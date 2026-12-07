from __future__ import annotations

import asyncio
import contextvars
import json
import types
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.agent_tools.external_tools import AgentRunExternalTools
from langbot_plugin.api.entities.builtin.runner.context import RunnerContext
from pkg import daemon_relay

INVOCATION_MARKER: contextvars.ContextVar[str | None] = contextvars.ContextVar("invocation_marker", default=None)


@pytest.mark.asyncio
async def test_mcp_initialize_guidance_is_stable_and_tool_list_stays_run_scoped():
    tool = {
        "name": "langbot_list_assets",
        "description": "List available assets",
        "inputSchema": {"type": "object"},
    }
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}

    available = types.SimpleNamespace(mcp_tools=Mock(return_value=[tool]))
    restricted = types.SimpleNamespace(mcp_tools=Mock(return_value=[]))
    initialized = await daemon_relay.handle_agent_runtime_mcp_payload(available, request)
    restricted_init = await daemon_relay.handle_agent_runtime_mcp_payload(restricted, request)

    assert initialized == restricted_init
    instructions = initialized["result"]["instructions"]
    assert "langbot_list_assets" in instructions
    assert "langbot_get_tool_detail" in instructions
    assert "langbot_call_tool" in instructions
    assert "outbox" in instructions
    assert "run_id" not in instructions

    request = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    available_list = await daemon_relay.handle_agent_runtime_mcp_payload(available, request)
    restricted_list = await daemon_relay.handle_agent_runtime_mcp_payload(restricted, request)
    assert available_list["result"] == {"tools": [tool]}
    assert restricted_list["result"] == {"tools": []}


@pytest.mark.asyncio
async def test_mcp_instructions_guide_knowledge_only_run_to_retrieval():
    ctx = RunnerContext.model_validate(
        {
            "run_id": "knowledge-only",
            "trigger": {"type": "message.received"},
            "event": {"event_id": "event-1", "event_type": "message.received", "source": "test"},
            "input": {"text": "Find the onboarding instructions"},
            "delivery": {"surface": "test"},
            "runtime": {},
            "resources": {"knowledge_bases": [{"kb_id": "kb-1", "operations": ["list", "retrieve"]}]},
        }
    )
    documents = [{"type": "text", "text": "Test onboarding document"}]
    retrieve = AsyncMock(return_value=documents)
    tools = AgentRunExternalTools(types.SimpleNamespace(retrieve_knowledge=retrieve), ctx)
    handle = daemon_relay.handle_agent_runtime_mcp_payload

    initialized = await handle(tools, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    instructions = initialized["result"]["instructions"]
    assert "For knowledge retrieval, pass the kb_id from knowledge_bases to langbot_retrieve_knowledge" in instructions
    assert "For ordinary and platform tools, inspect with langbot_get_tool_detail" in instructions
    assert "invoke with langbot_call_tool when the respective bridge tool is authorized" in instructions

    listed = await handle(tools, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert {tool["name"] for tool in listed["result"]["tools"]} == {
        "langbot_get_current_event",
        "langbot_list_assets",
        "langbot_retrieve_knowledge",
    }
    called = await handle(
        tools,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "langbot_retrieve_knowledge",
                "arguments": {"kb_id": "kb-1", "query_text": "onboarding"},
            },
        },
    )
    assert not called["result"].get("isError")
    # Older SDK versions wrap the document list in JSON within the MCP text block.
    assert documents[0]["text"] in called["result"]["content"][0]["text"]
    retrieve.assert_awaited_once_with(kb_id="kb-1", query_text="onboarding", top_k=5, filters={})


@pytest.mark.asyncio
async def test_daemon_listener_is_created_in_tenant_free_context(monkeypatch):
    observed = []
    expected_server = object()

    async def fake_serve(_handler, _host, _port):
        observed.append(INVOCATION_MARKER.get())
        return expected_server

    monkeypatch.setattr(daemon_relay.websockets, "serve", fake_serve)
    token = INVOCATION_MARKER.set("first-run")
    try:
        server = await daemon_relay._create_tenant_free_daemon_server(object(), "127.0.0.1", 0)
    finally:
        INVOCATION_MARKER.reset(token)

    assert server is expected_server
    assert observed == [None]


@pytest.mark.asyncio
async def test_mcp_request_uses_captured_run_context(monkeypatch):
    hub = daemon_relay.AgentRuntimeDaemonHub()
    websocket = types.SimpleNamespace(send=AsyncMock())
    connection = {
        "daemon_id": "daemon-1",
        "websocket": websocket,
        "last_seen_at": 0.0,
        "send_lock": asyncio.Lock(),
    }
    hub._connections["daemon-1"] = connection

    token = INVOCATION_MARKER.set("active-run")
    try:
        tool_context = contextvars.copy_context()
    finally:
        INVOCATION_MARKER.reset(token)

    tools = object()
    hub._jobs["job-1"] = {
        "job_id": "job-1",
        "owner": connection,
        "tools": tools,
        "tool_context": tool_context,
    }

    async def fake_handle(received_tools, _payload):
        assert received_tools is tools
        return {"marker": INVOCATION_MARKER.get()}

    monkeypatch.setattr(daemon_relay, "handle_agent_runtime_mcp_payload", fake_handle)
    assert INVOCATION_MARKER.get() is None

    await hub._handle_message(
        connection,
        json.dumps(
            {
                "type": "mcp.request",
                "job_id": "job-1",
                "request_id": "request-1",
                "payload": {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            }
        ),
    )
    await asyncio.gather(*connection["mcp_tasks"])

    response = json.loads(websocket.send.await_args.args[0])
    assert response["payload"] == {"marker": "active-run"}
    assert INVOCATION_MARKER.get() is None


@pytest.mark.asyncio
async def test_slow_mcp_request_does_not_block_connection(monkeypatch):
    hub = daemon_relay.AgentRuntimeDaemonHub()
    websocket = types.SimpleNamespace(send=AsyncMock())
    connection = {
        "daemon_id": "daemon-1",
        "websocket": websocket,
        "last_seen_at": 0.0,
        "send_lock": asyncio.Lock(),
    }
    hub._connections["daemon-1"] = connection
    hub._jobs["job-1"] = {
        "job_id": "job-1",
        "owner": connection,
        "tools": object(),
        "tool_context": contextvars.copy_context(),
    }
    release = asyncio.Event()

    async def slow_handle(_tools, _payload):
        await release.wait()
        return {"ok": True}

    monkeypatch.setattr(daemon_relay, "handle_agent_runtime_mcp_payload", slow_handle)
    request = {"type": "mcp.request", "job_id": "job-1", "request_id": "r1", "payload": {}}
    await asyncio.wait_for(hub._handle_message(connection, json.dumps(request)), 1)
    await asyncio.wait_for(hub._handle_message(connection, json.dumps({"type": "daemon.ping"})), 1)

    assert json.loads(websocket.send.await_args.args[0]) == {"type": "daemon.pong"}
    release.set()
    await asyncio.gather(*connection["mcp_tasks"])
    response = json.loads(websocket.send.await_args.args[0])
    assert response["type"] == "mcp.response"
    assert response["payload"] == {"ok": True}


def test_local_proxy_serializes_authenticated_http_headers():
    from pkg.session import mcp_server_to_acp

    proxy = daemon_relay.LocalMCPProxy(types.SimpleNamespace(), "job-1")
    proxy._server = types.SimpleNamespace(server_address=("127.0.0.1", 12345))

    assert proxy.token
    assert proxy.server_config() == {
        "name": proxy.server_name,
        "type": "http",
        "transport": "http",
        "url": "http://127.0.0.1:12345/mcp",
        "headers": {
            "Authorization": f"Bearer {proxy.token}",
            "X-LangBot-Agent-MCP-Token": proxy.token,
        },
    }
    assert mcp_server_to_acp(proxy.mcp_server()) == {
        "name": proxy.server_name,
        "type": "http",
        "url": "http://127.0.0.1:12345/mcp",
        "headers": [
            {"name": "Authorization", "value": f"Bearer {proxy.token}"},
            {"name": "X-LangBot-Agent-MCP-Token", "value": proxy.token},
        ],
    }


def test_mcp_server_to_acp_uses_name_value_arrays():
    from langbot_plugin.api.agent_tools.mcp_config import AgentMCPServerConfig
    from pkg.session import mcp_server_to_acp

    http = AgentMCPServerConfig.http(name="lb", url="http://x/mcp", headers={"Authorization": "Bearer t"})
    assert mcp_server_to_acp(http)["headers"] == [{"name": "Authorization", "value": "Bearer t"}]
    stdio = AgentMCPServerConfig.stdio(name="lb", command="python", args=["-m", "x"], env={"A": "1"})
    assert mcp_server_to_acp(stdio) == {
        "name": "lb",
        "type": "stdio",
        "command": "python",
        "args": ["-m", "x"],
        "env": [{"name": "A", "value": "1"}],
    }


@pytest.mark.asyncio
async def test_disconnect_releases_daemon_id_and_cancels_inflight_mcp(monkeypatch):
    hub = daemon_relay.AgentRuntimeDaemonHub()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hanging_handle(_tools, _payload):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(daemon_relay, "handle_agent_runtime_mcp_payload", hanging_handle)

    class FakeSocket:
        def __init__(self):
            self.send = AsyncMock()
            self.close = AsyncMock()

        async def recv(self):
            return json.dumps({"type": "daemon.hello", "daemon_id": "daemon-1", "protocol": "coding-relay-v1"})

        def __aiter__(self):
            return self._messages()

        async def _messages(self):
            hub._jobs["job-1"] = {
                "job_id": "job-1",
                "owner": hub._connections["daemon-1"],
                "tools": object(),
                "tool_context": contextvars.copy_context(),
                "done": asyncio.Event(),
            }
            hub._jobs["job-1"]["done"].set()
            yield json.dumps({"type": "mcp.request", "job_id": "job-1", "request_id": "r1", "payload": {}})
            await started.wait()

    await asyncio.wait_for(hub._handle_connection(FakeSocket()), 2)

    assert cancelled.is_set()
    assert "daemon-1" not in hub._connections
    assert "daemon-1" not in hub._fenced
