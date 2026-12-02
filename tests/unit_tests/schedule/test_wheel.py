import datetime as dt

from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.wheel import WheelEntry, WindowedTimingWheel


def test_wheel_replaces_and_removes_in_constant_lookup():
    clock = FakeClock(dt.datetime(2026, 1, 1))
    wheel = WindowedTimingWheel(clock)
    first = WheelEntry('task', 'ws', dt.datetime(2026, 1, 1, 0, 1), 1)
    second = WheelEntry('task', 'ws', dt.datetime(2026, 1, 1, 0, 2), 2)
    wheel.add(first)
    wheel.add(second)
    assert len(wheel) == 1
    assert wheel.get('task') == second
    assert wheel.remove('task') == second
    assert len(wheel) == 0


def test_wheel_never_fires_early_and_rebuilds_after_clock_jumps():
    clock = FakeClock(dt.datetime(2026, 1, 1))
    wheel = WindowedTimingWheel(clock)
    entry = WheelEntry('task', 'ws', dt.datetime(2026, 1, 1, 0, 0, 2), 1)
    wheel.add(entry)
    clock.advance(1)
    assert wheel.advance() == []
    clock.advance(1)
    assert wheel.advance() == [entry]

    wheel.add(entry)
    clock.jump_wall(-10)
    assert wheel.advance() == []
    assert wheel.rebuild_requested


def test_wheel_rebuilds_after_monotonic_suspend_jump():
    clock = FakeClock(dt.datetime(2026, 1, 1))
    wheel = WindowedTimingWheel(clock)
    wheel.add(WheelEntry('task', 'ws', dt.datetime(2026, 1, 1, 0, 1), 1))
    clock.advance(0, monotonic_seconds=31)
    assert wheel.advance() == []
    assert wheel.rebuild_requested
