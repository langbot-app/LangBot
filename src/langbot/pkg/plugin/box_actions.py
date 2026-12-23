"""Authenticated plugin Box resources and invocation file operations."""

from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.runtime.io.handler import ActionResponse
from ..agent.runner.output_files import commit_run_files, outputs_for, read_run_file, register_run_output
from ..box.runner import RunnerBoxService
from ..box.export_errors import BoxExportError
from .agent_run_support import _get_run_authorization, _validate_agent_run_session


def register(h):
    upload_action = getattr(Action, 'REGISTER_RUN_OUTPUT', None)

    async def dispatch(action, data):
        from .handler import _resolve_action_query

        action_context, _ = await h._require_plugin_action_context()
        context = h._execution_context(action_context)
        query = None
        run_id = data.get('run_id')
        context_actions = {
            upload_action,
            Action.OPEN_BOX,
            Action.BIND_BOX,
            Action.IMPORT_BOX_ATTACHMENTS,
            Action.EXPORT_BOX_FILES,
            Action.READ_RUN_FILE,
            Action.COMMIT_RUN_FILES,
        }
        if action in context_actions and not run_id:
            return ActionResponse.error('run_id is required for Box context operations')
        if run_id:
            shared_output = action in {Action.READ_RUN_FILE, Action.COMMIT_RUN_FILES}
            capability = 'run_outputs' if action == upload_action else 'box'
            session, error = await _validate_agent_run_session(
                run_id,
                data.get('caller_plugin_identity'),
                h.ap,
                'Box API',
                api_capability=None if shared_output else capability,
            )
            if error:
                return error
            if shared_output:
                allowed = _get_run_authorization(session).get('available_apis', {})
                if not (allowed.get('run_outputs') or allowed.get('box')):
                    return ActionResponse.error('Run file access not authorized')
            query = _resolve_action_query(
                {} if shared_output or action == upload_action else data, session, h.ap, action_context
            )
            if query is None:
                return ActionResponse.error('The current execution context has expired')
            from ..box.binding import run_context

            run_context(query).require_open(run_id)
            if shared_output:
                outputs_for(query, run_id=run_id)
        if action == upload_action:
            result = await register_run_output(
                h.ap,
                query,
                run_id,
                data.get('filename'),
                data.get('content_base64'),
                data.get('mime_type', 'application/octet-stream'),
                data.get('upload_id'),
            )
            return ActionResponse.success(result)
        if action == Action.READ_RUN_FILE:
            return ActionResponse.success(
                await read_run_file(
                    h.ap,
                    query,
                    data['file_id'],
                    **{
                        key: data[key]
                        for key in ('mode', 'offset', 'max_chars', 'page_start', 'page_end')
                        if key in data
                    },
                )
            )
        if action == Action.COMMIT_RUN_FILES:
            return ActionResponse.success(await commit_run_files(h.ap, query, data.get('file_ids')))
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

    if upload_action is not None:
        register_action(upload_action)
    for action in (
        Action.GET_BOX_STATUS,
        Action.LIST_BOXES,
        Action.ACQUIRE_BOX,
        Action.OPEN_BOX,
        Action.BIND_BOX,
        Action.IMPORT_BOX_ATTACHMENTS,
        Action.EXPORT_BOX_FILES,
        Action.READ_RUN_FILE,
        Action.COMMIT_RUN_FILES,
    ):
        register_action(action)
