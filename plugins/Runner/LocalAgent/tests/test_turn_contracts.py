"""Runner-visible turn boundaries shared by streaming and non-streaming models."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk

from pkg.agent_core import LangBotContextHooks
from tests.test_explicit_export_loop import ScriptedAPI
from tests.test_localagent_state_machine_and_fuzz import call_chunk, collect, setup_runner


def _tool_run(monkeypatch, streaming):
    runner, ctx, api = setup_runner(monkeypatch)
    ctx.delivery.supports_streaming = streaming
    model = ScriptedAPI(
        [
            Message(role="assistant", content="", tool_calls=call_chunk("call").tool_calls),
            Message(role="assistant", content="done"),
        ]
    )
    api.invoke_llm_with_usage = model.invoke_llm_with_usage
    api.invoke_llm_stream_events = model.invoke_llm_stream_events
    return runner, ctx, api, model


def _queue_follow_up(api, *, terminate):
    # Exercise leased delivery even on SDK versions without the optional ACK DTO.
    caps = SimpleNamespace(steering_ack=True)
    api.ctx = SimpleNamespace(context=SimpleNamespace(available_apis=caps))
    deliveries = ["first", "second"]
    api.steering_ack = AsyncMock(return_value=SimpleNamespace(acknowledged=deliveries))
    items = [{"delivery_id": name, "input": {"text": name}} for name in deliveries]
    api.steering_pull.side_effect = [{"items": items}, {"items": []}]
    api.call_tool.return_value = {"terminate": terminate, "value": "ok"}
    return deliveries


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
