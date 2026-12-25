"""Run-scoped spooling of input attachments for chunked reads.

An attachment is copied once into an anonymous temporary file and served in
bounded chunks, so a large file is never held in memory or sent as one message.
The files have no path: the OS reclaims them when the run ends or Core stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import tempfile
import typing

from ...box.binding import BoxRunPhase, run_context
from . import input_media

# Feishu serves message resources up to 100 MiB; keep one shared ceiling.
MAX_SPOOLED_ATTACHMENT_BYTES = 100 * 1024 * 1024
MAX_RUN_SPOOL_BYTES = 300 * 1024 * 1024
MAX_INSTANCE_SPOOL_BYTES = 2 * 1024 * 1024 * 1024
MAX_CHUNK_BYTES = 4 * 1024 * 1024
# Chunks may be re-read after a failure, but not without bound.
MAX_RUN_CHUNK_BYTES = 2 * MAX_RUN_SPOOL_BYTES
_SPOOL_TIMEOUT_SECONDS = 150
_IO_BYTES = 256 * 1024

_instance_bytes = 0
_instance_gates: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


class SpoolError(Exception):
    """A spool failure that is safe to show to the Runner."""


@dataclasses.dataclass
class SpooledFile:
    file: typing.BinaryIO
    size: int
    mime_type: str


class RunSpool:
    """Spooled attachments of one run. Callers hold the run's attachment lock."""

    def __init__(self) -> None:
        self._files: dict[str, SpooledFile] = {}
        self._bytes = 0
        self._returned = 0
        self._closed = False

    async def read(
        self, ref: str, component: typing.Any, adapter: typing.Any, offset: int, length: int
    ) -> tuple[SpooledFile, bytes]:
        self._ensure_open()
        spooled = self._files.get(ref)
        if spooled is None:
            spooled = self._files[ref] = await self._spool(component, adapter)
        if offset > spooled.size:
            raise SpoolError('Attachment offset is past the end of the file')
        length = min(length, spooled.size - offset)
        if self._returned + length > MAX_RUN_CHUNK_BYTES:
            raise SpoolError('Input attachment read budget for this run is exhausted')
        try:
            data = await asyncio.to_thread(_read_at, spooled.file, offset, length)
        except ValueError as exc:
            raise SpoolError('The current execution context has expired') from exc
        self._ensure_open()
        self._returned += len(data)
        return spooled, data

    async def _spool(self, component: typing.Any, adapter: typing.Any) -> SpooledFile:
        gate = _instance_gates.get(asyncio.get_running_loop())
        if gate is None:
            _instance_gates.clear()
            gate = _instance_gates[asyncio.get_running_loop()] = asyncio.Semaphore(4)
        file = tempfile.TemporaryFile(prefix='langbot-input-')
        size = 0
        try:
            async with asyncio.timeout(_SPOOL_TIMEOUT_SECONDS), gate:
                source, mime_type = await self._open(component, adapter)
                async with contextlib.aclosing(source):
                    async for chunk in source:
                        self._ensure_open()
                        self._reserve(len(chunk))
                        size += len(chunk)
                        if size > MAX_SPOOLED_ATTACHMENT_BYTES:
                            raise SpoolError(
                                f'The file exceeds the {MAX_SPOOLED_ATTACHMENT_BYTES // (1024 * 1024)} MiB limit'
                            )
                        await asyncio.to_thread(file.write, chunk)
                await asyncio.to_thread(file.flush)
            self._ensure_open()
        except BaseException as exc:
            file.close()
            self._release(size)
            if isinstance(exc, (SpoolError, asyncio.CancelledError)) or not isinstance(exc, Exception):
                raise
            if isinstance(exc, TimeoutError):
                raise SpoolError('Downloading the file timed out') from exc
            detail = str(exc) if type(exc).__name__ == 'LarkResourceError' else type(exc).__name__
            raise SpoolError(f'The file could not be downloaded: {detail}') from exc
        return SpooledFile(file, size, mime_type)

    @staticmethod
    async def _open(component: typing.Any, adapter: typing.Any):
        opener = getattr(adapter, 'open_file_stream', None)
        file_id = getattr(component, 'id', None)
        inline = any(getattr(component, name, None) for name in ('base64', 'url', 'path'))
        if not inline and file_id and callable(opener):
            return opener(str(file_id)), 'application/octet-stream'
        resolved = await input_media.read_component_bytes(component, adapter=adapter)
        if resolved is None:
            raise SpoolError('No payload is available or it exceeds the size limit')
        payload, mime_type = resolved

        async def chunks():
            for start in range(0, len(payload), _IO_BYTES):
                yield payload[start : start + _IO_BYTES]

        return chunks(), mime_type

    def _ensure_open(self) -> None:
        if self._closed:
            raise SpoolError('The current execution context has expired')

    def _reserve(self, amount: int) -> None:
        global _instance_bytes
        self._bytes += amount
        _instance_bytes += amount
        if self._bytes > MAX_RUN_SPOOL_BYTES or _instance_bytes > MAX_INSTANCE_SPOOL_BYTES:
            self._release(amount)
            raise SpoolError('Attachment storage for this run is exhausted')

    def _release(self, amount: int) -> None:
        global _instance_bytes
        self._bytes -= amount
        _instance_bytes -= amount

    def close(self) -> None:
        self._closed = True
        for spooled in self._files.values():
            spooled.file.close()
            self._release(spooled.size)
        self._files.clear()


def _read_at(file: typing.BinaryIO, offset: int, length: int) -> bytes:
    file.seek(offset)
    return file.read(length)


def spool_for(query: typing.Any) -> RunSpool:
    state = run_context(query)
    if state.phase is not BoxRunPhase.ACTIVE:
        raise SpoolError('The current execution context has expired')
    if state.inputs.spool is None:
        state.inputs.spool = RunSpool()
    return state.inputs.spool


def release(query: typing.Any) -> None:
    """Drop a run's spooled files; a download in progress stops at its next chunk."""
    spool = run_context(query).inputs.spool
    if spool is not None:
        spool.close()
