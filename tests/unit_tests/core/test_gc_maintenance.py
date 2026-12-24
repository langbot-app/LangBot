"""Unit tests for periodic cyclic garbage collection."""

from __future__ import annotations

import asyncio
import gc
from unittest.mock import Mock

import pytest

from langbot.pkg.utils.gc_maintenance import GarbageCollectionMaintainer
from langbot.pkg.utils import gc_maintenance, perf


class _ConnectionLike:
    """Mimics an SSL transport/protocol pair: only reclaimable by the cycle collector."""

    def __init__(self) -> None:
        self.peer = _Peer(self)
        self.buffer = bytearray(4096)


class _Peer:
    def __init__(self, owner: _ConnectionLike) -> None:
        self.owner = owner


def _live_connections() -> int:
    return sum(1 for obj in gc.get_objects() if type(obj) is _ConnectionLike)


def _open_and_close_long_lived_connection() -> None:
    conn = _ConnectionLike()
    # A connection that stays open across younger collections is promoted to
    # the oldest generation before it is closed.
    gc.collect(1)
    del conn


def test_long_lived_cycles_grow_until_full_collection_and_maintainer_bounds_them():
    was_enabled = gc.isenabled()
    gc.collect()
    gc.disable()  # make the "rare automatic full collection" deterministic
    try:
        counts = []
        for _ in range(5):
            for _ in range(40):
                _open_and_close_long_lived_connection()
            counts.append(_live_connections())
        # Without a full collection the garbage grows linearly with reconnects.
        assert counts == [40, 80, 120, 160, 200]

        maintainer = GarbageCollectionMaintainer(freeze_after_seconds=0, collect_interval_seconds=60)
        bounded = []
        for _ in range(5):
            for _ in range(40):
                _open_and_close_long_lived_connection()
            maintainer.collect_once()
            bounded.append(_live_connections())
        assert bounded == [0, 0, 0, 0, 0]
        assert maintainer.snapshot()['collections_total'] == 5
        assert maintainer.snapshot()['collected_total'] > 0
    finally:
        gc.collect()
        if was_enabled:
            gc.enable()


def test_freeze_once_collects_before_freezing_and_reports_frozen_objects():
    calls = []
    maintainer = GarbageCollectionMaintainer(
        freeze_after_seconds=1,
        collect_interval_seconds=1,
        collect=lambda generation: calls.append(('collect', generation)) or 3,
        freeze=lambda: calls.append(('freeze', None)),
        freeze_count=lambda: 1234,
    )

    assert maintainer.freeze_once() == 1234
    assert calls == [('collect', 2), ('freeze', None)]
    snapshot = maintainer.snapshot()
    assert snapshot['frozen'] is True
    assert snapshot['frozen_objects'] == 1234
    assert snapshot['last_collected'] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('freeze_enabled', [False, True])
async def test_run_collects_periodically_and_stops(freeze_enabled):
    calls = []
    second_collection = asyncio.Event()

    def collect(generation):
        calls.append(generation)
        if calls.count(2) == 2:
            second_collection.set()
        return 0

    logger = Mock()
    maintainer = GarbageCollectionMaintainer(
        freeze_after_seconds=0.01 if freeze_enabled else 0,
        collect_interval_seconds=0.01,
        logger=logger,
        collect=collect,
        freeze=lambda: calls.append('freeze'),
        freeze_count=lambda: 7,
    )

    maintainer.start()
    maintainer.start()  # idempotent
    try:
        await asyncio.wait_for(second_collection.wait(), timeout=5)
        assert maintainer.running
    finally:
        await maintainer.stop()

    assert not maintainer.running
    expected = [2, 'freeze', 2] if freeze_enabled else [2, 2]
    assert calls[: len(expected)] == expected
    assert all(generation == 2 for generation in calls[len(expected) :])
    assert maintainer.snapshot()['frozen'] is freeze_enabled
    if freeze_enabled:
        logger.info.assert_called_once()


def test_defaults_do_not_freeze_the_heap():
    # Frozen objects that later become cyclic garbage (replaced model catalog
    # snapshots, reloaded bots) are never reclaimed, so freezing must be opt-in.
    maintainer = GarbageCollectionMaintainer()
    assert maintainer.freeze_after_seconds == 0
    assert maintainer.collect_interval_seconds > 0
    assert maintainer.enabled


@pytest.mark.asyncio
async def test_disabled_maintainer_does_not_start_a_task():
    maintainer = GarbageCollectionMaintainer(freeze_after_seconds=0, collect_interval_seconds=0)
    maintainer.start()
    assert not maintainer.enabled
    assert not maintainer.running
    await maintainer.stop()


@pytest.mark.asyncio
async def test_process_gc_is_observed_separately_without_maintenance_or_tracing(monkeypatch):
    monkeypatch.setattr(perf, 'enabled', lambda: False)
    maintainer = GarbageCollectionMaintainer(collect_interval_seconds=0)
    callback = maintainer._monitor._observe
    maintainer.start()
    maintainer.start()
    try:
        assert gc.callbacks.count(callback) == 1
        assert maintainer._monitor._timer is None
        before = maintainer.snapshot()
        gc.collect(2)
        after = maintainer.snapshot()
        assert after['collections_total'] == 0
        full = after['process']['gen2']
        assert full['collections_total'] > before['process']['gen2']['collections_total']
        assert full['duration_ms_total'] >= full['max_duration_ms'] > 0
        assert set(after['process']) == {'gen0', 'gen1', 'gen2'}
    finally:
        await maintainer.stop()
    await maintainer.stop()
    assert callback not in gc.callbacks
    maintainer.start()
    try:
        assert gc.callbacks.count(callback) == 1
    finally:
        await maintainer.stop()


@pytest.mark.asyncio
async def test_gc_process_spans_are_flushed_outside_collection_and_distinguish_maintenance(monkeypatch):
    rows = []
    monkeypatch.setattr(perf, 'enabled', lambda: True)

    def capture(name, start, **kw):
        rows.append((name, start, kw))
        return True

    monkeypatch.setattr(perf, 'record_process', capture)
    maintainer = GarbageCollectionMaintainer(collect_interval_seconds=0)
    maintainer.start()
    timer = maintainer._monitor._timer
    try:
        gc.collect(2)
        maintainer.collect_once()
        assert not rows
    finally:
        await maintainer.stop()
    assert timer.cancelled()
    assert maintainer.snapshot()['collections_total'] == 1
    assert [name for name, _, _ in rows] == ['gc.pause', 'gc.pause', 'gc.coverage']
    assert [kw['operation'] for _, _, kw in rows[:-1]] == ['gen2', 'maintenance']
    _, begin, coverage = rows[-1]
    assert coverage['outcome'] == 'ok'
    for _, start, kw in rows[:-1]:
        assert begin <= start < start + kw['duration_ns'] <= begin + coverage['duration_ns']


@pytest.mark.parametrize('overflow', [True, False])
def test_dropped_pauses_do_not_claim_full_coverage(monkeypatch, overflow):
    rows = []

    def capture(name, start, **kw):
        rows.append((name, kw))
        return overflow or name != 'gc.pause'

    monkeypatch.setattr(perf, 'record_process', capture)
    monitor = gc_maintenance._CollectionMonitor()
    monitor._since = 1
    for generation in [0, 1] + [2] * (monitor._pauses.maxlen + int(overflow)):
        info = dict(generation=generation, collected=3, uncollectable=0)
        monitor._observe('start', info)
        monitor._observe('stop', info)
    assert monitor.snapshot()['gen1']['collected_total'] == 3
    monitor._flush()
    assert len(rows) == monitor._pauses.maxlen + 1
    assert rows[-1][0] == 'gc.coverage' and rows[-1][1]['outcome'] == 'incomplete'
    monitor._flush()
    assert rows[-1][1]['outcome'] == 'ok'


def test_gc_coverage_intervals_share_the_exact_same_endpoint(monkeypatch):
    intervals = []
    monkeypatch.setattr(perf, 'record_process', lambda name, start, **kw: intervals.append((start, kw['duration_ns'])))
    monitor = gc_maintenance._CollectionMonitor()
    monitor._since = 1
    monitor._flush()
    monitor._flush()
    assert sum(intervals[0]) == intervals[1][0]


def test_slow_collection_is_logged_as_warning(monkeypatch):
    logger = Mock()
    times = iter([10.0, 10.75])
    monkeypatch.setattr('langbot.pkg.utils.gc_maintenance.time.perf_counter', lambda: next(times))
    maintainer = GarbageCollectionMaintainer(collect=lambda generation: 0, logger=logger)

    maintainer.collect_once()

    logger.warning.assert_called_once()
    assert maintainer.snapshot()['max_duration_ms'] == pytest.approx(750.0)


@pytest.mark.parametrize('value', [-1, float('nan'), float('inf'), 'abc'])
def test_invalid_intervals_are_rejected(value):
    with pytest.raises(ValueError):
        GarbageCollectionMaintainer(freeze_after_seconds=value)
    with pytest.raises(ValueError):
        GarbageCollectionMaintainer(collect_interval_seconds=value)


@pytest.mark.asyncio
async def test_gen0_threshold_applies_while_running_and_is_restored():
    original = gc.get_threshold()
    maintainer = GarbageCollectionMaintainer(gen0_threshold='10000', collect_interval_seconds=0)
    try:
        maintainer.start()
        maintainer.start()
        assert gc.get_threshold() == (10000, *original[1:])
        assert maintainer.snapshot()['thresholds'][0] == 10000
    finally:
        await maintainer.stop()
    assert gc.get_threshold() == original


@pytest.mark.asyncio
async def test_default_keeps_the_interpreter_threshold():
    original = gc.get_threshold()
    maintainer = GarbageCollectionMaintainer(collect_interval_seconds=0)
    maintainer.start()
    try:
        assert gc.get_threshold() == original
    finally:
        await maintainer.stop()


def test_negative_gen0_threshold_is_rejected():
    with pytest.raises(ValueError, match='gen0_threshold'):
        GarbageCollectionMaintainer(gen0_threshold=-1)
