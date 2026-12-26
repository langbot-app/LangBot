"""Run-scoped MCP discovery and knowledge guidance through the public Runner bridge."""

import types
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.agent_tools import AgentRunExternalTools, AgentRunMCPBridge
from langbot_plugin.api.entities.builtin.runner.context import RunnerContext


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
    enabled = AgentRunMCPBridge(available)
    disabled = AgentRunMCPBridge(restricted)
    initialized = await enabled.handle_http_mcp_request(request)
    restricted_init = await disabled.handle_http_mcp_request(request)

    assert initialized == restricted_init
    instructions = initialized["result"]["instructions"]
    assert "langbot_list_assets" in instructions
    assert "langbot_get_tool_detail" in instructions
    assert "langbot_call_tool" in instructions
    assert "outbox" in instructions
    assert "run_id" not in instructions

    request = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    available_list = await enabled.handle_http_mcp_request(request)
    restricted_list = await disabled.handle_http_mcp_request(request)
    assert available_list["result"] == {"tools": [tool]}
    assert restricted_list["result"] == {"tools": []}


@pytest.mark.asyncio
async def test_mcp_instructions_guide_knowledge_only_run_to_retrieval():
    ctx = RunnerContext.model_validate(
        {
            "run_id": "knowledge-only",
            "trigger": {"type": "message.received"},
            "event": {
                "event_id": "event-1",
                "event_type": "message.received",
                "source": "test",
            },
            "input": {"text": "Find the onboarding instructions"},
            "delivery": {"surface": "test"},
            "runtime": {},
            "resources": {
                "knowledge_bases": [
                    {"kb_id": "kb-1", "operations": ["list", "retrieve"]}
                ]
            },
        }
    )
    documents = [{"type": "text", "text": "Test onboarding document"}]
    retrieve = AsyncMock(return_value=documents)
    tools = AgentRunExternalTools(
        types.SimpleNamespace(retrieve_knowledge=retrieve), ctx
    )
    handle = AgentRunMCPBridge(tools).handle_http_mcp_request

    initialized = await handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    instructions = initialized["result"]["instructions"]
    assert (
        "For knowledge retrieval, pass the kb_id from knowledge_bases to langbot_retrieve_knowledge"
        in instructions
    )
    assert (
        "For ordinary and platform tools, inspect with langbot_get_tool_detail"
        in instructions
    )
    assert (
        "invoke with langbot_call_tool when the respective bridge tool is authorized"
        in instructions
    )

    listed = await handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert {tool["name"] for tool in listed["result"]["tools"]} == {
        "langbot_get_current_event",
        "langbot_list_assets",
        "langbot_retrieve_knowledge",
    }
    called = await handle(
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
    retrieve.assert_awaited_once_with(
        kb_id="kb-1", query_text="onboarding", top_k=5, filters={}
    )
