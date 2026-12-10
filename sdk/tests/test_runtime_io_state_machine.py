"""Correlation and task ownership across interleaved wire events."""

import asyncio
import json
import random

import pytest

from langbot_plugin.entities.io.actions.enums import ActionType, CommonAction
from langbot_plugin.entities.io.errors import ActionCallError, ConnectionClosedError
from langbot_plugin.entities.io.resp import ActionResponse
from langbot_plugin.runtime.io.handler import Handler, STREAM_WINDOW
from tests.helpers.protocol import ProtocolConnection, ProtocolSession


class Action(ActionType):
    ECHO = "echo"
    STREAM = "stream"


def assert_drained(handler):
    assert not handler.resp_waiters
    assert not handler.resp_queues
    assert not handler._action_tasks_by_seq
    assert not handler._action_tasks
    assert not handler._active_tasks
    assert not handler._stream_contexts
    assert not handler._action_cancel_callbacks


@pytest.mark.parametrize("seed", [7, 43, 3438])
async def test_concurrent_rpc_transitions(seed, tmp_path):
    rng = random.Random(seed)
    conn = ProtocolConnection()
    handler = Handler(
        conn, cancel_active_tasks_on_close=True, file_storage_dir=tmp_path
    )
    handler.seq_id_index = 0
    gate = asyncio.Event()
    entered = asyncio.Event()
    calls = []

    @handler.action(Action.ECHO)
    async def echo(data):
        calls.append(data)
        entered.set()
        await gate.wait()
        return ActionResponse.success(data)

    pending = {}
    async with ProtocolSession(handler):
        for token in range(12):
            pending[token] = asyncio.create_task(
                handler.call_action(Action.ECHO, {"token": token})
            )
        frames = await conn.sent_messages(len(pending))
        ids = {frame["data"]["token"]: frame["seq_id"] for frame in frames}
        assert len(set(ids.values())) == len(pending)
        for incomplete in ({"action": "echo", "data": {}}, {"seq_id": 90, "action": 0}):
            await conn.incoming.put(json.dumps(incomplete))
        # Both directions can use the same sequence number simultaneously.
        await conn.send_peer_request("echo", {"inbound": True}, seq_id=ids[0])
        await asyncio.wait_for(entered.wait(), 2)
        await conn.send_peer_request("echo", {"duplicate": True}, seq_id=ids[0])

        order = list(pending)
        rng.shuffle(order)
        for i, token in enumerate(order):
            seq = ids[token]
            await conn.incoming.put(
                rng.choice(["{", "[]", "{}", json.dumps({"code": 0, "seq_id": seq})])
            )
            await conn.send_peer_response(99999)
            if i % 3 == 0:
                pending[token].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending[token]
            elif i % 3 == 1:
                await conn.send_peer_response(seq, code=1, message="peer failure")
                with pytest.raises(ActionCallError, match="peer failure"):
                    await asyncio.wait_for(pending[token], 2)
            else:
                await conn.send_peer_response(seq, data={"reply": token})
                assert await asyncio.wait_for(pending[token], 2) == {"reply": token}
            await conn.send_peer_response(seq, data={"stale": True})
            assert set(handler.resp_waiters) == {ids[t] for t in order[i + 1 :]}
        gate.set()
        replies = await conn.sent_messages(len(frames) + 1)
        assert replies[-1]["data"] == {"inbound": True}
    assert calls == [{"inbound": True}]
    assert_drained(handler)


async def test_disconnect_drains_stream_and_inbound_work_before_reconnect(tmp_path):
    old, new = ProtocolConnection(), ProtocolConnection()
    connected = asyncio.Event()
    started = asyncio.Event()
    finished = asyncio.Event()

    async def reconnect(handler):
        if handler.conn is new:
            return False
        assert finished.is_set()
        handler.conn = new
        connected.set()
        return True

    handler = Handler(
        old, reconnect, file_storage_dir=tmp_path, cancel_active_tasks_on_close=True
    )

    @handler.action(Action.ECHO)
    async def block(data):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    reader = asyncio.create_task(handler.run())
    stream = handler.call_action_generator(Action.STREAM, {})
    try:
        first = asyncio.create_task(anext(stream))
        [request] = await old.sent_messages()
        # Disconnect exactly where resuming the consumer would send an ACK.
        for index in range(1, STREAM_WINDOW // 2 + 1):
            await old.incoming.put(
                json.dumps(
                    {
                        "seq_id": request["seq_id"],
                        "code": 0,
                        "message": "ok",
                        "data": {"chunk": index},
                        "stream_index": index,
                    }
                )
            )
            assert await asyncio.wait_for(
                first if index == 1 else anext(stream), 2
            ) == {"chunk": index}
        await old.send_peer_request("echo", seq_id=1)
        await asyncio.wait_for(started.wait(), 2)
        unary = asyncio.create_task(handler.call_action(Action.ECHO, {}))
        _, pending = await old.sent_messages(2)
        await old.close_peer()
        await asyncio.wait_for(connected.wait(), 2)
        with pytest.raises(ConnectionClosedError):
            await unary
        assert not handler.resp_queues
        with pytest.raises(ConnectionClosedError):
            await asyncio.wait_for(anext(stream), 2)
        assert not new.sent
        fresh = asyncio.create_task(handler.call_action(Action.ECHO, {}))
        [req] = await new.sent_messages()
        await new.send_peer_response(pending["seq_id"], data={"old": True})
        await new.send_peer_response(req["seq_id"], data={"fresh": True})
        assert await asyncio.wait_for(fresh, 2) == {"fresh": True}
        await new.close_peer()
        await asyncio.wait_for(reader, 2)
    finally:
        await handler.conn.close_peer()
        await asyncio.wait_for(reader, 2)
        await stream.aclose()
    assert_drained(handler)


async def test_unscoped_action_waits_for_explicit_peer_cancellation(tmp_path):
    conn = ProtocolConnection()
    handler = Handler(
        conn, cancel_active_tasks_on_close=True, file_storage_dir=tmp_path
    )
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    finished = asyncio.Event()

    @handler.action(Action.ECHO)
    async def echo(data):
        handler.set_current_action_cancel_callback(cancelled.set)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async with ProtocolSession(handler):
        await conn.send_peer_request("echo", seq_id=7)
        await asyncio.wait_for(entered.wait(), 2)
        assert not cancelled.is_set()
        await conn.send_peer_request(
            CommonAction.CANCEL_ACTION.value, {"seq_id": 7}, seq_id=8
        )
        [ack] = await conn.sent_messages()
        assert ack["seq_id"] == 8 and ack["data"] == {"cancelled": True}
        await asyncio.wait_for(finished.wait(), 2)
        assert cancelled.is_set()
    assert_drained(handler)
