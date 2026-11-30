"""LangBot MCP server definition.

Wraps a curated subset of LangBot's HTTP service API as MCP tools. Tools call
the existing service layer directly (not the HTTP API over the network), so the
MCP surface stays aligned with the API by construction.

IMPORTANT: when you add, remove, or change an HTTP API endpoint that should be
agent-accessible, update the corresponding MCP tool here AND the skills under
``skills/`` (see AGENTS.md). The MCP tool surface and the API must stay aligned.

Scope (first version): core read operations plus the most common writes for
bots, pipelines, LLM/embedding models, knowledge bases, MCP servers, skills,
and read-only system info. This intentionally does NOT expose every one of the
~25 HTTP route groups — that keeps the agent surface small, safe, and
maintainable. Extend deliberately.
"""

from __future__ import annotations

import json
import base64
import binascii
import typing
import functools
import datetime as dt
from mcp import types as mcp_types

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from ..application import ApplicationAPIException
from ..application.artifact_operations import MAX_ARTIFACT_BYTES

from ..http.authz import Permission, require_permission
from .context import get_request_context
from ...i18n import error_text, language_scope
from ...telemetry import usage
from ...i18n.workspace import get_workspace_language, set_workspace_language

if typing.TYPE_CHECKING:
    from ...core import app as app_module


INSTRUCTIONS = """\
This MCP server manages a LangBot instance. LangBot is an LLM-native instant
messaging bot platform. Use these tools to inspect and manage bots, agents, Chats
(stored and named `pipeline` in tool names and fields),
models, knowledge bases, MCP servers, skills and scheduled tasks.

Authentication uses a LangBot API key (web-UI-created `lbk_...` key or the
global API key from config.yaml), passed as the `X-API-Key` header or
`Authorization: Bearer <key>`.

Prefer the `list_*` / `get_*` tools to discover resources before mutating. All
identifiers are UUIDs unless noted. Mutating tools take JSON objects matching
the same shape as the LangBot HTTP API request bodies.
"""


def _dump(value: typing.Any) -> str:
    """Serialize a tool result to a compact JSON string for the agent."""
    return json.dumps(value, ensure_ascii=False, default=str)


def _authorized(permission: Permission):
    context = get_request_context()
    require_permission(context, permission)
    return context


class LangBotMCPServer:
    """Builds and owns the FastMCP instance for LangBot."""

    def __init__(self, ap: app_module.Application) -> None:
        self.ap = ap
        # Stateless HTTP so the server does not need sticky sessions behind a
        # load balancer; json_response keeps responses simple (no SSE stream
        # required for unary tool calls).
        self.mcp = FastMCP(
            name='LangBot',
            instructions=INSTRUCTIONS,
            stateless_http=True,
            json_response=True,
        )
        self._register_tools()

    # ------------------------------------------------------------------ #
    # Tool registration
    # ------------------------------------------------------------------ #
    def _register_tools(self) -> None:
        ap = self.ap
        mcp = self

        async def artifact_operation(operation, context, payload):
            try:
                return await ap.application_api.execute(operation, context, payload)
            except ApplicationAPIException as exc:
                raise ToolError(error_text(exc.error.code, exc.error.message)) from exc

        async def schedule_operation(operation, context, payload):
            try:
                return await ap.application_api.execute(operation, context, payload)
            except ApplicationAPIException as exc:
                raise ToolError(error_text(exc.error.code, exc.error.message)) from exc

        @mcp.tool(
            description='Read the output publication policy owned by this authenticated caller for an Agent, Chat (pipeline) or event processor.'
        )
        async def get_artifact_publication(
            producer_type: typing.Literal['agent', 'pipeline', 'event_processor'], producer_id: str
        ) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await artifact_operation(
                    'artifact.publication.get',
                    context,
                    {
                        'producer_type': producer_type,
                        'producer_id': producer_id,
                    },
                )
            )

        @mcp.tool(
            description='Explicitly enable or disable producer output publication to this authenticated named account or API key. Cannot choose another recipient; requires resource.manage and resource.view.'
        )
        async def set_artifact_publication(
            producer_type: typing.Literal['agent', 'pipeline', 'event_processor'], producer_id: str, enabled: bool
        ) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(
                await artifact_operation(
                    'artifact.publication.set',
                    context,
                    {
                        'producer_type': producer_type,
                        'producer_id': producer_id,
                        'enabled': enabled,
                    },
                )
            )

        @mcp.tool(
            description='Disable this caller-owned producer publication policy, invalidating in-flight publication grants without changing existing asset recipients.'
        )
        async def disable_artifact_publication(
            producer_type: typing.Literal['agent', 'pipeline', 'event_processor'], producer_id: str
        ) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(
                await artifact_operation(
                    'artifact.publication.disable',
                    context,
                    {
                        'producer_type': producer_type,
                        'producer_id': producer_id,
                    },
                )
            )

        @mcp.tool(
            description='Upload a base64 file as a temporary caller-owned Artifact (10 MiB maximum). Returns a reference and metadata; does not make it readable by other callers.'
        )
        async def create_artifact(
            filename: str,
            content_base64: str,
            mime_type: str = 'application/octet-stream',
            ttl_seconds: int = 86400,
        ) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            if len(content_base64) > 4 * ((MAX_ARTIFACT_BYTES + 2) // 3):
                raise ToolError(error_text('artifact_too_large', 'Artifact exceeds the size limit.'))
            try:
                content = base64.b64decode(content_base64, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ToolError('Invalid base64 file content') from exc
            return _dump(
                await artifact_operation(
                    'artifact.create',
                    context,
                    {
                        'filename': filename,
                        'content': content,
                        'mime_type': mime_type,
                        'ttl_seconds': ttl_seconds,
                    },
                )
            )

        @mcp.tool(
            description='Reference one file in a fixed Skill version without copying its package. Requires source permission; the resulting Artifact ID does not grant access.'
        )
        async def create_skill_resource_artifact(
            skill_name: str,
            revision: str,
            path: str,
            ttl_seconds: int = 86400,
        ) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(
                await artifact_operation(
                    'artifact.skill_resource.create',
                    context,
                    {'skill_name': skill_name, 'revision': revision, 'path': path, 'ttl_seconds': ttl_seconds},
                )
            )

        @mcp.tool(
            description='Get metadata for a caller-owned Artifact without reading its content. The reference is not an access grant.'
        )
        async def get_artifact(artifact_id: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await artifact_operation('artifact.get', context, {'artifact_id': artifact_id}))

        @mcp.tool(
            description='Transfer exact Artifact bytes as base64 within max_bytes (at most 10 MiB). This file API does not extract text, render PDF pages or establish that a model understands the file.'
        )
        async def read_artifact(artifact_id: str, max_bytes: int = MAX_ARTIFACT_BYTES) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            result = await artifact_operation(
                'artifact.read',
                context,
                {
                    'artifact_id': artifact_id,
                    'max_bytes': max_bytes,
                },
            )
            return _dump(
                {
                    'metadata': result['metadata'],
                    'encoding': 'base64',
                    'content': base64.b64encode(result['content']).decode('ascii'),
                }
            )

        @mcp.tool(
            description='Read bounded text, a structured image or native PDF from an owned Artifact. PDF auto/text excludes visual content; native needs model file support. Page rendering is unavailable.'
        )
        async def read_artifact_content(
            artifact_id: str,
            mode: str = 'auto',
            offset: int = 0,
            max_chars: int = 8192,
            page_start: int = 1,
            page_end: int | None = None,
        ) -> mcp_types.CallToolResult:
            context = _authorized(Permission.RESOURCE_VIEW)
            elements = await artifact_operation(
                'artifact.read_content',
                context,
                {
                    'artifact_id': artifact_id,
                    'mode': mode,
                    'offset': offset,
                    'max_chars': max_chars,
                    'page_start': page_start,
                    'page_end': page_end,
                },
            )
            blocks = []
            for element in elements:
                if element['type'] == 'text':
                    blocks.append(mcp_types.TextContent(type='text', text=element['text']))
                else:
                    data_url = element.get('image_base64') or element['file_base64']
                    header, blob = data_url.split(';base64,', 1)
                    mime = header[5:]
                    if element['type'] == 'image_base64':
                        blocks.append(mcp_types.ImageContent(type='image', data=blob, mimeType=mime))
                    else:
                        blocks.append(
                            mcp_types.EmbeddedResource(
                                type='resource',
                                resource=mcp_types.BlobResourceContents(
                                    uri=f'artifact://{artifact_id}',
                                    blob=blob,
                                    mimeType=mime,
                                ),
                            )
                        )
            return mcp_types.CallToolResult(content=blocks)

        # ----- Scheduled tasks --------------------------------------- #
        @mcp.tool(
            description='List scheduled tasks in the authenticated Workspace. Archived tasks are hidden by default.'
        )
        async def list_schedules(
            status: str | None = None,
            owner_type: str | None = None,
            action_type: str | None = None,
            include_archived: bool = False,
        ) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await schedule_operation(
                    'schedule.list',
                    context,
                    {
                        'status': status,
                        'owner_type': owner_type,
                        'action_type': action_type,
                        'include_archived': include_archived,
                    },
                )
            )

        @mcp.tool(description='Get one scheduled task by UUID. Discover UUIDs with list_schedules.')
        async def get_schedule(schedule_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await schedule_operation('schedule.get', context, {'schedule_uuid': schedule_uuid}))

        @mcp.tool(description='Preview upcoming fire times for a schedule definition without creating a task.')
        async def preview_schedule(schedule_data: dict, count: int = 5) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await schedule_operation('schedule.preview', context, {'schedule_data': schedule_data, 'count': count})
            )

        @mcp.tool(description='Create a validated tenant-scoped scheduled task.')
        async def create_schedule(schedule_data: dict) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await schedule_operation('schedule.create', context, {'schedule_data': schedule_data}))

        @mcp.tool(description='Update a scheduled task definition by UUID.')
        async def update_schedule(schedule_uuid: str, schedule_data: dict) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(
                await schedule_operation(
                    'schedule.update', context, {'schedule_uuid': schedule_uuid, 'schedule_data': schedule_data}
                )
            )

        @mcp.tool(description='Pause a scheduled task and retain its definition.')
        async def pause_schedule(schedule_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await schedule_operation('schedule.pause', context, {'schedule_uuid': schedule_uuid}))

        @mcp.tool(description='Resume a paused scheduled task.')
        async def resume_schedule(schedule_uuid: str, run_at: str | None = None) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            parsed_run_at = None if run_at is None else dt.datetime.fromisoformat(run_at.replace('Z', '+00:00'))
            return _dump(
                await schedule_operation(
                    'schedule.resume', context, {'schedule_uuid': schedule_uuid, 'run_at': parsed_run_at}
                )
            )

        @mcp.tool(description='Archive a scheduled task while retaining its run history.')
        async def archive_schedule(schedule_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await schedule_operation('schedule.archive', context, {'schedule_uuid': schedule_uuid}))

        @mcp.tool(description='Permanently delete a scheduled task by UUID.')
        async def delete_schedule(schedule_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await schedule_operation('schedule.delete', context, {'schedule_uuid': schedule_uuid}))

        @mcp.tool(description='Trigger a scheduled task immediately and return its run record.')
        async def trigger_schedule(schedule_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await schedule_operation('schedule.trigger', context, {'schedule_uuid': schedule_uuid}))

        @mcp.tool(description='List recent runs for one scheduled task.')
        async def list_schedule_runs(schedule_uuid: str, limit: int = 50) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await schedule_operation('schedule.runs', context, {'schedule_uuid': schedule_uuid, 'limit': limit})
            )

        @mcp.tool(description='Cancel one running scheduled occurrence.')
        async def cancel_schedule_run(schedule_uuid: str, run_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(
                await schedule_operation(
                    'schedule.run_cancel', context, {'schedule_uuid': schedule_uuid, 'run_uuid': run_uuid}
                )
            )

        @mcp.tool(
            description='Add a persistent pin to a caller-owned Artifact without widening its access permissions.'
        )
        async def retain_artifact(artifact_id: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await artifact_operation('artifact.retain', context, {'artifact_id': artifact_id}))

        @mcp.tool(description='Release the caller-owned persistent pin and restore the temporary expiry grace period.')
        async def release_artifact(artifact_id: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await artifact_operation('artifact.release', context, {'artifact_id': artifact_id}))

        @mcp.tool(
            description='Delete an unpinned caller-owned Artifact. Refuses deletion while a persistent pin is in use.'
        )
        async def delete_artifact(artifact_id: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await artifact_operation('artifact.delete', context, {'artifact_id': artifact_id}))

        @mcp.tool(description="List the public URLs of an installed plugin's Webhook components.")
        async def list_plugin_webhooks(author: str, plugin_name: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await ap.application_api.invoke(
                    'plugin.webhooks', context, {'author': author, 'plugin_name': plugin_name}
                )
            )

        @mcp.tool(description='Inspect plugin installation permissions and pending member confirmation.')
        async def get_plugin_permissions(author: str, plugin_name: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await ap.application_api.invoke(
                    'plugin.permissions.get', context, {'author': author, 'plugin_name': plugin_name}
                )
            )

        @mcp.tool(
            description='Replace plugin grants with a subset of existing grants. API keys cannot confirm or add grants; use WebUI.'
        )
        async def revoke_plugin_permissions(
            author: str,
            plugin_name: str,
            workspace_operations: list[str],
            capabilities: list[str],
        ) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(
                await ap.application_api.invoke(
                    'plugin.permissions.update',
                    context,
                    {
                        'author': author,
                        'plugin_name': plugin_name,
                        'workspace_operations': workspace_operations,
                        'capabilities': capabilities,
                        'confirm': False,
                    },
                )
            )

        @mcp.tool(description='Get the Workspace language used for backend messages and default bot replies.')
        async def get_workspace_message_language() -> str:
            context = _authorized(Permission.WORKSPACE_VIEW)
            return _dump({'language': await get_workspace_language(ap, context.workspace_uuid, refresh=True)})

        @mcp.tool(
            description='Set the Workspace message language. Requires workspace.update; does not change personal UI language.'
        )
        async def set_workspace_message_language(
            language: typing.Literal['en_US', 'zh_Hans', 'zh_Hant', 'ja_JP', 'es_ES', 'ru_RU', 'th_TH', 'vi_VN'],
        ) -> str:
            context = _authorized(Permission.WORKSPACE_UPDATE)
            return _dump({'language': await set_workspace_language(ap, context.workspace_uuid, language)})

        @mcp.tool(description='Get the Workspace sandbox backend and detected selectable environments.')
        async def get_workspace_sandbox(refresh: bool = False) -> str:
            context = _authorized(Permission.WORKSPACE_VIEW)
            return _dump(await ap.application_api.execute('workspace.sandbox.get', context, {'refresh': refresh}))

        @mcp.tool(
            description='Set the Workspace sandbox backend for new tasks. Existing tasks keep their Box. Requires workspace.update.'
        )
        async def set_workspace_sandbox(
            backend: typing.Literal['docker', 'e2b', 'nsjail'],
            e2b: dict[str, str] | None = None,
            limits: dict[str, float | int | None] | None = None,
        ) -> str:
            context = _authorized(Permission.WORKSPACE_UPDATE)
            return _dump(
                await ap.application_api.execute(
                    'workspace.sandbox.update', context, {'backend': backend, 'e2b': e2b, 'limits': limits}
                )
            )

        @mcp.tool(
            description='Lightweight check of draft sandbox settings without saving or creating a sandbox. Requires workspace.update. Stored API keys are never returned.'
        )
        async def check_workspace_sandbox(e2b: dict[str, str] | None = None) -> str:
            context = _authorized(Permission.WORKSPACE_UPDATE)
            return _dump(await ap.application_api.execute('workspace.sandbox.check', context, {'e2b': e2b}))

        @mcp.tool(
            description='Test the supplied E2B template by creating, executing in and deleting a temporary sandbox. Consumes a sandbox slot and may incur provider charges. Does not save. Requires workspace.update.'
        )
        async def test_workspace_sandbox(e2b: dict[str, str] | None = None) -> str:
            context = _authorized(Permission.WORKSPACE_UPDATE)
            return _dump(await ap.application_api.execute('workspace.sandbox.test', context, {'e2b': e2b}))

        # ----- System (read-only) -------------------------------------- #
        @mcp.tool(description='Get basic LangBot system/runtime information (version, edition).')
        async def get_system_info() -> str:
            _authorized(Permission.WORKSPACE_VIEW)
            version = None
            try:
                version = ap.ver_mgr.get_current_version()
            except Exception:
                pass
            data = {
                'version': version,
                'edition': ap.instance_config.data.get('system', {}).get('edition'),
                'instance_id': ap.instance_config.data.get('system', {}).get('instance_id'),
            }
            return _dump(data)

        @mcp.tool(description='List knowledge engines and their capabilities.')
        async def list_knowledge_engines() -> str:
            return _dump(await ap.knowledge_service.list_knowledge_engines(_authorized(Permission.RESOURCE_VIEW)))

        @mcp.tool(description='Get creation or retrieval schema for an author/name knowledge engine.')
        async def get_knowledge_engine_schema(plugin_id: str, kind: typing.Literal['creation', 'retrieval']) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            if kind == 'creation':
                return _dump(await ap.knowledge_service.get_engine_creation_schema(context, plugin_id))
            return _dump(await ap.knowledge_service.get_engine_retrieval_schema(context, plugin_id))

        @mcp.tool(description='List document parsers, optionally filtered by MIME type.')
        async def list_knowledge_parsers(mime_type: str | None = None) -> str:
            return _dump(await ap.knowledge_service.list_parsers(_authorized(Permission.RESOURCE_VIEW), mime_type))

        @mcp.tool(
            description='Read Chat (pipeline) extension bindings, which authorize AI tools, enable-all switches and available extensions.'
        )
        async def get_pipeline_extensions(pipeline_uuid: str) -> str:
            return _dump(
                await ap.pipeline_service.get_pipeline_extensions(_authorized(Permission.RESOURCE_VIEW), pipeline_uuid)
            )

        @mcp.tool(
            description=(
                'Replace all Chat (pipeline) extension bindings (AI tool authorization only; plugin hooks and commands are enabled on the bot). All binding lists and switches are required. '
                'Plugin switches control EventListener, Tool and Command only, not the independently selected Runner. '
                'Do not add a Runner plugin here just to run it; installation, global enablement and Workspace access still apply.'
            )
        )
        async def update_pipeline_extensions(
            pipeline_uuid: str,
            bound_plugins: list[dict],
            bound_mcp_servers: list[str],
            bound_skills: list[str],
            bound_mcp_resources: list[dict],
            enable_all_plugins: bool,
            enable_all_mcp_servers: bool,
            enable_all_skills: bool,
            mcp_resource_agent_read_enabled: bool,
            workspace_operations: list[str] | None = None,
            allowed_platform_tools: list[str] | None = None,
        ) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            require_permission(context, Permission.RESOURCE_VIEW)
            await ap.pipeline_service.update_pipeline_extensions(
                context,
                pipeline_uuid,
                bound_plugins,
                bound_mcp_servers,
                enable_all_plugins,
                enable_all_mcp_servers,
                bound_skills,
                enable_all_skills,
                bound_mcp_resources,
                mcp_resource_agent_read_enabled,
                workspace_operations=workspace_operations,
                allowed_platform_tools=allowed_platform_tools,
            )
            return _dump(await ap.pipeline_service.get_pipeline_extensions(context, pipeline_uuid))

        @mcp.tool(
            description='Run one Chat (pipeline) turn in a fresh session. Calls configured models/tools. Never retry an unknown outcome automatically.'
        )
        async def run_pipeline(pipeline_uuid: str, message: str) -> str:
            from ..http.service.pipeline_run import run_pipeline as execute

            return _dump(await execute(ap, _authorized(Permission.RUNTIME_OPERATE), pipeline_uuid, message))

        @mcp.tool(
            description='Read Workspace sandbox status, sessions or recent errors. Does not create execution sessions.'
        )
        async def get_sandbox_diagnostics(kind: typing.Literal['status', 'sessions', 'errors'] = 'status') -> str:
            context = _authorized(Permission.RESOURCE_VIEW if kind == 'status' else Permission.AUDIT_VIEW)
            if kind == 'status':
                return _dump(await ap.box_service.get_status(context))
            if kind == 'sessions':
                return _dump(await ap.box_service.get_sessions(context))
            if ap.box_service.managed_admission_required:
                await ap.box_service.require_workspace_sandbox(context)
            return _dump(ap.box_service.get_recent_errors(context))

        @mcp.tool(
            description='Read bounded Workspace runtime records. Message image URLs may be renewed through the connected OneBot peer without downloading images or rewriting stored records; URLs remain temporary. LLM calls include optional details (timing in ms, complete provider usage, structured error); older records have null details. Filters follow the monitoring service: bot_ids, pipeline_ids, session_ids, start_time, end_time, mode (all/real/debug), execution_statuses (owning execution status groups), knowledge_base_id, user_query, launcher_id, is_active as supported by the record kind. Sessions read stored conversation summaries and do not support mode or execution_statuses.'
        )
        async def get_monitoring_records(
            kind: typing.Literal['messages', 'llm_calls', 'tool_calls', 'embedding_calls', 'sessions', 'errors'],
            limit: int = 100,
            offset: int = 0,
            filters: dict | None = None,
        ) -> str:
            import datetime

            context = _authorized(Permission.RESOURCE_VIEW)
            allowed = {'start_time', 'end_time', 'mode', 'execution_statuses'}
            if kind != 'embedding_calls':
                allowed |= {'bot_ids', 'pipeline_ids'}
            if kind in {'messages', 'tool_calls'}:
                allowed.add('session_ids')
            if kind == 'embedding_calls':
                allowed.add('knowledge_base_id')
            if kind == 'sessions':
                allowed -= {'mode', 'execution_statuses'}
                allowed |= {'user_query', 'launcher_id', 'is_active'}
            kwargs = dict(filters or {})
            if set(kwargs) - allowed:
                raise ValueError('Unsupported monitoring filter')
            for field in ('start_time', 'end_time'):
                if kwargs.get(field):
                    value = datetime.datetime.fromisoformat(kwargs[field].replace('Z', '+00:00'))
                    if value.tzinfo is not None:
                        value = value.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                    kwargs[field] = value
            limit, offset = ap.monitoring_service.normalize_page_window(limit, offset)
            rows, total = await getattr(ap.monitoring_service, 'get_' + kind)(
                context, limit=limit, offset=offset, **kwargs
            )
            return _dump({kind: rows, 'total': total, 'limit': limit, 'offset': offset})

        @mcp.tool(description='Read message details or session analysis within the authenticated Workspace.')
        async def get_monitoring_details(kind: typing.Literal['message', 'session'], identifier: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            if kind == 'message':
                return _dump(await ap.monitoring_service.get_message_details(context, identifier))
            return _dump(await ap.monitoring_service.get_session_analysis(context, identifier))

        @mcp.tool(
            description='Read a bounded snapshot of active and recently started Workspace executions, including the latest progress event. No percentage is estimated.'
        )
        async def get_inflight_executions() -> str:
            return _dump(await ap.monitoring_service.get_inflight_snapshot(_authorized(Permission.RESOURCE_VIEW)))

        @mcp.tool(
            description='Reset a bot session model context, preserving monitoring history. Refuses busy sessions.'
        )
        async def reset_session_context(bot_id: str, session_id: str) -> str:
            return _dump(
                await ap.monitoring_service.reset_session_context(
                    _authorized(Permission.RESOURCE_MANAGE),
                    bot_id,
                    session_id,
                )
            )

        @mcp.tool(
            description='Create/configure a Slack app for an existing Workspace bot draft. Returns a setup session; poll it for the installation authorization URL. The user must approve Slack installation. Configuration tokens stay in memory only.'
        )
        async def start_slack_setup(
            bot_uuid: str,
            access_token: str,
            refresh_token: str,
            webhook_url: str = '',
            name: str = 'LangBot',
            socket_mode: bool = False,
            redirect_url: str = '',
        ) -> str:
            from langbot.pkg.api.http.service.slack_setup import get_slack_setup

            return _dump(
                await get_slack_setup(ap).start(
                    _authorized(Permission.RESOURCE_MANAGE),
                    bot_uuid=bot_uuid,
                    access_token=access_token,
                    refresh_token=refresh_token,
                    webhook_url=webhook_url,
                    name=name,
                    socket_mode=socket_mode,
                    redirect_url=redirect_url,
                )
            )

        @mcp.tool(
            description='Read an owned Slack setup session. Success includes adapter credentials; save them with the existing bot update tool. Socket Mode additionally needs an App-Level Token with connections:write.'
        )
        async def get_slack_setup_status(session_id: str) -> str:
            from langbot.pkg.api.http.service.slack_setup import get_slack_setup

            return _dump(get_slack_setup(ap).status(_authorized(Permission.RESOURCE_MANAGE), session_id))

        @mcp.tool(
            description='Discard an owned Slack setup session and its temporary credentials. Does not delete the Slack app.'
        )
        async def cancel_slack_setup(session_id: str) -> str:
            from langbot.pkg.api.http.service.slack_setup import get_slack_setup

            service = get_slack_setup(ap)
            service.owned(_authorized(Permission.RESOURCE_MANAGE), session_id)
            service.discard(session_id)
            return _dump({'cancelled': True})

        @mcp.tool(
            description='List Workspace executions, including events that did not start a processor. The legacy pipeline_ids filter accepts Agent, Pipeline and event processor IDs; handling narrows rows to AI, command, plugin or message-policy-dropped handling. Returns bounded rows and summary metrics.'
        )
        async def get_monitoring_executions(
            limit: int = 50,
            offset: int = 0,
            bot_ids: list[str] | None = None,
            pipeline_ids: list[str] | None = None,
            statuses: list[str] | None = None,
            mode: typing.Literal['all', 'real', 'debug'] = 'all',
            handling: typing.Literal['all', 'ai', 'command', 'plugin', 'policy'] = 'all',
        ) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await ap.monitoring_service.get_executions(
                    context,
                    limit=limit,
                    offset=offset,
                    bot_ids=bot_ids,
                    pipeline_ids=pipeline_ids,
                    statuses=statuses,
                    mode=mode,
                    handling=handling,
                )
            )

        @mcp.tool(
            description='Read execution inputs, generated outputs, delivery records, calls, errors, related executions and conversation history. Use section=overview for inputs, outputs, deliveries and errors without loading history; request other sections on demand. Omit section for the full trace. Each section is independently paginated; follow pages[section].next_offset when has_more is true.'
        )
        async def get_monitoring_execution_detail(
            source: typing.Literal['auto', 'agent', 'pipeline', 'event'],
            identifier: str,
            section: str | None = None,
            offset: int = 0,
            limit: int = 100,
        ) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await ap.monitoring_service.get_execution_detail(
                    context,
                    source,
                    identifier,
                    section=section,
                    offset=offset,
                    limit=limit,
                )
            )

        # ----- Bots ---------------------------------------------------- #
        @mcp.tool(
            description='Synchronize a running Telegram or Discord bot command menu from its saved command_settings.platform_commands selection. Overwrites the entire platform command list; disabling registration clears previously managed commands. Returns sync time, errors, filtered commands and hash deduplication status.'
        )
        async def sync_bot_platform_commands(bot_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await ap.bot_service.sync_platform_commands(context, bot_uuid))

        @mcp.tool(description='List all messaging-platform bots. Secrets are redacted.')
        async def list_bots() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.bot_service.get_bots(context, include_secret=False))

        @mcp.tool(description='Get a single bot by its UUID. Secrets are redacted.')
        async def get_bot(bot_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.bot_service.get_bot(context, bot_uuid, include_secret=False))

        @mcp.tool(
            description=(
                'Create a bot. Cloud Workspace platform restrictions also apply to this tool. `bot_data` is a JSON object matching the LangBot '
                'POST /api/v1/platform/bots body: name and adapter are required non-empty strings; '
                'adapter_config is a required object containing adapter-specific settings. '
                'Use event_bindings for exclusive Agent/Chat (pipeline) routes; plugin_processors is an array '
                'of {processor_uuid, enabled} subscriptions that automatically match Runner-declared events. '
                'Subscriptions run independently of each other and of event_bindings. '
                'command_settings is an object: {enabled: bool, prefixes: [str], processors: [{processor_uuid, enabled}]} '
                'binding command_processor instances in priority order (message.received only). '
                'Optional platform_commands: {enabled: bool, selected: [command_name]} registers Telegram/Discord menus and overwrites platform commands. '
                'message_policy is an optional object {trigger, safety, output, plugins}. plugins={enable_all, plugins:[{author,name}]} enables commands and event listeners. It decides which messages the bot answers and how replies are sent '
                '(group respond rules, access control, ignore rules, aggregation; content filter, rate limit; long text, delay, @sender, quote, failure hints); '
                'omit it for the defaults, pass {} to admit everything unchanged. '
                'Each event_bindings item may carry `policy`, a partial message_policy overriding the bot policy for that route. '
                'Returns the new bot UUID.'
            )
        )
        async def create_bot(bot_data: dict) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump({'uuid': await ap.bot_service.create_bot(context, bot_data)})

        @mcp.tool(
            description=(
                'Update a bot by UUID. `bot_data` matches the PUT bot body. '
                'plugin_processors replaces the bot subscriptions with [{processor_uuid, enabled}]. '
                'command_settings replaces the bot command settings with '
                '{enabled: bool, prefixes: [str], processors: [{processor_uuid, enabled}]}; '
                'processors are command_processor instances, at most one per plugin, in priority order. '
                'Include platform_commands: {enabled: bool, selected: [command_name]} to register Telegram/Discord menus; disabling clears the registered list. '
                'Do not put event_processor targets in event_bindings; those are exclusive Agent/Chat (pipeline) routes. '
                'message_policy configures trigger, safety, output and plugins ({enable_all, plugins:[{author,name}]}). '
                'An event_bindings item keeps its stored `policy` override when the key is omitted; send `policy: null` to remove it.'
            )
        )
        async def update_bot(bot_uuid: str, bot_data: dict) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            await ap.bot_service.update_bot(context, bot_uuid, bot_data)
            return _dump({'ok': True})

        @mcp.tool(description='List commands provided by installed plugins in the current Workspace.')
        async def list_plugin_commands() -> str:
            _authorized(Permission.RESOURCE_VIEW)
            commands = await ap.plugin_connector.list_commands()
            return _dump({'commands': [c.model_dump() for c in commands]})

        @mcp.tool(
            description=(
                'List plugin commands, hooks and applicable processors for a bot route. '
                'Only plugins enabled there are listed unless include_disabled is true.'
            )
        )
        async def list_bot_plugin_registrations(
            bot_uuid: str, route_id: str | None = None, include_disabled: bool = False
        ) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await ap.bot_service.get_plugin_registrations(
                    context, bot_uuid, route_id, include_disabled=include_disabled
                )
            )

        @mcp.tool(description='Delete a bot by UUID.')
        async def delete_bot(bot_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            await ap.bot_service.delete_bot(context, bot_uuid)
            return _dump({'ok': True})

        @mcp.tool(description='List recent runtime route status for a bot event route table.')
        async def list_bot_event_route_statuses(bot_uuid: str) -> str:
            return _dump(
                await ap.bot_service.list_event_route_statuses(_authorized(Permission.RESOURCE_VIEW), bot_uuid)
            )

        @mcp.tool(description='Inspect message policy upgrade checks for this workspace without changing any settings.')
        async def list_message_upgrade_checks() -> str:
            return _dump(await ap.bot_service.list_upgrade_checks(_authorized(Permission.RESOURCE_VIEW)))

        @mcp.tool(
            description=(
                'Preview promoting the message-policy at-bot group response rule to a '
                'routing-layer is_at_bot filter. Reports which routes need migration '
                'without persisting changes.'
            )
        )
        async def preview_bot_group_filter_migration(bot_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.bot_service.preview_group_filter_migration(context, bot_uuid))

        @mcp.tool(
            description=(
                'Apply the group filter migration previewed by '
                'preview_bot_group_filter_migration. Adds is_at_bot=true filter to group '
                'message bindings and, when disable_pipeline_at_bot is true (default), '
                "turns off the at-bot rule in those routes' message policy. Idempotent."
            )
        )
        async def apply_bot_group_filter_migration(bot_uuid: str, disable_pipeline_at_bot: bool = True) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(
                await ap.bot_service.apply_group_filter_migration(
                    context,
                    bot_uuid,
                    disable_pipeline_at_bot=disable_pipeline_at_bot,
                )
            )

        # ----- Pipelines ----------------------------------------------- #
        @mcp.tool(description='List all Chats (pipelines).')
        async def list_pipelines() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.pipeline_service.get_pipelines(context))

        @mcp.tool(description='Get a single Chat (pipeline) by UUID.')
        async def get_pipeline(pipeline_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.pipeline_service.get_pipeline(context, pipeline_uuid))

        @mcp.tool(
            description=(
                'Create a Chat (pipeline). `pipeline_data` matches the LangBot POST '
                '/api/v1/pipelines body. Supplied config and extension preferences are preserved; '
                'omitting config uses installed Runner defaults. Returns the new pipeline UUID.'
            )
        )
        async def create_pipeline(pipeline_data: dict) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            create_as_default = pipeline_data.get('is_default') is True
            return _dump(
                {
                    'uuid': await ap.pipeline_service.create_pipeline(
                        context,
                        pipeline_data,
                        default=create_as_default,
                    )
                }
            )

        @mcp.tool(
            description='Update a Chat (pipeline) by UUID. `pipeline_data` matches the PUT body. Fetch the pipeline first: config merges top-level sections, preserving omitted sections and replacing each supplied section in full. Supplied sections must be objects. Invalid config is rejected before writing.'
        )
        async def update_pipeline(pipeline_uuid: str, pipeline_data: dict) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            await ap.pipeline_service.update_pipeline(context, pipeline_uuid, pipeline_data)
            return _dump({'ok': True})

        @mcp.tool(description='Delete a Chat (pipeline) by UUID.')
        async def delete_pipeline(pipeline_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            await ap.pipeline_service.delete_pipeline(context, pipeline_uuid)
            return _dump({'ok': True})

        # ----- Processors ---------------------------------------------- #
        @mcp.tool(
            description='List product-level processors: Agents, Chats (pipelines), Event processors and Command processors.'
        )
        async def list_processors() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.agent_service.get_agents(context))

        @mcp.tool(description='Get an Agent, Chat (pipeline), Event processor or Command processor by UUID.')
        async def get_processor(processor_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.agent_service.get_agent(context, processor_uuid))

        @mcp.tool(
            description=(
                'Create an Agent, Chat (pipeline), Event processor or Command processor. Set `processor_data.kind` to '
                '`agent`, `pipeline`, `event_processor` or `command_processor`. Event processors may be created without a component; '
                'then use update_processor with an installed component_ref from get_processor_metadata and optional '
                'parameters. Unconfigured instances support no events. A command_processor needs component_ref '
                '`plugin:<author>/<name>` (see command_processors in get_processor_metadata) and optional parameters '
                '{<command name>: {...}} validated against each Command spec.config. Returns UUID and kind.'
            )
        )
        async def create_processor(processor_data: dict) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(await ap.agent_service.create_agent(context, processor_data))

        @mcp.tool(description='Update an Agent, Chat (pipeline), Event processor or Command processor by UUID.')
        async def update_processor(processor_uuid: str, processor_data: dict) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            await ap.agent_service.update_agent(context, processor_uuid, processor_data)
            return _dump({'ok': True})

        @mcp.tool(description='Delete an Agent, Chat (pipeline), Event processor or Command processor by UUID.')
        async def delete_processor(processor_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            await ap.agent_service.delete_agent(context, processor_uuid)
            return _dump({'ok': True})

        @mcp.tool(
            description='Get processor kinds, installed event-capable Runner components and command-providing '
            'plugins (command_processors), each with configuration schemas.'
        )
        async def get_processor_metadata() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.agent_service.get_agent_metadata(context))

        @mcp.tool(
            description='List one Agent, Event processor or Command processor run history; use before_id to page older runs. '
            'created_at_ms, started_at_ms and finished_at_ms are Host lifecycle times in epoch milliseconds.'
        )
        async def list_processor_runs(processor_uuid: str, before_id: int | None = None) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.agent_service.get_processor_runs(context, processor_uuid, before_id=before_id))

        @mcp.tool(
            description='Read logs and action results for an Agent, Event processor or Command processor run; '
            'page using after_sequence.'
        )
        async def get_processor_run_events(
            processor_uuid: str,
            run_id: str,
            after_sequence: int | None = None,
        ) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(
                await ap.agent_service.get_processor_run_events(
                    context,
                    processor_uuid,
                    run_id,
                    after_sequence=after_sequence,
                )
            )

        # ----- Models -------------------------------------------------- #
        @mcp.tool(
            description=(
                'Run a synthetic event against an Agent or Event processor without platform delivery. '
                'Returns final text and execution_events containing reported messages/thinking and tool calls. '
                'Platform tools use mock adapters; other tools execute normally. '
                'For Event processors, data contains the complete typed event fields. '
                'Requires runtime.operate; payload accepts event_type, text, data, conversation_id, actor, subject and '
                'mock (errors/results keyed by platform tool name; unsupported_apis lists unavailable platform APIs). '
                'For Command processors, payload.text is a command line without the bot prefix (for example '
                '"draw a cat"); it runs once with admin privilege and returns outputs, status and run_id.'
            )
        )
        async def debug_agent(processor_uuid: str, payload: dict) -> str:
            context = _authorized(Permission.RUNTIME_OPERATE)
            return _dump(await ap.agent_service.debug_agent(context, processor_uuid, payload))

        @mcp.tool(description='Get the single starred LLM model UUID for the current Workspace.')
        async def get_starred_model() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump({'uuid': await ap.llm_model_service.get_starred_model(context)})

        @mcp.tool(
            description='Star one LLM model for this Workspace, replacing the previous choice. Pass null to clear.'
        )
        async def set_starred_model(model_uuid: str | None = None) -> str:
            context = _authorized(Permission.PROVIDER_SECRET_MANAGE)
            await ap.llm_model_service.set_starred_model(context, model_uuid)
            return _dump({'uuid': model_uuid})

        @mcp.tool(
            description='Resolve the default LLM model: starred model, then the available Space wizard recommendation.'
        )
        async def get_default_model() -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump({'uuid': await ap.llm_model_service.get_default_model(context)})

        @mcp.tool(description='List all configured LLM models. Secrets are redacted.')
        async def list_llm_models() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.llm_model_service.get_llm_models(context, include_secret=False))

        @mcp.tool(
            description=(
                'Get a single LLM model by UUID, including reasoning capabilities. '
                'Optional budget_tokens min/max describes numeric thinking-budget support; '
                'reasoning_config and extra_args retain the existing model API shape.'
            )
        )
        async def get_llm_model(model_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.llm_model_service.get_llm_model(context, model_uuid, include_secret=False))

        @mcp.tool(description='List all configured embedding models.')
        async def list_embedding_models() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.embedding_models_service.get_embedding_models(context, include_secret=False))

        @mcp.tool(description='List all configured ASR (speech recognition) models.')
        async def list_asr_models() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.asr_models_service.get_asr_models(context, include_secret=False))

        @mcp.tool(description='List all configured TTS (text-to-speech) models.')
        async def list_tts_models() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.tts_models_service.get_tts_models(context, include_secret=False))

        @mcp.tool(description='List all model providers (OpenAI-compatible, Anthropic, etc.).')
        async def list_model_providers() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.provider_service.get_providers(context, include_secret=False))

        # ----- Knowledge bases ----------------------------------------- #
        @mcp.tool(description='List all knowledge bases (RAG).')
        async def list_knowledge_bases() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.knowledge_service.get_knowledge_bases(context))

        @mcp.tool(description='Get a single knowledge base by UUID.')
        async def get_knowledge_base(kb_uuid: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.knowledge_service.get_knowledge_base(context, kb_uuid))

        @mcp.tool(
            description=('Retrieve (semantic search) from a knowledge base. Returns the matched chunks for `query`.')
        )
        async def retrieve_knowledge_base(kb_uuid: str, query: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.knowledge_service.retrieve_knowledge_base(context, kb_uuid, query))

        @mcp.tool(
            description=(
                'Add an authorized Artifact to a knowledge base without uploading its bytes again. '
                'Returns the ingestion task ID. The knowledge-base file retains its own reference; '
                "removing it does not delete other consumers' references."
            )
        )
        async def add_knowledge_file_artifact(
            kb_uuid: str, artifact_id: str, parser_plugin_id: str | None = None
        ) -> str:
            context = _authorized(Permission.RESOURCE_MANAGE)
            return _dump(
                await artifact_operation(
                    'knowledge.file.store_artifact',
                    context,
                    {'kb_uuid': kb_uuid, 'artifact_id': artifact_id, 'parser_plugin_id': parser_plugin_id},
                )
            )

        # ----- MCP servers (LangBot as MCP client) --------------------- #
        @mcp.tool(
            description=(
                'List external MCP servers registered in LangBot (the servers LangBot itself connects to as a client).'
            )
        )
        async def list_mcp_servers() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.mcp_service.get_mcp_servers(context))

        # ----- Skills -------------------------------------------------- #
        @mcp.tool(description='List installed skills.')
        async def list_skills() -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.skill_service.list_skills(context))

        @mcp.tool(description='Get a single skill by name.')
        async def get_skill(skill_name: str) -> str:
            context = _authorized(Permission.RESOURCE_VIEW)
            return _dump(await ap.skill_service.get_skill(context, skill_name))

    def tool(self, **options):
        """Register a tool boundary before its authorization and service call."""

        def register(fn):
            @functools.wraps(fn)
            async def observed(*args, **kwargs):
                context = get_request_context()
                status = '5xx'
                try:
                    async with self.ap.persistence_mgr.tenant_scope(context.workspace_uuid):
                        with language_scope(await get_workspace_language(self.ap, context.workspace_uuid)):
                            result = await fn(*args, **kwargs)
                            status = '2xx'
                            return result
                except Exception as exc:
                    status = f'{getattr(exc, "status_code", 500) // 100}xx'
                    raise
                finally:
                    domain = next((domain for domain in usage.MCP_DOMAINS if domain in fn.__name__), 'system')
                    usage.inc(
                        self.ap,
                        context.workspace_uuid,
                        'api.call',
                        group=f'mcp:{domain}',
                        method='POST',
                        client='mcp',
                        status=status,
                    )

            return self.mcp.tool(**options)(observed)

        return register

    # ------------------------------------------------------------------ #
    # ASGI app
    # ------------------------------------------------------------------ #
    def streamable_http_app(self):  # type: ignore[no-untyped-def]
        """Return the Starlette ASGI app serving MCP over streamable HTTP at /mcp."""
        return self.mcp.streamable_http_app()

    @property
    def session_manager(self):  # type: ignore[no-untyped-def]
        """Expose the session manager so its lifespan can be run by the host."""
        return self.mcp.session_manager
