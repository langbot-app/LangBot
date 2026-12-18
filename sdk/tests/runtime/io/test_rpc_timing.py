"""Trace action RPCs without changing envelopes or streaming lifetimes."""

import asyncio
import json

import pytest

from langbot_plugin.box.actions import LangBotToBoxAction
from langbot_plugin.entities.io.actions.enums import (
    ActionType,
    LangBotToRuntimeAction,
    PluginToRuntimeAction,
)
from langbot_plugin.entities.io.resp import ActionResponse
from langbot_plugin.runtime.io.handler import Handler
from langbot_plugin.utils import perf
from langbot_plugin.utils.log import log_scope
from tests.helpers.protocol import ProtocolConnection, ProtocolSession

TRACE = "Y-0123456789abcdef"


class LoopbackConnection(ProtocolConnection):
    async def send(self, message):
        await super().send(message)
        await self.incoming.put(message)


class PrivateAction(ActionType):
    STREAM = "private-action-label"


@pytest.fixture
def timings(monkeypatch):
    rows = []
    monkeypatch.setattr(perf, "_directory", "enabled")
    monkeypatch.setattr(perf, "_every", 1)
    monkeypatch.setattr(perf, "_submit", rows.append)
    return rows


@pytest.mark.parametrize(
    "action", [PluginToRuntimeAction.RUN_GET, LangBotToBoxAction.EXEC]
)
async def test_timing_pairs_frames_using_existing_wire_trace(timings, action):
    rows = timings
    handler = Handler(LoopbackConnection())
    handler.supports_log_trace = True

    @handler.action(action)
    async def respond(data):
        return ActionResponse.success(data)

    payload = {"run_id": "one", "text": "private content"}
    async with ProtocolSession(handler):
        with log_scope(TRACE):
            assert await handler.call_action(action, payload) == payload

    request = json.loads(handler.conn.sent[0])
    assert set(request) == {"seq_id", "action", "data", "log_trace_id"}
    assert request["log_trace_id"] == TRACE
    assert request["data"] == payload
    assert {row["name"] for row in rows} >= {
        "rpc.client",
        "rpc.wait",
        "rpc.server",
        "rpc.encode",
        "rpc.send",
        "rpc.decode",
        "rpc.dispatch_wait",
        "rpc.request_validate",
    }
    assert sum(row["name"] == "rpc.decode" for row in rows) == 2
    stages = {row["name"]: row for row in rows}
    for name in ("rpc.dispatch_wait", "rpc.request_validate"):
        assert stages[name]["run_id"] == perf._digest("one")
        assert stages[name]["duration_ns"] >= 0
    assert (
        stages["rpc.dispatch_wait"]["start_ns"]
        <= stages["rpc.request_validate"]["start_ns"]
    )
    assert {row["trace_id"] for row in rows} == {perf._digest(TRACE)}
    assert {row["rpc_id"] for row in rows} == {perf._digest(request["seq_id"], 8)}
    for row in rows:
        if row["name"] in ("rpc.server", "rpc.client"):
            assert row["operation"] == action.value
            assert row["run_id"] == perf._digest("one")
    assert "private content" not in repr(rows)
    assert handler._rpc_traces == {}


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("wire_trace", [False, True])
async def test_rpc_stage_boundary_survives_clock_read_delay(
    timings, monkeypatch, inline, wire_trace
):
    class Clock:
        # Both clocks advance together. Only the time spent between reads
        # changes, as when the thread is briefly descheduled.
        ticks = 0
        delay = 1_000_000
        epoch = 1_700_000_000_000_000_000

        def perf_counter_ns(self):
            self.ticks += 100
            return self.ticks

        def time_ns(self):
            self.ticks += self.delay
            self.delay //= 2
            return self.epoch + self.ticks

    clock = Clock()
    monkeypatch.setattr(perf, "time", clock)
    handler = Handler(LoopbackConnection())
    handler.inline_small_messages = inline
    handler.supports_log_trace = wire_trace
    action = PluginToRuntimeAction.RUN_GET

    @handler.action(action)
    async def respond(data):
        return ActionResponse.success(data)

    payload = {"run_id": "one"}
    async with ProtocolSession(handler):
        with log_scope(TRACE):
            assert await handler.call_action(action, payload) == payload

    (wait,) = [row for row in timings if row["name"] == "rpc.dispatch_wait"]
    (validate,) = [row for row in timings if row["name"] == "rpc.request_validate"]
    assert wait["start_ns"] <= validate["start_ns"]
    assert wait["start_ns"] + wait["duration_ns"] == validate["start_ns"]
    assert wait["duration_ns"] > 0 and validate["duration_ns"] > 0
    assert clock.epoch <= wait["start_ns"] <= clock.epoch + clock.ticks
    assert wait["span_id"] != validate["span_id"]
    for key in ("rpc_id", "trace_id", "run_id"):
        assert wait[key] == validate[key]


@pytest.mark.parametrize(
    "action, data",
    [
        (LangBotToRuntimeAction.RUN_RUNNER, {"context": {"run_id": "test-run"}}),
        (PluginToRuntimeAction.RUN_GET, {"run_id": "test-run"}),
    ],
)
async def test_queue_measurements_belong_to_the_run_without_a_wire_trace(
    timings, action, data
):
    conn = LoopbackConnection()
    end = perf.start()
    conn.last_receive_timing = (end - 500, end)
    handler = Handler(conn)

    @handler.action(action)
    async def respond(request):
        return ActionResponse.success({})

    async with ProtocolSession(handler):
        assert await handler.call_action(action, data) == {}
    assert "log_trace_id" not in json.loads(conn.sent[0])
    waits = [row for row in timings if row["name"] == "rpc.receive_queue"]
    assert [row["operation"] for row in waits] == ["request", "response"]
    assert {
        row["name"] for row in timings if row.get("run_id") == perf._digest("test-run")
    } >= {"rpc.dispatch_wait", "rpc.request_validate"}
    assert {row["duration_ns"] for row in waits} == {500}
    assert {row["run_id"] for row in waits} == {perf._digest("test-run")}
    assert len({row["rpc_id"] for row in waits}) == 1
    assert "test-run" not in repr(timings)


@pytest.mark.parametrize("early_close", [False, True])
async def test_stream_timing_is_isolated_across_yields(timings, early_close):
    rows = timings
    handler = Handler(LoopbackConnection())
    handler.supports_log_trace = True

    @handler.action(PrivateAction.STREAM)
    async def produce(data):
        yield ActionResponse.success({"index": 1})
        if early_close:
            await asyncio.Event().wait()

    async with ProtocolSession(handler):
        with log_scope(TRACE):
            stream = handler.call_action_generator(PrivateAction.STREAM, {}, timeout=2)
            assert await anext(stream) == {"index": 1}
            assert perf._parent.get() is None
            if early_close:
                await asyncio.wait_for(stream.aclose(), timeout=2)
            else:
                assert [row async for row in stream] == []
    (stream_row,) = [r for r in rows if r["name"] == "rpc.stream"]
    assert stream_row["operation"] == "other"
    assert stream_row["outcome"] == ("cancelled" if early_close else "ok")
    assert stream_row["trace_id"] == perf._digest(TRACE)
    assert PrivateAction.STREAM.value not in repr(rows)
    assert handler._rpc_traces == {}
    assert handler.resp_queues == {}


async def test_cancelled_call_clears_decode_trace(timings):
    handler = Handler(ProtocolConnection())
    async with ProtocolSession(handler):
        with log_scope(TRACE):
            call = asyncio.create_task(
                handler.call_action(PluginToRuntimeAction.RUN_GET, {})
            )
            await asyncio.wait_for(handler.conn.sent_event.wait(), timeout=2)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
    assert handler._rpc_traces == {}
    assert any(
        r["name"] == "rpc.client" and r["outcome"] == "cancelled" for r in timings
    )
