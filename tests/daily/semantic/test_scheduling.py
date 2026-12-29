"""Compare scheduled executions with civil-time and elapsed-time references."""

import asyncio
import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from hypothesis import example, given, strategies as st

from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.schedule.parser import apply_misfire, parse_schedule
from langbot.pkg.schedule.spi import ScheduledExecutionResult
from tests.daily.semantic import semantic_examples
from tests.unit_tests.schedule.test_engine_integration import WORKSPACE, _repository

pytestmark = pytest.mark.daily_semantic

# The affected local hour on each side of the equator. Lord Howe shifts by 30 minutes.
TRANSITIONS = [
    ('America/New_York', dt.date(2024, 3, 10), 2),
    ('America/New_York', dt.date(2024, 11, 3), 1),
    ('Europe/Berlin', dt.date(2024, 3, 31), 2),
    ('Europe/Berlin', dt.date(2024, 10, 27), 2),
    ('Australia/Lord_Howe', dt.date(2024, 10, 6), 2),
    ('Australia/Lord_Howe', dt.date(2024, 4, 7), 1),
]


@pytest.mark.contract('semantic_schedule_dst')
@semantic_examples
@given(st.sampled_from(TRANSITIONS), st.integers(0, 59), st.booleans())
@example(TRANSITIONS[0], 30, False)
@example(TRANSITIONS[5], 45, True)
def test_fixed_local_alarms_fire_once_on_selected_days_across_clock_changes(transition, minute, weekends):
    name, sunday, hour = transition
    zone = ZoneInfo(name)
    alarm = dt.time(hour, minute)
    saturday = sunday - dt.timedelta(days=1)
    start = dt.datetime.combine(saturday, dt.time(), zone).astimezone(dt.timezone.utc)
    days = 'SAT,SUN' if weekends else '*'
    schedule = parse_schedule('cron', timezone=name, cron_expression=f'{minute} {hour} * * {days}')

    # Visit real instants in order. This selects the first appearance of a
    # repeated time and the first available minute after a missing time.
    first = {}
    for offset in range(1, 9 * 24 * 60):
        instant = start + dt.timedelta(minutes=offset)
        local = instant.astimezone(zone)
        if local.time() >= alarm and (not weekends or local.weekday() >= 5):
            first.setdefault(local.date(), instant.replace(tzinfo=None))
            if len(first) == 3:
                break
    expected = list(first.values())
    assert len(expected) == 3
    assert schedule.preview_next_runs(3, now=start) == expected
    assert schedule.next_run(expected[1] - dt.timedelta(microseconds=1)) == expected[1]
    assert schedule.next_run(expected[1]) == expected[2]


@pytest.mark.contract('semantic_schedule_misfire')
@semantic_examples
@given(
    st.integers(60, 420),
    st.sampled_from(['skip', 'fire_once']),
    st.one_of(st.sampled_from([0, 59, 60, 61]), st.integers(62, 3600)),
)
@example(60, 'skip', 60)
@example(60, 'skip', 61)
@example(90, 'fire_once', 901)
async def test_late_interval_consumes_one_occurrence_and_preserves_original_phase(period, policy, late):
    due = dt.datetime(2026, 1, 31, 23, 59)
    clock = FakeClock(due - dt.timedelta(seconds=1))
    database, repository = await _repository()
    scheduler = SchedulerEngine(repository, clock=clock)
    calls = []

    def deliver(context):
        calls.append(context.scheduled_for)
        return ScheduledExecutionResult.success()

    scheduler.registry.register('test', deliver)
    try:
        task = await repository.create_task(
            WORKSPACE,
            name='Delivery window',
            action_type='test',
            schedule_type='interval',
            interval_seconds=period,
            next_run_at=due,
            remaining_runs=2,
            misfire_policy=policy,
        )
        clock.advance(1 + late)
        spec = parse_schedule('interval', interval_seconds=period, misfire_policy=policy)
        policy_decision, _ = apply_misfire(spec, due, clock.utc_now())
        assert policy_decision == ('fire' if late <= 60 else policy)
        await asyncio.gather(*await scheduler.tick_once())
        # Enumerate the original timetable. A delayed worker must not restart
        # the cadence from the recovery time or consume all missed periods.
        next_slot = due
        while next_slot <= clock.utc_now():
            next_slot += dt.timedelta(seconds=period)
        missed = policy == 'skip' and late > 60
        assert calls == ([] if missed else [due])
        stored = await repository.get_task(WORKSPACE, task.uuid)
        assert (stored.remaining_runs, stored.next_run_at) == (1, next_slot)

        clock.advance((next_slot - clock.utc_now()).total_seconds() - 1)
        assert not await scheduler.tick_once()
        await scheduler.load_horizon()
        clock.advance(1)
        await asyncio.gather(*await scheduler.tick_once())
        assert calls == ([next_slot] if missed else [due, next_slot])
        runs = await repository.list_runs(WORKSPACE, task.uuid)
        assert sorted((run.scheduled_for, run.status) for run in runs) == [
            (due, 'misfired' if missed else 'completed'),
            (next_slot, 'completed'),
        ]
        stored = await repository.get_task(WORKSPACE, task.uuid)
        assert (stored.remaining_runs, stored.next_run_at, stored.enabled) == (0, None, False)
    finally:
        await scheduler.shutdown()
        await database.dispose()
