"""Shared MCP JSON-RPC handling for LangBot Agent tool surfaces."""

from __future__ import annotations

import typing

DEFAULT_MCP_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_MCP_PROTOCOL_VERSIONS: frozenset[str] = frozenset(
    {
        "2024-11-05",
        "2025-03-26",
        "2025-06-18",
        "2025-11-25",
    }
)
DEFAULT_LANGBOT_MCP_INSTRUCTIONS = (
    "Use langbot_list_assets to discover run-authorized knowledge_bases, tools, "
    "platform_tools, and mcp_tools. Use mcp_tools to check which bridge tools are "
    "authorized for the current run. For knowledge retrieval, pass the kb_id from "
    "knowledge_bases to langbot_retrieve_knowledge when it is authorized in mcp_tools. "
    "For ordinary and platform tools, inspect with langbot_get_tool_detail and invoke "
    "with langbot_call_tool when the respective bridge tool is authorized. "
    "Event-level platform tools have Host-frozen targets. Follow the tool schemas "
    "and stop and report rejected calls. When Box tools are authorized, check "
    "langbot_get_box_status, acquire or select a Box, and use langbot_bind_box "
    "before calling sandbox tools. Import attachments with "
    "langbot_import_box_attachments when needed. Place deliverable files in the "
    "run outbox returned by binding, creating it if needed. Export selected files "
    "with langbot_export_box_files and send the resulting file IDs with "
    "langbot_reply_files when reply permission is available."
)


class MCPMethodNotFoundError(Exception):
    """Raised when a JSON-RPC MCP method is not supported."""


class MCPInvalidParamsError(Exception):
    """Raised when JSON-RPC MCP method params are invalid."""


def negotiate_protocol_version(requested: typing.Any) -> str:
    """Return a supported MCP protocol version for initialize negotiation."""
    if isinstance(requested, str):
        candidate = requested.strip()
        if candidate in SUPPORTED_MCP_PROTOCOL_VERSIONS:
            return candidate
    return DEFAULT_MCP_PROTOCOL_VERSION


class MCPToolResolver(typing.Protocol):
    """Async resolver for an MCP tool surface."""

    async def list_tools(self) -> list[dict[str, typing.Any]]: ...

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, typing.Any],
    ) -> dict[str, typing.Any]: ...


class SyncMCPToolResolver(typing.Protocol):
    """Sync resolver for an MCP tool surface."""

    def list_tools(self) -> list[dict[str, typing.Any]]: ...

    def call_tool(
        self,
        name: str,
        arguments: dict[str, typing.Any],
    ) -> dict[str, typing.Any]: ...


class AgentToolsMCPResolver:
    """Adapter for AgentRunExternalTools-like objects."""

    def __init__(self, tools: typing.Any, *, include_run_token: bool = False) -> None:
        self._tools = tools
        self._include_run_token = include_run_token

    async def list_tools(self) -> list[dict[str, typing.Any]]:
        return self._tools.mcp_tools(include_run_token=self._include_run_token)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        return await self._tools.call_mcp_tool(name, arguments)


def jsonrpc_result(
    message_id: typing.Any,
    result: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def jsonrpc_error(
    message_id: typing.Any,
    code: int,
    message: str,
) -> dict[str, typing.Any]:
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "error": {
            "code": code,
            "message": message,
        },
    }


def mcp_tool_error(message: str) -> dict[str, typing.Any]:
    return {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": message,
            }
        ],
    }


def initialize_result(
    params: dict[str, typing.Any],
    *,
    server_info: dict[str, typing.Any],
    instructions: str | None = None,
) -> dict[str, typing.Any]:
    result: dict[str, typing.Any] = {
        "protocolVersion": negotiate_protocol_version(params.get("protocolVersion")),
        "capabilities": {
            "tools": {
                "listChanged": False,
            }
        },
        "serverInfo": server_info,
    }
    if instructions:
        result["instructions"] = instructions
    return result


async def handle_mcp_payload(
    payload: typing.Any,
    resolver: MCPToolResolver,
    *,
    server_info: dict[str, typing.Any],
    instructions: str | None = None,
) -> dict[str, typing.Any] | list[dict[str, typing.Any]] | None:
    if isinstance(payload, list):
        if not payload:
            return jsonrpc_error(None, -32600, "Invalid request")
        responses: list[dict[str, typing.Any]] = []
        for item in payload:
            response = await handle_mcp_message(
                item,
                resolver,
                server_info=server_info,
                instructions=instructions,
            )
            if response is not None:
                responses.append(response)
        return responses or None
    return await handle_mcp_message(
        payload,
        resolver,
        server_info=server_info,
        instructions=instructions,
    )


async def handle_mcp_message(
    message: typing.Any,
    resolver: MCPToolResolver,
    *,
    server_info: dict[str, typing.Any],
    instructions: str | None = None,
) -> dict[str, typing.Any] | None:
    parsed, error = _validate_jsonrpc_message(message)
    if error is not None:
        return error
    if parsed is None:
        return None
    message_id, method, params = parsed

    if method == "initialize":
        return jsonrpc_result(
            message_id,
            initialize_result(
                params,
                server_info=server_info,
                instructions=instructions,
            ),
        )
    if method == "ping":
        return jsonrpc_result(message_id, {})

    try:
        result = await handle_mcp_tool_method(method, params, resolver)
    except MCPMethodNotFoundError:
        return jsonrpc_error(message_id, -32601, f"Method not found: {method}")
    except MCPInvalidParamsError as exc:
        return jsonrpc_error(message_id, -32602, str(exc))
    except Exception as exc:
        return jsonrpc_error(message_id, -32000, str(exc))
    return jsonrpc_result(message_id, result)


async def handle_mcp_tool_method(
    method: str,
    params: dict[str, typing.Any],
    resolver: MCPToolResolver,
) -> dict[str, typing.Any]:
    if method == "tools/list":
        return {"tools": await resolver.list_tools()}
    if method == "tools/call":
        name, arguments = _tool_call_args(params)
        return await resolver.call_tool(name, arguments)
    raise MCPMethodNotFoundError(method)


def handle_mcp_payload_sync(
    payload: typing.Any,
    resolver: SyncMCPToolResolver,
    *,
    server_info: dict[str, typing.Any],
    instructions: str | None = None,
) -> dict[str, typing.Any] | list[dict[str, typing.Any]] | None:
    if isinstance(payload, list):
        if not payload:
            return jsonrpc_error(None, -32600, "Invalid request")
        responses: list[dict[str, typing.Any]] = []
        for item in payload:
            response = handle_mcp_message_sync(
                item,
                resolver,
                server_info=server_info,
                instructions=instructions,
            )
            if response is not None:
                responses.append(response)
        return responses or None
    return handle_mcp_message_sync(
        payload,
        resolver,
        server_info=server_info,
        instructions=instructions,
    )


def handle_mcp_message_sync(
    message: typing.Any,
    resolver: SyncMCPToolResolver,
    *,
    server_info: dict[str, typing.Any],
    instructions: str | None = None,
) -> dict[str, typing.Any] | None:
    parsed, error = _validate_jsonrpc_message(message)
    if error is not None:
        return error
    if parsed is None:
        return None
    message_id, method, params = parsed

    if method == "initialize":
        return jsonrpc_result(
            message_id,
            initialize_result(
                params,
                server_info=server_info,
                instructions=instructions,
            ),
        )
    if method == "ping":
        return jsonrpc_result(message_id, {})

    try:
        result = handle_mcp_tool_method_sync(method, params, resolver)
    except MCPMethodNotFoundError:
        return jsonrpc_error(message_id, -32601, f"Method not found: {method}")
    except MCPInvalidParamsError as exc:
        return jsonrpc_error(message_id, -32602, str(exc))
    except Exception as exc:
        return jsonrpc_error(message_id, -32000, str(exc))
    return jsonrpc_result(message_id, result)


def handle_mcp_tool_method_sync(
    method: str,
    params: dict[str, typing.Any],
    resolver: SyncMCPToolResolver,
) -> dict[str, typing.Any]:
    if method == "tools/list":
        return {"tools": resolver.list_tools()}
    if method == "tools/call":
        name, arguments = _tool_call_args(params)
        return resolver.call_tool(name, arguments)
    raise MCPMethodNotFoundError(method)


def _validate_jsonrpc_message(
    message: typing.Any,
) -> tuple[
    tuple[typing.Any, str, dict[str, typing.Any]] | None,
    dict[str, typing.Any] | None,
]:
    if not isinstance(message, dict):
        return None, jsonrpc_error(None, -32600, "Invalid request")

    message_id = message.get("id")
    has_id = "id" in message and message_id is not None

    if message.get("jsonrpc") != "2.0":
        return None, jsonrpc_error(
            message_id if has_id else None,
            -32600,
            "Invalid request: jsonrpc must be '2.0'",
        )

    raw_method = message.get("method")
    if not isinstance(raw_method, str) or not raw_method:
        return None, jsonrpc_error(
            message_id if has_id else None,
            -32600,
            "Invalid request: method must be a non-empty string",
        )

    if not has_id:
        return None, None

    raw_params = message.get("params")
    if raw_params is None:
        params: dict[str, typing.Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return None, jsonrpc_error(
            message_id, -32602, "Invalid params: params must be an object"
        )

    return (message_id, raw_method, params), None


def _tool_call_args(params: dict[str, typing.Any]) -> tuple[str, dict[str, typing.Any]]:
    raw_name = params.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise MCPInvalidParamsError(
            "Invalid params: tool name must be a non-empty string"
        )
    raw_arguments = params.get("arguments")
    if raw_arguments is None:
        arguments: dict[str, typing.Any] = {}
    elif isinstance(raw_arguments, dict):
        arguments = dict(raw_arguments)
    else:
        raise MCPInvalidParamsError("Invalid params: arguments must be an object")
    return raw_name, arguments
