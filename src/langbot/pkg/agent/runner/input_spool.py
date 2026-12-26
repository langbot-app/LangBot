"""Run-scoped immutable input snapshots. Authorization stays with each caller."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import tempfile
import typing
import weakref
from collections import Counter

from ...box.binding import BoxRunPhase, run_context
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
_instance_gates: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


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

    async def read(self, upload, service, lifetime):
        global _memory_bytes
        async with self.lock:
            result = await service.read_dashboard_upload(upload, cached_content=self.data)
            value = result['content']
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
            return result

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
        self._files: dict[str, Snapshot] = {}
        self._bytes = 0
        self._memory = 0
        self._returned = 0
        self._uploads: dict[str, bytes] = {}
        self._closed = False
        self._upload_lock = asyncio.Lock()

    def _reserve_memory(self, size: int) -> bool:
        global _memory_bytes
        if self._memory + size > MAX_RUN_MEMORY_BYTES or _memory_bytes + size > MAX_INSTANCE_MEMORY_BYTES:
            return False
        self._memory += size
        _memory_bytes += size
        return True

    async def read_upload(self, asset: str, read_authorized) -> dict:
        async with self._upload_lock:
            if self._closed:
                raise SpoolError('The current execution context has expired')
            cached = self._uploads.get(asset)
            result = await read_authorized(cached_content=cached)
            if self._closed:
                raise SpoolError('The current execution context has expired')
            if cached is None and self._reserve_memory(len(result['content'])):
                self._uploads[asset] = result['content']
            return result

    def adopt_upload(self, asset: str, data: bytes) -> bool:
        if self._closed or asset in self._uploads or self._memory + len(data) > MAX_RUN_MEMORY_BYTES:
            return False
        self._uploads[asset] = data
        self._memory += len(data)
        return True

    async def acquire(self, ref, component, adapter, limit: int | None) -> Snapshot:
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
        self._files[ref] = item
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
        gate = _instance_gates.get(asyncio.get_running_loop())
        if gate is None:
            _instance_gates.clear()
            gate = _instance_gates[asyncio.get_running_loop()] = asyncio.Semaphore(4)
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
            detail = str(exc) if type(exc).__name__ == 'LarkResourceError' else type(exc).__name__
            raise SpoolError(f'The file could not be downloaded: {detail}') from exc
        return Snapshot(size, mime_type, file=file)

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
        for item in self._files.values():
            if item.file is not None:
                item.file.close()
        self._files.clear()
        self._uploads.clear()
        self._release(self._bytes)
        _memory_bytes -= self._memory
        self._memory = 0


class RunInputs:
    """One invocation owns its reads, quotas and any in-flight source work."""

    def __init__(self):
        self.components: dict | None = None
        self.lock = asyncio.Lock()
        self.spool: RunSpool | None = None
        self.read_bytes = 0
        self.content_read_bytes = 0
        self.materialized_refs: set[str] = set()
        self.artifact_refs: dict[str, str] = {}
        self._readers: Counter[str] = Counter()
        self._pending: dict[str, asyncio.Task] = {}
        self.closing = False
        self.drained = asyncio.Event()

    def check(self, query, run_id):
        state = run_context(query)
        if (
            self.closing
            or state.inputs is not self
            or state.phase is not BoxRunPhase.ACTIVE
            or state.run_id not in (None, run_id)
        ):
            raise SpoolError('The current execution context has expired')
        if state.run_id is None:
            # A directly registered session can precede Box acquisition.
            state.run_id = run_id

    @contextlib.asynccontextmanager
    async def access(self, query, run_id, ref):
        self.check(query, run_id)
        self._readers[ref] += 1
        try:
            # Serialize charging and materialization as before. A queued reader can
            # inherit the original acquisition if the first caller is cancelled.
            async with self.lock:
                self.check(query, run_id)
                yield
                self.check(query, run_id)
        finally:
            self._readers[ref] -= 1
            if not self._readers[ref]:
                del self._readers[ref]
                task = self._pending.get(ref)
                if task is not None:
                    self._cancel(task)
                    # The completion callback owns cleanup even on repeated cancellation.
                    await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            self._finish_close()

    @staticmethod
    def _cancel(task):
        if not task.cancelling():
            task.cancel()

    def _finished(self, ref, task):
        if not task.cancelled():
            task.exception()
        self._pending.pop(ref, None)
        self._finish_close()

    def _finish_close(self):
        if self.closing and not self._readers and not self._pending and not self.drained.is_set():
            if self.spool is not None:
                self.spool.close()
            self.components = None
            self.artifact_refs.clear()
            self.materialized_refs.clear()
            self.drained.set()

    async def snapshot(self, ref: str, component, adapter, limit: int | None) -> Snapshot:
        # Only a cancelled predecessor can leave an acquisition in progress:
        # consumers normally hold the lock until the snapshot has been published.
        previous = self._pending.get(ref)
        if previous is not None:
            await asyncio.shield(asyncio.gather(previous, return_exceptions=True))
            if self.closing:
                raise SpoolError('The current execution context has expired')
        if self.spool is None:
            self.spool = RunSpool()
        item = self.spool._files.get(ref)
        if item is None:
            # A failed or interrupted narrow read must not limit a later stream.
            task = asyncio.create_task(self.spool.acquire(ref, component, adapter, limit))
            self._pending[ref] = task
            task.add_done_callback(lambda done: self._finished(ref, done))
            try:
                item = await asyncio.shield(task)
            except asyncio.CancelledError:
                if self.closing and not asyncio.current_task().cancelling():
                    raise SpoolError('The current execution context has expired') from None
                raise
        if self.closing:
            raise SpoolError('The current execution context has expired')
        if limit is not None and item.size > limit:
            raise SpoolError('no payload is available or it exceeds the size limit')
        return item

    async def read_whole(self, query, run_id, ref, component, *, bound, ap, context, limit):
        """Resolve a granted input under access(). Never cache a bound asset's authorization."""
        if bound:
            from .dashboard_inputs import read_bound_input

            result = await read_bound_input(query, ap.artifact_service, context, bound, limit)
            self.check(query, run_id)
            return result['content'], result['metadata']
        item = await self.snapshot(ref, component, getattr(query, 'adapter', None), limit)
        payload = await item.read(0, item.size)
        self.check(query, run_id)
        return payload, {
            'ref': ref,
            'name': getattr(component, 'name', None) or None,
            'mime_type': item.mime_type,
            'size': item.size,
        }

    def close(self):
        if self.closing:
            return
        self.closing = True
        for task in self._pending.values():
            self._cancel(task)
        self._finish_close()


def spool_for(query) -> RunSpool:
    state = run_context(query)
    if state.phase is not BoxRunPhase.ACTIVE or state.inputs.closing:
        raise SpoolError('The current execution context has expired')
    if state.inputs.spool is None:
        state.inputs.spool = RunSpool()
    return state.inputs.spool


def release(query) -> None:
    run_context(query).inputs.close()
