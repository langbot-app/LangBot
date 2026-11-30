import datetime as dt
import time

import pytest

from langbot.pkg.schedule.parser import ScheduleSpec


@pytest.mark.parametrize(
    'cron, zone, after, expected, gap',
    [
        ('0 0 29 2 *', 'UTC', dt.datetime(2024, 2, 29), dt.datetime(2028, 2, 29), False),
        ('30 2 8 MAR *', 'America/New_York', dt.datetime(2025, 3, 9), dt.datetime(2026, 3, 8, 7), True),
        ('30 1 1 NOV *', 'America/New_York', dt.datetime(2026, 1, 1), dt.datetime(2026, 11, 1, 5, 30), False),
        ('30 1 1 NOV *', 'America/New_York', dt.datetime(2026, 11, 1, 6), dt.datetime(2027, 11, 1, 5, 30), False),
    ],
)
def test_sparse_cron_next_occurrence(cron, zone, after, expected, gap):
    spec = ScheduleSpec(schedule_type='cron', cron_expression=cron, timezone=zone)
    warnings = []
    start = time.perf_counter()
    result = spec.next_run(after, warning_sink=warnings)
    elapsed = time.perf_counter() - start
    assert result == expected
    assert bool(warnings) == gap
    assert elapsed < 0.050
