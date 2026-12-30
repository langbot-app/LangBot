"""The built-in knowledge tool must never widen the active run's configured scope."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, call

import pytest
from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, Message, ToolCall
from langbot_plugin.api.entities.builtin.runner.resources import (
    AgentResources,
    KnowledgeBaseResource,
    ModelResource,
)

from pkg.agent_core import AgentLoopEventType, LangBotToolExecutor, ToolCallRequest
from pkg.knowledge_tool import build_knowledge_tool
from pkg.model_calling import TOOL_RESULT_TRUNCATION_MARKER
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
    assert build_knowledge_tool(api, _config("kb"), {"other_lookup"}) is not None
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


async def test_search_keeps_sources_and_partial_failure_in_next_model_request():
    bases = [_base("a", "retrieve"), _base("b", "retrieve")]
    models = [ModelResource(model_id="primary")]
    api = FakeRunnerAPIProxy(models=models, knowledge_bases=bases)
    api._results = asyncio.Queue()
    text = '界😀"\\\n' * 100
    api.retrieve_knowledge.side_effect = [
        RuntimeError("private provider details"),
        [
            {"id": "c1", "content": text, "metadata": {"file_id": "d1", "document_name": "Guide"}},
            {"id": "c2", "content": "second", "metadata": {"document_id": "d2"}},
        ],
    ]
    call = ToolCall(
        id="lookup",
        type="function",
        function=FunctionCall(name="knowledge", arguments='{"action":"search","query_text":"q"}'),
    )
    api.invoke_llm.side_effect = [
        Message(role="assistant", content="", tool_calls=[call]),
        Message(role="assistant", content="done"),
    ]
    ctx = make_context(
        config={**_config(), "model": {"primary": "primary"}, "box-enabled": False, "max-tool-result-chars": 400},
        resources=AgentResources(models=models, knowledge_bases=bases),
        runtime_metadata={"streaming_supported": False},
    )
    ctx.context.selected_knowledge_base_ids = ["a", "b"]
    loop = await AgentRunAssembler(api, ctx).assemble()
    events = [event async for event in loop.run()]
    assert events[-1].error is None
    assert api.invoke_llm.await_count == 2
    assert api.retrieve_knowledge.await_count == 2
    messages = api.invoke_llm.await_args_list[1].kwargs["messages"]
    content = next(message.content for message in messages if message.tool_call_id == "lookup")
    assert len(content) <= 400
    result = json.loads(content)
    assert result["failed_kb_ids"] == ["a"]
    assert result["truncated"] is True
    first, second = result["results"]
    assert [(r["kb_id"], r["chunk_id"], r["document_id"]) for r in (first, second)] == [
        ("b", "c1", "d1"),
        ("b", "c2", "d2"),
    ]
    assert first["text"] and text.startswith(first["text"]) and first["text"] != text
    assert second["text"] == "second"
    assert "next_text_offset" not in content and "private" not in content
    assert api._results.get_nowait().type.value == "tool.call.started"
    receipt = {"action": "search", "count": 2, "failed": True}
    assert api._results.get_nowait().data["result"] == receipt
    assert [e.result for e in events if e.type == AgentLoopEventType.TOOL_EXECUTION_END] == [receipt]


async def test_search_keeps_empty_and_exact_fit_results_unchanged():
    api = FakeRunnerAPIProxy(knowledge_bases=[_base("a", "retrieve")])
    hit = {"kb_id": "a", "chunk_id": "hit", "document_id": None, "document_name": None, "text": "ok"}
    expected = {"results": [hit], "failed_kb_ids": []}
    budget = len(json.dumps(expected))
    api.retrieve_knowledge.side_effect = [[], [{"id": "hit", "content": "ok"}]]
    tool = build_knowledge_tool(api, {**_config("a"), "max-tool-result-chars": budget}, set())
    assert await tool.func(action="search", query_text="q") == {"results": [], "failed_kb_ids": []}
    assert await tool.func(action="search", query_text="q") == expected


@pytest.mark.parametrize("budget", [160, 43, 19, 1])
async def test_search_with_limited_room_never_splits_identifiers(budget):
    api = FakeRunnerAPIProxy(knowledge_bases=[_base("a", "retrieve"), _base("b", "retrieve")])
    api.retrieve_knowledge.side_effect = [
        RuntimeError("private"),
        [
            {"id": "hit", "content": "first", "metadata": {"document_name": "x" * 500}},
            {"id": "other", "content": "second"},
        ],
    ]
    tool = build_knowledge_tool(api, {**_config("a", "b"), "max-tool-result-chars": budget}, set())
    executor = LangBotToolExecutor(api, {"knowledge"}, max_result_chars=budget)
    executor.local_tools["knowledge"] = tool.func
    request = ToolCallRequest.from_raw(
        {"id": "q", "function": {"name": "knowledge", "arguments": '{"action":"search","query_text":"q"}'}}
    )
    outcome = await executor.execute(executor.prepare(request))
    content = outcome.message.content
    assert outcome.event_result == {"action": "search", "count": int(budget == 160), "failed": True}
    if budget == 1:
        # Even the shortest budget error needs 19 characters. Only that error goes to the generic preview.
        assert outcome.result == {"error": "budget"}
        assert TOOL_RESULT_TRUNCATION_MARKER in content
        return
    assert len(content) <= budget
    result = json.loads(content)
    if budget >= 43:
        assert result["failed_kb_ids"] == ["a"]
    if budget == 160:
        assert result["truncated"] is True
        assert [hit["chunk_id"] for hit in result["results"]] == ["hit"]
    else:
        assert "budget" in result["error"]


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


async def test_subset_is_validated_before_any_lookup():
    api = FakeRunnerAPIProxy(knowledge_bases=[_base(k, "retrieve") for k in "abcd"])
    tool = build_knowledge_tool(api, _config("a", "b", "c"), set())
    for ids in ([], ["a", "d"], ["a", "missing"], ["a", "a"], None, "a", [{}]):
        assert "error" in await tool.func(action="search", query_text="q", kb_ids=ids)
    assert "error" in await tool.func(action="search", query_text="q", kb_ids=["a"], kb_id="b")
    api.retrieve_knowledge.assert_not_awaited()
    api.retrieve_knowledge.side_effect = [[{"id": "c1", "content": "only C"}], TimeoutError()]
    result = await tool.func(action="search", query_text="q", kb_ids=["c", "a"])
    assert [c.kwargs["kb_id"] for c in api.retrieve_knowledge.await_args_list] == ["c", "a"]
    assert result["failed_kb_ids"] == ["a"]
    assert result["results"][0]["text"] == "only C"


@pytest.mark.parametrize("auto,lookup", [(True, False), (True, True), (False, False), (False, True)])
async def test_automatic_and_explicit_calls(auto, lookup):
    bases = [_base("a", "retrieve"), _base("blocked", "list")]
    models = [ModelResource(model_id="model-primary")]
    api = FakeRunnerAPIProxy(models=models, knowledge_bases=bases)
    api.retrieve_knowledge.return_value = []
    ctx = make_context(
        config={
            **_config("a", "blocked"),
            "model": {"primary": "model-primary"},
            "box-enabled": False,
            "knowledge-auto-retrieve": auto,
            "knowledge-tool-enabled": lookup,
        },
        resources=AgentResources(models=models, knowledge_bases=bases),
    )
    loop = await AgentRunAssembler(api, ctx).assemble()
    assert api.retrieve_knowledge.await_count == int(auto)
    tools = [t for t in loop.tools if t.name == "knowledge"]
    assert len(tools) == int(lookup)
    if lookup:
        await tools[0].func(action="search", kb_id="a", query_text="explicit")
    assert [c.kwargs["kb_id"] for c in api.retrieve_knowledge.await_args_list] == ["a"] * (int(auto) + int(lookup))
