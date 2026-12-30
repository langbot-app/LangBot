"""Exercise both SDK handlers with faults applied only to encoded frames."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from langbot_plugin.entities.io.actions.enums import ActionType
from langbot_plugin.entities.io.errors import ConnectionClosedError
from langbot_plugin.entities.io.resp import ActionResponse
from langbot_plugin.runtime.io.handler import Handler
from tests.helpers.protocol import ProtocolConnection


class Action(ActionType):
    APPEND = "append"
    READ = "read"


class Endpoint(ProtocolConnection):
    def __init__(self):
        super().__init__()
        self.pause_next = False
        self.paused = asyncio.Event()
        self.release = asyncio.Event()
        self.drop_next = False

    async def send(self, message):
        if self.pause_next:
            self.pause_next = False
            self.paused.set()
            await self.release.wait()
        await super().send(message)
        if self.drop_next:
            self.drop_next = False
            return
        await self.peer.incoming.put(message)


def link():
    left, right = Endpoint(), Endpoint()
    left.peer, right.peer = right, left
    return left, right


@asynccontextmanager
async def rpc_pair(inline):
    left, right = link()
    client = Handler(left, cancel_active_tasks_on_close=True)
    server = Handler(right, cancel_active_tasks_on_close=True)
    client.inline_small_messages = server.inline_small_messages = inline
    ledger = []

    @server.action(Action.APPEND)
    def append(data):
        # Intentionally non-idempotent. Every execution must be visible.
        ledger.append(data["entry"])
        return ActionResponse.success({"entry": data["entry"], "index": len(ledger)})

    @server.action(Action.READ)
    def read(data):
        return ActionResponse.success({"entries": ledger.copy()})

    tasks = [asyncio.create_task(handler.run()) for handler in (client, server)]
    try:
        yield client, server, ledger
    finally:
        for handler in (client, server):
            handler.set_disconnect_callback(None)
            await handler.conn.close_peer()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)


@asynccontextmanager
async def pending_append(client, entry):
    task = asyncio.create_task(client.call_action(Action.APPEND, {"entry": entry}))
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("inline", [False, True])
async def test_duplicate_inflight_request_and_reordered_replies(inline):
    async with rpc_pair(inline) as (client, server, ledger):
        server.conn.pause_next = True
        async with pending_append(client, "first") as first:
            await asyncio.wait_for(server.conn.paused.wait(), timeout=5)
            assert ledger == ["first"]
            # Redeliver the original bytes while its response is still blocked.
            await server.conn.incoming.put(client.conn.sent[0])
            second = await client.call_action(Action.APPEND, {"entry": "second"})
            assert ledger == ["first", "second"]
            assert second == {"entry": "second", "index": 2}
            assert not first.done()
            server.conn.release.set()
            assert await first == {"entry": "first", "index": 1}

        sent = [json.loads(frame)["seq_id"] for frame in client.conn.sent]
        replies = [json.loads(frame)["seq_id"] for frame in server.conn.sent]
        assert len(sent) == len(set(sent)) == 2
        assert replies == sent[::-1]
        assert client.resp_waiters == {}


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("lost", ["request", "reply"])
async def test_disconnect_does_not_replay_or_confirm_unknown_append(inline, lost):
    async with rpc_pair(inline) as (client, server, ledger):
        old_left, old_right = client.conn, server.conn
        left, right = link()
        connected = asyncio.Event()

        async def reconnect(handler):
            handler.conn = left if handler is client else right
            if client.conn is left and server.conn is right:
                connected.set()
            return True

        client.set_disconnect_callback(reconnect)
        server.set_disconnect_callback(reconnect)
        lossy = old_left if lost == "request" else old_right
        lossy.drop_next = True
        expected = [] if lost == "request" else ["old"]
        async with pending_append(client, "old") as old:
            await asyncio.wait_for(lossy.sent_event.wait(), timeout=5)
            assert ledger == expected
            await old_left.close_peer()
            await old_right.close_peer()
            with pytest.raises(ConnectionClosedError):
                await asyncio.wait_for(old, timeout=5)
            await asyncio.wait_for(connected.wait(), timeout=5)

        assert client.resp_waiters == {}
        assert await client.call_action(Action.READ, {}) == {"entries": expected}
        right.pause_next = True
        async with pending_append(client, "new") as new:
            await asyncio.wait_for(right.paused.wait(), timeout=5)
            if lost == "reply":
                # A stale success must not complete a different operation.
                await left.incoming.put(old_right.sent[0])
            # The read reply passes through the same FIFO after the stale frame.
            state = await client.call_action(Action.READ, {})
            assert state == {"entries": [*expected, "new"]}
            assert ledger == [*expected, "new"]
            assert not new.done()
            right.release.set()
            assert await new == {"entry": "new", "index": len(expected) + 1}

        assert [json.loads(frame)["action"] for frame in left.sent] == [
            "read",
            "append",
            "read",
        ]
        assert client.resp_waiters == {}
