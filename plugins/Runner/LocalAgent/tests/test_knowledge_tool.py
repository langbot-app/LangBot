"""The built-in knowledge tool must never widen the active run's configured scope."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, call

import pytest
from langbot_plugin.api.entities.builtin.runner.resources import (
    AgentResources,
    KnowledgeBaseResource,
    ModelResource,
)

from pkg.agent_core import ToolCallRequest
from pkg.knowledge_tool import build_knowledge_tool
from pkg.run_assembly import AgentRunAssembler
from tests.test_runner import FakeRunnerAPIProxy, make_context


def _base(kb_id, *operations):
    return KnowledgeBaseResource(kb_id=kb_id, operations=list(operations))


def _config(*ids):
    return {"knowledge-tool-enabled": True, "knowledge-bases": list(ids)}


@pytest.mark.parametrize("value", [None, False, "true", 1])
def test_knowledge_tool_requires_explicit_opt_in(value):
    assert build_knowledge_tool(None, {"knowledge-tool-enabled": value}, set()) is None


def test_knowledge_tool_requires_usable_grants_and_yields_to_existing_tools():
    api = FakeRunnerAPIProxy(knowledge_bases=[_base("kb", "retrieve"), _base("list-only", "list")])
    assert build_knowledge_tool(api, _config("kb"), {"knowledge"}) is None
    assert build_knowledge_tool(api, _config("kb"), {"query_knowledge"}) is None
    assert build_knowledge_tool(api, _config("list-only", "other"), set()) is None
    assert build_knowledge_tool(api, _config(), set()) is None


@pytest.mark.parametrize("automatic", [True, False])
async def test_active_runner_can_search_and_read_without_changing_automatic_lookup(automatic):
    bases = [_base("selected", "retrieve", "list"), _base("unselected", "retrieve", "list")]
    models = [ModelResource(model_id="model-primary")]
    api = FakeRunnerAPIProxy(models=models, knowledge_bases=bases)
    api.list_knowledge_bases = AsyncMock(
        return_value=[{"uuid": "selected", "name": "Manual"}, {"uuid": "unselected", "name": "Private"}]
    )
    api.retrieve_knowledge.return_value = [
        {
            "id": "hit",
            "content": [{"type": "text", "text": "passage"}],
            "metadata": {"file_id": "doc", "knowledge_base_id": "unselected", "private": "sensitive"},
        }
    ]
    page = {"document_id": "doc", "items": [{"chunk_id": "hit", "position": 2, "text": "nearby"}], "next_offset": 4}
    api.read_knowledge_base = AsyncMock(return_value=page)
    api._results = asyncio.Queue()
    ctx = make_context(
        config={**_config("selected", "ungranted"), "model": {"primary": "model-primary"}, "box-enabled": False},
        resources=AgentResources(models=models, knowledge_bases=bases),
    )
    if not automatic:
        ctx.context.selected_knowledge_base_ids = ["selected", "ungranted"]
        ctx.config["knowledge-bases"] = []
    loop = await AgentRunAssembler(api, ctx).assemble()
    if automatic:
        api.retrieve_knowledge.assert_awaited_once_with(kb_id="selected", query_text="test input", top_k=5)
    else:
        api.retrieve_knowledge.assert_not_awaited()
    tool = next(tool for tool in loop.tools if tool.name == "knowledge")
    assert set(tool.parameters["properties"]["action"]["enum"]) == {"list", "search", "read"}

    async def invoke(**args):
        request = ToolCallRequest.from_raw(
            {"id": "request", "function": {"name": "knowledge", "arguments": json.dumps(args)}}
        )
        outcome = await loop.tool_executor.execute(loop.tool_executor.prepare(request))
        assert outcome.error is None
        assert outcome.event_result == {"action": args["action"], "count": 1, "failed": False}
        assert json.loads(outcome.message.content) == outcome.result
        started, completed = api._results.get_nowait(), api._results.get_nowait()
        assert started.type.value == "tool.call.started"
        assert completed.data["result"] == outcome.event_result
        return outcome.result

    assert await invoke(action="list") == {"bases": [{"kb_id": "selected", "name": "Manual"}]}
    result = await invoke(action="search", query_text=" question ", top_k=3)
    api.retrieve_knowledge.assert_awaited_with(kb_id="selected", query_text="question", top_k=3)
    assert "sensitive" not in str(result)
    hit = result["results"][0]
    assert hit["kb_id"] == "selected" and hit["text"] == "passage"
    assert await invoke(action="read", kb_id=hit["kb_id"], chunk_id=hit["chunk_id"], window=2) == page
    await invoke(action="read", kb_id="selected", document_id=hit["document_id"], offset=4, limit=1)
    await invoke(action="read", kb_id="selected", chunk_id="hit", text_offset=4096, window=0)
    assert api.read_knowledge_base.await_args_list == [
        call("selected", chunk_id="hit", window=2),
        call("selected", document_id="doc", offset=4, limit=1),
        call("selected", chunk_id="hit", text_offset=4096, window=0),
    ]
    api.call_tool.assert_not_awaited()


async def test_large_document_page_keeps_valid_model_json_and_resumes_at_first_omitted_passage():
    bases = [_base("selected", "retrieve", "list")]
    models = [ModelResource(model_id="primary")]
    api = FakeRunnerAPIProxy(models=models, knowledge_bases=bases)
    rows = [{"chunk_id": str(i), "position": i, "text": "界" * 4096} for i in range(8)]

    async def page(kb_id, *, document_id, offset):
        return {"document_id": document_id, "items": rows[offset:], "next_offset": None}

    api.read_knowledge_base = page
    api.retrieve_knowledge.return_value = []
    ctx = make_context(
        config={**_config("selected"), "model": {"primary": "primary"}, "box-enabled": False},
        resources=AgentResources(models=models, knowledge_bases=bases),
    )
    loop = await AgentRunAssembler(api, ctx).assemble()

    async def read(offset):
        args = {"action": "read", "kb_id": "selected", "document_id": "doc", "offset": offset}
        request = ToolCallRequest.from_raw(
            {"id": "read", "function": {"name": "knowledge", "arguments": json.dumps(args)}}
        )
        outcome = await loop.tool_executor.execute(loop.tool_executor.prepare(request))
        assert len(outcome.message.content) <= 20000
        return json.loads(outcome.message.content)

    first = await read(3)
    assert first["next_offset"] == 7
    last = await read(first["next_offset"])
    assert first["items"] + last["items"] == rows[3:]
    assert last["next_offset"] is None


async def test_escaped_passage_continuation_keeps_absolute_character_offset():
    api = FakeRunnerAPIProxy(knowledge_bases=[_base("a", "retrieve")])
    text = '"\\\n' * 100
    api.read_knowledge_base = AsyncMock(
        return_value={"document_id": "doc", "items": [{"chunk_id": "id", "text": text}], "next_offset": None}
    )
    tool = build_knowledge_tool(api, {**_config("a"), "max-tool-result-chars": 240}, set())
    result = await tool.func(action="read", kb_id="a", chunk_id="id", window=0, text_offset=4096)
    assert len(json.dumps(result, ensure_ascii=False)) <= 240
    item = result["items"][0]
    assert 0 < len(item["text"]) < len(text)
    assert item["text"] == text[: item["next_text_offset"] - 4096]


async def test_retrieve_grant_enables_search_and_read_without_listing():
    api = FakeRunnerAPIProxy(knowledge_bases=[_base("a", "retrieve"), _base("b", "retrieve")])
    api.retrieve_knowledge.side_effect = [RuntimeError("private provider details"), [{"id": "hit", "content": "ok"}]]
    tool = build_knowledge_tool(api, _config("a", "b"), set())
    assert tool.parameters["properties"]["action"]["enum"] == ["search", "read"]
    assert "chunk_id" in tool.parameters["properties"]
    assert "error" in await tool.func(action="list")
    api.read_knowledge_base = AsyncMock(return_value={"items": [{"text": "passage"}]})
    assert await tool.func(action="read", kb_id="b", chunk_id="hit") == {"items": [{"text": "passage"}]}
    api.read_knowledge_base.assert_awaited_once_with("b", chunk_id="hit")
    result = await tool.func(action="search", query_text="query")
    assert result["failed_kb_ids"] == ["a"]
    assert result["results"][0]["kb_id"] == "b"
    assert "private" not in str(result)


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "edit"},
        {"action": "search", "kb_id": "unselected", "query_text": "a"},
        {"action": "search", "kb_id": "ungranted", "query_text": "a"},
        {"action": "search", "query_text": " "},
        {"action": "search", "top_k": True, "query_text": "a"},
        {"action": "search", "top_k": 11, "query_text": "a"},
        {"action": "search", "query_text": "a", "run_id": "other"},
        {"action": "read", "kb_id": "unselected", "chunk_id": "x"},
        {"action": "read", "kb_id": "a", "document_id": "x", "window": 0},
        {"action": "read", "kb_id": "a", "document_id": "x", "chunk_id": "y"},
        {"action": "read", "kb_id": "a", "document_id": "x", "limit": 11},
        {"action": "read", "kb_id": "a", "document_id": "x", "offset": False},
        {"action": "read", "kb_id": "a", "chunk_id": "x", "window": 4},
        {"action": "read", "kb_id": "a", "chunk_id": "x", "text_offset": 1},
    ],
)
async def test_denied_targets_and_malformed_arguments_never_reach_host(arguments):
    api = FakeRunnerAPIProxy(knowledge_bases=[_base("a", "retrieve"), _base("unselected", "retrieve")])
    api.read_knowledge_base = AsyncMock()
    tool = build_knowledge_tool(api, _config("a", "ungranted"), set())
    assert "error" in await tool.func(**arguments)
    api.read_knowledge_base.assert_not_awaited()
    api.retrieve_knowledge.assert_not_awaited()


async def test_unsupported_reads_do_not_leak_host_details_and_cancellation_propagates():
    api = FakeRunnerAPIProxy(knowledge_bases=[_base("a", "retrieve")])
    api.read_knowledge_base = AsyncMock(side_effect=[ValueError("private"), asyncio.CancelledError()])
    tool = build_knowledge_tool(api, _config("a"), set())
    result = await tool.func(action="read", kb_id="a", chunk_id="hit")
    assert "search" in result["error"] and "private" not in result["error"]
    with pytest.raises(asyncio.CancelledError):
        await tool.func(action="read", kb_id="a", chunk_id="hit")
