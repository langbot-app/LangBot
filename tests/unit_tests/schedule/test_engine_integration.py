from __future__ import annotations

import ast
import asyncio
import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.entity.persistence import agent_run, monitoring, user  # noqa: F401
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.schedule import (
    ScheduledTaskRun,
    ScheduledWorkspaceCounter,
)
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.persistence.tenant_uow import TenantScopeRequiredError
from langbot.pkg.platform.schedule_executor import BotMessageScheduledExecutor
from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.schedule.spi import ErrorBucket, ExecutorRegistry, ScheduledExecutionResult


pytestmark = pytest.mark.asyncio
WORKSPACE = '00000000-0000-0000-0000-00000000000a'


async def _repository():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            sa.insert(Workspace).values(uuid=WORKSPACE, instance_uuid='instance', name='Workspace', slug='workspace')
        )
    return engine, SchedulerRepository(engine)


async def _task(repository, **values):
    return await repository.create_task(
        WORKSPACE,
        name='scheduled task',
        schedule_type='cron',
        cron_expression='0 9 * * *',
        timezone='UTC',
        action_type='test',
        action_spec_json={},
        next_run_at=dt.datetime(2026, 1, 1, 9),
        concurrency_policy='allow',
        **values,
    )


@pytest.mark.parametrize('status, run_id', [('completed', 'agent-1'), ('failed', 'agent-2'), ('completed', None)])
async def test_engine_persists_agent_run_link_once(status, run_id):
    engine, repository = await _repository()
    registry = ExecutorRegistry()
    registry.register('test', lambda _: ScheduledExecutionResult(status=status, agent_run_id=run_id))
    try:
        task = await _task(repository)
        clock = FakeClock(dt.datetime(2026, 1, 1, 9))
        scheduler = SchedulerEngine(repository, clock=clock, registry=registry)
        await scheduler.on_task_changed(task)
        clock.advance(1)
        await asyncio.gather(*await scheduler.tick_once())
        [run] = await repository.list_runs(WORKSPACE, task.uuid)
        assert run.status == status
        assert run.agent_run_id == run_id
        await repository.complete_run(WORKSPACE, run.uuid, 'completed', agent_run_id='late')
        [stored] = await repository.list_runs(WORKSPACE, task.uuid)
        assert stored.agent_run_id == run_id
    finally:
        await engine.dispose()


async def test_engine_uses_parser_for_cron_cursor_and_skips_misfires():
    engine, repository = await _repository()
    calls = []
    registry = ExecutorRegistry()
    registry.register('test', lambda context: calls.append(context) or ScheduledExecutionResult.success())
    try:
        task = await _task(repository, remaining_runs=2)
        clock = FakeClock(dt.datetime(2026, 1, 1, 9))
        scheduler = SchedulerEngine(repository, clock=clock, registry=registry)
        await scheduler.on_task_changed(task)
        clock.advance(1)
        await asyncio.gather(*await scheduler.tick_once())
        stored = await repository.get_task(WORKSPACE, task.uuid)
        assert stored.next_run_at == dt.datetime(2026, 1, 2, 9)
        assert len(calls) == 1

        late_task = await _task(repository, owner_key='late', remaining_runs=2)
        late_clock = FakeClock(dt.datetime(2026, 1, 1, 9, 5))
        late_scheduler = SchedulerEngine(repository, clock=late_clock, registry=registry)
        await late_scheduler.on_task_changed(late_task)
        late_clock.advance(1)
        await asyncio.gather(*await late_scheduler.tick_once())
        late_run = await repository.get_task(WORKSPACE, late_task.uuid)
        assert len(calls) == 1
        assert late_run.last_run_status == 'misfired'
        assert late_run.schedule_version == late_task.schedule_version + 1
    finally:
        await engine.dispose()


async def test_cloud_runtime_bot_message_is_scoped_to_the_scheduled_workspace():
    engine, _ = await _repository()
    other_workspace = '00000000-0000-0000-0000-00000000000b'
    bots = {WORKSPACE: 'bot-a', other_workspace: 'bot-b'}
    message = [{'type': 'Plain', 'text': 'scheduled message'}]
    try:
        async with engine.begin() as connection:
            await connection.execute(
                sa.insert(Workspace).values(
                    uuid=other_workspace,
                    instance_uuid='instance',
                    name='Other workspace',
                    slug='other',
                    source='cloud_projection',
                )
            )
            await connection.execute(
                sa.insert(Bot),
                [
                    {
                        'uuid': bot_uuid,
                        'workspace_uuid': workspace_uuid,
                        'name': bot_uuid,
                        'description': '',
                        'adapter': 'http_bot',
                        'adapter_config': {},
                        'enable': True,
                    }
                    for workspace_uuid, bot_uuid in bots.items()
                ],
            )

        persistence = PersistenceManager(SimpleNamespace(), mode=PersistenceMode.CLOUD_RUNTIME)
        persistence.db = SimpleNamespace(get_engine=lambda: engine)
        send_message = AsyncMock()
        runtime_bot = SimpleNamespace(adapter=SimpleNamespace(send_message=send_message))
        ap = SimpleNamespace(
            persistence_mgr=persistence,
            platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=runtime_bot)),
        )
        ap.bot_service = BotService(ap)
        repository = SchedulerRepository(persistence)
        clock = FakeClock(dt.datetime(2026, 1, 1, 9))
        scheduler = SchedulerEngine(repository, clock=clock)
        scheduler.registry.register('bot_message', BotMessageScheduledExecutor(ap))

        for workspace_uuid, bot_uuid, expected in (
            (WORKSPACE, bots[WORKSPACE], ('completed', None)),
            (other_workspace, bots[other_workspace], ('completed', None)),
            (other_workspace, bots[WORKSPACE], ('failed', 'bot_not_found')),
        ):
            task = await repository.create_task(
                workspace_uuid,
                name='Scheduled bot message',
                schedule_type='interval',
                interval_seconds=86400,
                next_run_at=clock.utc_now(),
                action_type='bot_message',
                action_spec_json={
                    'type': 'bot_message',
                    'bot_uuid': bot_uuid,
                    'target': {'target_type': 'person', 'target_id': workspace_uuid},
                    'message_chain': message,
                },
            )
            await scheduler.on_task_changed(task)
            clock.advance(1)
            await asyncio.gather(*await scheduler.tick_once())
            [run] = await repository.list_runs(workspace_uuid, task.uuid)
            assert (run.status, run.status_reason) == expected, run.error_message

        assert [
            (target_type, target_id, delivered.model_dump())
            for target_type, target_id, delivered in (call.args for call in send_message.await_args_list)
        ] == [('person', WORKSPACE, message), ('person', other_workspace, message)]
        with pytest.raises(TenantScopeRequiredError):
            await persistence.execute_async(sa.select(Bot.uuid))
    finally:
        await engine.dispose()


async def test_skipped_claim_does_not_consume_remaining_runs():
    engine, repository = await _repository()
    try:
        task = await _task(
            repository, remaining_runs=2, circuit_state='open', circuit_open_until=dt.datetime(2026, 1, 1, 10)
        )
        run = await repository.claim_due(
            WORKSPACE,
            task.uuid,
            task.schedule_version,
            task.next_run_at,
            now=dt.datetime(2026, 1, 1, 9),
            next_run_at=dt.datetime(2026, 1, 2, 9),
        )
        assert run.status == 'skipped'
        after_skip = await repository.get_task(WORKSPACE, task.uuid)
        assert after_skip.remaining_runs == 2
        assert after_skip.schedule_version == task.schedule_version + 1
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    'schedule, seconds',
    [
        ({'schedule_type': 'interval', 'interval_seconds': 60}, 60),
        ({'schedule_type': 'cron', 'cron_expression': '*/2 * * * *'}, 120),
    ],
)
async def test_skipped_final_run_returns_on_the_next_scheduled_tick(schedule, seconds):
    engine, repository = await _repository()
    due = dt.datetime(2026, 1, 1, 9)
    clock = FakeClock(due - dt.timedelta(seconds=1))
    calls = []
    registry = ExecutorRegistry()
    registry.register('test', lambda _: calls.append(clock.utc_now()) or ScheduledExecutionResult.success())
    try:
        task = await repository.create_task(
            WORKSPACE,
            name='limited schedule',
            action_type='test',
            next_run_at=due,
            remaining_runs=1,
            circuit_state='open',
            circuit_open_until=due + dt.timedelta(seconds=30),
            **schedule,
        )
        scheduler = SchedulerEngine(repository, clock=clock, registry=registry)
        await scheduler.on_task_changed(task)
        clock.advance(1)
        await asyncio.gather(*await scheduler.tick_once())
        [skip] = await repository.list_runs(WORKSPACE, task.uuid)
        assert (skip.status, skip.status_reason) == ('skipped', 'circuit_open')
        assert calls == []
        stored = await repository.get_task(WORKSPACE, task.uuid)
        next_due = due + dt.timedelta(seconds=seconds)
        assert stored.status == 'active' and stored.enabled
        assert stored.remaining_runs == 1
        assert stored.next_run_at == next_due

        assert await scheduler.load_horizon() == 1
        clock.advance(seconds)
        await asyncio.gather(*await scheduler.tick_once())
        assert calls == [next_due]
        stored = await repository.get_task(WORKSPACE, task.uuid)
        assert stored.status == 'completed' and not stored.enabled
        assert stored.remaining_runs == 0
        assert stored.next_run_at is None
        assert await scheduler.load_horizon() == 0
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    'policy, reason', [('forbid', 'task_concurrency_limit'), ('allow', 'workspace_concurrency_limit')]
)
async def test_concurrency_skip_keeps_final_interval_without_a_supplied_cursor(policy, reason):
    engine, repository = await _repository()
    due = dt.datetime(2026, 1, 1, 9)
    try:
        task = await repository.create_task(
            WORKSPACE,
            name='limited interval',
            action_type='test',
            schedule_type='interval',
            interval_seconds=60,
            concurrency_policy=policy,
            next_run_at=due,
            remaining_runs=2,
        )
        first = await repository.claim_due(WORKSPACE, task.uuid, task.schedule_version, due, now=due)
        assert first.status == 'running'
        second = due + dt.timedelta(minutes=1)
        skip = await repository.claim_due(
            WORKSPACE, task.uuid, task.schedule_version + 1, second, now=second, max_concurrent_runs=1
        )
        assert (skip.status, skip.status_reason) == ('skipped', reason)
        stored = await repository.get_task(WORKSPACE, task.uuid)
        assert stored.enabled and stored.remaining_runs == 1
        assert stored.next_run_at == due + dt.timedelta(minutes=2)
    finally:
        await engine.dispose()


@pytest.mark.parametrize('cursor', [{}, {'next_run_at': dt.datetime(2026, 1, 2, 9)}])
async def test_final_misfire_consumes_the_last_run(cursor):
    engine, repository = await _repository()
    try:
        task = await _task(repository, remaining_runs=1)
        run = await repository.claim_due(
            WORKSPACE,
            task.uuid,
            task.schedule_version,
            task.next_run_at,
            now=dt.datetime(2026, 1, 1, 9, 5),
            **cursor,
        )
        assert run.status == 'misfired'
        stored = await repository.get_task(WORKSPACE, task.uuid)
        assert stored.status == 'completed' and not stored.enabled
        assert stored.remaining_runs == 0
        assert stored.next_run_at is None
    finally:
        await engine.dispose()


@pytest.mark.parametrize('retry_succeeds', [True, False])
async def test_temporary_failure_schedules_bounded_retry_without_moving_primary_cursor(retry_succeeds):
    engine, repository = await _repository()
    attempts = []
    registry = ExecutorRegistry()

    async def execute(context):
        attempts.append((context.attempt, context.trigger_source))
        if context.attempt == 1 or not retry_succeeds:
            return ScheduledExecutionResult.failure(ErrorBucket.TEMPORARY_UNAVAILABLE)
        return ScheduledExecutionResult.success()

    registry.register('test', execute)
    try:
        task = await _task(repository, retry_policy_json={'max_attempts': 2, 'backoff_seconds': 0}, remaining_runs=2)
        clock = FakeClock(dt.datetime(2026, 1, 1, 9))
        scheduler = SchedulerEngine(repository, clock=clock, registry=registry)
        run = await repository.claim_due(
            WORKSPACE,
            task.uuid,
            task.schedule_version,
            task.next_run_at,
            now=clock.utc_now(),
            next_run_at=dt.datetime(2026, 1, 2, 9),
        )
        await scheduler.execute_run(run, task)
        # Zero backoff dispatches a worker before execute_run returns. Join its
        # completion write before inspecting attempts and the next occurrence.
        await asyncio.wait_for(asyncio.gather(*scheduler._in_flight), timeout=10)
        assert attempts == [(1, 'schedule'), (2, 'retry')]
        runs = await repository.list_runs(WORKSPACE, task.uuid)
        assert sorted((row.attempt, row.status) for row in runs) == [
            (1, 'failed'),
            (2, 'completed' if retry_succeeds else 'failed'),
        ]
        stored = await repository.get_task(WORKSPACE, task.uuid)
        assert stored.next_run_at == dt.datetime(2026, 1, 2, 9)
        assert stored.remaining_runs == 1
    finally:
        await scheduler.shutdown() if 'scheduler' in locals() else None
        await engine.dispose()


async def test_shutdown_cancellation_is_interrupted_and_releases_counter():
    engine, repository = await _repository()
    started = asyncio.Event()
    release = asyncio.Event()
    registry = ExecutorRegistry()

    async def execute(_context):
        started.set()
        await release.wait()
        return ScheduledExecutionResult.success()

    registry.register('test', execute)
    try:
        task = await _task(repository, remaining_runs=2)
        run = await repository.claim_due(
            WORKSPACE, task.uuid, task.schedule_version, task.next_run_at, now=dt.datetime(2026, 1, 1, 9)
        )
        scheduler = SchedulerEngine(repository, registry=registry)
        execution = asyncio.create_task(scheduler.execute_run(run, task))
        await started.wait()
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution
        async with engine.connect() as connection:
            stored = (
                (await connection.execute(sa.select(ScheduledTaskRun).where(ScheduledTaskRun.uuid == run.uuid)))
                .mappings()
                .one()
            )
            counter = (
                (
                    await connection.execute(
                        sa.select(ScheduledWorkspaceCounter).where(
                            ScheduledWorkspaceCounter.workspace_uuid == WORKSPACE
                        )
                    )
                )
                .mappings()
                .one()
            )
        assert stored['status'] == 'interrupted'
        assert stored['status_reason'] == 'host_shutdown'
        assert stored['error_bucket'] == 'delivery_unknown'
        assert counter['running_count'] == 0
    finally:
        await engine.dispose()


async def test_start_waits_for_readiness_inside_background_loop():
    engine, repository = await _repository()
    try:
        scheduler = SchedulerEngine(repository, startup_timeout_seconds=30)
        await scheduler.start()
        assert scheduler._loop_task is not None
        assert not scheduler._ready.is_set()
        await scheduler.shutdown()
    finally:
        await engine.dispose()


def test_schedule_package_has_no_business_or_dialect_imports():
    root = Path(__file__).parents[3] / 'src' / 'langbot' / 'pkg' / 'schedule'
    forbidden = ('pkg.agent', 'pkg.workflow', 'pkg.pipeline', 'pkg.plugin', 'pkg.platform', 'pkg.box', 'pkg.core.app')
    for path in root.glob('*.py'):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ''
                assert not module.startswith(forbidden), (path, module)
                assert not any(alias.name.startswith('sqlite_') for alias in node.names), (path, module)
            elif isinstance(node, ast.Import):
                assert not any(name.startswith(forbidden) for name in (a.name for a in node.names)), path
            elif isinstance(node, ast.Attribute) and node.attr == 'name':
                source = ast.unparse(node.value)
                assert 'dialect' not in source, (path, source)


async def test_alert_notifier_runs_only_for_first_circuit_open_transition():
    notifications = []

    class Repository:
        def __init__(self):
            self.calls = 0

        async def complete_run(self, *_args, **_kwargs):
            self.calls += 1
            return SimpleNamespace(circuit_opened=self.calls == 1)

    repository = Repository()
    scheduler = SchedulerEngine(repository, alert_notifier=lambda *args: notifications.append(args))
    run = SimpleNamespace(uuid='run', workspace_uuid=WORKSPACE)
    result = ScheduledExecutionResult.failure(ErrorBucket.PERMANENT_INVALID)
    await scheduler._complete(WORKSPACE, run, result)
    await scheduler._complete(WORKSPACE, run, result)
    assert len(notifications) == 1
    assert notifications[0][1] == 'circuit_open'
