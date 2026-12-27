import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.schedule import (
    ScheduledTask,
    ScheduledTaskDispatchIndex,
    ScheduledTaskRun,
    ScheduledTaskRunTarget,
    ScheduledWorkspaceCounter,
)
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.schedule.spi import ErrorBucket, ExecutorRegistry, ScheduledExecutionResult

pytestmark = pytest.mark.asyncio
NOW = dt.datetime(2026, 1, 1)


async def test_loop_retries_initial_scan_and_failed_wheel_tick(monkeypatch, caplog):
    scanned = AsyncMock(side_effect=[OSError('db unavailable'), []])
    scheduler = SchedulerEngine(SimpleNamespace(horizon_scan=scanned), clock=FakeClock(NOW))
    advanced = asyncio.Event()

    fail_then_advance = Mock(side_effect=[RuntimeError('tick failed'), None])

    def advance_or_fail():
        fail_then_advance()
        advanced.set()
        return []

    monkeypatch.setattr(scheduler.wheel, 'advance', advance_or_fail)
    await scheduler.set_ready()
    await scheduler.start()
    try:
        await asyncio.wait_for(advanced.wait(), 6)
        assert scanned.await_count == 2
        assert not scheduler._loop_task.done()
        failures = [record for record in caplog.records if record.message == 'scheduler tick failed']
        assert [record.backoff_seconds for record in failures] == [1, 2]
    finally:
        await scheduler.shutdown()


async def test_shutdown_awaits_rebuild_cleanup():
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def scan(_horizon):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    scheduler = SchedulerEngine(SimpleNamespace(horizon_scan=scan))
    scheduler._schedule_rebuild()
    await started.wait()
    await scheduler.shutdown()
    assert scheduler._rebuild_task.cancelled()
    assert cleaned.is_set()


async def test_fast_workspace_executes_while_sixteen_agent_runs_are_blocked():
    slow_started = asyncio.Event()
    fast_finished = asyncio.Event()
    release = asyncio.Event()
    active_agents = 0

    async def execute(context):
        nonlocal active_agents
        if context.action_type == 'agent':
            active_agents += 1
            if active_agents == 16:
                slow_started.set()
            await release.wait()
        else:
            fast_finished.set()
        return ScheduledExecutionResult.success()

    registry = ExecutorRegistry()
    registry.register('agent', execute)
    registry.register('bot_message', execute)

    def get_task(workspace, _uuid):
        return {
            'action_type': 'bot_message' if workspace == 'fast' else 'agent',
            'schedule_type': 'once',
            'run_at': NOW,
        }

    def claim(workspace, task_uuid, *_args, **_kwargs):
        return {'status': 'running', 'workspace_uuid': workspace, 'task_uuid': task_uuid}

    clock = FakeClock(NOW)
    scheduler = SchedulerEngine(SimpleNamespace(get_task=get_task, claim_due=claim), registry=registry, clock=clock)
    try:
        for i in range(16):
            await scheduler.on_task_changed({'uuid': str(i), 'workspace_uuid': 'slow', 'next_run_at': NOW})
        clock.advance(1)
        await scheduler.tick_once()
        await asyncio.wait_for(slow_started.wait(), 2)
        await scheduler.on_task_changed({'uuid': 'fast', 'workspace_uuid': 'fast', 'next_run_at': clock.utc_now()})
        clock.advance(1)
        await scheduler.tick_once()
        await asyncio.wait_for(fast_finished.wait(), 2)
    finally:
        release.set()
        await scheduler.shutdown()


async def test_herd_has_bounded_workers_and_execution_concurrency():
    clock = FakeClock(NOW)
    saturated = asyncio.Event()
    release = asyncio.Event()
    seen = set()
    active = peak = 0

    async def execute(context):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 3:
            saturated.set()
        await release.wait()
        seen.add(context.task_uuid)
        active -= 1
        return ScheduledExecutionResult.success()

    registry = ExecutorRegistry()
    registry.register('test', execute)
    repository = SimpleNamespace(
        claim_due=lambda ws, task, *args, **kwargs: {'workspace_uuid': ws, 'task_uuid': task, 'status': 'running'},
        get_task=lambda *_: {'action_type': 'test', 'schedule_type': 'once', 'run_at': NOW},
    )
    scheduler = SchedulerEngine(
        repository, clock=clock, registry=registry, max_concurrent_claims=2, max_concurrent_executions=3
    )
    for i in range(10_000):
        await scheduler.on_task_changed({'uuid': str(i), 'workspace_uuid': 'ws', 'next_run_at': NOW})
    clock.advance(1)
    try:
        workers = await scheduler.tick_once()
        await asyncio.wait_for(saturated.wait(), 2)
        assert len(workers) <= 5
        assert sum(task.get_name().startswith('scheduled-claim-') for task in asyncio.all_tasks()) <= 5
        release.set()
        await asyncio.gather(*workers)
        assert len(seen) == 10_000
        assert peak == 3
    finally:
        release.set()
        await scheduler.shutdown()


async def test_dispatch_limits_repository_work_separately_from_actions():
    clock = FakeClock(NOW)
    registry = ExecutorRegistry()
    actions = asyncio.Barrier(4)
    busy = peak = 0
    finished = []

    async def access(result):
        nonlocal busy, peak
        busy += 1
        peak = max(peak, busy)
        try:
            await asyncio.sleep(0)
            return result
        finally:
            busy -= 1

    async def get_task(*_):
        task = await access({'action_type': 'test', 'schedule_type': 'once', 'run_at': NOW})
        clock.advance(1)
        return task

    async def claim(workspace, key, *_args, now, **_kwargs):
        assert now == clock.utc_now()
        return await access({'workspace_uuid': workspace, 'task_uuid': key, 'uuid': key, 'status': 'running'})

    async def execute(_context):
        # Four actions can make progress even with only one database slot.
        await actions.wait()
        return ScheduledExecutionResult.success()

    async def complete(_workspace, run_uuid, status, **kwargs):
        await access(None)
        finished.append((run_uuid, status))

    registry.register('test', execute)
    repository = SimpleNamespace(get_task=get_task, claim_due=claim, complete_run=complete)
    engine = SchedulerEngine(
        repository, clock=clock, registry=registry, max_concurrent_claims=1, max_concurrent_executions=4
    )
    try:
        for i in range(12):
            await engine.on_task_changed({'uuid': str(i), 'workspace_uuid': 'ws', 'next_run_at': NOW})
        clock.advance(1)
        async with asyncio.timeout(5):
            await asyncio.gather(*await engine.tick_once())
        assert sorted(finished) == sorted((str(i), 'completed') for i in range(12))
        assert peak == 1
    finally:
        await engine.shutdown(drain_timeout=0)


async def test_shutdown_joins_the_single_write_of_an_already_finished_action():
    entered = asyncio.Event()
    release = asyncio.Event()
    writes = []

    async def finish(_workspace, _run, status, **kwargs):
        entered.set()
        await release.wait()
        writes.append(status)

    registry = ExecutorRegistry()
    registry.register('test', lambda ctx: ScheduledExecutionResult.success())
    engine = SchedulerEngine(SimpleNamespace(complete_run=finish), registry=registry)
    worker = engine.start_run({'uuid': 'finished', 'workspace_uuid': 'ws'}, {'action_type': 'test'})
    await asyncio.wait_for(entered.wait(), 2)
    shutdown = asyncio.create_task(engine.shutdown(drain_timeout=0))
    try:
        async with asyncio.timeout(2):
            while not worker.cancelling():
                await asyncio.sleep(0)
        assert not shutdown.done()
    finally:
        release.set()
        await shutdown
    assert writes == ['completed']


async def test_shutdown_interrupts_claim_waiting_for_execution_slot():
    clock = FakeClock(NOW)
    both_claimed = asyncio.Event()
    claimed = []
    completed = {}

    def claim(workspace, task_uuid, *_args, **_kwargs):
        claimed.append(task_uuid)
        if len(claimed) == 2:
            both_claimed.set()
        return {'workspace_uuid': workspace, 'task_uuid': task_uuid, 'uuid': task_uuid, 'status': 'running'}

    def complete(_workspace, run_uuid, status, **kwargs):
        completed[run_uuid] = (status, kwargs['status_reason'])

    registry = ExecutorRegistry()
    registry.register('test', lambda _: asyncio.Event().wait())
    scheduler = SchedulerEngine(
        SimpleNamespace(
            get_task=lambda *_: {'action_type': 'test', 'schedule_type': 'once', 'run_at': NOW},
            claim_due=claim,
            complete_run=complete,
        ),
        clock=clock,
        registry=registry,
        max_concurrent_executions=1,
    )
    try:
        for task_uuid in ('first', 'waiting'):
            await scheduler.on_task_changed({'uuid': task_uuid, 'workspace_uuid': 'ws', 'next_run_at': NOW})
        clock.advance(1)
        await scheduler.tick_once()
        await asyncio.wait_for(both_claimed.wait(), 2)
    finally:
        await scheduler.shutdown(drain_timeout=0)
    assert completed == dict.fromkeys(('first', 'waiting'), ('interrupted', 'host_shutdown'))


async def test_restart_recovers_retry_after_backoff_once(tmp_path):
    uri = f'sqlite+aiosqlite:///{tmp_path / "scheduler.db"}'
    engine = create_async_engine(uri)
    repository = SchedulerRepository(engine)
    clock = FakeClock(NOW)
    registry = ExecutorRegistry()
    registry.register('agent', lambda _: ScheduledExecutionResult.failure(ErrorBucket.TEMPORARY_UNAVAILABLE))
    first = SchedulerEngine(repository, clock=clock, registry=registry)
    try:
        async with engine.begin() as connection:
            for table in (
                Workspace,
                ScheduledTask,
                ScheduledTaskRun,
                ScheduledTaskRunTarget,
                ScheduledWorkspaceCounter,
                ScheduledTaskDispatchIndex,
                ExecutionLeaseScope,
            ):
                await connection.run_sync(table.__table__.create)
            await connection.execute(sa.insert(Workspace).values(uuid='ws', instance_uuid='i', name='W', slug='w'))
        task = await repository.create_task(
            'ws',
            name='once',
            schedule_type='once',
            run_at=NOW,
            next_run_at=NOW,
            action_type='agent',
            action_spec_json={},
            retry_policy_json={'max_attempts': 2, 'backoff_seconds': 60},
        )
        clock.advance(1)
        await asyncio.gather(*await first.tick_once())
        assert (await repository.get_task('ws', task.uuid)).next_run_at is None
        assert {run.status for run in await repository.list_runs('ws', task.uuid)} == {'failed', 'retry_scheduled'}
    finally:
        await first.shutdown()
        await engine.dispose()

    engine = create_async_engine(uri)
    repository = SchedulerRepository(engine)
    calls = []
    registry = ExecutorRegistry()
    registry.register(
        'agent', lambda ctx: calls.append((ctx.run_uuid, ctx.attempt)) or ScheduledExecutionResult.success()
    )
    restored = SchedulerEngine(repository, clock=clock, registry=registry)
    try:
        await restored.load_horizon()
        assert not restored._in_flight
        clock.advance(60)
        (retry,) = await repository.list_due_retries(clock.utc_now())
        await restored.load_horizon()
        await asyncio.gather(*restored._in_flight)
        await restored.load_horizon()
        assert calls == [(retry[2], 2)]
        assert await repository.claim_retry('ws', retry[2]) is None
        assert (await repository.get_run('ws', task.uuid, retry[2])).status == 'completed'
        async with engine.connect() as connection:
            assert await connection.scalar(sa.select(ScheduledWorkspaceCounter.running_count)) == 0
    finally:
        await restored.shutdown()
        await engine.dispose()


async def test_horizon_paginates_equal_due_times_into_wheel():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    repository = SchedulerRepository(engine)
    scheduler = SchedulerEngine(repository, clock=FakeClock(NOW))
    rows = [
        dict(task_uuid=f'task-{i:04}', workspace_uuid='ws', enabled=True, next_run_at=NOW, schedule_version=1)
        for i in range(2001)
    ]
    try:
        async with engine.begin() as connection:
            await connection.run_sync(ScheduledTaskDispatchIndex.__table__.create)
            await connection.run_sync(ScheduledTaskRun.__table__.create)
            await connection.execute(sa.insert(ScheduledTaskDispatchIndex), rows[::-1])
        assert len(await repository.horizon_scan(NOW, limit=100)) == 100
        assert await scheduler.load_horizon() == len(rows)
        assert {entry.task_uuid for entry in scheduler.wheel.entries()} == {row['task_uuid'] for row in rows}
    finally:
        await scheduler.shutdown()
        await engine.dispose()
