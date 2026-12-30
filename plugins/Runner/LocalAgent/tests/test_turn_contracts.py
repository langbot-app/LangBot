"""Runner-visible turn boundaries shared by streaming and non-streaming models."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk
from langbot_plugin.api.entities.builtin.runner.box import BoxBinding, BoxStatus
from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIError, AgentAPIException
from langbot_plugin.api.entities.builtin.runner.input import InputAttachment
from langbot_plugin.api.entities.builtin.runner.resources import ToolResource

from components.runner.default import RunInterruptChecker
from pkg.agent_core import LangBotContextHooks
from tests.test_explicit_export_loop import ScriptedAPI
from tests.test_localagent_state_machine_and_fuzz import call_chunk, collect, setup_runner


def _tool_run(monkeypatch, streaming, tool_name="echo"):
    runner, ctx, api = setup_runner(monkeypatch)
    ctx.delivery.supports_streaming = streaming
    calls = call_chunk("call").tool_calls
    calls[0].function.name = tool_name
    model = ScriptedAPI(
        [
            Message(role="assistant", content="", tool_calls=calls),
            Message(role="assistant", content="done"),
        ]
    )
    api.invoke_llm_with_usage = model.invoke_llm_with_usage
    api.invoke_llm_stream_events = model.invoke_llm_stream_events
    return runner, ctx, api, model


def _queue_follow_up(api, *, terminate):
    caps = SimpleNamespace(steering_pull=True, steering_ack=True)
    api.ctx = SimpleNamespace(context=SimpleNamespace(available_apis=caps))
    deliveries = ["first", "second"]
    api.steering_ack = AsyncMock(return_value=SimpleNamespace(acknowledged=deliveries))
    items = [{"delivery_id": name, "input": {"text": name}} for name in deliveries]
    api.steering_pull.side_effect = [{"items": items}, {"items": []}]
    api.call_tool.return_value = {"terminate": terminate, "value": "ok"}
    return deliveries


@pytest.mark.parametrize("before_delivery", [True, False])
async def test_cancel_at_delivery_boundary_closes_stream_without_reading_again(monkeypatch, before_delivery):
    runner, ctx, api, _ = _tool_run(monkeypatch, True)
    cancelled = False
    provider = []

    async def is_cancelled(self, **kwargs):
        return cancelled

    async def stream(**kwargs):
        nonlocal cancelled
        try:
            provider.append("first")
            cancelled = before_delivery
            yield MessageChunk(role="assistant", content="first", is_final=False)
            provider.append("second")
            yield MessageChunk(role="assistant", content="second", is_final=True)
        finally:
            provider.append("closed")

    monkeypatch.setattr(RunInterruptChecker, "is_cancelled", is_cancelled)
    api.invoke_llm_stream_events = stream
    results = []
    async for result in runner.run(ctx):
        results.append(result)
        cancelled = True

    expected = [] if before_delivery else ["message.delta"]
    assert [r.type for r in results] == [*expected, "run.failed"]
    assert results[-1].data["code"] == "cancelled"
    assert provider == ["first", "closed"]


@pytest.mark.parametrize("outcome", ["cancelled", "runner.timeout"])
async def test_interrupted_lazy_import_stops_before_command_or_next_model_turn(monkeypatch, outcome):
    runner, ctx, api, model = _tool_run(monkeypatch, False, "exec")
    ctx._api = api
    ctx.context.available_apis.box = True
    ctx.context.available_apis.run_get = True
    ctx.input.attachments = [InputAttachment(ref="input-1", name="input.txt")]
    api.get_allowed_tools = Mock(return_value=[ToolResource(tool_name="exec")])
    api.get_box_status = AsyncMock(return_value=BoxStatus(enabled=True, available=True, required_reuse_key="key"))
    api.open_box = AsyncMock(return_value=BoxBinding(box_id="box", outbox="/out/run"))
    api.import_box_attachments = AsyncMock()
    if outcome == "cancelled":

        async def blocked_import(_):
            await asyncio.Event().wait()

        api.import_box_attachments.side_effect = blocked_import
        api.run_get.side_effect = lambda _: {
            "status": "cancelled" if api.import_box_attachments.await_count else "running"
        }
    else:
        api.import_box_attachments.side_effect = AgentAPIException(
            AgentAPIError(code="deadline_exceeded", message="expired")
        )

    results = await collect(runner.run(ctx))

    api.import_box_attachments.assert_awaited_once()
    assert results[-1].type == "run.failed"
    assert results[-1].data["code"] == outcome
    assert results[-1].data["retryable"] is (outcome == "runner.timeout")
    assert len(model.histories) == 1
    api.call_tool.assert_not_awaited()


@pytest.mark.parametrize("streaming", [False, True])
async def test_one_run_api_serves_ledger_and_tool_turns_through_final_cancellation(monkeypatch, streaming):
    runner, ctx, api, _ = _tool_run(monkeypatch, streaming)
    get_run_api = Mock(return_value=api)
    monkeypatch.setattr(runner, "get_run_api", get_run_api)
    grants = Mock(wraps=api.get_allowed_tools)
    monkeypatch.setattr(api, "get_allowed_tools", grants)
    ctx.context.available_apis.run_get = True
    api.call_tool.return_value = "ok"
    # The second pull follows the final model response, after both usage events.
    api.run_get.side_effect = lambda _: {"status": "cancelled" if api.steering_pull.await_count == 2 else "running"}

    results = await collect(runner.run(ctx))

    get_run_api.assert_called_once_with(ctx)
    grants.assert_called_once_with()
    api.call_tool.assert_awaited_once()
    assert results[-1].type == "run.failed" and results[-1].data["code"] == "cancelled"
    assert results[-1].usage.total_tokens == 10
    assert not any(r.type in {"message.completed", "run.completed"} for r in results)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_deadline_in_context_count_prevents_model_dispatch(monkeypatch, streaming, wrapped):
    runner, ctx, api, model = _tool_run(monkeypatch, streaming)
    api.count_tokens.side_effect = AgentAPIException(
        AgentAPIError(
            code="host.action_error" if wrapped else "deadline_exceeded",
            message="Host deadline expired",
            details={"response_data": {"code": "deadline_exceeded"}} if wrapped else {},
        )
    )
    results = await collect(runner.run(ctx))
    assert not model.histories
    assert [r.type for r in results] == ["run.failed"]
    assert results[0].data["code"] == "runner.timeout"
    assert results[0].data["retryable"] is True


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("terminate", [False, True])
async def test_claimed_steering_continues_even_after_terminating_tools(monkeypatch, streaming, terminate):
    runner, ctx, api, model = _tool_run(monkeypatch, streaming)
    deliveries = _queue_follow_up(api, terminate=terminate)
    results = await collect(runner.run(ctx))

    api.call_tool.assert_awaited_once()
    assert api.steering_pull.await_args_list[0].kwargs["claim"] is True
    api.steering_ack.assert_awaited_once_with(deliveries)
    assert len(model.histories) == 2
    follow_up = model.histories[1]
    assert [m.role for m in follow_up] == ["user", "assistant", "tool", "user"]
    assert follow_up[2].tool_call_id == "call"
    assert follow_up[3].content == "first\n\nsecond"
    terminals = [r.type for r in results if r.type in {"run.completed", "run.failed", "run.cancelled"}]
    assert terminals == ["run.completed"]
    assert [r.data["message"]["content"] for r in results if r.type == "message.completed"] == ["done"]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("steering", [False, True])
async def test_empty_stop_after_tools_cannot_consume_new_input(monkeypatch, streaming, steering):
    runner, ctx, api, model = _tool_run(monkeypatch, streaming)
    if steering:
        _queue_follow_up(api, terminate=False)
    else:
        api.call_tool.return_value = {"value": "ok"}
    model.turns = iter(
        [
            Message(role="assistant", content="", tool_calls=call_chunk("call").tool_calls),
            Message(role="assistant", content="", provider_specific_fields={"finish_reason": "stop"}),
        ]
    )

    async def stream(messages, **kwargs):
        # Preserve the normal stop marker so this is not an empty transport sentinel.
        yield MessageChunk(**model.next_turn(messages).model_dump(), is_final=True)

    api.invoke_llm_stream_events = stream
    results = await collect(runner.run(ctx))

    api.call_tool.assert_awaited_once()
    assert len(model.histories) == 2
    if steering:
        assert model.histories[1][-1].content == "first\n\nsecond"
        api.steering_ack.assert_not_awaited()
        assert results[-1].type == "run.failed"
        assert results[-1].data["code"] == "runner.empty_response"
        assert not any(r.type in {"message.completed", "run.completed"} for r in results)
    else:
        assert results[-1].type == "run.completed"


@pytest.mark.parametrize("streaming", [False, True])
async def test_stop_hook_prevents_tool_dispatch(monkeypatch, streaming):
    runner, ctx, api, model = _tool_run(monkeypatch, streaming)
    monkeypatch.setattr(LangBotContextHooks, "should_stop_after_turn", AsyncMock(return_value=True))
    results = await collect(runner.run(ctx))

    api.call_tool.assert_not_awaited()
    assert len(model.histories) == 1
    assert [r.type for r in results] == ["run.completed"]


async def test_context_overflow_after_visible_output_never_retries(monkeypatch):
    runner, ctx, api = setup_runner(monkeypatch)
    # Offer a valid recovery so this cannot pass just because the prompt already fits.
    recovery = AsyncMock(return_value=[Message(role="user", content="shorter")])
    monkeypatch.setattr(LangBotContextHooks, "recover_context_overflow", recovery)
    calls = []

    async def stream(**kwargs):
        calls.append(kwargs["llm_model_uuid"])
        yield MessageChunk(role="assistant", content="visible", is_final=False)
        raise RuntimeError("context length exceeded")

    api.invoke_llm_stream = stream
    results = await collect(runner.run(ctx))

    assert calls == ["model"]
    assert [r.type for r in results] == ["message.delta", "run.failed"]
    assert results[0].data["chunk"]["content"] == "visible"
    assert results[-1].data["code"] == "runner.llm_error"


@pytest.mark.parametrize("streaming", [False, True])
async def test_failed_follow_up_keeps_lease(monkeypatch, streaming):
    runner, ctx, api, model = _tool_run(monkeypatch, streaming)
    _queue_follow_up(api, terminate=True)

    def responses():
        yield Message(role="assistant", content="", tool_calls=call_chunk("call").tool_calls)
        raise RuntimeError("provider unavailable")

    model.turns = responses()
    results = await collect(runner.run(ctx))
    assert len(model.histories) == 2
    api.steering_ack.assert_not_awaited()
    assert results[-1].type == "run.failed"


async def test_claim_without_delivery_id_prevents_follow_up_and_ack(monkeypatch):
    runner, ctx, api, model = _tool_run(monkeypatch, False)
    _queue_follow_up(api, terminate=False)
    api.steering_pull.side_effect = [{"items": [{"input": {"text": "missing lease"}}]}]
    results = await collect(runner.run(ctx))
    assert len(model.histories) == 1
    api.steering_ack.assert_not_awaited()
    assert results[-1].type == "run.failed"
    assert "delivery ID" in results[-1].data["error"]


async def test_incomplete_ack_stops_before_new_tool_side_effects(monkeypatch):
    runner, ctx, api, model = _tool_run(monkeypatch, False)
    _queue_follow_up(api, terminate=False)
    api.steering_ack.return_value = SimpleNamespace(acknowledged=["first"], unknown=["second"])
    model.turns = iter([Message(role="assistant", content="", tool_calls=call_chunk(i).tool_calls) for i in ("a", "b")])
    results = await collect(runner.run(ctx))
    assert results[-1].type == "run.failed"
    assert "acknowledge" in results[-1].data["error"]
    api.call_tool.assert_awaited_once()


@pytest.mark.parametrize("streaming", [False, True])
async def test_length_stop_discards_even_well_formed_tool_calls(monkeypatch, streaming):
    runner, ctx, api = setup_runner(monkeypatch)
    ctx.delivery.supports_streaming = streaming
    chunk = call_chunk("a", "b")
    chunk.provider_specific_fields = {"finish_reason": "length"}

    async def stream(**kwargs):
        yield chunk

    api.invoke_llm_stream = stream
    api.invoke_llm.return_value = Message(
        role="assistant",
        content="",
        tool_calls=chunk.tool_calls,
        provider_specific_fields=chunk.provider_specific_fields,
    )
    results = await collect(runner.run(ctx))
    api.call_tool.assert_not_awaited()
    assert [r.type for r in results] == ["run.failed"]
    assert results[-1].data["code"] == "runner.llm_error"


async def test_budget_cannot_ack_a_partial_steering_batch(monkeypatch):
    runner, ctx, api, model = _tool_run(monkeypatch, True)
    _queue_follow_up(api, terminate=False)
    prepare = LangBotContextHooks.prepare_model_turn

    async def drop_first_input(self, messages):
        prepared = await prepare(self, messages)
        if prepared[-1].content == "second":
            del prepared[-2]
        return prepared

    monkeypatch.setattr(LangBotContextHooks, "prepare_model_turn", drop_first_input)
    results = await collect(runner.run(ctx))
    assert len(model.histories) == 1
    api.steering_ack.assert_not_awaited()
    assert results[-1].type == "run.failed"
    assert "steering" in results[-1].data["error"]
