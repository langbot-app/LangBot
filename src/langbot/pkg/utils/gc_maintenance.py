from __future__ import annotations

import asyncio
import contextlib
import gc
import math
import threading
import time
import typing
from collections import deque

from . import perf


# Freezing is off by default: Core periodically replaces large startup
# structures (model catalog snapshots, bot/pipeline reloads). Frozen objects that
# later become cyclic garbage are never reclaimed, which on Cloud grew RSS by
# ~290 MiB/h and left an unfrozen heap that made each full collection take >1 s.
DEFAULT_FREEZE_AFTER_SECONDS = 0.0
DEFAULT_COLLECT_INTERVAL_SECONDS = 1800.0
# 0 keeps the interpreter's own threshold.
DEFAULT_GEN0_THRESHOLD = 0
SLOW_COLLECTION_LOG_SECONDS = 0.5


class _CollectionMonitor:
    """Track process GC even when periodic maintenance is off."""

    def __init__(self) -> None:
        self.generations = [dict(collections=0, collected=0, uncollectable=0, total_ns=0, max_ns=0) for _ in range(3)]
        self.maintenance_thread: int | None = None
        self._started = 0
        self._since = 0
        self._timer: asyncio.TimerHandle | None = None
        self._pauses: deque[tuple[int, int, str]] = deque(maxlen=64)
        self._lost = False

    def start(self) -> None:
        if self._observe in gc.callbacks:
            return
        loop = asyncio.get_running_loop() if perf.enabled() and perf.record_process is not None else None
        gc.callbacks.append(self._observe)
        if loop is not None:
            self._since = time.time_ns()
            self._timer = loop.call_later(1, self._flush)

    def stop(self) -> None:
        if self._observe in gc.callbacks:
            gc.callbacks.remove(self._observe)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
            self._flush()
            self._since = 0

    def _observe(self, phase: str, info: dict[str, int]) -> None:
        # GC can interrupt any thread, even the recorder while holding its lock.
        # Never log, submit spans or schedule work from inside this callback.
        now = time.perf_counter_ns()
        if phase == 'start':
            self._started = now
            return
        generation = info['generation']
        if not self._started or generation not in (0, 1, 2):
            return
        elapsed = now - self._started
        stats = self.generations[generation]
        stats['collections'] += 1
        stats['collected'] += info['collected']
        stats['uncollectable'] += info['uncollectable']
        stats['total_ns'] += elapsed
        stats['max_ns'] = max(stats['max_ns'], elapsed)
        if generation == 2 and self._since:
            operation = 'maintenance' if self.maintenance_thread == threading.get_ident() else 'gen2'
            if len(self._pauses) == self._pauses.maxlen:
                self._lost = True
            self._pauses.append((time.time_ns(), elapsed, operation))
        self._started = 0

    def _flush(self) -> None:
        # Adjacent windows share one wall-clock endpoint. Measuring each offset
        # afresh when emitting spans can manufacture gaps under load.
        end = time.time_ns()
        record = perf.record_process
        if record is None:
            return
        # An emission can itself trigger a collection. Leave it for the next interval.
        while self._pauses and self._pauses[0][0] <= end:
            stop, duration, operation = self._pauses.popleft()
            if not record('gc.pause', stop - duration, duration_ns=duration, operation=operation):
                self._lost = True
        outcome = 'incomplete' if self._lost else 'ok'
        self._lost = False
        record('gc.coverage', self._since, duration_ns=end - self._since, outcome=outcome)
        self._since = end
        if self._timer is not None:
            self._timer = asyncio.get_running_loop().call_later(1, self._flush)

    def snapshot(self) -> dict[str, dict[str, int | float]]:
        return {
            f'gen{gen}': {
                'collections_total': stats['collections'],
                'collected_total': stats['collected'],
                'uncollectable_total': stats['uncollectable'],
                'duration_ms_total': stats['total_ns'] / 1e6,
                'max_duration_ms': stats['max_ns'] / 1e6,
            }
            for gen, stats in enumerate(self.generations)
        }


class GarbageCollectionMaintainer:
    """Keep cyclic garbage bounded in a long-running process with a large heap.

    CPython only runs a full (generation 2) collection after the objects
    promoted since the previous full collection reach 25% of all long-lived
    objects. A shared Core keeps tens of millions of long-lived objects (model
    catalogs, bots, pipelines), so full collections become rare while
    reconnecting platform adapters keep producing cyclic garbage: every closed
    TLS connection leaves an ``SSLProtocol``/transport/``SSLContext`` cycle of
    several hundred KiB that reference counting cannot free.

    The maintainer runs a full collection on a fixed interval so that garbage
    stays bounded. Optionally it can first freeze the heap once startup has
    settled (``freeze_after_seconds``), which moves those objects to the
    permanent generation so collections no longer traverse them. Freezing is
    off by default: objects frozen at startup that later become cyclic garbage
    (for example a replaced model catalog snapshot) are never reclaimed, and
    Core replaces such structures continuously, so the frozen heap leaks.

    A busy Core has the opposite problem too. With CPython's default generation
    0 threshold (700 allocations) the objects of requests still in flight are
    promoted to the oldest generation within a second, reach that 25% again and
    again, and trigger a full collection that stops the event loop for seconds.
    ``gen0_threshold`` raises the threshold so they are freed while still young.
    """

    def __init__(
        self,
        *,
        freeze_after_seconds: float = DEFAULT_FREEZE_AFTER_SECONDS,
        collect_interval_seconds: float = DEFAULT_COLLECT_INTERVAL_SECONDS,
        gen0_threshold: int = DEFAULT_GEN0_THRESHOLD,
        logger: typing.Any = None,
        collect: typing.Callable[[int], int] = gc.collect,
        freeze: typing.Callable[[], None] = gc.freeze,
        freeze_count: typing.Callable[[], int] = gc.get_freeze_count,
    ) -> None:
        self.freeze_after_seconds = self._non_negative(freeze_after_seconds, 'freeze_after_seconds')
        self.collect_interval_seconds = self._non_negative(collect_interval_seconds, 'collect_interval_seconds')
        self.gen0_threshold = int(self._non_negative(gen0_threshold, 'gen0_threshold'))
        self._original_threshold: tuple[int, int, int] | None = None
        self._logger = logger
        self._collect = collect
        self._freeze = freeze
        self._freeze_count = freeze_count
        self._task: asyncio.Task[None] | None = None
        self._frozen = False
        self._collections_total = 0
        self._collected_total = 0
        self._last_collected = 0
        self._last_duration_ms = 0.0
        self._max_duration_ms = 0.0
        self._monitor = _CollectionMonitor()

    @staticmethod
    def _non_negative(value: typing.Any, name: str) -> float:
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError(f'{name} must be a finite number >= 0')
        return number

    @property
    def enabled(self) -> bool:
        return self.freeze_after_seconds > 0 or self.collect_interval_seconds > 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start maintenance on the current event loop; repeated calls are safe."""

        self._monitor.start()
        if self.gen0_threshold and self._original_threshold is None:
            self._original_threshold = gc.get_threshold()
            gc.set_threshold(self.gen0_threshold, *self._original_threshold[1:])
        if self.running or not self.enabled:
            return
        self._task = asyncio.create_task(self._run(), name='gc-maintenance')

    async def stop(self) -> None:
        self._monitor.stop()
        if self._original_threshold is not None:
            gc.set_threshold(*self._original_threshold)
            self._original_threshold = None
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def freeze_once(self) -> int:
        """Collect, then move every surviving tracked object to the permanent generation."""

        self.collect_once()
        self._freeze()
        self._frozen = True
        return self._freeze_count()

    def collect_once(self) -> int:
        started = time.perf_counter()
        self._monitor.maintenance_thread = threading.get_ident()
        try:
            collected = int(self._collect(2))
        finally:
            self._monitor.maintenance_thread = None
        duration_ms = (time.perf_counter() - started) * 1000
        self._collections_total += 1
        self._collected_total += collected
        self._last_collected = collected
        self._last_duration_ms = duration_ms
        self._max_duration_ms = max(self._max_duration_ms, duration_ms)
        if duration_ms >= SLOW_COLLECTION_LOG_SECONDS * 1000:
            self._log('warning', f'Full garbage collection took {duration_ms:.0f} ms (collected {collected} objects)')
        return collected

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        if self.freeze_after_seconds > 0:
            await asyncio.sleep(self.freeze_after_seconds)
            frozen = self.freeze_once()
            self._log(
                'info',
                f'Froze {frozen} startup objects out of cyclic garbage collection '
                f'({loop.time() - started_at:.0f}s after start)',
            )
        if self.collect_interval_seconds <= 0:
            return
        while True:
            await asyncio.sleep(self.collect_interval_seconds)
            try:
                self.collect_once()
            except Exception as exc:  # pragma: no cover - gc.collect does not raise in practice
                self._log('warning', f'Periodic garbage collection failed: {exc}')

    def _log(self, level: str, message: str) -> None:
        if self._logger is None:
            return
        with contextlib.suppress(Exception):
            getattr(self._logger, level)(message)

    def snapshot(self) -> dict[str, typing.Any]:
        return {
            'running': self.running,
            'frozen': self._frozen,
            'frozen_objects': self._freeze_count() if self._frozen else 0,
            'collections_total': self._collections_total,
            'collected_total': self._collected_total,
            'last_collected': self._last_collected,
            'last_duration_ms': self._last_duration_ms,
            'max_duration_ms': self._max_duration_ms,
            'freeze_after_seconds': self.freeze_after_seconds,
            'collect_interval_seconds': self.collect_interval_seconds,
            'thresholds': list(gc.get_threshold()),
            'process': self._monitor.snapshot(),
        }
