from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
from time import perf_counter_ns

import websockets
from websockets.exceptions import ConnectionClosed as WebSocketClosed
from websockets.frames import Frame, Opcode

from langbot_plugin.runtime.io import connection as io_connection
from langbot_plugin.runtime.io.connection import (
    MAX_MESSAGE_BYTES,
    MAX_MESSAGE_FRAGMENTS,
    split_utf8_chunks,
)
from langbot_plugin.entities.io.errors import ConnectionClosedError
from langbot_plugin.runtime.bounded_executor import run_blocking_with_backpressure
from langbot_plugin.utils import perf


_MAX_PENDING_TIMINGS = 64


def _consume_result(task: asyncio.Future) -> None:
    if not task.cancelled():
        task.exception()


class _ReceiveTiming:
    """Track the first frame of each message without retaining any frame data."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._arrivals: deque[int] = deque(maxlen=_MAX_PENDING_TIMINGS)
        self._skipped = 0

    def process_event(self, event):
        if isinstance(event, Frame) and event.opcode in (Opcode.TEXT, Opcode.BINARY):
            if len(self._arrivals) == self._arrivals.maxlen:
                # The deque evicts its oldest timestamp, not the actual message.
                self._skipped += 1
            self._arrivals.append(perf_counter_ns())
        super().process_event(event)

    def take_timing(self) -> tuple[int, int] | None:
        if self._skipped:
            self._skipped -= 1
            return None
        if self._arrivals:
            return self._arrivals.popleft(), perf_counter_ns()
        return None


class _TimedClient(_ReceiveTiming, websockets.ClientConnection):
    pass


class _TimedServer(_ReceiveTiming, websockets.ServerConnection):
    pass


def timing_options(*, client: bool) -> dict:
    if not perf.enabled():
        return {}
    return {"create_connection": _TimedClient if client else _TimedServer}


class WebSocketConnection(io_connection.Connection):
    """The connection for WebSocket connections."""

    supports_binary_frames: bool = True

    @property
    def max_receive_frame_bytes(self) -> int | None:
        protocol = getattr(self.websocket, "protocol", None)
        limits = [
            value
            for attr in ("max_size", "max_message_size", "max_fragment_size")
            if isinstance((value := getattr(protocol, attr, None)), int) and value > 0
        ]
        if limits:
            return min(*limits, MAX_MESSAGE_BYTES)
        return None

    def __init__(
        self,
        websocket: websockets.ServerConnection | websockets.ClientConnection,
        chunk_size: int = 512 * 1024,  # 512KB text frame chunks by default
    ):
        self.websocket = websocket
        self.chunk_size = chunk_size
        self.request_headers: Mapping[str, str] = {}
        self.last_receive_timing: tuple[int, int] | None = None
        self._send_lock = asyncio.Lock()  # 发送锁，防止并发发送冲突

    async def send(self, message: str) -> None:
        """Send message with chunking support for large data."""
        async with self._send_lock:  # 确保同一时间只有一个send操作
            # The JSON codec normally escapes non-ASCII characters. In that
            # case the exact wire length is available without copying the frame.
            message_size = (
                len(message)
                if message.isascii()
                else len(await run_blocking_with_backpressure(message.encode, "utf-8"))
            )
            if message_size > MAX_MESSAGE_BYTES:
                raise ValueError(
                    f"Runtime message exceeds {MAX_MESSAGE_BYTES} byte limit "
                    f"({message_size} bytes). Reduce attachment size or pass files "
                    "by reference instead of inline base64."
                )
            if message_size > self.chunk_size * MAX_MESSAGE_FRAGMENTS:
                raise ValueError(
                    "Runtime message would require too many WebSocket fragments"
                )

            # For small messages, send directly
            if message_size <= self.chunk_size:
                try:
                    await self.websocket.send(message, text=True)
                except WebSocketClosed:
                    raise ConnectionClosedError("Connection closed during send")
                return

            # For large messages, use chunking with streaming
            try:
                # Send one fragmented WebSocket message. Sending each chunk as
                # an independent message forces the receiver to guess message
                # boundaries and permits unbounded cross-message accumulation.
                chunks = await run_blocking_with_backpressure(
                    split_utf8_chunks,
                    message,
                    self.chunk_size,
                )
                await self._send_fragments_uncancelled(chunks)
            except WebSocketClosed:
                raise ConnectionClosedError("Connection closed during send")

    async def _send_fragments_uncancelled(self, chunks: list[str]) -> None:
        """Send a fragmented message to completion even if the caller is cancelled.

        websockets only fails the connection on ``Exception`` while a
        fragmented message is half-sent. A cancellation (for example an
        action cancelled by ``__cancel_action``) leaves the protocol waiting
        for a continuation frame, and every later send on this connection
        raises ``ProtocolError: expected a continuation frame``.
        """
        send = asyncio.ensure_future(self.websocket.send(chunks))
        try:
            await asyncio.shield(send)
        except asyncio.CancelledError:
            # Keep later senders behind the lock until the message is whole.
            send.add_done_callback(_consume_result)
            await asyncio.wait({send})
            raise

    async def send_bytes(self, message: bytes) -> None:
        """Send one bounded binary WebSocket frame directly."""
        if not isinstance(message, (bytes, bytearray, memoryview)):
            raise TypeError("Binary WebSocket frame requires bytes")
        if len(message) > MAX_MESSAGE_BYTES:
            raise ValueError(
                f"Runtime message exceeds {MAX_MESSAGE_BYTES} byte limit "
                f"({len(message)} bytes)."
            )
        async with self._send_lock:
            try:
                await self.websocket.send(message)
            except WebSocketClosed:
                raise ConnectionClosedError("Connection closed during send")

    async def receive(self) -> str | bytes:
        """Receive text or binary WebSocket message with bounded streaming."""
        self.last_receive_timing = None
        try:
            message_chunks: list[str | bytes | bytearray] = []
            received_bytes = 0
            is_binary: bool | None = None

            async for data in self.websocket.recv_streaming(decode=None):
                chunk_is_binary = isinstance(data, (bytes, bytearray))
                if is_binary is None:
                    if isinstance(self.websocket, _ReceiveTiming):
                        self.last_receive_timing = self.websocket.take_timing()
                    is_binary = chunk_is_binary
                elif is_binary != chunk_is_binary:
                    await self.close()
                    raise ConnectionClosedError("Mixed text and binary WebSocket frame")
                message_chunks.append(data)
                if len(message_chunks) > MAX_MESSAGE_FRAGMENTS:
                    await self.close()
                    raise ConnectionClosedError(
                        "Runtime message has too many WebSocket fragments"
                    )
                received_bytes += (
                    len(data)
                    if chunk_is_binary or data.isascii()
                    else len(data.encode("utf-8"))
                )
                if received_bytes > MAX_MESSAGE_BYTES:
                    await self.close()
                    raise ConnectionClosedError(
                        f"Runtime message exceeds {MAX_MESSAGE_BYTES} byte limit"
                    )
                if len(message_chunks) % 100 == 0:
                    await asyncio.sleep(0)

            # recv_streaming yields exactly one WebSocket message. JSON
            # validation belongs to Handler; never concatenate separate peer
            # messages while waiting for one that happens to parse.
            if not message_chunks:
                return ""
            if is_binary:
                if len(message_chunks) == 1:
                    chunk = message_chunks[0]
                    return chunk if isinstance(chunk, bytes) else bytes(chunk)
                return await run_blocking_with_backpressure(b"".join, message_chunks)
            if len(message_chunks) == 1:
                return message_chunks[0]
            return await run_blocking_with_backpressure("".join, message_chunks)

        except WebSocketClosed:
            raise ConnectionClosedError("Connection closed")

    async def close(self) -> None:
        await self.websocket.close()
