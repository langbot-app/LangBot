"""Shared MCP JSON-RPC handling for LangBot Agent tool surfaces."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
import typing
from http.server import BaseHTTPRequestHandler

DEFAULT_MCP_PROTOCOL_VERSION = "2025-06-18"
MAX_HTTP_MCP_BODY_BYTES = 1024 * 1024
MAX_HTTP_MCP_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_MCP_BATCH_SIZE = 32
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
    "platform_tools, skills, workspace_operations, and mcp_tools. Use mcp_tools to check which bridge tools are "
    "authorized for the current run. For knowledge retrieval, pass the kb_id from "
    "knowledge_bases to langbot_retrieve_knowledge when it is authorized in mcp_tools. "
    "For ordinary and platform tools, inspect with langbot_get_tool_detail and invoke "
    "with langbot_call_tool when the respective bridge tool is authorized. "
    "When authorized, use langbot_activate_skill with a listed skill_name to read its instructions. "
    "For langbot_call_workspace_operation, use only listed workspace_operations and check "
    "their input_schema and side effects with include_schemas=true first. "
    "Event-level platform tools have Host-frozen targets. Follow the tool schemas "
    "and stop and report rejected calls. When Box tools are authorized, check "
    "langbot_get_box_status. langbot_acquire_box accepts an optional reuse_key; "
    "when omitted, use the required key from status, the current conversation id, "
    "or the current run id. Acquire or select a Box, and use langbot_bind_box "
    "before calling sandbox tools. Import attachments with "
    "langbot_import_box_attachments when needed. Place deliverable files in the "
    "run outbox returned by binding, creating it if needed. Export selected files "
    "with langbot_export_box_files and send the resulting file IDs with "
    "langbot_reply_files when reply permission is available. For any registered "
    "run output, use langbot_commit_run_files only if listed and explicitly "
    "asked to publish selected file IDs to the authorized caller. Publishing "
    "is separate from replying to a conversation."
)


class MCPMethodNotFoundError(Exception):
    """Raised when a JSON-RPC MCP method is not supported."""


class MCPInvalidParamsError(Exception):
    """Raised when JSON-RPC MCP method params are invalid."""


class HTTPBodyError(Exception):
    """Raised when an HTTP MCP request body violates framing or size bounds."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def read_bounded_http_json(
    handler: BaseHTTPRequestHandler,
    *,
    max_bytes: int = MAX_HTTP_MCP_BODY_BYTES,
) -> typing.Any:
    """Read and parse a bounded JSON HTTP body, rejecting chunked or invalid framing."""
    if handler.headers.get("Transfer-Encoding"):
        handler.close_connection = True
        raise HTTPBodyError(400, "Transfer-Encoding is not supported")

    raw_length = handler.headers.get("Content-Length")
    if raw_length is None:
        length = 0
    else:
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise HTTPBodyError(400, "invalid Content-Length") from exc
    if length < 0:
        raise HTTPBodyError(400, "invalid Content-Length")
    if length > max_bytes:
        handler.close_connection = True
        raise HTTPBodyError(413, "request body too large")

    if length == 0:
        return {}

    raw = handler.rfile.read(length)
    if len(raw) < length:
        handler.close_connection = True
        raise HTTPBodyError(400, "incomplete request body")

    try:
        body = raw.decode("utf-8")
        return json.loads(body) if body else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPBodyError(400, f"invalid JSON: {exc}") from exc


def encode_bounded_http_json(
    payload: typing.Any,
    *,
    status: int = 200,
    max_bytes: int = MAX_HTTP_MCP_RESPONSE_BYTES,
) -> tuple[int, bytes]:
    """Encode a JSON HTTP response while enforcing a maximum response byte limit."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(data) > max_bytes:
        oversize = json.dumps(
            jsonrpc_error(None, -32000, "response body too large"),
            ensure_ascii=False,
        ).encode("utf-8")
        return 413, oversize
    return status, data


def run_coroutine_in_context_threadsafe(
    coro: typing.Coroutine[typing.Any, typing.Any, typing.Any],
    loop: asyncio.AbstractEventLoop,
    context: contextvars.Context,
    timeout: float,
) -> typing.Any:
    """Run ``coro`` on ``loop`` inside ``context`` and cancel the task on timeout."""
    result_future: concurrent.futures.Future[typing.Any] = concurrent.futures.Future()
    task_holder: dict[str, asyncio.Task[typing.Any] | None] = {"task": None}

    def _start() -> None:
        if result_future.cancelled():
            coro.close()
            return
        try:
            task = context.run(asyncio.create_task, coro)
        except Exception as exc:
            coro.close()
            if not result_future.done():
                result_future.set_exception(exc)
            return
        task_holder["task"] = task

        def _on_done(done_task: asyncio.Task[typing.Any]) -> None:
            if result_future.done():
                if not done_task.cancelled():
                    done_task.exception()
                return
            try:
                if done_task.cancelled():
                    result_future.cancel()
                else:
                    exc = done_task.exception()
                    if exc is not None:
                        result_future.set_exception(exc)
                    else:
                        result_future.set_result(done_task.result())
            except Exception as exc:
                if not result_future.done():
                    result_future.set_exception(exc)

        task.add_done_callback(_on_done)

    def _cancel_task() -> None:
        task = task_holder["task"]
        if task is not None and not task.done():
            task.cancel()

    try:
        loop.call_soon_threadsafe(_start)
    except RuntimeError:
        coro.close()
        raise

    try:
        return result_future.result(timeout=timeout)
    except BaseException:
        result_future.cancel()
        try:
            loop.call_soon_threadsafe(_cancel_task)
        except RuntimeError:
            pass
        raise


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
        if len(payload) > MAX_MCP_BATCH_SIZE:
            return jsonrpc_error(
                None,
                -32600,
                f"Invalid request: batch size exceeds limit ({MAX_MCP_BATCH_SIZE})",
            )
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
        if len(payload) > MAX_MCP_BATCH_SIZE:
            return jsonrpc_error(
                None,
                -32600,
                f"Invalid request: batch size exceeds limit ({MAX_MCP_BATCH_SIZE})",
            )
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
