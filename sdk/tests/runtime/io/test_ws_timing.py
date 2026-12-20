from __future__ import annotations

import asyncio

import websockets
from websockets.frames import Frame, Opcode

from langbot_plugin.runtime.io.connections import ws


class Peer:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.events = []

    def process_event(self, event):
        self.events.append(event)

    async def recv_streaming(self, decode=None):
        for chunk in next(self.messages):
            yield chunk


class TimedPeer(ws._ReceiveTiming, Peer):
    pass


async def test_disabled_keeps_default_factories_and_skips_clock(monkeypatch):
    def unexpected_clock():
        raise AssertionError("The default transport does not need timing")

    monkeypatch.setattr(ws.perf, "enabled", lambda: False)
    assert ws.timing_options(client=True) == ws.timing_options(client=False) == {}
    monkeypatch.setattr(ws, "perf_counter_ns", unexpected_clock)
    conn = ws.WebSocketConnection(Peer([["hello"]]))
    assert await conn.receive() == "hello"
    assert conn.last_receive_timing is None


async def test_idle_wait_and_later_fragments_are_excluded(monkeypatch):
    now = 0
    monkeypatch.setattr(ws, "perf_counter_ns", lambda: now)

    class WaitingPeer(TimedPeer):
        async def recv_streaming(self, decode=None):
            nonlocal now
            now = 1000
            self.process_event(Frame(Opcode.TEXT, b"a", fin=False))
            now = 1005
            yield "a"
            now = 2000
            self.process_event(Frame(Opcode.CONT, b"b"))
            yield "b"

    conn = ws.WebSocketConnection(WaitingPeer([]))
    assert await conn.receive() == "ab"
    assert conn.last_receive_timing == (1000, 1005)


async def test_only_message_starts_are_timed_and_all_events_are_forwarded(monkeypatch):
    ticks = iter([10, 20, 30, 40])
    monkeypatch.setattr(ws, "perf_counter_ns", lambda: next(ticks))
    peer = TimedPeer([["a", "b"], [b"x"]])
    conn = ws.WebSocketConnection(peer)
    events = [
        object(),  # opening handshake
        Frame(Opcode.TEXT, b"a", fin=False),
        Frame(Opcode.PING, b""),
        Frame(Opcode.CONT, b"b"),
        Frame(Opcode.BINARY, b"x"),
    ]
    for event in events:
        peer.process_event(event)
    assert peer.events == events
    assert await conn.receive() == "ab"
    assert conn.last_receive_timing == (10, 30)
    assert await conn.receive() == b"x"
    assert conn.last_receive_timing == (20, 40)


async def test_overflow_skips_evicted_times_without_shifting_messages(monkeypatch):
    monkeypatch.setattr(ws, "_MAX_PENDING_TIMINGS", 2)
    ticks = iter([10, 20, 30, 40, 50, 60, 70])
    monkeypatch.setattr(ws, "perf_counter_ns", lambda: next(ticks))
    peer = TimedPeer([["0"], ["1"], ["2"], ["3"]])
    conn = ws.WebSocketConnection(peer)
    peer.process_event(Frame(Opcode.TEXT, b"0"))
    assert await conn.receive() == "0"
    assert conn.last_receive_timing == (10, 20)
    for payload in (b"1", b"2", b"3"):
        peer.process_event(Frame(Opcode.TEXT, payload))
    assert await conn.receive() == "1"
    assert conn.last_receive_timing is None
    assert await conn.receive() == "2"
    assert conn.last_receive_timing == (40, 60)
    assert await conn.receive() == "3"
    assert conn.last_receive_timing == (50, 70)


async def test_both_factories_measure_real_fragmented_messages(monkeypatch):
    monkeypatch.setattr(ws.perf, "enabled", lambda: True)
    timings = []

    async def echo(websocket):
        conn = ws.WebSocketConnection(websocket)
        data = await conn.receive()
        timings.append(conn.last_receive_timing)
        await websocket.send(data.encode())

    async with websockets.serve(
        echo, "127.0.0.1", 0, **ws.timing_options(client=False)
    ) as server:
        port = server.sockets[0].getsockname()[1]
        async with websockets.connect(
            f"ws://127.0.0.1:{port}", proxy=None, **ws.timing_options(client=True)
        ) as websocket:
            conn = ws.WebSocketConnection(websocket)
            await websocket.send(["hello", " world"])
            assert await asyncio.wait_for(conn.receive(), 3) == b"hello world"
            timings.append(conn.last_receive_timing)
    assert len(timings) == 2
    assert all(pair and 0 < pair[0] <= pair[1] for pair in timings)
