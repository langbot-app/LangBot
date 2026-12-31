"""The fallback for workflow 'every' triggers stays aligned after the first slot."""

import datetime as dt

import pytest

from langbot.pkg.api.http.service import schedule
from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.schedule.engine import SchedulerEngine
from tests.unit_tests.schedule.test_schedule_hardening_lang746 import WORKSPACE, _repository, _service


@pytest.mark.parametrize(
    'zone, every, due, now, expected',
    [
        # 23:55 local is the last multiple of seven. Midnight starts a new grid.
        ('Asia/Shanghai', 7, '2026-01-01T15:55', '2026-01-01T15:55', '2026-01-01T16:00'),
        ('UTC', 7, '2026-01-01T23:55', '2026-01-02T00:08', '2026-01-02T00:14'),
        # The nonexistent 02:15 is skipped. The repeated 01:30 fires twice.
        ('America/New_York', 45, '2026-03-08T06:30', '2026-03-08T06:30', '2026-03-08T07:00'),
        ('America/New_York', 45, '2026-11-01T05:30', '2026-11-01T05:30', '2026-11-01T06:30'),
    ],
)
def test_workflow_next_occurrence_uses_local_minutes(zone, every, due, now, expected):
    task = {'owner_type': 'workflow', 'schedule_type': 'interval', 'timezone': zone, 'interval_seconds': every * 60}
    parse = dt.datetime.fromisoformat
    engine = SchedulerEngine(None)
    assert engine._next_run_at(task, parse(due), parse(now)) == parse(expected)


def test_other_intervals_keep_their_phase_when_a_worker_is_late():
    engine = SchedulerEngine(None)
    due = dt.datetime(2026, 1, 1, 23, 55)
    for owner, period in [('user', 420), ('plugin', 420), ('workflow', 90), ('workflow', 90000)]:
        task = {'owner_type': owner, 'schedule_type': 'interval', 'interval_seconds': period}
        now = due + dt.timedelta(seconds=period + 10)
        assert engine._next_run_at(task, due, now) == due + dt.timedelta(seconds=2 * period)


@pytest.mark.asyncio
async def test_resume_uses_the_workflow_clock_but_user_intervals_remain_relative(monkeypatch):
    engine, repository = await _repository()
    service = _service(repository)
    now = dt.datetime(2026, 1, 1, 23, 58, 12, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(schedule, '_utc_now', lambda: now)
    try:
        await WorkflowService(service.ap)._reconcile_schedules(
            WORKSPACE, 'wf', {'triggers': [{'type': 'schedule', 'start': 's', 'every': 7}]}
        )
        (projected,) = await repository.list_tasks(WORKSPACE)
        user = await repository.create_task(
            WORKSPACE,
            name='Relative',
            schedule_type='interval',
            interval_seconds=420,
            action_type='workflow',
            action_spec_json={'type': 'workflow', 'workflow_uuid': 'wf'},
        )
        for task, expected in ((user, dt.datetime(2026, 1, 2, 0, 5, 12)), (projected, dt.datetime(2026, 1, 2))):
            await service.pause(WORKSPACE, task.uuid)
            await service.resume(WORKSPACE, task.uuid)
            assert (await repository.get_task(WORKSPACE, task.uuid)).next_run_at == expected
    finally:
        await engine.dispose()
