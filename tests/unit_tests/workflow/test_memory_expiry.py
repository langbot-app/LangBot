"""The Remember step stores UTC deadlines for calendar days and elapsed hours."""

from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from langbot.pkg.workflow.steps import run_step


@pytest.mark.parametrize(
    'start, expires, deadline',
    [
        (datetime(2026, 3, 8, 1, 30), '2', datetime(2026, 3, 8, 8, 30)),
        (datetime(2026, 11, 1, 0, 30), 2, datetime(2026, 11, 1, 6, 30)),
        (datetime(2026, 3, 8, 1, 30), 'day', datetime(2026, 3, 9, 4)),
        (datetime(2026, 11, 1, 0, 30), 'day', datetime(2026, 11, 2, 5)),
    ],
)
async def test_remember_across_clock_changes(start, expires, deadline):
    save = AsyncMock(return_value={'visits': 1})
    items = [{'key': 'visits', 'value': 1}]
    await run_step(
        'remember',
        {'scope': 'user', 'items': items, 'expires': expires},
        {},
        ap=None,
        runtime=None,
        memory={},
        save_memory=save,
        history=[],
        now=start.replace(tzinfo=ZoneInfo('America/New_York')),
    )
    save.assert_awaited_once_with('user', items, deadline)
