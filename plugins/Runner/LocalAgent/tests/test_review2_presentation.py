"""Model-boundary regressions for optional input admission and workspace routes."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from langbot_plugin.api.entities.builtin.provider.message import (
    ContentElement,
    FunctionCall,
    LLMInvokeResult,
    Message,
    ToolCall,
)
from langbot_plugin.api.entities.builtin.runner.resources import KnowledgeBaseResource, ToolResource

from tests.test_request_presentation import hints, make_run, op, run


def knowledge_run(auto=True):
    ctx, api, requests = make_run(
        hints={"primary": hints(1024, 128)},
        config={"context-reserve-tokens": 0, "knowledge-bases": ["selected"], "knowledge-auto-retrieve": auto},
    )
    ctx.resources.knowledge_bases = api._knowledge_bases = [
        KnowledgeBaseResource(kb_id="selected", operations=["retrieve"])
    ]
    ctx.context.available_apis.history_page = True
    api.history_page.return_value = {
        "items": [{"role": "assistant", "content": "previous answer"}],
        "has_more": False,
    }
    return ctx, api, requests


async def test_optional_rag_cannot_spend_automatic_reserves_last_output_token():
    ctx, api, requests = knowledge_run()
    api.retrieve_knowledge.return_value = [{"content": [{"type": "text", "text": "optional evidence"}]}]

    async def count(*, messages, **kwargs):
        history = "previous answer" in str(messages)
        optional = "optional evidence" in str(messages)
        return (924 if history else 100) + 100 * optional

    api.count_tokens.side_effect = count
    assert (await run(ctx, api))[-1] == "run.completed"
    (request,) = requests
    assert "previous answer" in str(request["messages"]) and "optional evidence" not in str(request["messages"])
    api.retrieve_knowledge.assert_awaited_once()
    budget = request["extra_args"]["_langbot_request_budget"]
    assert 1 < budget["max_output_tokens"] <= 100
    assert 924 + budget["max_output_tokens"] + budget["max_injection_tokens"] <= 1024


async def test_disabled_retrieval_does_not_probe_an_optional_image_view():
    ctx, api, requests = knowledge_run(auto=False)
    ctx.input.contents = [ContentElement.from_image_url("https://example.invalid/photo.png")]

    async def count(*, messages, **kwargs):
        if "previous answer" not in str(messages):
            raise TimeoutError("optional image estimate is unavailable")
        return 924

    api.count_tokens.side_effect = count
    assert (await run(ctx, api))[-1] == "run.completed"
    (request,) = requests
    assert "photo.png" in str(request["messages"]) and "previous answer" in str(request["messages"])
    api.count_tokens.assert_awaited_once()
    api.retrieve_knowledge.assert_not_awaited()


@pytest.mark.parametrize("already_aliased", [False, True])
async def test_direct_and_discovery_collisions_keep_all_authorized_routes(already_aliased):
    ops = ["bot.list", *(f"bot.t{i}" for i in range(8))]
    ctx, api, _ = make_run(ops=[op(name) for name in ops], hints={"primary": hints(8192, 200)})
    ordinary = ["ws_bot__list", "workspace_describe"]
    if already_aliased:
        ordinary.append("workspace_describe_2")
    ctx.resources.tools = api._tools = [ToolResource(tool_name=name) for name in ordinary]
    api.call_tool.return_value = {"source": "ordinary"}
    api.workspace = SimpleNamespace(call=AsyncMock(return_value={"source": "workspace"}))
    requests = []

    async def invoke(**kwargs):
        requests.append(kwargs)
        names = [f.name for f in kwargs["funcs"]]
        assert len(names) == len(set(names))
        if len(requests) > 1:
            return LLMInvokeResult(message=Message(role="assistant", content="done"))
        assert set(ordinary) <= set(names)
        describe = next(tool.name for tool in kwargs["funcs"] if "Get documentation, risk level" in tool.description)
        assert describe not in ordinary and f"`{describe}`" in str(kwargs["messages"])
        tools = [(name, {}) for name in ordinary]
        tools += [
            ("workspace_search", {"domain": "bot"}),
            (describe, {"operation_id": "bot.list"}),
            *(("workspace_call", {"operation_id": name}) for name in ops),
            ("workspace_call", {"operation_id": "ungranted.op"}),
        ]
        return LLMInvokeResult(
            message=Message(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(id=str(i), type="function", function=FunctionCall(name=name, arguments=json.dumps(args)))
                    for i, (name, args) in enumerate(tools)
                ],
            )
        )

    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    first, final = requests
    assert [t.name for t in first["funcs"]] == [t.name for t in final["funcs"]]
    assert api.workspace.call.await_args_list == [call(name) for name in ops]
    assert api.call_tool.await_args_list == [call(tool_name=name, parameters={}) for name in ordinary]
    receipts = [m.content for m in final["messages"] if m.role == "tool"]
    assert len(receipts) == len(ordinary) + len(ops) + 3
    assert all(name in receipts[len(ordinary)] for name in ops)
    assert "input_schema" in receipts[len(ordinary) + 1]
    assert "not_authorized" in receipts[-1]


@pytest.mark.parametrize("allow_alias", [False, True])
async def test_provider_filter_also_applies_to_discovery_alias_and_ordinary_handlers(allow_alias):
    ordinary = ["ws_bot__list", "workspace_describe"]
    alias = "workspace_describe_2"
    allowed = [*ordinary, "workspace_search", *(["workspace_call", alias] if allow_alias else [])]
    ctx, api, _ = make_run(
        ops=[op("bot.list"), *(op(f"bot.t{i}") for i in range(8))],
        hints={"primary": {**hints(8192, 200), "supports_tools": False, "tool_names": allowed}},
    )
    ctx.resources.tools = api._tools = [ToolResource(tool_name=name) for name in ordinary]
    api.call_tool.return_value = {"source": "ordinary"}
    api.workspace = SimpleNamespace(call=AsyncMock())
    requests = []

    async def invoke(**kwargs):
        requests.append(kwargs)
        if len(requests) > 1:
            return LLMInvokeResult(message=Message(role="assistant", content="done"))
        tools = [(name, {}) for name in ordinary] + [(alias, {"operation_id": "bot.list"})]
        return LLMInvokeResult(
            message=Message(
                role="assistant",
                tool_calls=[
                    ToolCall(id=str(i), type="function", function=FunctionCall(name=name, arguments=json.dumps(args)))
                    for i, (name, args) in enumerate(tools)
                ],
            )
        )

    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    first, final = requests
    exposed = {f.name for f in first["funcs"]}
    assert exposed <= set(allowed) and set(ordinary) <= exposed
    assert (alias in exposed) == allow_alias
    assert (f"`{alias}`" in str(first["messages"])) == allow_alias
    last_receipt = next(m.content for m in final["messages"] if m.tool_call_id == "2")
    assert ("input_schema" in last_receipt) if allow_alias else ("not authorized" in last_receipt)
    assert api.call_tool.await_args_list == [call(tool_name=name, parameters={}) for name in ordinary]
    api.workspace.call.assert_not_awaited()
