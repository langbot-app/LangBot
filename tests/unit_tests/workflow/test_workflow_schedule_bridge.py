"""Unit tests bridging workflow schedule triggers to SchedulerEngine."""

from __future__ import annotations

import contextlib
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.schedule.spi import ErrorBucket, ScheduledExecutionContext
from langbot.pkg.workflow.schedule_executor import WorkflowScheduledExecutor


class _MemoryRepo:
    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}
        self.targets: dict[tuple[str, int], dict] = {}
        self._seq = 0

    def execution_scope(self, _workspace_uuid: str):
        return contextlib.nullcontext()

    async def list_tasks(self, workspace_uuid: str, *, include_archived: bool = False):
        return [
            dict(row)
            for row in self.tasks.values()
            if row['workspace_uuid'] == workspace_uuid and (include_archived or row.get('status') != 'archived')
        ]

    async def create_task(self, workspace_uuid: str, values: dict):
        self._seq += 1
        row = {'uuid': f'task-{self._seq}', 'workspace_uuid': workspace_uuid, **values}
        self.tasks[row['uuid']] = row
        return dict(row)

    async def update_task(self, workspace_uuid: str, task_uuid: str, values: dict):
        row = self.tasks[task_uuid]
        row.update(values)
        return dict(row)

    async def archive_task(self, workspace_uuid: str, task_uuid: str, *, reason: str | None = None):
        row = self.tasks[task_uuid]
        row['status'] = 'archived'
        row['enabled'] = False
        row['archive_reason'] = reason
        return dict(row)

    async def create_run_targets(self, workspace_uuid: str, run_uuid: str, targets: list[dict]):
        rows = []
        for item in targets:
            row = {'workspace_uuid': workspace_uuid, 'run_uuid': run_uuid, **item}
            self.targets[(run_uuid, int(item['target_index']))] = row
            rows.append(row)
        return rows

    async def record_target(self, workspace_uuid: str, run_uuid: str, target_index: int, **values):
        row = self.targets.setdefault(
            (run_uuid, target_index),
            {'workspace_uuid': workspace_uuid, 'run_uuid': run_uuid, 'target_index': target_index},
        )
        row.update(values)
        return dict(row)


def _ctx(action_spec: dict, *, workspace_uuid: str = 'ws-1', task_uuid: str = 'task-1', run_uuid: str = 'run-1'):
    return ScheduledExecutionContext(
        workspace_uuid=workspace_uuid,
        task_uuid=task_uuid,
        run_uuid=run_uuid,
        occurrence_key='sched:2026-12-01T09:00:00',
        trigger_source='schedule',
        scheduled_for=dt.datetime(2026, 12, 1, 9, 0, 0),
        attempt=1,
        action_type='workflow',
        action_spec=action_spec,
        timeout_seconds=60,
    )


@pytest.mark.asyncio
async def test_workflow_service_reconciles_cron_and_interval_triggers():
    repo = _MemoryRepo()
    ap = SimpleNamespace(scheduler_mgr=SimpleNamespace(repository=repo))
    service = WorkflowService(ap)

    workflow = {
        'uuid': 'wf-1',
        'name': 'Daily digest',
        'timezone': 'Asia/Shanghai',
        'triggers': [
            {
                'type': 'schedule',
                'start': 'start-cron',
                'cron': '0 9 * * 1-5',
                'bot_uuid': 'bot-1',
                'targets': [{'type': 'group', 'id': 'g-1'}],
            },
            {
                'type': 'schedule',
                'start': 'start-every',
                'every': 15,
                'bot_uuid': 'bot-1',
                'targets': [{'type': 'person', 'id': 'u-1'}],
            },
        ],
    }

    await service._reconcile_schedules('ws-1', 'wf-1', workflow)
    active = await repo.list_tasks('ws-1')
    assert len(active) == 2
    by_key = {row['owner_key']: row for row in active}
    assert by_key['start-cron']['schedule_type'] == 'cron'
    assert by_key['start-cron']['cron_expression'] == '0 9 * * 1-5'
    assert by_key['start-cron']['timezone'] == 'Asia/Shanghai'
    assert by_key['start-cron']['action_spec_json']['bot_uuid'] == 'bot-1'
    # ``every`` keeps its minute-of-day meaning in the workflow time zone.
    assert by_key['start-every']['schedule_type'] == 'cron'
    assert by_key['start-every']['cron_expression'] == '*/15 * * * *'
    assert by_key['start-every']['timezone'] == 'Asia/Shanghai'

    # Removing the workflow archives projected tasks; projecting again reactivates them cleanly.
    await service._reconcile_schedules('ws-1', 'wf-1', None)
    assert await repo.list_tasks('ws-1') == []
    archived = await repo.list_tasks('ws-1', include_archived=True)
    assert all(row['status'] == 'archived' and row['archive_reason'] == 'workflow_start_deleted' for row in archived)

    await service._reconcile_schedules('ws-1', 'wf-1', workflow)
    reactivated = await repo.list_tasks('ws-1')
    assert len(reactivated) == 2
    assert all(row['status'] == 'active' and row['archive_reason'] is None for row in reactivated)

    # Deleting archives all projected tasks.
    await service._reconcile_schedules('ws-1', 'wf-1', None)
    assert await repo.list_tasks('ws-1') == []


@pytest.mark.asyncio
@pytest.mark.parametrize('winner', ['edit', 'restore', 'remove', 'exclude_new_start', 'delete'])
async def test_a_late_projection_cannot_replace_schedules_of_a_newer_workflow(monkeypatch, winner):
    from langbot.pkg.persistence.mgr import PersistenceManager
    from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
    from tests.unit_tests.schedule.test_schedule_hardening_lang746 import WORKSPACE, _repository

    engine, _ = await _repository()
    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    repository = SchedulerRepository(persistence)
    service = WorkflowService(
        SimpleNamespace(
            persistence_mgr=persistence,
            instance_config=SimpleNamespace(data={}),
            scheduler_mgr=SimpleNamespace(repository=repository),
        )
    )

    def graph(*starts, hour=8):
        nodes = []
        for key in starts:
            config = {
                'type': 'schedule',
                'bot_uuid': 'reports',
                'targets': [{'type': 'person', 'id': key}],
                'cron': f'15 {hour} * * *',
            }
            nodes.append({'type': 'start', 'id': key, 'name': key, 'config': config})
        return {'nodes': nodes or [{'type': 'start', 'id': 'chat', 'config': {'type': 'message'}}], 'edges': []}

    try:
        flow = await service.create_workflow(WORKSPACE, {'graph': graph('orders', 'refunds')})
        read = repository.list_tasks
        original = {t.owner_key: t.uuid for t in await read(WORKSPACE)}
        await repository.pause_task(WORKSPACE, original['refunds'])
        if winner == 'remove':
            await service.update_workflow(WORKSPACE, flow, {'graph': graph('orders')})
        late = {'name': 'Renamed'}
        if winner == 'restore':
            late = {'graph': graph()}
        elif winner == 'exclude_new_start':
            late = {'graph': graph('extra', 'orders', 'refunds')}

        committed = {}

        async def save_after_snapshot(*args, **kwargs):
            snapshot = await read(*args, **kwargs)
            monkeypatch.setattr(repository, 'list_tasks', read)
            if winner == 'restore':
                await service.restore_version(WORKSPACE, flow, 1)
            elif winner == 'delete':
                await service.delete_workflow(WORKSPACE, flow)
            else:
                ids = ('orders',) if winner == 'remove' else ('orders', 'refunds')
                await service.update_workflow(WORKSPACE, flow, {'graph': graph(*ids, hour=12)})
            committed['rows'] = await snapshot_rows()
            return snapshot

        async def snapshot_rows():
            return {
                task.owner_key: (task.uuid, task.schedule_version, task.status, task.cron_expression, task.next_run_at)
                for task in await read(WORKSPACE, include_archived=True)
            }

        monkeypatch.setattr(repository, 'list_tasks', save_after_snapshot)
        if winner == 'remove':
            await service.restore_version(WORKSPACE, flow, 1)
        else:
            await service.update_workflow(WORKSPACE, flow, late)

        expected = set() if winner == 'delete' else {'orders'} if winner == 'remove' else {'orders', 'refunds'}
        saved = await service.get_workflow(WORKSPACE, flow)
        assert (saved is None) == (winner == 'delete')
        if saved is not None:
            assert {t['start'] for t in saved['triggers']} == expected
        assert await snapshot_rows() == committed['rows']
        visible = {t.owner_key: t for t in await read(WORKSPACE)}
        assert set(visible) == expected
        if 'refunds' in visible:
            assert visible['refunds'].uuid == original['refunds'] and visible['refunds'].status == 'paused'
        ready = await repository.horizon_scan(dt.datetime.max)
        assert [row['task_uuid'] for row in ready] == ([] if winner == 'delete' else [original['orders']])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('peer', ['active', 'paused', 'archived'])
async def test_overlapping_projections_of_the_same_start_only_create_it_once(monkeypatch, peer):
    from langbot.pkg.entity.errors.schedule import ScheduleChanged
    from langbot.pkg.persistence.mgr import PersistenceManager
    from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
    from tests.unit_tests.schedule.test_schedule_hardening_lang746 import WORKSPACE, _repository

    engine, _ = await _repository()
    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    app = SimpleNamespace(persistence_mgr=persistence, instance_config=SimpleNamespace(data={}))
    service = WorkflowService(app)
    notifications = []
    repository = SchedulerRepository(persistence, after_commit=lambda task: notifications.append(task.uuid))
    read = repository.list_tasks
    config = {
        'type': 'schedule',
        'bot_uuid': 'reports',
        'targets': [{'type': 'person', 'id': 'sales'}],
        'cron': '15 8 * * *',
    }
    graph = {'nodes': [{'type': 'start', 'id': 'orders', 'config': config}], 'edges': []}
    try:
        # Two callers read back the same saved revision before either projects its new start.
        flow = await service.create_workflow(WORKSPACE, {'graph': graph})
        saved = await service.get_workflow(WORKSPACE, flow)
        app.scheduler_mgr = SimpleNamespace(repository=repository)

        async def project_after_snapshot(*args, **kwargs):
            snapshot = await read(*args, **kwargs)
            assert not snapshot
            monkeypatch.setattr(repository, 'list_tasks', read)
            await service._reconcile_schedules(WORKSPACE, flow, saved)
            [task] = await read(WORKSPACE)
            if peer == 'paused':
                await repository.pause_task(WORKSPACE, task.uuid)
            elif peer == 'archived':
                await repository.archive_task(WORKSPACE, task.uuid)
            return snapshot

        monkeypatch.setattr(repository, 'list_tasks', project_after_snapshot)
        with pytest.raises(ScheduleChanged) if peer == 'archived' else contextlib.nullcontext():
            await service._reconcile_schedules(WORKSPACE, flow, saved)

        [task] = await read(WORKSPACE, include_archived=True)
        assert (task.owner_ref, task.owner_key, task.status) == (flow, 'orders', peer)
        assert task.schedule_version == (1 if peer == 'active' else 2)
        assert notifications == [task.uuid] * task.schedule_version
        ready = await repository.horizon_scan(dt.datetime.max)
        assert [row['task_uuid'] for row in ready] == ([task.uuid] if peer == 'active' else [])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_startup_projects_schedules_of_workflows_saved_before_the_scheduler():
    repo = _MemoryRepo()
    rows = {
        'ws-1': [SimpleNamespace(uuid='wf-1'), SimpleNamespace(uuid='wf-2')],
        'ws-2': [SimpleNamespace(uuid='wf-3')],
    }
    workflows = {
        'wf-1': {'name': 'A', 'triggers': [{'type': 'schedule', 'start': 's', 'every': 45}]},
        'wf-2': {'name': 'B', 'triggers': [{'type': 'message', 'start': 'm'}]},
        'wf-3': {
            'name': 'C',
            'triggers': [{'type': 'schedule', 'start': 's', 'cron': '0 8 * * *'}],
        },
    }
    current = {}

    async def execute_async(statement):
        return SimpleNamespace(all=lambda: rows[current['workspace']])

    bindings = [SimpleNamespace(workspace_uuid='ws-1'), SimpleNamespace(workspace_uuid='ws-2')]
    ap = SimpleNamespace(
        scheduler_mgr=SimpleNamespace(repository=repo),
        workspace_service=SimpleNamespace(list_active_execution_bindings=AsyncMock(return_value=bindings)),
        persistence_mgr=SimpleNamespace(execute_async=execute_async),
        logger=SimpleNamespace(warning=lambda *_: None),
    )
    service = WorkflowService(ap)

    async def context_for(workspace_uuid):
        current['workspace'] = workspace_uuid
        return workspace_uuid

    service.execution_context_for_workspace = context_for
    service._serialize = lambda row: {'uuid': row.uuid, **workflows[row.uuid]}

    assert await service.reconcile_all_schedules() == 3
    (interval,) = await repo.list_tasks('ws-1')
    # 45 minutes has no cron form: an interval aligned to the minute-of-day grid.
    assert (interval['schedule_type'], interval['interval_seconds']) == ('interval', 2700)
    assert interval['next_run_at'].minute % 15 == 0
    (cron,) = await repo.list_tasks('ws-2')
    assert (cron['owner_ref'], cron['cron_expression']) == ('wf-3', '0 8 * * *')

    # Idempotent: a second startup keeps the same tasks and pending occurrences.
    await service.reconcile_all_schedules()
    assert [row['next_run_at'] for row in await repo.list_tasks('ws-1')] == [interval['next_run_at']]


@pytest.mark.asyncio
async def test_workflow_scheduled_executor_fans_out_bot_targets_and_isolates_failures():
    repo = _MemoryRepo()
    delivered: list[tuple[dict, str]] = []

    async def run_triggered(workflow, trigger_type, data, target=None, start=None):
        if target['id'] == 'g-bad':
            raise RuntimeError('rate limited')
        delivered.append((target, start))

    async def run_event_delivery(fn, *args, **kwargs):
        return await fn(*args, **kwargs)

    bot = SimpleNamespace(
        enable=True,
        workspace_uuid='ws-1',
        bot_entity=SimpleNamespace(uuid='bot-1'),
        _run_event_delivery=run_event_delivery,
        run_triggered_workflow=run_triggered,
    )
    workflow_service = SimpleNamespace(
        get_workflow=AsyncMock(return_value={'uuid': 'wf-1'}),
    )
    ap = SimpleNamespace(
        workflow_service=workflow_service,
        platform_mgr=SimpleNamespace(bots=[bot]),
        scheduler_mgr=SimpleNamespace(repository=repo),
    )

    executor = WorkflowScheduledExecutor(ap)
    result = await executor.execute(
        _ctx(
            {
                'type': 'workflow',
                'workflow_uuid': 'wf-1',
                'start_step_id': 'start-1',
                'bot_uuid': 'bot-1',
                'targets': [{'type': 'group', 'id': 'g-ok'}, {'type': 'group', 'id': 'g-bad'}],
            }
        )
    )

    assert result.status == 'completed'
    assert result.status_reason == 'partial_target_failure'
    assert delivered == [({'type': 'group', 'id': 'g-ok'}, 'start-1')]
    assert repo.targets[('run-1', 0)]['status'] == 'completed'
    assert repo.targets[('run-1', 1)]['status'] == 'failed'
    assert 'rate limited' in repo.targets[('run-1', 1)]['error_message']


@pytest.mark.asyncio
async def test_workflow_scheduled_executor_standalone_and_error_classification():
    execute_workflow = AsyncMock(return_value=('exec-9', SimpleNamespace(replies=[])))
    workflow_service = SimpleNamespace(
        get_workflow=AsyncMock(return_value={'uuid': 'wf-1'}),
        execute_workflow=execute_workflow,
    )
    ap = SimpleNamespace(workflow_service=workflow_service, platform_mgr=SimpleNamespace(bots=[]))
    executor = WorkflowScheduledExecutor(ap)

    ok = await executor.execute(_ctx({'type': 'workflow', 'workflow_uuid': 'wf-1', 'start_step_id': 'start-1'}))
    assert ok.status == 'completed'
    assert ok.result_summary == 'workflow execution exec-9'
    assert execute_workflow.await_count == 1

    # Missing workflow -> PERMANENT_INVALID
    workflow_service.get_workflow = AsyncMock(return_value=None)
    missing = await executor.execute(_ctx({'type': 'workflow', 'workflow_uuid': 'wf-404', 'start_step_id': 'start-1'}))
    assert missing.error_bucket == ErrorBucket.PERMANENT_INVALID

    # Unavailable bot -> TEMPORARY_UNAVAILABLE
    workflow_service.get_workflow = AsyncMock(return_value={'uuid': 'wf-1'})
    no_bot = await executor.execute(
        _ctx({'type': 'workflow', 'workflow_uuid': 'wf-1', 'start_step_id': 'start-1', 'bot_uuid': 'bot-missing'})
    )
    assert no_bot.error_bucket == ErrorBucket.TEMPORARY_UNAVAILABLE


@pytest.mark.asyncio
async def test_once_schedule_start_runs_at_the_wall_time_of_the_workflow_zone():
    from langbot.pkg.workflow.triggers import schedule_due, validate_triggers

    repo = _MemoryRepo()
    service = WorkflowService(SimpleNamespace(scheduler_mgr=SimpleNamespace(repository=repo)))
    trigger = {
        'type': 'schedule',
        'start': 'launch',
        'run_at': '2030-04-01T09:30',
        'bot_uuid': 'bot-1',
        'targets': [{'type': 'group', 'id': 'g-1'}],
    }
    validate_triggers([dict(trigger)])
    with pytest.raises(ValueError):
        validate_triggers([{**trigger, 'run_at': 'tomorrow'}])
    await service._reconcile_schedules(
        'ws-1',
        'wf-1',
        {'name': 'Launch', 'timezone': 'Asia/Shanghai', 'triggers': [trigger]},
    )
    (task,) = await repo.list_tasks('ws-1')
    assert task['schedule_type'] == 'once'
    # 09:30 in Shanghai is 01:30 UTC.
    assert task['run_at'].replace(tzinfo=None) == dt.datetime(2030, 4, 1, 1, 30)
    assert task['name'] == 'Launch'
    assert schedule_due(trigger, dt.datetime(2030, 4, 1, 9, 30))
    assert not schedule_due(trigger, dt.datetime(2030, 4, 1, 9, 31))


@pytest.mark.asyncio
async def test_schedules_run_inside_a_tenant_scope_on_cloud(tmp_path):
    """Cloud persistence rejects unscoped queries, and neither startup nor the engine has a request scope."""
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import create_async_engine

    from langbot.pkg.entity.persistence.schedule import ScheduledTask, ScheduledTaskRun
    from langbot.pkg.entity.persistence.user import User
    from langbot.pkg.entity.persistence.workflow import Workflow
    from langbot.pkg.entity.persistence.workspace import Workspace
    from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
    from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
    from langbot.pkg.schedule.engine import SchedulerEngine

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "cloud.db"}')
    async with engine.begin() as conn:
        for table in (User, Workspace, Workflow, ScheduledTask, ScheduledTaskRun):
            await conn.run_sync(lambda sync: table.__table__.create(sync))
        await conn.execute(
            sa.insert(Workspace).values(uuid='ws-1', instance_uuid='i', name='Workspace', slug='workspace')
        )
        await conn.execute(
            sa.insert(Workflow).values(uuid='wf-1', workspace_uuid='ws-1', name='A', graph={'nodes': [], 'edges': []})
        )
        # Execute a persisted claim, just as a scheduler worker would after claiming a run.
        await conn.execute(
            sa.insert(ScheduledTask).values(
                uuid='task-1',
                workspace_uuid='ws-1',
                owner_type='user',
                name='Schedule',
                schedule_type='once',
                action_type='workflow',
                action_spec_json={'workflow_uuid': 'wf-1'},
            )
        )
        await conn.execute(
            sa.insert(ScheduledTaskRun).values(
                uuid='run-1',
                workspace_uuid='ws-1',
                task_uuid='task-1',
                occurrence_key='test:1',
                trigger_source='schedule',
                scheduled_for=dt.datetime(2026, 1, 1),
                status='running',
            )
        )
    persistence = PersistenceManager(SimpleNamespace(), mode=PersistenceMode.CLOUD_RUNTIME)
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    warnings = []
    ap = SimpleNamespace(
        persistence_mgr=persistence,
        workspace_service=SimpleNamespace(
            list_active_execution_bindings=AsyncMock(return_value=[SimpleNamespace(workspace_uuid='ws-1')]),
            get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid='i', placement_generation=1)),
        ),
        logger=SimpleNamespace(warning=warnings.append, exception=warnings.append),
    )
    repository = SchedulerRepository(persistence)
    ap.scheduler_mgr = SchedulerEngine(repository, logger=ap.logger)
    service = ap.workflow_service = WorkflowService(ap)
    service._reconcile_schedules = AsyncMock()
    try:
        assert await service.reconcile_all_schedules() == 1

        async def load(context):
            workflow = await service.get_workflow(
                await service.execution_context_for_workspace(context.workspace_uuid), 'wf-1'
            )
            return {'status': 'completed', 'result_summary': workflow['name']}

        ap.scheduler_mgr.registry.register('workflow', load)
        ap.scheduler_mgr._complete = AsyncMock(return_value=False)
        result = await ap.scheduler_mgr.execute_run(
            {'uuid': 'run-1', 'workspace_uuid': 'ws-1', 'task_uuid': 'task-1'},
            {'uuid': 'task-1', 'action_type': 'workflow'},
        )
        assert (result.status, result.result_summary) == ('completed', 'A'), result.error_message
        assert not warnings
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    'extra',
    [
        {'bot_uuid': 'bot'},
        {'targets': [{'id': 'x'}]},
        {'start_step_id': 'step'},
        {'input_text': '  '},
        {'input_text': None, 'expected_updated_at': 'x'},
        {'input_text': None, 'sandbox_scope': 'card-1'},
    ],
)
async def test_isolated_message_does_not_accept_delivery_or_arbitrary_steps(extra):
    service = SimpleNamespace(get_workflow=AsyncMock())
    result = await WorkflowScheduledExecutor(SimpleNamespace(workflow_service=service)).execute(
        _ctx({'type': 'workflow', 'workflow_uuid': 'wf-1', 'input_text': 'work', **extra})
    )
    assert result.status_reason == 'invalid_action_spec'
    service.get_workflow.assert_not_called()


async def test_workflow_message_validates_revision_start_and_returns_only_bounded_output():
    import json
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
    from langbot.pkg.api.http.service.workflow import WorkflowExecutionFailedError
    from langbot.pkg.workflow.runtime import WorkflowRuntime

    data = {'type': 'workflow', 'workflow_uuid': 'wf-1', 'input_text': 'Draft', 'expected_updated_at': 'v1'}
    node = {'type': 'start', 'id': 'start', 'config': {'type': 'message'}}
    graph = {'nodes': [node], 'edges': [], 'settings': [{'key': 'private', 'value': 'redact-me', 'type': 'secret'}]}
    flow = {'uuid': 'wf-1', 'updated_at': 'v1', 'graph': graph}
    runtime = WorkflowRuntime(SimpleNamespace(), replies=[MessageChain([Plain(text='redact-me' + 'y' * 4100)])])
    runtime.step_count = 1
    runtime.step_summaries = [{'name': 'redact-me', 'type': 'start', 'state': 'completed'}]
    service = SimpleNamespace(
        get_workflow=AsyncMock(return_value=flow), execute_workflow=AsyncMock(return_value=('actual', runtime))
    )
    executor = WorkflowScheduledExecutor(SimpleNamespace(workflow_service=service))
    changed = await executor.execute(_ctx({**data, 'expected_updated_at': 'v0'}))
    assert changed.status_reason == 'workflow_changed'
    node['config'] = {'type': 'webhook'}
    rejected = await executor.execute(_ctx(data))
    assert rejected.status_reason == 'workflow_message_start_required'
    service.execute_workflow.assert_not_called()
    node['config'] = {'type': 'message'}
    response = await executor.execute(_ctx(data))
    result = json.loads(response.result_summary)
    assert result['truncated'] and len(result['output']) == 4000 and result['execution_uuid'] == 'actual'
    assert 'redact-me' not in response.result_summary
    call = service.execute_workflow.await_args.kwargs
    assert call['start'] == 'start' and call['trigger_type'] == 'schedule'
    assert call['message_context'].message_content == 'Draft' and call['session_id'] == 'schedule:task-1'
    service.execute_workflow.side_effect = WorkflowExecutionFailedError('failed-id', 'redact-me')
    failure = await executor.execute(_ctx(data))
    assert failure.status == 'failed' and json.loads(failure.result_summary)['execution_uuid'] == 'failed-id'
    assert 'redact-me' not in failure.result_summary
    service.execute_workflow.side_effect = TimeoutError()
    assert (await executor.execute(_ctx(data))).error_bucket == ErrorBucket.DELIVERY_UNKNOWN


@pytest.mark.parametrize('requested', [None, 'card-1'])
async def test_scheduled_workflow_only_passes_host_resolved_sandbox_scope_to_agents(monkeypatch, requested):
    from langbot.pkg.api.context import ExecutionContext
    from langbot.pkg.workflow import schedule_executor
    from langbot.pkg.workflow.agents import run_agent
    from langbot.pkg.workflow.runtime import WorkflowRuntime

    source = {'type': 'workflow', 'workflow_uuid': 'wf-1', 'input_text': 'Draft', 'sandbox_scope': requested}
    task = _ctx(source)
    graph = {'nodes': [{'id': 'start', 'type': 'start', 'config': {'type': 'message'}}], 'edges': []}
    service = SimpleNamespace(
        get_workflow=AsyncMock(return_value={'graph': graph}),
        execution_context_for_workspace=AsyncMock(
            return_value=ExecutionContext(instance_uuid='i', workspace_uuid='ws-1', placement_generation=1)
        ),
    )
    calls = []

    async def run(envelope, binding, *, adapter_context):
        calls.append(adapter_context)
        yield SimpleNamespace(content='answer')

    async def execute(context, workflow_uuid, *, runtime=None, **kwargs):
        runtime = runtime or WorkflowRuntime(context)
        await run_agent(
            app,
            runtime,
            {},
            config={'runner': {'id': 'plugin:a/b/c'}, 'runner_config': {'plugin:a/b/c': {}}},
            text='Draft',
            deliver=False,
            use_history=True,
            step_id='agent',
            processor_id='worker',
        )
        return 'execution-id', runtime

    service.execute_workflow = AsyncMock(side_effect=execute)
    app = SimpleNamespace(workflow_service=service, agent_run_orchestrator=SimpleNamespace(run=run))
    resolver = AsyncMock(return_value=SimpleNamespace(owner='owner/board', sandbox_scope='host-resolved'))
    monkeypatch.setattr(schedule_executor, 'resolve_schedule_plugin', resolver)
    executor = WorkflowScheduledExecutor(app)
    result = await executor.execute(task)
    assert result.status == 'completed'
    assert len(calls) == 1
    assert 'host-resolved' not in result.result_summary
    if requested is None:
        resolver.assert_not_awaited()
        assert '_sandbox_scope' not in calls[0]
    else:
        resolver.assert_awaited_once_with(app, task, requested)
        assert calls[0]['_sandbox_scope'] == 'host-resolved'
        resolver.side_effect = PermissionError('denied')
        denied = await executor.execute(task)
        assert denied.error_bucket == ErrorBucket.PERMISSION_DENIED
        assert service.execute_workflow.await_count == 1


@pytest.mark.asyncio
async def test_message_schedule_only_receives_the_creating_members_resolved_group():
    from dataclasses import replace

    from langbot.pkg.api.context import ExecutionContext

    action = {'type': 'workflow', 'workflow_uuid': 'wf-1', 'input_text': 'Draft', 'sandbox_group': 'reports'}
    task = replace(_ctx(action), agent_creator='schedule:member:alice')
    graph = {'nodes': [{'id': 'start', 'type': 'start', 'config': {'type': 'message'}}], 'edges': []}
    service = SimpleNamespace(
        get_workflow=AsyncMock(return_value={'graph': graph}),
        execution_context_for_workspace=AsyncMock(
            return_value=ExecutionContext(instance_uuid='i', workspace_uuid='ws-1', placement_generation=1)
        ),
        execute_workflow=AsyncMock(
            return_value=('execution', SimpleNamespace(replies=[], step_count=0, step_summaries=[]))
        ),
    )
    resolver = AsyncMock(return_value='scheduled-' + 'a' * 64)
    executor = WorkflowScheduledExecutor(SimpleNamespace(workflow_service=service), member_sandbox=resolver)
    assert (await executor.execute(task)).status == 'completed'
    resolver.assert_awaited_once_with(task, 'reports')
    assert service.execute_workflow.await_args.kwargs['runtime'].sandbox_scope == resolver.return_value
    for invalid in (replace(task, trigger_depth=1), replace(task, agent_creator='schedule:plugin:alice'), _ctx(action)):
        assert (await executor.execute(invalid)).error_bucket == ErrorBucket.PERMISSION_DENIED
    assert resolver.await_count == 1
    resolver.side_effect = PermissionError('membership removed')
    assert (await executor.execute(task)).status_reason == 'sandbox_scope_denied'
    executor.member_sandbox = None
    assert (await executor.execute(task)).status_reason == 'sandbox_scope_denied'
    assert service.execute_workflow.await_count == 1


@pytest.mark.asyncio
async def test_schedule_pinned_from_workflow_list_rejects_same_second_edits(monkeypatch):
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import create_async_engine

    from langbot.pkg.api.http.service import workflow
    from langbot.pkg.entity.persistence.base import Base
    from langbot.pkg.entity.persistence.workflow import Workflow, WorkflowVersion
    from langbot.pkg.persistence.mgr import PersistenceManager

    instant = dt.datetime(2026, 6, 1, 12)
    monkeypatch.setattr(workflow, '_utcnow', lambda: instant)
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as conn:
            # Hold both clocks still, even on slow CI workers.
            raw = await conn.get_raw_connection()
            await raw.driver_connection.create_function('current_timestamp', 0, lambda: str(instant))
            tables = [Workflow.__table__, WorkflowVersion.__table__]
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
        manager = PersistenceManager(SimpleNamespace())
        manager.db = SimpleNamespace(get_engine=lambda: engine)
        app = SimpleNamespace(persistence_mgr=manager)
        service = app.workflow_service = WorkflowService(app)
        service._reconcile_schedules = AsyncMock()
        service.execute_workflow = AsyncMock(side_effect=RuntimeError('unexpected execution'))
        graph = {'nodes': [{'id': 'start', 'type': 'start', 'name': '', 'config': {'type': 'message'}}], 'edges': []}
        await manager.execute_async(
            sa.insert(Workflow).values(uuid='wf', workspace_uuid='ws-1', name='Old', graph=graph)
        )
        for name in ('Edited', 'Old'):
            (listed,) = await service.get_workflows('ws-1')
            action = {
                'type': 'workflow',
                'workflow_uuid': 'wf',
                'input_text': 'Draft',
                'expected_updated_at': listed['updated_at'],
            }
            await service.update_workflow('ws-1', 'wf', {'name': name})
            response = await WorkflowScheduledExecutor(app).execute(_ctx(action))
            assert response.status_reason == 'workflow_changed'
            service.execute_workflow.assert_not_awaited()
            assert (await service.get_workflow('ws-1', 'wf'))['updated_at'] > listed['updated_at']
    finally:
        await engine.dispose()
