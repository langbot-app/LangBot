import datetime as dt

import pytest

from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.parser import CronExpression, parse_schedule, preview_next_runs


def test_fake_clock_can_separate_wall_and_monotonic_jumps():
    clock = FakeClock(dt.datetime(2026, 1, 1), monotonic_start=10)
    clock.advance(-10, monotonic_seconds=31)
    assert clock.utc_now() == dt.datetime(2025, 12, 31, 23, 59, 50)
    assert clock.monotonic() == 41


def test_cron_supports_names_and_posix_day_or_semantics():
    spec = parse_schedule({'schedule_type': 'cron', 'cron_expression': '0 9 1 * MON', 'timezone': 'UTC'})
    assert spec.next_run(dt.datetime(2026, 6, 2, 10)) == dt.datetime(2026, 6, 8, 9)


@pytest.mark.parametrize(
    ('named', 'numeric'),
    [
        ('SUN-SAT', '0-6'),
        ('SUN-TUE', '0-2'),
        ('sun-sat/2', '0-6/2'),
        ('SUN-6', '0-6'),
        ('SUN-0', '0'),
        ('SUN-SUN', '7'),
        ('SUN-7', '7'),
        ('MON-SUN', '1-7'),
        ('MON-FRI', '1-5'),
    ],
)
def test_cron_named_weekday_ranges_match_numeric_ranges(named, numeric):
    assert CronExpression.parse(f'0 9 * * {named}').day_of_week == CronExpression.parse(
        f'0 9 * * {numeric}'
    ).day_of_week


def test_cron_sunday_start_range_preview():
    spec = {'schedule_type': 'cron', 'cron_expression': '0 9 * * SUN-SAT', 'timezone': 'UTC'}
    now = dt.datetime(2026, 12, 12, 10)
    assert preview_next_runs(spec, 3, now=now) == [
        dt.datetime(2026, 12, 13, 9),
        dt.datetime(2026, 12, 14, 9),
        dt.datetime(2026, 12, 15, 9),
    ]


@pytest.mark.parametrize('weekday_range', ['FRI-MON', '6-1'])
def test_cron_rejects_descending_weekday_ranges(weekday_range):
    with pytest.raises(ValueError, match='ranges must be ascending'):
        CronExpression.parse(f'0 9 * * {weekday_range}')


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
