"""Regressions at the paid model request and durable conversation-cursor boundaries."""

import json
from contextlib import aclosing
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, LLMInvokeResult, Message, ToolCall
from langbot_plugin.api.entities.builtin.runner.resources import ToolResource

from components.runner.default import DefaultRunner
from pkg.agent_core.langbot import LangBotContextHooks
from pkg.context_pipeline import (
    ContextAssembler,
    ContextBudget,
    ContextCompactor,
    ContextTokenCounterRequiredError,
    estimate_text_tokens,
    message_to_text,
)
from pkg.model_calling import ModelCallError
from tests.test_request_presentation import hints, make_run
from tests.test_runner import FakeRunnerAPIProxy, make_context, make_token_counter


@pytest.mark.parametrize("steer", [False, True])
async def test_two_large_text_receipts_complete_without_reexecution(steer):
    ctx, api, _ = make_run(hints={"primary": hints(1200, 200)}, config={"context-reserve-tokens": 200})
    ctx.resources.tools = api._tools = [
        ToolResource(tool_name="lookup", parameters={"type": "object", "properties": {"step": {"type": "integer"}}})
    ]
    ctx.input.text = "Return the ticket IDs from both lookups verbatim."
    keys = ["task_key_id_01", "task_key_id_02"]
    receipts = [f"first-{n}:" + ("x" * 984) + f" {key} " + ("y" * 984) + f":last-{n}." for n, key in enumerate(keys, 1)]
    assert all(len(r) == 2000 for r in receipts)
    api.call_tool.side_effect = receipts
    steering = "Also compare the second lookup."
    if steer:
        api.steering_pull.side_effect = [{"items": [{"input": {"text": steering}}]}, {"items": []}, {"items": []}]
    requests = []

    async def invoke(**kwargs):
        request = kwargs["messages"]
        requests.append(request)
        turn = len(requests)
        assert (await api._count_tokens(**kwargs)) <= 1000
        if turn <= 2:
            call = ToolCall(
                id=f"lookup-{turn}",
                type="function",
                function=FunctionCall(name="lookup", arguments=json.dumps({"step": turn})),
            )
            return LLMInvokeResult(message=Message(role="assistant", content="", tool_calls=[call]))
        visible = [key for key in keys if any(key in m.content for m in request if m.role == "tool")]
        return LLMInvokeResult(message=Message(role="assistant", content=" ".join(visible)))

    api.invoke_llm_with_usage = invoke
    runner = DefaultRunner()
    runner.get_run_api = lambda _: api
    async with aclosing(runner.run(ctx)) as results:
        events = [event async for event in results]
    assert len(requests) == 3, [(e.type.value, e.data) for e in events if e.type.value == "run.failed"]
    assert [c.kwargs for c in api.call_tool.await_args_list] == [
        {"tool_name": "lookup", "parameters": {"step": n}} for n in (1, 2)
    ]
    assert next(m for m in requests[1] if m.role == "tool").content == receipts[0]
    final = requests[-1]
    assert [m.content for m in final if m.role == "user"] == [ctx.input.text, *([steering] if steer else [])]
    call1, result1, call2, result2 = [m for m in final if m.role in ("assistant", "tool")]
    assert [c.id for c in call1.tool_calls] == [result1.tool_call_id] == ["lookup-1"]
    assert [c.id for c in call2.tool_calls] == [result2.tool_call_id] == ["lookup-2"]
    assert "first-1" in result1.content and "last-1" in result1.content
    assert result1.content != receipts[0] and result2.content == receipts[1]
    assert any(e.type.value == "message.completed" and e.data["message"]["content"] == " ".join(keys) for e in events)
    assert events[-1].type.value == "run.completed"


@pytest.mark.parametrize("fits", [True, False])
@pytest.mark.parametrize("source", ["user", "result", "arguments"])
async def test_checkpoint_restores_full_ref_or_leaves_cursor_replayable(fits, source):
    ref = "task_key_id_01" if fits else "task_key_id_" + "x" * 800
    prose = "继续检查所有关键任务" * 13 + "继续检查所"
    assert len(prose) == 135
    ctx = make_context(history_available=True, input_text="继续")
    ctx.context.available_apis.state = True
    api = FakeRunnerAPIProxy()
    if source != "user":
        args = {"id": ref} if source == "arguments" else {}
        result = {"detail": "历史" * 700}
        if source == "result":
            result["id"] = ref
        call = ToolCall(id="call-17", type="function", function=FunctionCall(name="lookup", arguments=json.dumps(args)))
        messages = [
            Message(role="assistant", content="", tool_calls=[call]),
            Message(
                role="tool",
                tool_call_id="call-17",
                content=json.dumps({"result": result}, ensure_ascii=False),
            ),
        ]
    else:
        messages = [Message(role="user", content=ref + " " + "历史" * 700)]
    rows = [
        {"seq": seq, "event_id": "past", "content_json": m.model_dump()}
        for seq, m in enumerate(messages, 18 - len(messages))
    ]
    persisted = {}

    async def state_set(scope, key, value):
        persisted[key] = value

    def page(direction, after_cursor=None, **_):
        return {
            "items": rows[::-1] if direction == "backward" else [row for row in rows if row["seq"] > int(after_cursor)]
        }

    api.history_page.side_effect = page
    api.state_set.side_effect = state_set
    api.state_get.side_effect = lambda scope, key: {"value": persisted.get(key)}
    wrapped = f"<conversation_summary>\nv=1 source=llm count=1\n{prose}\n</conversation_summary>"
    summarizer = AsyncMock()
    summarizer.summarize.return_value = wrapped
    budget = ContextBudget(window_tokens=500, reserve_tokens=200, keep_recent_tokens=20, summary_tokens=160)

    def fresh():
        return ContextAssembler(api, ctx, budget=budget, summarizer=summarizer, token_counter=make_token_counter(api))

    first = await fresh().assemble()
    assert first.compacted and summarizer.summarize.await_args.args[1] == 160
    if fits:
        (record,) = persisted.values()
        assert record["covers_until"] == "17" and ref in record["summary"]
        assert "继续检查" in record["summary"] and estimate_text_tokens(record["summary"]) <= 160
    else:
        assert not persisted
    restored = await fresh().load_frame()
    assert any(ref in message_to_text(m) for m in restored.history)
    assert api.history_page.await_args.kwargs.get("after_cursor") == ("17" if fits else None)


async def test_overflow_retry_uses_reclaimed_receipt_text_without_moving_history_cursor():
    counter = make_token_counter()
    hooks = LangBotContextHooks(
        ContextCompactor(
            ContextBudget(window_tokens=1600, reserve_tokens=200), token_counter=counter, protect_fixed=True
        )
    )
    original = [Message(role="user", content="Run both lookups once.")]
    for key in ("t1", "t2"):
        call = ToolCall(id=key, type="function", function=FunctionCall(name="lookup", arguments="{}"))
        original.extend(
            [
                Message(role="assistant", content="", tool_calls=[call]),
                Message(role="tool", tool_call_id=key, content="x" * 2250),
            ]
        )
    hooks._tool_chain_ids = [("t1",), ("t2",)]
    err = ModelCallError("context_length_exceeded", code="context_length_exceeded")
    retry = await hooks.recover_context_overflow(original, err)
    assert retry is not None and await counter.count(retry) < await counter.count(original)
    assert await counter.count(retry) <= hooks._overflow_retry_budget().input_tokens
    assert retry[0] == original[0] and retry[-2:] == original[-2:]
    assert [(r.tool_call_id, c.tool_calls[0].id) for c, r in zip(retry[1::2], retry[2::2])] == [
        ("t1", "t1"),
        ("t2", "t2"),
    ]
    assert await hooks.recover_context_overflow(retry, err) is None


async def test_impossible_consumed_tool_reference_reports_budget_instead_of_losing_evidence():
    compactor = ContextCompactor(
        ContextBudget(window_tokens=200, reserve_tokens=100), token_counter=make_token_counter(), protect_fixed=True
    )
    messages = [Message(role="user", content="Report both ticket IDs.")]
    for n, result in enumerate(["ticket_key_" + "x" * 900, "ticket_key_02"]):
        call = ToolCall(id=f"t{n}", type="function", function=FunctionCall(name="lookup", arguments="{}"))
        messages += [
            Message(role="assistant", content="", tool_calls=[call]),
            Message(role="tool", tool_call_id=call.id, content=result),
        ]
    with pytest.raises(ContextTokenCounterRequiredError, match="exact references"):
        await compactor.compact_messages_async(messages, task_tool_batches=2)


async def test_repeated_compaction_keeps_exact_path_from_first_tool():
    ctx, api, _ = make_run(hints={"primary": hints(1060, 200)}, config={"context-reserve-tokens": 200})
    ctx.input.text = "Return the file path from the first lookup after checking the next two receipts."
    ctx.resources.tools = api._tools = [ToolResource(tool_name="lookup")]
    path = "/work/a"
    api.call_tool.side_effect = [
        json.dumps({"pad": "x" * 990, "path": path, "tail": "y" * 990}),
        "a" * 1800,
        "b" * 2940,
    ]
    requests = []

    async def invoke(**kwargs):
        request = kwargs["messages"]
        requests.append(request)
        n = len(requests)
        if n <= 3:
            call = ToolCall(
                id=f"t{n}", type="function", function=FunctionCall(name="lookup", arguments=json.dumps({"step": n}))
            )
            return LLMInvokeResult(message=Message(role="assistant", content="", tool_calls=[call]))
        first = next(m for m in request if m.tool_call_id == "t1")
        return LLMInvokeResult(message=Message(role="assistant", content=path if path in first.content else "unknown"))

    api.invoke_llm_with_usage = invoke
    runner = DefaultRunner()
    runner.get_run_api = lambda _: api
    async with aclosing(runner.run(ctx)) as results:
        events = [event async for event in results]
    assert len(requests) == 4, [(e.type.value, e.data) for e in events if e.type.value == "run.failed"]
    assert api.call_tool.await_count == 3
    assert [c.kwargs["parameters"] for c in api.call_tool.await_args_list] == [{"step": i} for i in range(1, 4)]
    before = next(m.content for m in requests[2] if m.tool_call_id == "t1")
    after = next(m.content for m in requests[3] if m.tool_call_id == "t1")
    assert path in before and path in after and len(after) < len(before)
    assert any(e.type.value == "message.completed" and e.data["message"]["content"] == path for e in events)
