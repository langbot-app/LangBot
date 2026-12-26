"""Run-scoped immutable input snapshots. Authorization stays with each caller."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import tempfile
import typing
import weakref

from ...entity.errors.platform import SafeAttachmentError
from . import input_media

MAX_SPOOLED_ATTACHMENT_BYTES = 100 * 1024 * 1024
MAX_RUN_SPOOL_BYTES = 300 * 1024 * 1024
MAX_INSTANCE_SPOOL_BYTES = 2 * 1024 * 1024 * 1024
MAX_CHUNK_BYTES = 4 * 1024 * 1024
MAX_RUN_CHUNK_BYTES = 2 * MAX_RUN_SPOOL_BYTES
# Whole reads already hold bytes. Keep at most one ordinary file's worth per run.
MAX_RUN_MEMORY_BYTES = input_media.MAX_ATTACHMENT_BYTES
MAX_INSTANCE_MEMORY_BYTES = 64 * 1024 * 1024
_SPOOL_TIMEOUT_SECONDS = 150
_instance_bytes = 0
_memory_bytes = 0
# Active downloads own the gate. A contended semaphore itself retains its loop.
_instance_gates = weakref.WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]()


def resource_stats(*, include_instance: bool) -> dict[str, int]:
    """Sample existing reservations without visiting runs or opening files."""
    limits = {
        'max_spooled_attachment_bytes': MAX_SPOOLED_ATTACHMENT_BYTES,
        'max_whole_attachment_bytes': input_media.MAX_ATTACHMENT_BYTES,
        'max_run_read_bytes': input_media.MAX_RUN_READ_BYTES,
        'max_run_spool_bytes': MAX_RUN_SPOOL_BYTES,
        'max_run_memory_bytes': MAX_RUN_MEMORY_BYTES,
        'max_run_chunk_bytes': MAX_RUN_CHUNK_BYTES,
    }
    if include_instance:
        limits.update(
            memory_reserved_bytes=_memory_bytes,
            spool_reserved_bytes=_instance_bytes,
            max_instance_memory_bytes=MAX_INSTANCE_MEMORY_BYTES,
            max_instance_spool_bytes=MAX_INSTANCE_SPOOL_BYTES,
        )
    return limits


class SpoolError(Exception):
    """A spool failure that is safe to show to the Runner."""


async def _file_io(fn, *args):
    """Keep the file alive and the cursor serialized through repeated cancellations."""
    # Submit directly, preserving to_thread's context propagation without an extra task per block.
    worker = asyncio.get_running_loop().run_in_executor(None, contextvars.copy_context().run, fn, *args)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        drained = asyncio.gather(worker, return_exceptions=True)
        while not drained.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(drained)
        raise


@dataclasses.dataclass
class Snapshot:
    size: int
    mime_type: str
    file: typing.BinaryIO | None = None
    data: bytes | None = dataclasses.field(default=None, repr=False)

    async def read(self, offset: int, length: int) -> bytes:
        if self.data is not None:
            return self.data[offset : offset + length]

        # The run lock covers the entire seek/read, including cancelled callers.
        file = self.file
        assert file is not None

        def read_at():
            file.seek(offset)
            return file.read(length)

        return await _file_io(read_at)


class PendingUpload:
    """One short-lived reservation before a Run exists. Transfer without recharging."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.data: bytes | None = None
        self.timer: asyncio.TimerHandle | None = None
        self.transferred = False

    def remember(self, upload, value, lifetime):
        global _memory_bytes
        if (
            not self.transferred
            and self.data is None
            and len(value) <= MAX_RUN_MEMORY_BYTES
            and _memory_bytes + len(value) <= MAX_INSTANCE_MEMORY_BYTES
        ):
            self.data = value
            _memory_bytes += len(value)
            # Discarded events need no Run. The timer retains neither
            # the owning upload nor the originating request context.
            close = weakref.finalize(upload, self.clear)
            self.timer = asyncio.get_running_loop().call_later(lifetime, close, context=contextvars.Context())

    def clear(self):
        global _memory_bytes
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.data is not None:
            _memory_bytes -= len(self.data)
            self.data = None

    def transfer(self, target: RunSpool, asset: str):
        self.transferred = True
        if self.data is not None and target.adopt_upload(asset, self.data):
            self.data = None
        self.clear()


class RunSpool:
    """One completed snapshot per ordinary ref, independent of the first reader."""

    def __init__(self):
        self._files = contextlib.ExitStack()
        self._bytes = 0
        self._memory = 0
        self._returned = 0
        self._uploads: dict[str, bytes] = {}
        self._closed = False

    def _reserve_memory(self, size: int) -> bool:
        global _memory_bytes
        if self._memory + size > MAX_RUN_MEMORY_BYTES or _memory_bytes + size > MAX_INSTANCE_MEMORY_BYTES:
            return False
        self._memory += size
        _memory_bytes += size
        return True

    async def read_uploads(self, assets, read_authorized):
        """All bound consumers share one reservation under RunInputs.access."""
        if self._closed:
            raise SpoolError('The current execution context has expired')
        cached = {key: self._uploads[key] for key in assets if key in self._uploads}
        results = await read_authorized(assets, cached=cached)
        if self._closed:
            raise SpoolError('The current execution context has expired')
        # Cache in selection order, independent of DB ordering or storage backend.
        for key in assets:
            payload = results[key]['content']
            if key not in self._uploads and self._reserve_memory(len(payload)):
                self._uploads[key] = payload
        return results

    def adopt_upload(self, asset: str, data: bytes) -> bool:
        if self._closed or asset in self._uploads or self._memory + len(data) > MAX_RUN_MEMORY_BYTES:
            return False
        self._uploads[asset] = data
        self._memory += len(data)
        return True

    async def acquire(self, component, adapter, limit: int | None) -> Snapshot:
        """A None limit selects a chunked request with the larger streaming ceiling."""
        if limit is None:
            item = await self._spool(component, adapter)
        else:
            payload, mime = await self._whole(component, adapter, limit)
            size = len(payload)
            if self._reserve_memory(size):
                item = Snapshot(size, mime, data=payload)
            else:
                item = await self._spool(component, adapter, resolved=(payload, mime))
        return item

    async def read(self, item: Snapshot, offset: int, length: int) -> bytes:
        if offset > item.size:
            raise SpoolError('Attachment offset is past the end of the file')
        length = min(length, item.size - offset, MAX_CHUNK_BYTES)
        if self._returned + length > MAX_RUN_CHUNK_BYTES:
            raise SpoolError('Input attachment read budget for this run is exhausted')
        data = await item.read(offset, length)
        self._returned += len(data)
        return data

    @staticmethod
    async def _whole(component, adapter, limit):
        resolved = await input_media.read_component_bytes(component, adapter=adapter, max_bytes=limit)
        if resolved is None:
            raise SpoolError('no payload is available or it exceeds the size limit')
        return resolved

    async def _spool(self, component, adapter, *, resolved=None):
        loop = asyncio.get_running_loop()
        gate = _instance_gates.get(loop)
        if gate is None:
            gate = _instance_gates[loop] = asyncio.Semaphore(4)
        file = tempfile.TemporaryFile(prefix='langbot-input-')
        size = 0
        try:
            async with asyncio.timeout(_SPOOL_TIMEOUT_SECONDS), gate:
                stream = input_media.file_stream(component, adapter) if resolved is None else None
                if stream is not None:
                    mime_type = 'application/octet-stream'
                    async with contextlib.aclosing(stream):
                        async for chunk in stream:
                            self._reserve(size, len(chunk))
                            size += len(chunk)
                            await _file_io(file.write, chunk)
                else:
                    payload, mime_type = resolved or await self._whole(
                        component, adapter, input_media.MAX_ATTACHMENT_BYTES
                    )
                    self._reserve(0, len(payload))
                    size = len(payload)
                    await _file_io(file.write, payload)
                await _file_io(file.flush)
        except BaseException as exc:
            # A second flush failure on close must not mask the write failure or leak the quota.
            with contextlib.suppress(OSError):
                file.close()
            self._release(size)
            if isinstance(exc, SpoolError) or not isinstance(exc, Exception):
                raise
            if isinstance(exc, TimeoutError):
                raise SpoolError('Downloading the file timed out') from exc
            detail = str(exc) if isinstance(exc, SafeAttachmentError) else type(exc).__name__
            raise SpoolError(f'The file could not be downloaded: {detail}') from exc
        return Snapshot(size, mime_type, file=self._files.enter_context(file))

    def _reserve(self, size, amount):
        global _instance_bytes
        if size + amount > MAX_SPOOLED_ATTACHMENT_BYTES:
            raise SpoolError(f'The file exceeds the {MAX_SPOOLED_ATTACHMENT_BYTES // (1024 * 1024)} MiB limit')
        if self._bytes + amount > MAX_RUN_SPOOL_BYTES or _instance_bytes + amount > MAX_INSTANCE_SPOOL_BYTES:
            raise SpoolError('Attachment storage for this run is exhausted')
        self._bytes += amount
        _instance_bytes += amount

    def _release(self, amount):
        global _instance_bytes
        self._bytes -= amount
        _instance_bytes -= amount

    def close(self):
        global _memory_bytes
        self._closed = True
        self._files.close()
        self._uploads.clear()
        self._release(self._bytes)
        _memory_bytes -= self._memory
        self._memory = 0
