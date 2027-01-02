"""Run-scoped output handles for plugin Runners, independent of the execution backend."""

from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIException
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.runtime.io.handler import ActionResponse

from ..agent.runner.output_files import commit_run_files, outputs_for, read_run_file, register_run_output
from ..agent.runner.run_context import run_context
from .agent_run_support import _get_run_authorization, _resolve_action_query, _validate_agent_run_session


def register(h):
    async def dispatch(action, data):
        action_context, _ = await h._require_plugin_action_context()
        run_id = data.get('run_id')
        if not run_id:
            return ActionResponse.error('run_id is required')
        session, error = await _validate_agent_run_session(
            run_id,
            data.get('caller_plugin_identity'),
            h.ap,
            'Run file',
            api_capability=None if action == Action.READ_RUN_FILE else 'run_outputs',
        )
        if error:
            return error
        allowed = _get_run_authorization(session).get('available_apis', {})
        if action == Action.READ_RUN_FILE and not (allowed.get('output_read') or allowed.get('run_outputs')):
            return ActionResponse.error('Run file access not authorized')
        if action == Action.COMMIT_RUN_FILES and allowed.get('output_commit') is not True:
            return ActionResponse.error('Run file publication not authorized')

        # Resolve only the session's Query. A caller-supplied query_id cannot select another run.
        query = _resolve_action_query({}, session, h.ap, action_context)
        if query is None:
            return ActionResponse.error('The current execution context has expired')
        run_context(query).require_open(run_id)
        if action == Action.REGISTER_RUN_OUTPUT:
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

        outputs_for(query, run_id=run_id)
        if action == Action.READ_RUN_FILE:
            options = {
                key: data[key] for key in ('mode', 'offset', 'max_chars', 'page_start', 'page_end') if key in data
            }
            return ActionResponse.success(await read_run_file(h.ap, query, data['file_id'], **options))
        if action == Action.COMMIT_RUN_FILES:
            return ActionResponse.success(await commit_run_files(h.ap, query, data.get('file_ids'), run_id=run_id))
        raise ValueError('Unsupported run file action')

    def register_action(action):
        @h.action(action)
        async def invoke(data):
            try:
                return await dispatch(action, data)
            except AgentAPIException as exc:
                return ActionResponse.error(str(exc), data={'error': exc.error.model_dump(mode='json')})
            except Exception as exc:
                return ActionResponse.error(f'{type(exc).__name__}: {exc}')

    for action in (Action.REGISTER_RUN_OUTPUT, Action.READ_RUN_FILE, Action.COMMIT_RUN_FILES):
        register_action(action)
