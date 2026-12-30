"""A cancelled fragmented send must not poison the WebSocket connection."""

from __future__ import annotations

import asyncio

import pytest
import websockets

from langbot_plugin.runtime.io.connections.ws import WebSocketConnection


async def test_cancelled_fragmented_send_keeps_connection_usable():
    received: list[str] = []
    got_after = asyncio.Event()

    async def handler(ws):
        async for message in ws:
            received.append(message)
            if message == "after":
                got_after.set()

    async with websockets.serve(handler, "127.0.0.1", 0, max_size=None) as server:
        port = server.sockets[0].getsockname()[1]
        async with websockets.connect(
            f"ws://127.0.0.1:{port}", max_size=None
        ) as client:
            # Simulate a slow peer: the second fragment blocks in drain() until
            # released, so the send is cancelled half-way through the message.
            blocked = asyncio.Event()
            release = asyncio.Event()
            drains = 0
            original_drain = client.drain

            async def slow_drain():
                nonlocal drains
                drains += 1
                if drains == 2:
                    blocked.set()
                    await release.wait()
                await original_drain()

            client.drain = slow_drain
            connection = WebSocketConnection(client, chunk_size=1024)
            big = "x" * (64 * 1024)

            send = asyncio.create_task(connection.send(big))
            await asyncio.wait_for(blocked.wait(), 5)
            send.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(send, 5)

            # Before the fix: ProtocolError("expected a continuation frame").
            await asyncio.wait_for(connection.send("after"), 5)
            await asyncio.wait_for(got_after.wait(), 5)

    assert received == [big, "after"]
