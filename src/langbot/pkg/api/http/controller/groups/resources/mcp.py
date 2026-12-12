from __future__ import annotations

import html
import quart
from urllib.parse import unquote

from ....authz import Permission
from ....context import RequestContext
from ......operation_trace import service as settings_service
from ......provider.tools.loaders.mcp_policy import MCPStdioDisabledError
from ... import group


def _oauth_callback_page(ok: bool, message: str) -> quart.Response:
    safe_message = html.escape(message, quote=True)
    status = 'success' if ok else 'error'
    payload = 'true' if ok else 'false'
    body = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>LangBot MCP authorization</title>
<style>body{{font-family:system-ui,sans-serif;margin:3rem;color:#1f2937}}p{{max-width:34rem;line-height:1.6}}</style>
</head><body>
<p>{safe_message}</p>
<script>
try {{
  if (window.opener) {{
    window.opener.postMessage({{ type: 'langbot-mcp-oauth', ok: {payload} }}, window.location.origin);
  }}
}} catch (e) {{}}
if ({payload}) {{ setTimeout(function () {{ window.close(); }}, 1200); }}
</script>
</body></html>"""
    response = quart.Response(body, status=200 if ok else 400, content_type='text/html; charset=utf-8')
    response.headers['Content-Security-Policy'] = (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'"
    )
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-OAuth-Result'] = status
    return response


@group.group_class('mcp', '/api/v1/mcp')
class MCPRouterGroup(group.RouterGroup):
    async def initialize(self) -> None:
        @self.route(
            '/servers',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            servers = await self.ap.mcp_service.get_mcp_servers(request_context, contain_runtime_info=True)
            return self.success(data={'servers': servers})

        @self.route(
            '/servers',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(request_context: RequestContext) -> str:
            data = await group.require_json_object()
            try:
                server_uuid = await self.ap.mcp_service.create_mcp_server(request_context, data)
            except MCPStdioDisabledError as exc:
                return self.http_status(403, exc.code, str(exc))
            except ValueError as exc:
                return self.http_status(400, -1, str(exc))
            return self.success(data={'uuid': server_uuid})

        @self.route(
            '/servers/<path:server_name>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            server_name = unquote(server_name)
            server_data = await self.ap.mcp_service.get_mcp_server_by_name(request_context, server_name)
            if server_data is None:
                return self.http_status(404, -1, 'Server not found')
            return self.success(data={'server': server_data})

        @self.route(
            '/servers/<path:server_name>',
            methods=['PUT', 'DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            server_name = unquote(server_name)
            server_data = await self.ap.mcp_service.get_mcp_server_by_name(request_context, server_name)
            if server_data is None:
                return self.http_status(404, -1, 'Server not found')
            # Name the MCP server in the trace, and for an update record which
            # fields actually moved so the card answers "what changed" rather
            # than only "the MCP config was touched".
            quart.g.operation_log_resource_id = server_name
            if quart.request.method == 'PUT':
                data = await quart.request.json
                try:
                    await self.ap.mcp_service.update_mcp_server(request_context, server_data['uuid'], data)
                except MCPStdioDisabledError as exc:
                    return self.http_status(403, exc.code, str(exc))
                except ValueError as exc:
                    return self.http_status(400, -1, str(exc))
                changes = settings_service.changed_fields(
                    server_data,
                    data if isinstance(data, dict) else {},
                    ignore=('uuid',),
                )
                rule = settings_service.ACTION_RULES_BY_ACTION.get('mcp_config')
                quart.g.operation_log_changes = changes
                if rule is not None and changes:
                    quart.g.operation_log_summary = settings_service.build_summary(rule, changes)
            else:
                await self.ap.mcp_service.delete_mcp_server(request_context, server_data['uuid'])
            return self.success()

        @self.route(
            '/servers/<path:server_name>/oauth/status',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            server_name = unquote(server_name)
            oauth = await self.ap.mcp_service.get_oauth_status(request_context, server_name)
            return self.success(data={'oauth': oauth})

        @self.route(
            '/servers/<path:server_name>/oauth/authorize',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            server_name = unquote(server_name)
            data = await group.require_json_object()
            try:
                authorization = await self.ap.mcp_service.start_oauth_authorization(
                    request_context,
                    server_name,
                    force=bool(data.get('force', False)),
                )
            except ValueError as exc:
                return self.http_status(400, 'oauth_authorization_failed', str(exc))
            return self.success(data=authorization)

        @self.route(
            '/servers/<path:server_name>/oauth',
            methods=['DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            server_name = unquote(server_name)
            oauth = await self.ap.mcp_service.disconnect_oauth(request_context, server_name)
            return self.success(data={'oauth': oauth})

        @self.route(
            '/oauth/callback',
            methods=['GET'],
            auth_type=group.AuthType.NONE,
        )
        async def _() -> quart.Response:
            state = str(quart.request.args.get('state') or '')
            code = quart.request.args.get('code')
            error = quart.request.args.get('error')
            error_description = quart.request.args.get('error_description')
            if not state:
                return _oauth_callback_page(False, 'Missing OAuth state')
            try:
                await self.ap.mcp_service.complete_oauth_authorization(
                    state,
                    code,
                    error=error,
                    error_description=error_description,
                )
            except Exception as exc:
                return _oauth_callback_page(False, str(exc))
            return _oauth_callback_page(True, 'Authorization complete. You can close this window.')

        @self.route(
            '/servers/<path:server_name>/test',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            """测试MCP服务器连接"""
            server_name = unquote(server_name)
            server_data = await quart.request.json
            try:
                task_id = await self.ap.mcp_service.test_mcp_server(
                    request_context,
                    server_name=server_name,
                    server_data=server_data,
                )
            except MCPStdioDisabledError as exc:
                return self.http_status(403, exc.code, str(exc))
            return self.success(data={'task_id': task_id})

        @self.route(
            '/servers/<path:server_name>/resources',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            """Get resources from an MCP server"""
            server_name = unquote(server_name)
            resources = await self.ap.mcp_service.get_mcp_server_resources(request_context, server_name)
            templates = await self.ap.mcp_service.get_mcp_server_resource_templates(request_context, server_name)
            runtime_info = await self.ap.mcp_service.get_runtime_info(request_context, server_name)
            return self.success(
                data={
                    'resources': resources,
                    'resource_templates': templates,
                    'resource_capabilities': (runtime_info or {}).get('resource_capabilities', {}),
                }
            )

        @self.route(
            '/servers/<path:server_name>/resource-templates',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            """Get resource templates from an MCP server"""
            server_name = unquote(server_name)
            templates = await self.ap.mcp_service.get_mcp_server_resource_templates(request_context, server_name)
            return self.success(data={'resource_templates': templates})

        @self.route(
            '/servers/<path:server_name>/logs',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.AUDIT_VIEW,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            """Get logs from an MCP server"""
            server_name = unquote(server_name)
            try:
                limit = int(quart.request.args.get('limit', 200))
            except (TypeError, ValueError):
                limit = 200
            limit = min(limit, 500)
            level = quart.request.args.get('level') or None
            logs = await self.ap.mcp_service.get_mcp_server_logs(
                request_context,
                server_name,
                limit=limit,
                level=level,
            )
            return self.success(data={'logs': logs})

        @self.route(
            '/servers/<path:server_name>/resources/read',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(server_name: str, request_context: RequestContext) -> str:
            """Read a resource from an MCP server"""
            server_name = unquote(server_name)
            data = await group.require_json_object()
            uri = data.get('uri')
            if not uri:
                return self.http_status(400, -1, 'URI is required')
            envelope = await self.ap.mcp_service.read_mcp_server_resource_envelope(
                request_context,
                server_name,
                uri,
                max_bytes=data.get('max_bytes'),
                include_blob=bool(data.get('include_blob', False)),
            )
            return self.success(data=envelope)
