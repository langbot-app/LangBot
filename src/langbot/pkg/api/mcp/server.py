"""LangBot's MCP transport boundary.

Workspace management tools are declared in :mod:`declarative` and execute the
same ApplicationAPI operations as HTTP, Assistant and plugin consumers. Only
the Artifact byte conversions below are MCP protocol adapters.
"""

from __future__ import annotations

import functools
import json
import typing
import base64

from mcp import types as mcp_types
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from ..application import ApplicationAPI, ApplicationAPIException
from ..application.artifact_operations import MAX_ARTIFACT_BYTES
from ...i18n import error_text
from ...telemetry import usage
from .context import get_request_context
from .declarative import execute_artifact_adapter, register_operation_tools

if typing.TYPE_CHECKING:
    from ...core import app as app_module


INSTRUCTIONS = """\
This MCP server manages one LangBot Workspace: AI agents that answer in chat
apps such as QQ, WeChat, WeCom, Lark, DingTalk, Slack, Discord and Telegram.
Use the operation tools to inspect and manage bots, processors (Chats, Agents,
workflows and plugin processors), schedules, models, knowledge bases, plugins,
MCP connections, skills, monitoring records and sandbox settings.

To set up a working bot, check models first, then create or reuse a processor,
connect it to a bot, and confirm with a real message on the target chat app.
Read before changing, and confirm with the user before deleting anything.

Authentication uses a LangBot API key passed as X-API-Key or Authorization:
Bearer. Workspace identity, permissions, tenant scope, language context,
validation, redaction and audit records come from ApplicationAPI.
"""


def _dump(value: typing.Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


class LangBotMCPServer:
    """Build and own the FastMCP instance for LangBot."""

    def __init__(self, ap: app_module.Application) -> None:
        self.ap = ap
        self.application_api = getattr(ap, 'application_api', None)
        if self.application_api is None:
            self.application_api = ApplicationAPI(ap)
            ap.application_api = self.application_api
        self.mcp = FastMCP(
            name='LangBot',
            instructions=INSTRUCTIONS,
            stateless_http=True,
            json_response=True,
            # FastMCP defaults ``host`` to 127.0.0.1 and then enables DNS
            # rebinding protection with a localhost-only Host allowlist, so
            # every request reaching LangBot through a public domain, LAN IP
            # or reverse proxy (e.g. cloud.langbot.app) is rejected with
            # "421 Invalid Host header". LangBot serves /mcp on whatever host
            # the HTTP API uses, and MCPMount authenticates every request
            # with an explicit API key header before it reaches this app, so
            # a rebinding page cannot act with ambient credentials.
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        self._register_tools()

    def _register_tools(self) -> None:
        register_operation_tools(self)
        self._register_artifact_adapters()

    async def execute_operation(self, operation_id: str, payload: dict):
        context = get_request_context()
        return await self.application_api.execute(operation_id, context, payload)

    def _register_artifact_adapters(self) -> None:
        @self.tool(
            name='create_artifact',
            description='Upload a bounded caller-owned file as base64. The returned reference does not grant access.',
        )
        async def create_artifact(
            filename: str,
            content_base64: str,
            mime_type: str = 'application/octet-stream',
            ttl_seconds: int = 86400,
        ) -> str:
            return _dump(
                await execute_artifact_adapter(
                    self,
                    'artifact.create',
                    {
                        'filename': filename,
                        'content_base64': content_base64,
                        'mime_type': mime_type,
                        'ttl_seconds': ttl_seconds,
                    },
                )
            )

        @self.tool(
            name='read_artifact',
            description='Read exact bytes from an owned Artifact as base64 within the requested byte limit.',
        )
        async def read_artifact(artifact_id: str, max_bytes: int = MAX_ARTIFACT_BYTES) -> str:
            result = await self.execute_operation('artifact.read', {'artifact_id': artifact_id, 'max_bytes': max_bytes})
            return _dump(
                {
                    'metadata': result['metadata'],
                    'encoding': 'base64',
                    'content': base64.b64encode(result['content']).decode('ascii'),
                }
            )

        @self.tool(
            name='read_artifact_content',
            description='Read bounded text, image or native PDF content from an owned Artifact.',
        )
        async def read_artifact_content(
            artifact_id: str,
            mode: str = 'auto',
            offset: int = 0,
            max_chars: int = 8192,
            page_start: int = 1,
            page_end: int | None = None,
        ) -> mcp_types.CallToolResult:
            return await execute_artifact_adapter(
                self,
                'artifact.read_content',
                {
                    'artifact_id': artifact_id,
                    'mode': mode,
                    'offset': offset,
                    'max_chars': max_chars,
                    'page_start': page_start,
                    'page_end': page_end,
                },
            )

    def tool(self, **options):
        """Wrap an MCP callable with usage accounting and error conversion only."""

        def register(fn):
            @functools.wraps(fn)
            async def observed(*args, **kwargs):
                context = get_request_context()
                status = '5xx'
                try:
                    async with self.ap.persistence_mgr.tenant_scope(context.workspace_uuid):
                        result = await fn(*args, **kwargs)
                    status = '2xx'
                    return result
                except ApplicationAPIException as exc:
                    status = f'{exc.error.status_code // 100}xx'
                    raise ToolError(error_text(exc.error.code, exc.error.message)) from exc
                except ToolError:
                    status = '4xx'
                    raise
                except Exception as exc:
                    status = f'{getattr(exc, "status_code", 500) // 100}xx'
                    raise
                finally:
                    usage.inc(
                        self.ap,
                        context.workspace_uuid,
                        'api.call',
                        group=f'mcp:{next((domain for domain in usage.MCP_DOMAINS if domain in fn.__name__), "system")}',
                        method='POST',
                        client='mcp',
                        status=status,
                    )

            return self.mcp.tool(**options)(observed)

        return register

    def streamable_http_app(self):  # type: ignore[no-untyped-def]
        return self.mcp.streamable_http_app()

    @property
    def session_manager(self):  # type: ignore[no-untyped-def]
        return self.mcp.session_manager
