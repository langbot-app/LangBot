"""Stdio MCP proxy for a run-scoped LangBot Runner bridge."""

from __future__ import annotations

import json
import os
import sys
import typing
import urllib.error
import urllib.request

from langbot_plugin.api.agent_tools.mcp_protocol import (
    DEFAULT_LANGBOT_MCP_INSTRUCTIONS,
    handle_mcp_message_sync,
    handle_mcp_payload_sync,
    jsonrpc_error,
)

SERVER_INFO = {"name": "langbot-agent", "version": "0.1.0"}


def _write_message(
    message: dict[str, typing.Any] | list[dict[str, typing.Any]],
) -> None:
    sys.stdout.write(
        json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
    sys.stdout.flush()


class _BridgeSyncResolver:
    def __init__(self, *, endpoint: str, token: str, timeout: float) -> None:
        self._endpoint = endpoint
        self._token = token
        self._timeout = timeout

    def _call_bridge(
        self, method: str, params: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        response = _bridge_request(
            endpoint=self._endpoint,
            token=self._token,
            method=method,
            params=params,
            timeout=self._timeout,
        )
        if response.get("ok"):
            result = response.get("result")
            return result if isinstance(result, dict) else {"result": result}
        raise RuntimeError(str(response.get("error") or "LangBot MCP bridge error"))

    def list_tools(self) -> list[dict[str, typing.Any]]:
        result = self._call_bridge("tools/list", {})
        tools = result.get("tools")
        return list(tools) if isinstance(tools, list) else []

    def call_tool(
        self, name: str, arguments: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        return self._call_bridge("tools/call", {"name": name, "arguments": arguments})


def _bridge_request(
    *,
    endpoint: str,
    token: str,
    method: str,
    params: dict[str, typing.Any],
    timeout: float,
) -> dict[str, typing.Any]:
    payload = json.dumps(
        {"method": method, "params": params}, ensure_ascii=False
    ).encode("utf-8")
    request = urllib.request.Request(
        endpoint.rstrip("/") + "/mcp",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-LangBot-Agent-MCP-Token": token,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
    except Exception as e:
        return {"ok": False, "error": str(e)}

    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        return {"ok": False, "error": f"invalid bridge response: {e}"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "bridge response must be an object"}
    return data


def handle_message(
    message: dict[str, typing.Any],
    *,
    endpoint: str,
    token: str,
    timeout: float,
) -> dict[str, typing.Any] | None:
    resolver = _BridgeSyncResolver(endpoint=endpoint, token=token, timeout=timeout)
    return handle_mcp_message_sync(
        message,
        resolver,
        server_info=SERVER_INFO,
        instructions=DEFAULT_LANGBOT_MCP_INSTRUCTIONS,
    )


def main() -> int:
    endpoint = os.environ.get("LANGBOT_AGENT_MCP_ENDPOINT", "")
    token = os.environ.get("LANGBOT_AGENT_MCP_TOKEN", "")
    try:
        timeout = float(os.environ.get("LANGBOT_AGENT_MCP_TIMEOUT", "60") or 60)
    except ValueError:
        timeout = 60.0

    if not endpoint or not token:
        sys.stderr.write(
            "LANGBOT_AGENT_MCP_ENDPOINT and LANGBOT_AGENT_MCP_TOKEN are required\n"
        )
        sys.stderr.flush()
        return 2

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as e:
            _write_message(jsonrpc_error(None, -32700, f"Parse error: {e}"))
            continue
        if isinstance(message, list):
            resolver = _BridgeSyncResolver(
                endpoint=endpoint, token=token, timeout=timeout
            )
            response = handle_mcp_payload_sync(
                message,
                resolver,
                server_info=SERVER_INFO,
                instructions=DEFAULT_LANGBOT_MCP_INSTRUCTIONS,
            )
        elif isinstance(message, dict):
            response = handle_message(
                message, endpoint=endpoint, token=token, timeout=timeout
            )
        else:
            _write_message(jsonrpc_error(None, -32600, "Invalid request"))
            continue

        if response is not None:
            _write_message(response)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
