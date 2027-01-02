"""Runner-owned Box selection over Host-owned execution and file services."""

from __future__ import annotations

import hashlib
import re

from langbot_plugin.api.entities.builtin.runner import box as runner_box
from langbot_plugin.box import client as box_client
from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError
from langbot_plugin.box.models import BoxExecutionStatus
from .binding import BoxRunGuard, BoxScope, RunBoxBinding, SessionHandle, binding_for, require_open_run
from .export_errors import export_error
from ..agent.runner.errors import RunValidationError
from ..agent.runner.run_context import run_context
from .transfers import BoxTransferCoordinator
from ..agent.runner.output_files import (
    OutputFile,
    RunOutputLimitError,
    outputs_for,
    run_artifact_context,
)
from ..api.http.service.tenant import require_workspace_uuid
from ..entity.box_session_id import backend_suffix, has_limits_revision
from ..entity.shared_sandbox import SharedSandbox
from ..i18n import t


#: The durable workspace of the workspace assistant, see ``assistant.py``.
ASSISTANT_WORKSPACE = 'assistant'


def prepare_run_box(ap, query, run_id, context, *, owner, selection, shared, plan):
    """Bind only the admitted identity and plan until a sandbox operation needs a backend."""

    async def setup(box):
        from .agent_workspace import AgentWorkspaceTurn
        from .managed_turn import ManagedBoxTurn

        run = run_context(query)
        selected = selection if selection is not None else await ap.box_service.resolve_workspace_selection(context)
        _require_current_run(query, run)
        if run.box is not box or run.run_id != run_id:
            raise BoxValidationError(t('Run file access has ended.'))
        box.backend = selected['backend']
        box.e2b_config = selected['e2b']
        box.limits = selected.get('limits', {})
        if shared is not None:
            box.shared = shared
        box.file_plan = plan
        box.managed_turn = ManagedBoxTurn.for_run(ap.box_service, query, run_id, context)
        if box.shared is None:
            box.agent_turn = AgentWorkspaceTurn.for_run(ap, box.backend, run_id, context, owner)

    return setup


def _require_current_run(query, state):
    if query is not None and run_context(query) is not state:
        raise BoxValidationError(t('Run file access has ended.'))
    require_open_run(state)


async def acquire_run_session(box, context, query, spec, backend, *, scope=None, shared=None):
    """Register the same run both on initial acquisition and after a command timeout."""
    state = run_context(query)
    sandbox = state.ensure_box()
    if sandbox.agent_turn is not None:
        return await sandbox.agent_turn.acquire(box, context, query, spec)
    turn = sandbox.managed_turn
    receipts = sandbox.receipts

    async def create(token=None):
        _require_current_run(query, state)
        if turn and turn.closed:
            raise BoxValidationError(t('Run file access has ended.'))
        if shared is not None and shared.receipt is not None:
            spec['expected_session_generation'] = shared.receipt[1]
        elif scope is not None:
            session_id = spec['session_id']
            # Pin the repeat CREATE itself. Rejecting its reply after a timeout
            # would leave an unrelated VM occupying the slot and break recovery.
            current = sandbox.binding
            previous = current.handle if isinstance(current, RunBoxBinding) else None
            if previous is None or not previous.matches_logical_id(session_id):
                previous = next((h for h in receipts.values() if h.matches_logical_id(session_id)), None)
            if previous is not None:
                if previous.scope != scope:
                    raise BoxValidationError(t('Box not found in the current Workspace'))
                spec['expected_session_generation'] = previous.generation
        return await box.create_session(
            context,
            {**spec, 'managed_turn_id': token} if token else spec,
            selected_backend=backend,
            selected_e2b_config=sandbox.e2b_config,
            selected_limits=sandbox.limits,
            query=query,
        )

    return await turn.acquire(getattr(box, 'client', None), create) if turn else await create()


class RunnerBoxService:
    def __init__(self, box):
        self.box = box

    @staticmethod
    async def _prepare(query, run_id=None):
        """First sandbox request pins the workspace once, before any session lookup."""
        run = run_context(query)
        require_open_run(run, run_id)
        box = run.ensure_box()
        if run.box_setup is not None:
            async with box.setup_lock:
                _require_current_run(query, run)
                if run.box_setup is not None:
                    await run.box_setup(box)
                    _require_current_run(query, run)
                    run.box_setup = None
        return run

    @staticmethod
    def plan_files(query, run_id: str, refs: list[str]) -> runner_box.RunBoxFiles | None:
        """Publish destinations without allocating, reading or staging any data."""
        if not hasattr(runner_box, 'RunBoxFiles') or not hasattr(box_client, 'EnsureOutbox'):
            return None
        state = run_context(query)
        available = state.inputs.files(query)
        paths = {}
        for ref in refs:
            if ref and (target := BoxTransferCoordinator.input_target(run_id, ref, available.get(ref))):
                paths[ref] = target[1]
        return runner_box.RunBoxFiles(run_id=run_id, outbox=f'/workspace/outbox/{run_id}', inputs=paths)

    @staticmethod
    def _shared_sandbox(context, state) -> SharedSandbox | None:
        shared = state.shared
        if shared is None:
            return None
        workspace = require_workspace_uuid(context)
        if isinstance(shared, str) and shared.startswith('scheduled-'):
            # Scheduled members supply a Host-derived task scope.
            shared = state.shared = SharedSandbox(workspace, shared)
        if not isinstance(shared, SharedSandbox) or state.agent_turn is not None:
            raise BoxValidationError('Invalid shared sandbox scope')
        shared.require_workspace(workspace)
        return shared

    def _visible(self, state, item) -> bool:
        # A list and a direct lookup must apply the same owner and network policy.
        if self.box.managed_admission_required and item.get('backend_name') == 'opensandbox':
            if item['session_id'] == ASSISTANT_WORKSPACE:
                return state.managed_assistant
            if item.get('network') == 'on':
                return False
        # Even when two nodes share one Box, each must acquire it before binding.
        if state.shared is None:
            return not item['session_id'].startswith(('scheduled-', 'workflow-'))
        receipt = state.receipts.get(item['session_id'])
        return receipt is not None and receipt.generation == item.get('session_generation')

    async def status(self, context, query=None):
        state = await self._prepare(query)
        shared = self._shared_sandbox(context, state.box)
        status = await self.box.get_status(context)
        _require_current_run(query, state)
        capacity = status.get('capacity', {})
        scope = shared.scope if shared else None
        global_only = False
        if self.box.managed_admission_required and status.get('available'):
            global_only = not await self.box.custom_session_scope(context)
            _require_current_run(query, state)
        if scope and global_only:
            raise BoxValidationError('Isolated sandbox scopes are unavailable on this plan')
        return {
            'enabled': self.box.enabled,
            'available': status.get('available', False),
            'limit': capacity.get('limit'),
            'used': capacity.get('used'),
            'remaining': capacity.get('remaining'),
            'required_reuse_key': 'global' if global_only else scope,
            'reason': status.get('connector_error'),
        }

    async def sessions(self, context, query=None, *, installation_uuid=None):
        state = await self._prepare(query)
        self._shared_sandbox(context, state.box)
        agent_turn = state.box.agent_turn
        if agent_turn is not None:
            agent_turn.authorize(context, installation_uuid)
            if not agent_turn.receipt:
                return []
        # Filter only with the authority that requested this snapshot.
        items = await self._all_sessions(context)
        _require_current_run(query, state)
        if agent_turn is not None:
            scope = BoxScope.for_run(context, state, None)
            return [
                item
                for item in items
                if item.get('durable_workspace') == agent_turn.name
                and SessionHandle.from_session(scope, item) == agent_turn.receipt
            ]
        return [item for item in items if not item.get('durable_workspace') and self._visible(state.box, item)]

    async def _all_sessions(self, context):
        context = await self.box.require_workspace_sandbox(context)
        return await self.box.client.get_sessions(action_context=self.box.action_context(context))

    async def _session(self, context, box_id):
        context = await self.box.require_workspace_sandbox(context)
        action = self.box.action_context(context)
        try:
            return await self.box.client.get_session(box_id, action_context=action)
        except BoxSessionNotFoundError:
            return None

    @staticmethod
    def public_session(item):
        return {'id': item['session_id'], 'status': item.get('status', 'idle')}

    async def _pin_selection(self, context, query, state):
        if not self.box.managed_admission_required and query is not None and state.box.e2b_config is None:
            selection = await self.box.resolve_workspace_selection(context)
            _require_current_run(query, state)
            if state.box.e2b_config is None:
                state.box.backend = state.box.backend or selection['backend']
                state.box.e2b_config = selection['e2b']
                state.box.limits = selection.get('limits', {})

    async def acquire(self, context, data, query=None, *, installation_uuid=None):
        state = await self._prepare(query)
        shared = self._shared_sandbox(context, state.box)
        scope = BoxScope.for_run(context, query, shared)
        await self._pin_selection(context, query, state)
        request = runner_box.BoxAcquireRequest.model_validate(data)
        key = request.reuse_key
        agent_turn = state.box.agent_turn
        if shared is not None:
            if key != shared.scope:
                raise BoxValidationError('The run requires its own sandbox scope')
            if self.box.managed_admission_required and not await self.box.custom_session_scope(context):
                raise BoxValidationError('Isolated sandbox scopes are unavailable on this plan')
        elif agent_turn is not None:
            agent_turn.authorize(context, installation_uuid)
        session_id = scope.logical_id(key, managed=self.box.managed_admission_required)
        # Plugin options cannot override policy, host mounts, or execution identity.
        if 'mounts' in request.options or 'local_mounts' in request.options:
            raise BoxValidationError(
                'Local Box mounts are no longer supported; remove mounts from the runner configuration'
            )
        if set(request.options) - {'image'}:
            raise BoxValidationError('Only the Box image can be specified; resource limits are Host-owned')
        spec = {'session_id': session_id, **request.options}
        _require_current_run(query, state)
        backend = state.box.backend
        result = await acquire_run_session(self.box, context, query, spec, backend, scope=scope, shared=shared)
        _require_current_run(query, state)
        if shared is not None:
            shared.pin(result)
        if query is not None:
            # The first receipt owns this ID, even if another acquire raced a replacement.
            handle = SessionHandle.from_session(scope, result)
            if state.box.receipts.setdefault(handle.session_id, handle) != handle:
                raise BoxValidationError(
                    t('Bound Box generation is no longer available; start a new run and explicitly acquire a Box')
                )
        return self.public_session(result)

    async def open(self, context, query, run_id, data, *, installation_uuid=None):
        """Select once per run. Competing opens must not allocate a losing key."""
        state = await self._prepare(query, run_id)
        request = runner_box.BoxAcquireRequest.model_validate(data)
        options = dict(request.options)
        planned = options.pop('run_files', False)
        if planned is not False:
            if planned is not True or state.box.file_plan is None or state.box.file_plan.run_id != run_id:
                raise BoxValidationError('No file plan for this Box run')
            data = {**data, 'options': options}
        async with state.box.binding_lock:
            _require_current_run(query, state)
            require_open_run(state, run_id)
            if state.box.binding is not None:
                shared = self._shared_sandbox(context, state.box)
                scope = BoxScope.for_run(context, query, shared)
                key = scope.logical_id(request.reuse_key, managed=self.box.managed_admission_required)
                if (
                    state.box.binding.scope != scope
                    or not state.box.binding.handle.matches_logical_id(key)
                    or (shared is not None and request.reuse_key != shared.scope)
                    or any(state.box.binding.spec.get(k) != v or k != 'image' for k, v in options.items())
                ):
                    raise BoxValidationError('A run cannot change its Box after binding')
                box_id = state.box.binding.session_id
            else:
                acquired = await self.acquire(context, data, query, installation_uuid=installation_uuid)
                _require_current_run(query, state)
                box_id = acquired['id']
                if box_id not in state.box.receipts:
                    raise BoxValidationError('Box acquisition has no matching receipt')
            result = await self._bind(context, query, run_id, box_id, installation_uuid=installation_uuid)
            if planned:
                state.box.binding.use_planned_files = True
            return result

    async def bind(self, context, query, run_id, box_id, *, durable=None, installation_uuid=None):
        state = await self._prepare(query, run_id)
        async with state.box.binding_lock:
            _require_current_run(query, state)
            return await self._bind(
                context, query, run_id, box_id, durable=durable, installation_uuid=installation_uuid
            )

    async def _bind(
        self,
        context,
        query,
        run_id,
        box_id,
        *,
        durable=None,
        installation_uuid=None,
    ):
        state = await self._prepare(query, run_id)
        shared = self._shared_sandbox(context, state.box)
        scope = BoxScope.for_run(context, query, shared)
        await self._pin_selection(context, query, state)
        agent_turn = state.box.agent_turn
        if agent_turn is not None:
            agent_turn.authorize(context, installation_uuid)
            if run_id != agent_turn.run_id or not agent_turn.receipt or agent_turn.receipt.session_id != box_id:
                raise BoxValidationError(t('Box not found in the current Workspace'))
            durable = agent_turn.name
        current = state.box.binding
        if current is not None:
            binding_for(query)
            if current.run_id != run_id or current.session_id != box_id or (current.scope and current.scope != scope):
                raise BoxValidationError('A run cannot change its Box after binding')
            return self.binding_info(current)
        item = await self._session(context, box_id)
        _require_current_run(query, state)
        if (
            item is None
            or item['session_id'] != box_id
            or (item.get('durable_workspace') or None) != durable
            or not self._visible(state.box, item)
        ):
            raise BoxValidationError(t('Box not found in the current Workspace'))
        backend = state.box.backend
        if backend is not None and item.get('backend_name') != backend:
            raise BoxValidationError('Box does not match the task sandbox backend')
        fields = ('image', 'network', 'cpus', 'memory_mb', 'pids_limit', 'read_only_rootfs', 'persistent')
        spec = {key: item[key] for key in fields if key in item}
        if backend is not None:
            spec['backend'] = backend
        if not self.box.managed_admission_required:
            limits = state.box.limits or {}
            if limits.get('config') and not has_limits_revision(box_id, limits['revision']):
                raise BoxValidationError('Box does not match the task workspace limits')
            if limits.get('config'):
                spec = self.box.apply_workspace_limits(spec, limits)
            selected_config = state.box.e2b_config
            if item.get('backend_name') == 'e2b' and selected_config is not None:
                suffix = backend_suffix('e2b', selected_config['revision'] if selected_config else None)
                if not item['session_id'].endswith(suffix):
                    raise BoxValidationError('Box does not match the task E2B configuration')
            if item.get('backend_name') == 'e2b' and selected_config:
                spec['e2b_config'] = selected_config['config']
        handle = SessionHandle.from_session(scope, item)
        generation = handle.generation
        if agent_turn is not None:
            if agent_turn.receipt != handle:
                raise BoxValidationError(t('The Agent workspace session has been replaced'))
            spec.update(
                durable_workspace=agent_turn.name,
                durable_turn_id=agent_turn.id,
                workspace_quota_mb=agent_turn.quota_mb,
            )
        # Selecting a visible pre-existing Box without acquire remains supported.
        # A run which acquired this ID must bind exactly the observed incarnation.
        expected = state.box.receipts.get(box_id)
        if expected is not None and expected != handle:
            raise BoxValidationError(
                t('Bound Box generation is no longer available; start a new run and explicitly acquire a Box')
            )
        turn = state.box.managed_turn
        managed = bool(turn and item.get('managed_turn_supported') and not durable)
        if managed:
            await turn.bind(self.box.client, run_id, box_id, generation)
            _require_current_run(query, state)
        binding = RunBoxBinding(
            run_id,
            expected or handle,
            spec,
            run_id,
            needs_file_cleanup=not managed,
            timeout_recovery_supported=item.get('timeout_recovery_supported') is True,
            retains_workspace_on_timeout=item.get('retains_workspace_on_timeout'),
        )
        outputs_for(query, run_id=run_id, create=True)
        state.box.binding = binding
        return self.binding_info(binding)

    @staticmethod
    def binding_info(binding):
        return {
            'box_id': binding.session_id,
            'outbox': f'/workspace/outbox/{binding.io_scope}',
        }

    async def prepare_paths(self, query, spec, request, action_context):
        """Resolve only literal Host destinations. Never parse or rewrite a command."""
        guard = BoxRunGuard(query)
        binding = guard.binding
        plan = guard.box.file_plan
        if plan is None or plan.run_id != binding.run_id or plan.outbox != self.binding_info(binding)['outbox']:
            raise BoxValidationError('The Box file plan has expired')
        if binding.session_generation != spec.expected_session_generation:
            raise BoxSessionNotFoundError('The Box generation changed before file preparation')

        def referenced(path, *, directory=False):
            if request is not None:
                return request.path == path or (directory and request.path.startswith(path + '/'))
            end = r'(?![\w.-])' if directory else r'(?![\w./-])'
            literal = r'(?<![\w./-])' + re.escape(path) + end
            return any(
                path in text and re.search(literal, text) for text in (spec.cmd, spec.workdir, *spec.env.values())
            )

        refs = [ref for ref, path in plan.inputs.items() if referenced(path)]
        if refs:
            result = await self.import_attachments(query, refs)
            guard.check_target()
            if [(item['id'], item['path']) for item in result['items']] != [(key, plan.inputs[key]) for key in refs]:
                raise BoxValidationError('The Box input receipt does not match the file plan')
        if not referenced(plan.outbox, directory=True):
            return
        async with binding.recovery_lock:
            guard.check_target()
            if binding.outbox_generation == guard.handle.generation:
                return
            # The user's workdir may itself be the new directory. This fixed file
            # operation carries no user command, environment or artifact mounts.
            setup = spec.model_copy(update={'cmd': '', 'env': {}, 'workdir': '/workspace', 'artifact_mounts': []})
            binding.needs_file_cleanup = True
            result = await self.box.client.execute_file_operation(
                setup, box_client.EnsureOutbox(io_scope=binding.io_scope), action_context=action_context
            )
            await self.box._validated_execution_context(guard.context)
            guard.check_target()
            if not result.ok:
                # This operation runs before normal dispatch, so account for a confirmed
                # retirement here before a subsequent input upload uses the old lease.
                if result.status == BoxExecutionStatus.TIMED_OUT:
                    binding.timed_out_reset = True
                raise BoxValidationError(result.stderr or 'Could not prepare the run output directory')
            if result.file_result != {'ok': True, 'op': 'ensure_outbox', 'files': []}:
                raise BoxValidationError('Invalid Box output directory receipt')
            binding.outbox_generation = guard.handle.generation

    async def restore_pending_inputs(self, query, binding: RunBoxBinding) -> None:
        """Under recovery_lock, restore only refs successfully imported into the retired Box."""
        if not binding.pending_inputs:
            return
        guard = BoxRunGuard(query)
        if guard.binding is not binding:
            raise BoxValidationError(t('The Box binding changed during timeout recovery'))

        def check_target() -> None:
            guard.check_target()
            if binding.timed_out_reset:
                raise BoxValidationError(t('The Box generation changed during attachment import'))

        available = guard.run.inputs.files(query)
        # A retained directory can contain user edits. On older managed OpenSandbox
        # peers the presence of a file pool is unknown, so only verify the file.
        retained = (
            binding.spec.get('durable_workspace')
            or binding.retains_workspace_on_timeout is True
            or (
                binding.retains_workspace_on_timeout is not False
                and self.box.managed_admission_required
                and binding.backend_name == 'opensandbox'
            )
        )
        for key, previous in list(binding.pending_inputs.items()):
            if key not in available:
                raise BoxValidationError(t('The Box input could not be restored. Start a new run.'))
            if retained:
                context = await self.box.require_workspace_sandbox(guard.context)
                check_target()
                content = await self.box.client.download_file(
                    binding.session_id,
                    previous['path'],
                    action_context=self.box.action_context(context),
                    expected_session_generation=guard.handle.generation,
                )
                await self.box._validated_execution_context(context)
                scope = binding.input_scope(key)
                if hashlib.sha256(content).hexdigest() != binding.input_digests.get(scope):
                    raise BoxValidationError(t('The Box input could not be restored. Start a new run.'))
            else:
                item = await self.box.materialize_inbound_attachment(query, key, available[key])
                if not item or item.get('path') != previous['path']:
                    raise BoxValidationError(t('The Box input could not be restored. Start a new run.'))
            check_target()
            binding.imported[key] = binding.pending_inputs.pop(key)

    async def import_attachments(self, query, attachment_ids):
        guard = BoxRunGuard(query)
        binding = guard.binding
        available = guard.run.inputs.files(query)
        ids = list(available) if attachment_ids is None else attachment_ids
        if not isinstance(ids, list) or any(type(key) is not str or key not in available for key in ids):
            raise BoxValidationError('Unknown input attachment reference')
        if len(ids) != len(set(ids)):
            raise BoxValidationError('Duplicate input attachment reference')
        for _ in range(2):
            if binding.needs_recovery:
                await self.box._recover_timed_out_binding(query, binding)
            async with binding.recovery_lock:
                guard.check()
                if binding.needs_recovery:
                    continue
                generation = binding.session_generation
                if binding.imported_generation != generation:
                    binding.imported.clear()
                    binding.imported_generation = generation
                results = {}
                retry_generation = False
                for key in ids:
                    if binding.session_generation != generation or binding.timed_out_reset:
                        retry_generation = True
                        break
                    if key in binding.imported:
                        results[key] = binding.imported[key]
                        continue
                    try:
                        item = await self.box.materialize_inbound_attachment(query, key, available[key])
                    except BoxSessionNotFoundError:
                        migrated = (
                            generation is not None
                            and binding.session_generation is not None
                            and binding.is_timeout_recovery_ancestor(generation, binding.session_generation)
                        )
                        if migrated or binding.timed_out_reset:
                            retry_generation = True
                            break
                        raise
                    if binding.session_generation != generation or binding.timed_out_reset:
                        retry_generation = True
                        break
                    guard.check()
                    if not item:
                        raise BoxValidationError(f'Failed to import input attachment {key}')
                    entry = {'id': key, **item}
                    binding.imported[key] = entry
                    results[key] = entry
                if not retry_generation:
                    return {'items': [results[key] for key in ids]}
        raise BoxValidationError(t('The Box generation changed during attachment import'))

    async def export_files(self, query, paths):
        guard = BoxRunGuard(query)
        if not isinstance(paths, list) or not paths or len(paths) > self.box.ATTACHMENT_MAX_FILES:
            raise BoxValidationError(f'paths must contain 1 to {self.box.ATTACHMENT_MAX_FILES} file paths')
        if any(
            not isinstance(p, str)
            or not p.startswith('/')
            or '\\' in p
            or '\x00' in p
            or any(c in {'', '.', '..'} for c in p.split('/')[1:])
            for p in paths
        ):
            raise BoxValidationError('paths must be normalized absolute sandbox file paths')
        if len(set(paths)) != len(paths):
            raise BoxValidationError('Duplicate export file paths')
        outputs = guard.outputs
        async with outputs.lock:
            guard.check()
            items = await self.box.collect_selected_files(query, paths)
            guard.check()
            context = run_artifact_context(query)
            files = [
                OutputFile(
                    item['name'],
                    item['content'],
                    item['mime_type'],
                    item['type'],
                    item['digest'],
                    source_path=item['_outbox_path'],
                )
                for item in items
            ]
            try:
                selected = await outputs.register_batch(
                    self.box.ap,
                    query,
                    files,
                    source_is_current=guard.is_current,
                    interruptible=True,
                    byte_limit=self.box.ATTACHMENT_MAX_TOTAL_BYTES,
                )
                try:
                    warning = await self.box.clear_selected_files(query, items)
                except Exception:
                    warning = 'Files accepted, but cleanup failed; do not repeat delivery.'
                await outputs.check_committed(self.box.ap, query, context, guard.is_current)
            except RunOutputLimitError as exc:
                raise export_error(
                    exc.kind,
                    limit=exc.limit,
                    actual=exc.actual,
                    remaining=exc.remaining,
                    path=exc.source_path,
                    absolute_path=True,
                ) from exc
            except RunValidationError as exc:
                raise BoxValidationError(str(exc)) from exc
            excluded = outputs.submitted | outputs.unconfirmed
            return {
                'warning': warning,
                'selected_ids': [key for key in selected if key not in excluded],
                'items': [dict(item) for key, item in outputs.exported.items() if key not in excluded],
            }
