"""The same one-time occurrence expressed on two local calendars must run only once."""

import datetime as dt
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from hypothesis import example, given, strategies as st
import pytest

from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_scheduled_workflows import WORKSPACE, _fire, _schedule, _services

pytestmark = pytest.mark.daily_semantic


async def _occurrence(tasks):
    [task] = await tasks.list_schedules(WORKSPACE)
    rows = await tasks.repository.horizon_scan(dt.datetime.max)
    ready = [(row['task_uuid'], row['next_run_at']) for row in rows]
    return task['uuid'], task['run_at'], task['next_run_at'], task['status'], task['manual_paused'], ready


@pytest.mark.contract('semantic_schedule_timezone_equivalence')
@semantic_examples
@given(
    month=st.sampled_from((1, 7)),
    minute=st.integers(0, 1439),
    zone=st.sampled_from(('Pacific/Kiritimati', 'Pacific/Marquesas', 'Asia/Kathmandu', 'America/New_York')),
    pause=st.booleans(),
)
@example(month=1, minute=5, zone='Pacific/Marquesas', pause=True)
@example(month=7, minute=1439, zone='Pacific/Kiritimati', pause=False)
async def test_moving_the_same_occurrence_across_timezones_preserves_dispatch_and_delivery(month, minute, zone, pause):
    instant = dt.datetime(2099, month, 1) + dt.timedelta(minutes=minute)
    local = instant.replace(tzinfo=dt.timezone.utc).astimezone(ZoneInfo(zone))
    target = {'type': 'group', 'id': 'team'}
    deliveries = []

    async def deliver(flow, kind, data, *, target, start):
        deliveries.append(
            (flow['uuid'], kind, start, target, data['scheduled_at'], data['task_uuid'], data['run_uuid'])
        )

    bot = SimpleNamespace(
        enable=True,
        workspace_uuid=WORKSPACE,
        bot_entity=SimpleNamespace(uuid='reports'),
        _run_event_delivery=lambda fn, *args, **kwargs: fn(*args, **kwargs),
        run_triggered_workflow=deliver,
    )
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'once.db'
        async with _services(path=path) as (flows, tasks):
            original = _schedule([target], run_at=instant.strftime('%Y-%m-%dT%H:%M'))
            flow = await flows.create_workflow(WORKSPACE, {'graph': original, 'timezone': 'UTC'})
            [task] = await tasks.list_schedules(WORKSPACE)
            key = task['uuid']
            due = instant.isoformat()
            active = await _occurrence(tasks)
            assert active == (key, due, due, 'active', False, [(key, instant)])
            if pause:
                await tasks.pause_schedule(WORKSPACE, key)
            before = await _occurrence(tasks)
            translated = _schedule([target], run_at=local.strftime('%Y-%m-%dT%H:%M'))
            await flows.update_workflow(WORKSPACE, flow, {'graph': translated, 'timezone': zone})
            assert await _occurrence(tasks) == before

        async with _services(path=path) as (flows, tasks):
            assert await flows.reconcile_all_schedules() == 1
            assert await _occurrence(tasks) == before
            if pause:
                await tasks.resume_schedule(WORKSPACE, key)
            assert await _occurrence(tasks) == active
            tasks.ap.platform_mgr.bots.append(bot)
            task = await tasks.get_schedule(WORKSPACE, key)
            assert task['timezone'] == zone
            run = await _fire(tasks, task)
            assert run['status'] == 'completed'
            assert deliveries == [(flow, 'schedule', 'start', target, due, key, run['uuid'])]
            spent = await _occurrence(tasks)
            assert spent == (key, due, None, 'completed', False, [])
            await flows.restore_version(WORKSPACE, flow, 1)
            assert await _occurrence(tasks) == spent
            assert await tasks.list_runs(WORKSPACE, key) == [run]
