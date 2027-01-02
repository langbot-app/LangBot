import datetime as dt

import pytest
from hypothesis import example, given, strategies as st

from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.parser import parse_schedule, preview_next_runs


def test_fake_clock_can_separate_wall_and_monotonic_jumps():
    clock = FakeClock(dt.datetime(2026, 1, 1), monotonic_start=10)
    clock.advance(-10, monotonic_seconds=31)
    assert clock.utc_now() == dt.datetime(2025, 12, 31, 23, 59, 50)
    assert clock.monotonic() == 41


def test_cron_supports_names_and_posix_day_or_semantics():
    spec = parse_schedule({'schedule_type': 'cron', 'cron_expression': '0 9 1 * MON', 'timezone': 'UTC'})
    assert spec.next_run(dt.datetime(2026, 6, 2, 10)) == dt.datetime(2026, 6, 8, 9)


@pytest.mark.parametrize(
    ('expression', 'expected_dates'),
    [
        ('0 9 1-31 * 1', ['2026-12-29', '2026-12-30', '2026-12-31']),
        ('0 9 1 * 0-6', ['2026-12-29', '2026-12-30', '2026-12-31']),
        ('0 9 1 * 0-7', ['2026-12-29', '2026-12-30', '2026-12-31']),
        ('0 9 * * 1', ['2027-01-04', '2027-01-11', '2027-01-18']),
        ('0 9 1 * *', ['2027-01-01', '2027-02-01', '2027-03-01']),
        ('0 9 1 * 7', ['2027-01-01', '2027-01-03', '2027-01-10']),
        ('0 9 */1 * 1', ['2026-12-29', '2026-12-30', '2026-12-31']),
        ('0 9 1 * */1', ['2026-12-29', '2026-12-30', '2026-12-31']),
        ('0 9 *,1 * 1', ['2026-12-29', '2026-12-30', '2026-12-31']),
        ('0 9 1 * *,0', ['2026-12-29', '2026-12-30', '2026-12-31']),
        ('0 9 */2 * 1', ['2026-12-29', '2026-12-31', '2027-01-01']),
    ],
)
def test_cron_day_matching_preserves_workflow_field_syntax(expression, expected_dates):
    from langbot.pkg.workflow.triggers import cron_matches

    now = dt.datetime(2026, 12, 29)
    expected = [dt.datetime.fromisoformat(date).replace(hour=9) for date in expected_dates]
    # The workflow matcher distinguishes a literal * from explicit ranges, steps and lists.
    matching = [
        now.replace(hour=9) + dt.timedelta(days=day)
        for day in range((expected[-1] - now).days + 1)
        if cron_matches(expression, now.replace(hour=9) + dt.timedelta(days=day))
    ]
    assert matching == expected
    spec = parse_schedule('cron', cron_expression=expression)
    assert spec.preview_next_runs(3, now=now) == expected


def test_cron_full_named_weekday_range_is_not_a_literal_wildcard():
    now = dt.datetime(2026, 12, 29)
    spec = parse_schedule('cron', cron_expression='0 9 1 * SUN-SAT')
    assert spec.preview_next_runs(3, now=now) == [now.replace(hour=9) + dt.timedelta(days=i) for i in range(3)]


def test_scheduler_reschedules_a_full_day_range_without_skipping_to_monday():
    from langbot.pkg.schedule.engine import SchedulerEngine

    due = dt.datetime(2026, 12, 29, 9)
    now = due + dt.timedelta(seconds=1)
    scheduler = SchedulerEngine(object(), clock=FakeClock(now))
    task = {'schedule_type': 'cron', 'cron_expression': '0 9 1-31 * 1'}
    assert scheduler._next_run_at(task, due, now) == dt.datetime(2026, 12, 30, 9)


@pytest.mark.parametrize(
    ('weekdays', 'dates'),
    [
        ('SUN-SAT', range(13, 21)),
        ('SUN-TUE', [13, 14, 15, 20]),
        ('sun-sat/2', [13, 15, 17, 19, 20]),
        ('SUN-2,FRI', [13, 14, 15, 18, 20]),
        ('SUN-0', [13, 20]),
        ('SUN-7', [13, 20]),
        ('SUN-SUN', [13, 20]),
        ('0-SUN', range(13, 21)),
        ('MON-SUN', range(13, 21)),
        ('FRI-SUN', [13, 18, 19, 20]),
    ],
)
def test_cron_preview_across_two_sundays(weekdays, dates):
    # December 13 and 20 are Sundays. Include both to catch missing or extra runs.
    spec = parse_schedule('cron', cron_expression=f'0 9 * * {weekdays}')
    runs = spec.preview_next_runs(len(dates), now=dt.datetime(2026, 12, 12, 10))
    assert runs == [dt.datetime(2026, 12, day, 9) for day in dates]


@pytest.mark.parametrize('weekdays', ['FRI-MON', '7-6', '5-0', '5--1', '8-0', 'SUN-8'])
def test_cron_rejects_invalid_weekday_ranges(weekdays):
    with pytest.raises(ValueError):
        parse_schedule('cron', cron_expression=f'0 9 * * {weekdays}')


@given(st.integers(0, 6), st.integers(1, 7), st.integers(1, 7), st.integers(0, 6))
@example(0, 2, 1, 5)
@example(0, 6, 2, 0)
@example(5, 7, 2, 3)
def test_weekday_range_steps_and_lists_match_calendar(first, last, step, extra):
    names = ('SUN', 'MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN')
    start, end = sorted((first, last))
    selected = {day % 7 for day in range(start, end + 1, step)} | {extra}
    sunday = dt.datetime(2026, 12, 13, 9)
    fortnight = [sunday + dt.timedelta(days=i) for i in range(14)]
    expected = [day for day in fortnight if day.isoweekday() % 7 in selected]
    # SUN-7 denotes Sunday alone, whereas 0-7 covers the full week.
    starts = [str(start)] if (start, end) == (0, 7) else [str(start), names[start].lower()]
    for left in starts:
        for right in (str(end), names[end]):
            expression = f'0 9 * * {left}-{right}/{step},{names[extra]}'
            spec = parse_schedule('cron', cron_expression=expression)
            assert spec.preview_next_runs(len(expected), now=sunday - dt.timedelta(minutes=1)) == expected


def test_cron_step_after_a_single_value_counts_to_the_end_of_the_field():
    # 0/6 in the hour field starts at hour 0 and repeats every six hours.
    spec = parse_schedule('cron', cron_expression='0 0/6 * * *')
    assert spec.preview_next_runs(4, now=dt.datetime(2026, 12, 15, 0)) == [
        dt.datetime(2026, 12, 15, 6),
        dt.datetime(2026, 12, 15, 12),
        dt.datetime(2026, 12, 15, 18),
        dt.datetime(2026, 12, 16, 0),
    ]
    minutes = parse_schedule('cron', cron_expression='5/15 * * * *')
    assert minutes.preview_next_runs(4, now=dt.datetime(2026, 12, 15, 0)) == [
        dt.datetime(2026, 12, 15, 0, 5),
        dt.datetime(2026, 12, 15, 0, 20),
        dt.datetime(2026, 12, 15, 0, 35),
        dt.datetime(2026, 12, 15, 0, 50),
    ]


def test_interval_once_preview_and_validation():
    now = dt.datetime(2026, 1, 1)
    assert preview_next_runs({'schedule_type': 'interval', 'interval_seconds': 60}, 3, now=now) == [
        now + dt.timedelta(minutes=1),
        now + dt.timedelta(minutes=2),
        now + dt.timedelta(minutes=3),
    ]
    with pytest.raises(ValueError, match='at least 60'):
        parse_schedule({'schedule_type': 'interval', 'interval_seconds': 59})
    with pytest.raises(ValueError, match='future'):
        parse_schedule(
            {'schedule_type': 'once', 'run_at': now - dt.timedelta(seconds=1)},
            now=now,
        )


def test_dst_gap_is_shifted_and_fold_fires_once():
    gap = parse_schedule(
        {
            'schedule_type': 'cron',
            'cron_expression': '30 2 * * *',
            'timezone': 'America/New_York',
        }
    )
    assert gap.next_run(dt.datetime(2026, 3, 8, 6)) == dt.datetime(2026, 3, 8, 7)
    fold = parse_schedule(
        {
            'schedule_type': 'cron',
            'cron_expression': '30 1 * * *',
            'timezone': 'America/New_York',
        }
    )
    first = fold.next_run(dt.datetime(2026, 11, 1, 4))
    assert first == dt.datetime(2026, 11, 1, 5, 30)
    assert fold.next_run(first) == dt.datetime(2026, 11, 2, 6, 30)


@pytest.mark.parametrize(
    ('cron', 'after', 'expected'),
    [
        ('*/15 * * * *', (5, 45), (6, 0)),
        ('*/15 * * * *', (6, 0), (6, 15)),
        ('0 * * * *', (5, 0), (6, 0)),
        ('*/15 1 * * *', (5, 45), (6, 0)),
        ('30 * * * *', (5, 30), (6, 30)),
    ],
)
def test_wildcard_cron_repeats_through_the_fall_back_hour(cron, after, expected):
    spec = parse_schedule('cron', cron_expression=cron, timezone='America/New_York')
    assert spec.next_run(dt.datetime(2026, 11, 1, *after)) == dt.datetime(2026, 11, 1, *expected)


def test_fixed_time_cron_does_not_repeat_when_asked_during_the_second_hour():
    spec = parse_schedule('cron', cron_expression='30 1 * * *', timezone='America/New_York')
    assert spec.next_run(dt.datetime(2026, 11, 1, 6, 10)) == dt.datetime(2026, 11, 2, 6, 30)


@pytest.mark.parametrize(
    ('zone', 'start'),
    [
        ('America/New_York', dt.datetime(2026, 11, 1, 3)),
        ('America/New_York', dt.datetime(2026, 3, 8, 5)),
        # Lord Howe turns its clocks back by half an hour.
        ('Australia/Lord_Howe', dt.datetime(2026, 4, 4, 12)),
    ],
)
@pytest.mark.parametrize('jitter_seconds', [0, 1800])
def test_wildcard_cron_across_clock_changes_matches_every_real_minute(zone, start, jitter_seconds):
    spec = parse_schedule(
        'cron', cron_expression='*/15 * * * *', timezone=zone, task_uuid='task-1', jitter_seconds=jitter_seconds
    )
    jitter = spec.next_run(start) - start
    jitter %= dt.timedelta(minutes=15)
    # Every real quarter hour is a wall-clock quarter hour in these zones.
    slots = [start + dt.timedelta(minutes=15 * i) + jitter for i in range(-8, 33)]
    for minute in range(0, 6 * 60):
        after = start + dt.timedelta(minutes=minute)
        assert spec.next_run(after) == next(slot for slot in slots if slot > after), after


def test_jitter_is_stable_and_independent_of_python_hash_seed():
    values = {
        parse_schedule(
            {
                'schedule_type': 'cron',
                'cron_expression': '* * * * *',
                'timezone': 'UTC',
                'task_uuid': 'task-1',
                'jitter_seconds': 17,
            }
        ).next_run(dt.datetime(2026, 1, 1, 0, 0))
        for _ in range(3)
    }
    assert len(values) == 1


def test_cron_keeps_a_pending_jittered_run_and_advances_from_its_due_time():
    spec = parse_schedule('cron', cron_expression='0 9 * * *', task_uuid='task-1', jitter_seconds=60)
    morning = dt.datetime(2026, 1, 1, 9)
    due = spec.next_run(morning - dt.timedelta(seconds=1))
    assert morning < due < morning + dt.timedelta(minutes=1)
    assert spec.next_run(due - dt.timedelta(microseconds=1)) == due
    assert spec.next_run(due) == due + dt.timedelta(days=1)


def test_jitter_longer_than_the_cron_period_does_not_skip_occurrences():
    spec = parse_schedule('cron', cron_expression='* * * * *', task_uuid='every-minute', jitter_seconds=180)
    start = dt.datetime(2026, 1, 1)
    first, second, third = spec.preview_next_runs(3, now=start)
    minute = dt.timedelta(minutes=1)
    assert start < first <= start + minute
    assert second - first == third - second == minute
