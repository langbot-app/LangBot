from __future__ import annotations

from typing import TYPE_CHECKING

from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError

from ..i18n import t

if TYPE_CHECKING:
    import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query
    from .service import BoxService


class BoxBindingRecoveryCoordinator:
    def __init__(self, box: BoxService):
        self._box = box

    async def recover_timed_out_binding(
        self, query: pipeline_query.Query, binding, *, retired_generation: str | None = None
    ) -> None:
        """Coalesce recoveries without taking the output lock held by file operations."""
        box = self._box
        from .runner import RunnerBoxService, acquire_run_session, binding_for

        run_id, session_id = binding.run_id, binding.session_id
        initial = binding.session_generation
        if retired_generation is None:
            if not initial or not (binding.timed_out_reset or binding.pending_inputs):
                return
            if getattr(query, '_sandbox_scope', None) is not None:
                raise BoxSessionNotFoundError('The shared sandbox expired. Restart the task.')
            if not binding.timeout_recovery_supported:
                raise BoxSessionNotFoundError(
                    t('Bound Box generation is no longer available; start a new run and explicitly acquire a Box')
                )
            source = initial
        else:
            source = retired_generation
            if not initial or (source != initial and not binding.is_timeout_recovery_ancestor(source, initial)):
                raise BoxValidationError(t('Box retirement does not match the bound generation'))

        def current_turn():
            return getattr(query, '_agent_box_turn', None) or getattr(query, '_managed_box_turn', None)

        turn = current_turn()
        context = box._query_execution_context(query)

        def check_run():
            if (
                binding_for(query) is not binding
                or binding.run_id != run_id
                or binding.session_id != session_id
                or binding.outputs.closed
                or current_turn() is not turn
                or (turn is not None and (turn.closed or turn.run_id != run_id))
                or box._query_execution_context(query) != context
            ):
                raise BoxValidationError(t('The Box binding changed during timeout recovery'))

        async with binding.recovery_lock:
            check_run()
            if getattr(query, '_sandbox_scope', None) is not None:
                raise BoxSessionNotFoundError('The shared sandbox expired. Restart the task.')
            execution_context = await box._validated_execution_context(context)
            check_run()
            old_generation = binding.session_generation
            if old_generation != source:
                if not old_generation or not binding.is_timeout_recovery_ancestor(source, old_generation):
                    raise BoxValidationError(t('The Box generation changed during timeout recovery'))
            if not binding.timed_out_reset and (old_generation != source or retired_generation is None):
                # Another caller may already have recovered the session. Retry only
                # unfinished inputs, never allocate another successor for them.
                await RunnerBoxService(box).restore_pending_inputs(query, binding)
                check_run()
                return
            reacquire_spec = {
                key: value
                for key, value in binding.spec.items()
                if key
                not in (
                    'backend',
                    'e2b_config',
                    'credential_source',
                    'expected_session_generation',
                    'recover_from_generation',
                )
            }
            reacquire_spec['session_id'] = session_id
            reacquire_spec['recover_from_generation'] = old_generation
            recreated = await acquire_run_session(
                box, execution_context, query, reacquire_spec, binding.spec.get('backend')
            )
            await box._validated_execution_context(execution_context)
            check_run()
            generation = recreated.get('session_generation')
            if (
                binding.session_generation != old_generation
                or recreated.get('session_id') != session_id
                or not isinstance(generation, str)
                or not generation.strip()
                or generation == old_generation
                or generation in binding.recovered_generations
                or (binding.backend_name is not None and recreated.get('backend_name') != binding.backend_name)
                or recreated.get('sandbox_config_revision') != binding.sandbox_config_revision
            ):
                raise BoxValidationError(t('Timeout recovery did not return a matching Box successor'))
            binding.recovered_generations[old_generation] = generation
            binding.session_generation = generation
            binding.retains_workspace_on_timeout = recreated.get('retains_workspace_on_timeout')
            receipts = getattr(query, '_box_acquisitions', None)
            successor = binding.handle
            if receipts is not None and successor is not None:
                receipts[session_id] = successor
            binding.pending_inputs.update(binding.imported)
            binding.imported.clear()
            binding.imported_generation = generation
            binding.timed_out_reset = False
            await RunnerBoxService(box).restore_pending_inputs(query, binding)
            check_run()
