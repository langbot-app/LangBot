"""Authenticated Box resources and sandbox-bound file transfers."""

from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.runtime.io.handler import ActionResponse
from ..box.runner import RunnerBoxService
from ..box.export_errors import BoxExportError
from .agent_run_support import _resolve_action_query, _validate_agent_run_session


def register(h):
    async def dispatch(action, data):
        action_context, _ = await h._require_plugin_action_context()
        context = h._execution_context(action_context)
        query = None
        run_id = data.get('run_id')
        context_actions = {
            Action.OPEN_BOX,
            Action.BIND_BOX,
            Action.IMPORT_BOX_ATTACHMENTS,
            Action.EXPORT_BOX_FILES,
        }
        if action in context_actions and not run_id:
            return ActionResponse.error('run_id is required for Box context operations')
        if run_id:
            session, error = await _validate_agent_run_session(
                run_id,
                data.get('caller_plugin_identity'),
                h.ap,
                'Box API',
                api_capability='box',
            )
            if error:
                return error
            query = _resolve_action_query({}, session, h.ap, action_context)
            if query is None:
                return ActionResponse.error('The current execution context has expired')
            from ..agent.runner.run_context import run_context

            run_context(query).require_open(run_id)
        service = RunnerBoxService(h.ap.box_service)
        if action == Action.GET_BOX_STATUS:
            return ActionResponse.success(await service.status(context, query))
        if action == Action.LIST_BOXES:
            return ActionResponse.success(
                {
                    'items': [
                        service.public_session(s)
                        for s in await service.sessions(
                            context, query, installation_uuid=action_context.installation_uuid
                        )
                    ]
                }
            )
        if action in {Action.ACQUIRE_BOX, Action.OPEN_BOX}:
            request = {k: v for k, v in data.items() if k not in {'run_id', 'caller_plugin_identity'}}
            if action == Action.OPEN_BOX:
                return ActionResponse.success(
                    await service.open(
                        context, query, run_id, request, installation_uuid=action_context.installation_uuid
                    )
                )
            return ActionResponse.success(
                await service.acquire(context, request, query, installation_uuid=action_context.installation_uuid)
            )
        if action == Action.BIND_BOX:
            return ActionResponse.success(
                await service.bind(
                    context, query, run_id, data['box_id'], installation_uuid=action_context.installation_uuid
                )
            )
        if action == Action.IMPORT_BOX_ATTACHMENTS:
            return ActionResponse.success(await service.import_attachments(query, data.get('attachment_ids')))
        if action == Action.EXPORT_BOX_FILES:
            return ActionResponse.success(await service.export_files(query, data.get('paths')))
        raise ValueError('Unsupported Box action')

    def register_action(action):
        @h.action(action)
        async def invoke(data):
            try:
                return await dispatch(action, data)
            except BoxExportError as exc:
                return ActionResponse.error(str(exc), data={'error': exc.error.model_dump(mode='json')})
            except Exception as exc:
                return ActionResponse.error(f'{type(exc).__name__}: {exc}')

    for action in (
        Action.GET_BOX_STATUS,
        Action.LIST_BOXES,
        Action.ACQUIRE_BOX,
        Action.OPEN_BOX,
        Action.BIND_BOX,
        Action.IMPORT_BOX_ATTACHMENTS,
        Action.EXPORT_BOX_FILES,
    ):
        register_action(action)
