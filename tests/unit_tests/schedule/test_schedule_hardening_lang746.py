"""Regression tests for the scheduled-task review fixes merged into the workflow branch."""

from __future__ import annotations

import asyncio
import datetime as dt
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.entity.errors.schedule import ScheduleChanged
from langbot.pkg.entity.persistence import agent_run, monitoring, skill, user  # noqa: F401
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.schedule import ScheduledWorkspaceCounter
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork
from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.schedule.reconciler import WorkflowScheduleReconciler
from langbot.pkg.schedule.spi import ErrorBucket, ExecutorRegistry, ScheduledExecutionResult
from langbot.pkg.utils import execution_lease
from langbot.pkg.workflow.triggers import every_as_cron, next_every_slot, schedule_due

pytestmark = pytest.mark.asyncio
WORKSPACE = '00000000-0000-0000-0000-00000000000a'


def _agent_action():
    return {'type': 'agent', 'agent_uuid': 'agent', 'prompt_template': 'hello'}


async def _repository():
    # Scope registrations are cached per process; each test has a fresh database.
    execution_lease._scope_written_at.clear()
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            sa.insert(Workspace).values(uuid=WORKSPACE, instance_uuid='instance', name='Workspace', slug='workspace')
        )
    return engine, SchedulerRepository(engine)


async def _task(repository, **values):
    data = dict(
        name='task',
        schedule_type='interval',
        interval_seconds=3600,
        action_type='agent',
        action_spec_json=_agent_action(),
        next_run_at=dt.datetime(2026, 1, 1),
    )
    data.update(values)
    return await repository.create_task(WORKSPACE, **data)


async def test_running_rows_use_the_host_lease_and_register_its_scope():
    engine, repository = await _repository()
    try:
        task = await _task(repository)
        run = await repository.trigger_task(WORKSPACE, task.uuid)
        assert run.execution_owner_id == execution_lease.OWNER_ID
        async with engine.connect() as connection:
            owners = (await connection.execute(sa.select(ExecutionLeaseScope.owner_id))).scalars().all()
        assert execution_lease.OWNER_ID in owners
        await repository.complete_run(WORKSPACE, run.uuid, 'completed')

        claimed = await repository.claim_due(
            WORKSPACE,
            task.uuid,
            (await repository.get_task(WORKSPACE, task.uuid)).schedule_version,
            task.next_run_at,
            now=task.next_run_at,
        )
        assert (claimed.status, claimed.execution_owner_id) == ('running', execution_lease.OWNER_ID)
    finally:
        await engine.dispose()


async def test_resume_re_enables_a_completed_once_task():
    engine, repository = await _repository()
    try:
        task = await _task(repository, schedule_type='once', interval_seconds=None, run_at=dt.datetime(2026, 1, 1))
        await repository.claim_due(WORKSPACE, task.uuid, task.schedule_version, task.next_run_at, next_run_at=None)
        finished = await repository.get_task(WORKSPACE, task.uuid)
        assert (finished.status, finished.enabled) == ('completed', False)
        resumed = await repository.resume_task(
            WORKSPACE, task.uuid, next_run_at=dt.datetime(2030, 1, 1), run_at=dt.datetime(2030, 1, 1)
        )
        assert (resumed.status, resumed.enabled, resumed.next_run_at) == ('active', True, dt.datetime(2030, 1, 1))
    finally:
        await engine.dispose()


async def test_retry_of_a_paused_task_is_dropped_but_a_completed_once_task_still_retries():
    engine, repository = await _repository()
    try:
        task = await _task(repository)
        retry = await repository.schedule_retry(
            WORKSPACE, task.uuid, scheduled_for=dt.datetime(2026, 1, 1), attempt=2, occurrence_key='o:retry:2'
        )
        await repository.pause_task(WORKSPACE, task.uuid)
        assert await repository.claim_retry(WORKSPACE, retry.uuid) is None
        assert (await repository.get_run(WORKSPACE, task.uuid, retry.uuid)).status == 'skipped'

        once = await _task(repository, schedule_type='once', interval_seconds=None, run_at=dt.datetime(2026, 1, 1))
        await repository.claim_due(WORKSPACE, once.uuid, once.schedule_version, once.next_run_at, next_run_at=None)
        retry = await repository.schedule_retry(
            WORKSPACE, once.uuid, scheduled_for=dt.datetime(2026, 1, 1), attempt=2, occurrence_key='once:retry:2'
        )
        claimed = await repository.claim_retry(WORKSPACE, retry.uuid)
        assert claimed is not None and claimed.status == 'running'
        assert claimed.execution_owner_id == execution_lease.OWNER_ID
    finally:
        await engine.dispose()


async def test_skipped_manual_trigger_notifies_the_wheel_about_the_new_version():
    engine, repository = await _repository()
    notified = []
    repository.register_after_commit(lambda task: notified.append(task.schedule_version))
    try:
        task = await _task(repository)
        async with engine.begin() as connection:
            await connection.execute(
                sa.insert(ScheduledWorkspaceCounter).values(workspace_uuid=WORKSPACE, running_count=5)
            )
        notified.clear()
        skipped = await repository.trigger_task(WORKSPACE, task.uuid)
        assert (skipped.status, skipped.trigger_source) == ('skipped', 'manual')
        assert notified == [(await repository.get_task(WORKSPACE, task.uuid)).schedule_version]
    finally:
        await engine.dispose()


async def test_user_cancel_stops_the_action_and_suppresses_retry():
    engine, repository = await _repository()
    started = asyncio.Event()

    async def slow(_context):
        started.set()
        await asyncio.sleep(30)
        return ScheduledExecutionResult.success()

    registry = ExecutorRegistry()
    registry.register('agent', slow)
    scheduler = SchedulerEngine(repository, clock=FakeClock(dt.datetime(2026, 1, 1)), registry=registry)
    try:
        task = await _task(repository, retry_policy_json={'max_attempts': 3, 'backoff_seconds': 0})
        run = await repository.trigger_task(WORKSPACE, task.uuid)
        worker = scheduler.start_run(run, task)
        await asyncio.wait_for(started.wait(), 5)
        assert await repository.cancel_run(WORKSPACE, task.uuid, run.uuid) is not None
        assert scheduler.cancel_run(run.uuid) is True
        result = await asyncio.wait_for(worker, 5)
        assert result.status == 'cancelled'
        runs = await repository.list_runs(WORKSPACE, task.uuid)
        assert [(item.uuid, item.status) for item in runs] == [(run.uuid, 'cancelled')]
    finally:
        await scheduler.shutdown()
        await engine.dispose()


async def test_completion_after_cancel_does_not_schedule_a_retry():
    engine, repository = await _repository()
    registry = ExecutorRegistry()
    registry.register('agent', lambda _: ScheduledExecutionResult.failure(ErrorBucket.TEMPORARY_UNAVAILABLE))
    scheduler = SchedulerEngine(repository, clock=FakeClock(dt.datetime(2026, 1, 1)), registry=registry)
    try:
        task = await _task(repository, retry_policy_json={'max_attempts': 3, 'backoff_seconds': 60})
        run = await repository.trigger_task(WORKSPACE, task.uuid)
        await repository.cancel_run(WORKSPACE, task.uuid, run.uuid)
        await scheduler.execute_run(run, task)
        runs = await repository.list_runs(WORKSPACE, task.uuid)
        assert [item.status for item in runs] == ['cancelled']
    finally:
        await scheduler.shutdown()
        await engine.dispose()


@pytest.mark.parametrize('source', ['manual', 'retry'])
async def test_cancelled_claim_does_not_dispatch_an_action(source):
    engine, repository = await _repository()
    registry = ExecutorRegistry()
    calls = []
    release_lookup = asyncio.Event()

    async def execute(context):
        calls.append(context.run_uuid)
        return ScheduledExecutionResult.failure(ErrorBucket.TEMPORARY_UNAVAILABLE)

    registry.register('agent', execute)
    scheduler = SchedulerEngine(repository, clock=FakeClock(dt.datetime(2026, 1, 1)), registry=registry)
    try:
        task = await _task(repository, retry_policy_json={'max_attempts': 3, 'backoff_seconds': 60})
        if source == 'retry':
            run = await repository.schedule_retry(
                WORKSPACE, task.uuid, scheduled_for=scheduler.clock.utc_now(), attempt=2, occurrence_key='test:retry:2'
            )
            # Pause the worker after it claims the retry, before it registers the action.
            lookup_started = asyncio.get_running_loop().create_future()
            get_task = repository.get_task

            async def delayed_lookup(*args, **kwargs):
                repository.get_task = get_task
                lookup_started.set_result(asyncio.current_task())
                await release_lookup.wait()
                return await get_task(*args, **kwargs)

            repository.get_task = delayed_lookup
            await scheduler.load_horizon()
            worker = await asyncio.wait_for(lookup_started, 5)
            assert (await repository.get_run(WORKSPACE, task.uuid, run.uuid)).status == 'running'
        else:
            run = await repository.trigger_task(WORKSPACE, task.uuid)
            worker = None

        row = await repository.cancel_run(WORKSPACE, task.uuid, run.uuid)
        assert row is not None and row.status == 'cancelled'
        assert scheduler.cancel_run(run.uuid) is False
        if worker is None:
            result = await scheduler.execute_run(run, task)
        else:
            release_lookup.set()
            result = await asyncio.wait_for(worker, 5)

        assert calls == []
        assert result.status == 'cancelled' and result.status_reason == 'user_cancelled'
        runs = await repository.list_runs(WORKSPACE, task.uuid)
        assert [(item.uuid, item.status, item.finished_at) for item in runs] == [
            (row.uuid, 'cancelled', row.finished_at)
        ]
        assert (await repository.get_task(WORKSPACE, task.uuid)).consecutive_failures == 0
        async with engine.connect() as connection:
            count = (await connection.execute(sa.select(ScheduledWorkspaceCounter.running_count))).scalar_one()
        assert count == 0
    finally:
        release_lookup.set()
        await scheduler.shutdown()
        await engine.dispose()


def _service(repository, scheduler=None):
    app = SimpleNamespace(
        persistence_mgr=repository.engine,
        instance_config=SimpleNamespace(data={}),
        deployment=SimpleNamespace(mode='local'),
        scheduler_mgr=scheduler or SimpleNamespace(repository=repository),
    )
    return ScheduleService(app)


async def test_update_rejects_scheduler_owned_fields_and_keeps_retry_policy():
    engine, repository = await _repository()
    service = _service(repository)
    try:
        created = await service.create(
            WORKSPACE,
            {
                'name': 'n',
                'schedule_type': 'interval',
                'interval_seconds': 600,
                'retry_policy': {'max_attempts': 2},
                'action_spec': _agent_action(),
            },
        )
        assert created['retry_policy_json']['max_attempts'] == 2
        for field in ('status', 'owner_type', 'schedule_version', 'circuit_state', 'workspace_uuid'):
            with pytest.raises(ValueError, match='unsupported schedule fields'):
                await service.update(WORKSPACE, created['uuid'], {field: 'x'})
        with pytest.raises(ValueError, match='unsupported schedule fields'):
            await service.create(WORKSPACE, {'name': 'x', 'status': 'paused', 'action_spec': _agent_action()})
        with pytest.raises(ValueError, match='unsupported schedule fields'):
            await service.create(WORKSPACE, {'name': 'x', 'owner_type': 'plugin', 'action_spec': _agent_action()})
        # The WebUI marks its own tasks as user-owned; that stays accepted.
        mine = await service.create(
            WORKSPACE,
            {
                'name': 'ui',
                'owner_type': 'user',
                'schedule_type': 'interval',
                'interval_seconds': 600,
                'action_spec': _agent_action(),
            },
        )
        assert mine['owner_type'] == 'user'
        updated = await service.update(WORKSPACE, created['uuid'], {'interval_seconds': 1200})
        assert updated['interval_seconds'] == 1200
        assert updated['retry_policy_json']['max_attempts'] == 2
        assert updated['owner_type'] == 'user'
    finally:
        await engine.dispose()


def _plugin_request():
    return RequestContext(
        instance_uuid='instance',
        placement_generation=1,
        request_id='request',
        auth_type='plugin',
        principal=PrincipalContext(PrincipalType.PLUGIN, installation_uuid='mine'),
        workspace=WorkspaceContext(WORKSPACE, None, None, frozenset()),
    )


@pytest.mark.parametrize('closed', ['archived', 'exhausted'])
async def test_keyed_trigger_recovers_retained_receipt_after_schedule_closes(closed):
    engine, repository = await _repository()
    launches = []
    service = _service(
        repository, SimpleNamespace(repository=repository, start_run=lambda run, _: launches.append(run.uuid))
    )
    caller = _plugin_request()
    other = replace(caller, principal=replace(caller.principal, installation_uuid='other'))
    try:
        task = await _task(repository, schedule_type='once', interval_seconds=None, run_at=dt.datetime(2026, 1, 1))
        first = await service.trigger_schedule(caller, task.uuid, idempotency_key='report')
        await repository.complete_run(WORKSPACE, first['uuid'], 'completed')
        if closed == 'archived':
            await service.archive_schedule(caller, task.uuid)
        else:
            claimed = await repository.claim_due(
                WORKSPACE, task.uuid, task.schedule_version, task.next_run_at, now=task.next_run_at, next_run_at=None
            )
            assert claimed.status == 'running'

        assert await service.trigger_schedule(caller, task.uuid, idempotency_key='new') is None
        assert await service.trigger_schedule(other, task.uuid, idempotency_key='report') is None
        assert await service.trigger_schedule(caller, task.uuid) is None
        replay = await service.trigger_schedule(caller, task.uuid, idempotency_key='report')
        assert replay is not None and (replay['uuid'], replay['status']) == (first['uuid'], 'completed')
        assert await repository.cleanup_terminal_runs(WORKSPACE, dt.datetime.max) == 1
        assert await service.trigger_schedule(caller, task.uuid, idempotency_key='report') is None
        assert launches == [first['uuid']]
    finally:
        await engine.dispose()


async def test_plugin_caller_cannot_schedule_another_plugins_handler():
    engine, repository = await _repository()
    service = _service(repository)
    try:
        base = {'name': 'p', 'schedule_type': 'interval', 'interval_seconds': 600}
        action = {'type': 'plugin_handler', 'handler_key': 'h', 'payload': {}}
        with pytest.raises(PermissionError):
            await service.create(
                _plugin_request(), {**base, 'action_spec': {**action, 'installation_uuid': 'someone-else'}}
            )
        own = await service.create(_plugin_request(), {**base, 'action_spec': {**action, 'installation_uuid': 'mine'}})
        with pytest.raises(PermissionError):
            await service.update(
                _plugin_request(), own['uuid'], {'action_spec': {**action, 'installation_uuid': 'someone-else'}}
            )
    finally:
        await engine.dispose()


async def test_manual_trigger_returns_while_the_run_continues_in_background():
    engine, repository = await _repository()
    release = asyncio.Event()

    async def wait(_context):
        await release.wait()
        return ScheduledExecutionResult.success()

    registry = ExecutorRegistry()
    registry.register('agent', wait)
    scheduler = SchedulerEngine(repository, clock=FakeClock(dt.datetime(2026, 1, 1)), registry=registry)
    service = _service(repository, scheduler)
    try:
        created = await service.create(
            WORKSPACE,
            {'name': 'n', 'schedule_type': 'interval', 'interval_seconds': 600, 'action_spec': _agent_action()},
        )
        run = await asyncio.wait_for(service.trigger(WORKSPACE, created['uuid']), 5)
        assert run['status'] == 'running'
        release.set()
        for _ in range(100):
            if (await repository.get_run(WORKSPACE, created['uuid'], run['uuid'])).status != 'running':
                break
            await asyncio.sleep(0.02)
        assert (await repository.get_run(WORKSPACE, created['uuid'], run['uuid'])).status == 'completed'
    finally:
        await scheduler.shutdown()
        await engine.dispose()


@pytest.mark.parametrize('every', [1, 2, 5, 15, 30, 60, 120, 180, 300, 360, 420, 720, 1440])
def test_every_as_cron_matches_the_legacy_minute_of_day_rule(every):
    from langbot.pkg.workflow.triggers import cron_matches

    cron = every_as_cron(every)
    assert cron is not None
    start = dt.datetime(2026, 3, 1)
    for minute in range(0, 1440 * 2, 1):
        moment = start + dt.timedelta(minutes=minute)
        assert cron_matches(cron, moment) == schedule_due({'every': every}, moment), (every, moment)


def test_unrepresentable_every_falls_back_to_the_next_grid_slot():
    assert every_as_cron(45) is None
    after = dt.datetime(2026, 3, 1, 1, 10, tzinfo=dt.timezone.utc)
    # Asia/Shanghai is UTC+8: 09:10 local, next multiple of 45 min is 09:45 local.
    slot = next_every_slot(45, 'Asia/Shanghai', after)
    assert slot == dt.datetime(2026, 3, 1, 1, 45, tzinfo=dt.timezone.utc)
    late = dt.datetime(2026, 3, 1, 15, 50, tzinfo=dt.timezone.utc)  # 23:50 local
    assert next_every_slot(45, 'Asia/Shanghai', late) == dt.datetime(2026, 3, 1, 16, 0, tzinfo=dt.timezone.utc)


@pytest.mark.parametrize(
    'zone, after, expected',
    [
        # Spring skips 02:15, but 03:00 is on the 45-minute grid.
        ('America/New_York', '2026-03-08T06:50Z', '2026-03-08T07:00Z'),
        # Both sides of a repeated hour must find its second 01:30.
        ('America/New_York', '2026-11-01T05:55Z', '2026-11-01T06:30Z'),
        ('America/New_York', '2026-11-01T06:15Z', '2026-11-01T06:30Z'),
        # Lord Howe turns its clocks back by half an hour.
        ('Australia/Lord_Howe', '2026-04-04T14:55Z', '2026-04-04T15:00Z'),
    ],
)
async def test_first_interval_slot_across_clock_changes(zone, after, expected):
    slot = next_every_slot(45, zone, dt.datetime.fromisoformat(after))
    assert slot == dt.datetime.fromisoformat(expected)


@pytest.mark.parametrize('pause', [True, False])
async def test_restoring_a_workflow_start_clears_its_archive_but_keeps_a_manual_pause(pause):
    engine, repository = await _repository()
    reconciler = WorkflowScheduleReconciler(repository)
    node = {'start_step_id': 's', 'schedule_type': 'cron', 'cron_expression': '0 9 * * *'}
    try:
        (first,) = await reconciler.reconcile_workflow(WORKSPACE, 'wf', [node])
        if pause:
            await repository.pause_task(WORKSPACE, first.uuid)
        await reconciler.reconcile_workflow(WORKSPACE, 'wf', [])
        assert await repository.list_tasks(WORKSPACE) == []

        await reconciler.reconcile_workflow(WORKSPACE, 'wf', [node])
        (restored,) = await repository.list_tasks(WORKSPACE)
        assert restored.uuid == first.uuid
        assert restored.archived_at is None and restored.archive_reason is None
        assert restored.enabled and restored.manual_paused is pause
        assert restored.status == ('paused' if pause else 'active')
        assert (restored.next_run_at is None) is pause
        if pause:
            due = dt.datetime(2030, 1, 1, 9)
            await repository.resume_task(WORKSPACE, restored.uuid, next_run_at=due)
            resumed = await repository.get_task(WORKSPACE, restored.uuid)
            assert resumed.status == 'active' and not resumed.manual_paused and resumed.next_run_at == due
    finally:
        await engine.dispose()


@pytest.mark.parametrize('pause', [True, False])
@pytest.mark.parametrize('overlap', [False, True])
async def test_workflow_rename_preserves_a_concurrent_schedule_toggle(monkeypatch, pause, overlap):
    engine, repository = await _repository()
    reconciler = WorkflowScheduleReconciler(repository)
    node = {'start_step_id': 's', 'schedule_type': 'cron', 'cron_expression': '0 9 * * *'}
    try:
        (task,) = await reconciler.reconcile_workflow(WORKSPACE, 'wf', [node])
        if not pause:
            await repository.pause_task(WORKSPACE, task.uuid)
        due = dt.datetime(2099, 1, 1, 9)

        async def toggle():
            if pause:
                await repository.pause_task(WORKSPACE, task.uuid)
            else:
                await repository.resume_task(WORKSPACE, task.uuid, next_run_at=due)

        if overlap:
            read = repository.list_tasks

            async def toggle_after_snapshot(*args, **kwargs):
                snapshot = await read(*args, **kwargs)
                await toggle()
                return snapshot

            monkeypatch.setattr(repository, 'list_tasks', toggle_after_snapshot)
        else:
            await toggle()
        await reconciler.reconcile_workflow(WORKSPACE, 'wf', [{**node, 'name': 'Renamed'}])
        saved = await repository.get_task(WORKSPACE, task.uuid)
        assert saved.name == 'Renamed'
        assert saved.manual_paused is pause
        assert saved.status == ('paused' if pause else 'active')
        assert saved.next_run_at == (None if pause else due)
        ready = await repository.horizon_scan(dt.datetime.max)
        assert [row['task_uuid'] for row in ready] == ([] if pause else [task.uuid])
    finally:
        await engine.dispose()


@pytest.mark.parametrize('winner', ['newer_revision', 'removed_start', 'second_toggle'])
async def test_workflow_projection_does_not_overwrite_a_newer_winner(monkeypatch, winner):
    engine, repository = await _repository()
    reconciler = WorkflowScheduleReconciler(repository)
    node = {'start_step_id': 's', 'name': 'Original', 'schedule_type': 'cron', 'cron_expression': '0 9 * * *'}
    try:
        (task,) = await reconciler.reconcile_workflow(WORKSPACE, 'wf', [node], source_revision=1)
        update = repository.update_task
        attempts = []

        async def intervene(workspace, task_uuid, values, **kwargs):
            attempts.append(kwargs.get('expected_version'))
            if winner == 'newer_revision':
                await update(workspace, task_uuid, name='Newest', source_revision=3)
            elif winner == 'removed_start':
                await update(workspace, task_uuid, status='archived', enabled=False, next_run_at=None)
            elif len(attempts) == 1:
                await update(workspace, task_uuid, status='paused', manual_paused=True, next_run_at=None)
            else:
                await update(workspace, task_uuid, status='active', manual_paused=False, next_run_at=task.next_run_at)
            return await update(workspace, task_uuid, values, **kwargs)

        monkeypatch.setattr(repository, 'update_task', intervene)
        rename = reconciler.reconcile_workflow(WORKSPACE, 'wf', [{**node, 'name': 'Late'}], source_revision=2)
        if winner == 'newer_revision':
            (newest,) = await rename
            assert newest.source_revision == 3 and newest.name == 'Newest'
        else:
            with pytest.raises(ScheduleChanged):
                await rename
            saved = await repository.get_task(WORKSPACE, task.uuid)
            assert saved.name == 'Original'
            assert saved.status == ('archived' if winner == 'removed_start' else 'active')
        assert attempts == ([1, 2] if winner == 'second_toggle' else [1])
    finally:
        await engine.dispose()


async def test_reprojecting_an_unchanged_interval_keeps_its_pending_occurrence():
    engine, repository = await _repository()
    reconciler = WorkflowScheduleReconciler(repository)
    node = {'start_step_id': 's', 'name': 'wf', 'schedule_type': 'interval', 'interval_seconds': 2700}
    try:
        (first,) = await reconciler.reconcile_workflow(WORKSPACE, 'wf-1', [node])
        pending = first.next_run_at
        (again,) = await reconciler.reconcile_workflow(WORKSPACE, 'wf-1', [{**node, 'name': 'renamed'}])
        assert again.next_run_at == pending
        (changed,) = await reconciler.reconcile_workflow(WORKSPACE, 'wf-1', [{**node, 'interval_seconds': 3600}])
        assert changed.interval_seconds == 3600
    finally:
        await engine.dispose()


async def test_delivery_normalizes_text_components_into_a_platform_chain():
    from langbot.pkg.platform.schedule_delivery import normalize_message_chain
    from langbot_plugin.api.entities.builtin.platform import message as platform_message

    for raw in (
        {'type': 'text', 'text': 'hi'},
        [{'type': 'text', 'text': 'hi'}],
        'hi',
        [{'type': 'Plain', 'text': 'hi'}],
    ):
        chain = platform_message.MessageChain.model_validate(normalize_message_chain(raw))
        assert str(chain) == 'hi'


async def test_workspace_timezone_defaults_new_schedules_and_rejects_unknown_zones():
    from langbot.pkg.api.application.auxiliary import timezone_get, timezone_update, Timezone
    from langbot.pkg.i18n.workspace import set_workspace_timezone

    engine, repository = await _repository()

    @asynccontextmanager
    async def tenant_uow(workspace_uuid):
        async with TenantUnitOfWork(engine, workspace_uuid) as uow:
            yield uow

    persistence = SimpleNamespace(tenant_uow=tenant_uow, get_db_engine=lambda: engine)
    app = SimpleNamespace(
        persistence_mgr=persistence,
        instance_config=SimpleNamespace(data={}),
        deployment=SimpleNamespace(mode='local'),
        scheduler_mgr=SimpleNamespace(repository=repository),
    )
    context = SimpleNamespace(workspace_uuid=WORKSPACE)
    try:
        assert await timezone_get(app, context, None) == {'timezone': 'UTC', 'configured': False}
        with pytest.raises(ValueError):
            await set_workspace_timezone(app, WORKSPACE, 'Mars/Olympus')
        assert (await timezone_update(app, context, Timezone(timezone='Asia/Shanghai')))['timezone'] == 'Asia/Shanghai'
        assert await timezone_get(app, context, None) == {'timezone': 'Asia/Shanghai', 'configured': True}
        service = ScheduleService(app)
        created = await service.create(
            WORKSPACE,
            {'name': 'n', 'schedule_type': 'interval', 'interval_seconds': 600, 'action_spec': _agent_action()},
        )
        assert created['timezone'] == 'Asia/Shanghai'
        explicit = await service.create(
            WORKSPACE,
            {
                'name': 'm',
                'schedule_type': 'interval',
                'interval_seconds': 600,
                'timezone': 'Europe/London',
                'action_spec': _agent_action(),
            },
        )
        assert explicit['timezone'] == 'Europe/London'
    finally:
        await engine.dispose()
