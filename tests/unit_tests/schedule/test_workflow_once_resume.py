"""A manually rescheduled occurrence survives projection until its source time changes."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.service import workflow
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.entity.errors.schedule import ScheduleChanged
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.schedule import reconciler
from tests.unit_tests.schedule.test_schedule_hardening_lang746 import WORKSPACE, _repository

pytestmark = pytest.mark.asyncio
REPLACEMENT = dt.datetime(2099, 1, 2, 8, 15, 23)


def graph(at):
    config = {'type': 'schedule', 'run_at': at, 'bot_uuid': 'reports', 'targets': [{'type': 'group', 'id': 'team'}]}
    return {'nodes': [{'type': 'start', 'id': 'launch', 'config': config}], 'edges': []}


@pytest.fixture
async def services():
    engine, _ = await _repository()
    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    ap = SimpleNamespace(
        persistence_mgr=persistence,
        instance_config=SimpleNamespace(data={}),
        scheduler_mgr=SimpleNamespace(repository=SchedulerRepository(persistence)),
        workspace_service=SimpleNamespace(
            list_active_execution_bindings=AsyncMock(return_value=[SimpleNamespace(workspace_uuid=WORKSPACE)])
        ),
        logger=SimpleNamespace(warning=pytest.fail),
    )
    try:
        yield workflow.WorkflowService(ap), ScheduleService(ap)
    finally:
        await engine.dispose()


@pytest.mark.parametrize('elapsed', [True, False])
@pytest.mark.parametrize('restart', [True, False])
async def test_resume_at_new_time_survives_rename_and_recovery(services, monkeypatch, elapsed, restart):
    class BeforeRun(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2020, 1, 1, tzinfo=tz)

    flows, tasks = services
    old = '2020-01-01T08:15' if elapsed else '2099-01-01T08:15'
    with monkeypatch.context() as before:
        before.setattr(workflow, 'datetime', BeforeRun)
        before.setattr(reconciler, 'dt', SimpleNamespace(datetime=BeforeRun, timezone=dt.timezone))
        flow = await flows.create_workflow(WORKSPACE, {'graph': graph(old), 'timezone': 'UTC'})
    repo = tasks.repository
    [task] = await repo.list_tasks(WORKSPACE)
    if elapsed:
        run = await repo.claim_due(WORKSPACE, task.uuid, task.schedule_version, task.run_at, now=task.run_at)
        await repo.complete_run(WORKSPACE, run.uuid, 'completed')
    else:
        await tasks.pause_schedule(WORKSPACE, task.uuid)
    resumed = await tasks.resume_schedule(WORKSPACE, task.uuid, REPLACEMENT.isoformat() + 'Z')
    assert resumed['next_run_at'] == REPLACEMENT.isoformat()
    if restart:
        assert await flows.reconcile_all_schedules() == 1
    else:
        await flows.update_workflow(WORKSPACE, flow, {'name': 'New label'})
    [ready] = await repo.horizon_scan(dt.datetime.max)
    assert (ready['task_uuid'], ready['next_run_at']) == (task.uuid, REPLACEMENT)
    await tasks.pause_schedule(WORKSPACE, task.uuid)
    await flows.update_workflow(WORKSPACE, flow, {'graph': graph(old)})
    assert not await repo.horizon_scan(dt.datetime.max)
    again = await tasks.resume_schedule(WORKSPACE, task.uuid)
    assert again['run_at'] == again['next_run_at'] == REPLACEMENT.isoformat()


@pytest.mark.parametrize('edit', ['time', 'timezone', 'restore'])
async def test_source_reschedule_wins_only_after_commit(services, edit):
    flows, tasks = services
    old = graph('2099-01-01T08:15')
    flow = await flows.create_workflow(WORKSPACE, {'graph': old, 'timezone': 'UTC'})
    [task] = await tasks.repository.list_tasks(WORKSPACE)
    await tasks.pause_schedule(WORKSPACE, task.uuid)
    await tasks.resume_schedule(WORKSPACE, task.uuid, REPLACEMENT)
    if edit == 'timezone':
        change = {'timezone': 'Asia/Kathmandu'}
        expected = dt.datetime(2099, 1, 1, 2, 30)
    else:
        change = {'graph': graph('2099-01-03T08:15')}
        expected = dt.datetime(2099, 1, 3, 8, 15)
    with pytest.raises(RuntimeError, match='abort'):
        async with flows.ap.persistence_mgr.tenant_write_uow(WORKSPACE, operation='workflow.version'):
            await flows.update_workflow(WORKSPACE, flow, change)
            raise RuntimeError('abort')
    assert await flows.reconcile_all_schedules() == 1
    assert (await tasks.get_schedule(WORKSPACE, task.uuid))['next_run_at'] == REPLACEMENT.isoformat()
    await flows.update_workflow(WORKSPACE, flow, change)
    if edit == 'restore':
        await tasks.pause_schedule(WORKSPACE, task.uuid)
        await tasks.resume_schedule(WORKSPACE, task.uuid, REPLACEMENT)
        await flows.restore_version(WORKSPACE, flow, 1)
        expected = dt.datetime(2099, 1, 1, 8, 15)
    [ready] = await tasks.repository.horizon_scan(dt.datetime.max)
    assert (ready['task_uuid'], ready['next_run_at']) == (task.uuid, expected)


@pytest.mark.parametrize('prior_override', [True, False])
async def test_resume_cannot_replace_a_source_edit_waiting_for_projection(services, monkeypatch, prior_override):
    flows, tasks = services
    original = {'graph': graph('2099-01-01T08:15'), 'timezone': 'UTC'}
    flow = await flows.create_workflow(WORKSPACE, original)
    [task] = await tasks.repository.list_tasks(WORKSPACE)
    if prior_override:
        await tasks.resume_schedule(WORKSPACE, task.uuid, REPLACEMENT)
    await tasks.pause_schedule(WORKSPACE, task.uuid)
    resume = tasks.repository.resume_task

    async def after_read(*args, **kwargs):
        with monkeypatch.context() as edit:
            edit.setattr(flows, '_reconcile_schedules', AsyncMock())
            await flows.update_workflow(WORKSPACE, flow, {'graph': graph('2099-01-04T08:15')})
        return await resume(*args, **kwargs)

    monkeypatch.setattr(tasks.repository, 'resume_task', after_read)
    with pytest.raises(ScheduleChanged):
        await tasks.resume_schedule(WORKSPACE, task.uuid, '2099-01-03T08:15:00Z')
    assert await flows.reconcile_all_schedules() == 1
    current = await tasks.get_schedule(WORKSPACE, task.uuid)
    assert current['run_at'] == '2099-01-04T08:15:00'
    assert current['manual_paused'] and current['next_run_at'] is None


async def test_retiring_one_occurrence_leaves_other_starts_and_workflows_dispatchable(services, monkeypatch):
    flows, tasks = services
    source = graph('2099-01-01T08:15')
    sibling = graph('2099-01-05T08:15')['nodes'][0]
    source['nodes'].append({**sibling, 'id': 'sibling'})
    flow = await flows.create_workflow(WORKSPACE, {'graph': source, 'timezone': 'UTC'})
    await flows.create_workflow(WORKSPACE, {'graph': graph('2099-01-09T08:15'), 'timezone': 'UTC'})
    keep = set()
    for task in await tasks.repository.list_tasks(WORKSPACE):
        await tasks.resume_schedule(WORKSPACE, task.uuid, REPLACEMENT)
        if task.owner_key == 'sibling' or task.owner_ref != flow:
            keep.add(task.uuid)
        else:
            retired = task.uuid

    async def ready():
        return {r['task_uuid']: r['next_run_at'] for r in await tasks.repository.horizon_scan(dt.datetime.max)}

    edited = {'graph': {'nodes': source['nodes'][1:], 'edges': []}}
    with monkeypatch.context() as edit:
        edit.setattr(flows, '_reconcile_schedules', AsyncMock())
        await flows.update_workflow(WORKSPACE, flow, edited)
    assert await ready() == dict.fromkeys(keep, REPLACEMENT)
    await flows.restore_version(WORKSPACE, flow, 1)
    assert await ready() == {**dict.fromkeys(keep, REPLACEMENT), retired: dt.datetime(2099, 1, 1, 8, 15)}
