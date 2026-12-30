"""A spent one-shot start must not block other starts in its workflow."""

import datetime as dt
from types import SimpleNamespace

import pytest

from langbot.pkg.api.http.service import workflow
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.schedule import reconciler
from tests.unit_tests.schedule.test_schedule_hardening_lang746 import WORKSPACE, _repository


def graph(once, cron):
    nodes = []
    for key, schedule in [('single', {'run_at': once}), ('daily', {'cron': cron})]:
        config = {'type': 'schedule', 'bot_uuid': 'reports', 'targets': [{'type': 'person', 'id': key}]}
        nodes.append({'type': 'start', 'id': key, 'config': {**config, **schedule}})
    return {'nodes': nodes, 'edges': []}


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['completed', 'paused', 'active'])
async def test_elapsed_once_allows_a_sibling_cron_edit_without_changing_its_state(monkeypatch, state):
    class BeforeRun(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2020, 4, 1, tzinfo=tz)

    engine, _ = await _repository()
    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    repository = SchedulerRepository(persistence)
    service = workflow.WorkflowService(
        SimpleNamespace(
            persistence_mgr=persistence,
            instance_config=SimpleNamespace(data={}),
            scheduler_mgr=SimpleNamespace(repository=repository),
        )
    )
    once = '2020-04-01T09:30'
    try:
        with monkeypatch.context() as before:
            before.setattr(workflow, 'datetime', BeforeRun)
            before.setattr(reconciler, 'dt', SimpleNamespace(datetime=BeforeRun, timezone=dt.timezone))
            flow = await service.create_workflow(
                WORKSPACE, {'graph': graph(once, '0 8 * * *'), 'timezone': 'Asia/Shanghai'}
            )
        tasks = {t.owner_key: t for t in await repository.list_tasks(WORKSPACE)}
        task = tasks['single']
        assert task.next_run_at == dt.datetime(2020, 4, 1, 1, 30)
        if state == 'completed':
            run = await repository.claim_due(
                WORKSPACE, task.uuid, task.schedule_version, task.next_run_at, now=task.next_run_at
            )
            await repository.complete_run(WORKSPACE, run.uuid, 'completed')
        elif state == 'paused':
            await repository.pause_task(WORKSPACE, task.uuid)
        await service.update_workflow(WORKSPACE, flow, {'graph': graph(once, '0 11 * * *')})

        saved = await repository.get_task(WORKSPACE, task.uuid)
        assert saved.status == state
        assert saved.enabled is (state != 'completed')
        assert saved.manual_paused is (state == 'paused')
        assert saved.next_run_at == (task.next_run_at if state == 'active' else None)
        daily = await repository.get_task(WORKSPACE, tasks['daily'].uuid)
        assert daily.cron_expression == '0 11 * * *' and daily.next_run_at.hour == 3
        ready = await repository.horizon_scan(dt.datetime.max)
        expected = {daily.uuid, task.uuid} if state == 'active' else {daily.uuid}
        assert {r['task_uuid'] for r in ready} == expected
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    'existing', [None, {'schedule_type': 'once', 'status': 'completed', 'run_at': dt.datetime(2019, 1, 1)}]
)
def test_new_or_changed_one_shot_still_rejects_a_past_time(existing):
    start = {'id': 'single', 'schedule_type': 'once', 'run_at': dt.datetime(2020, 1, 1)}
    with pytest.raises(ValueError, match='in the future'):
        reconciler.WorkflowScheduleReconciler._task_values(WORKSPACE, 'workflow', start, None, existing)


def test_changing_the_one_shot_to_a_future_instant_schedules_it():
    prior = {'schedule_type': 'once', 'status': 'completed', 'run_at': dt.datetime(2019, 1, 1), 'enabled': False}
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    start = {'id': 'single', 'schedule_type': 'once', 'run_at': future}
    result = reconciler.WorkflowScheduleReconciler._task_values(WORKSPACE, 'workflow', start, None, prior)
    assert result['status'] == 'active' and result['enabled']
    assert result['next_run_at'] == future.replace(tzinfo=None)
