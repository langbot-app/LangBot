"""Opt-in scheduler load tests. Wall time measures cost; FakeClock controls due times."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import ExitStack
import datetime as dt
import json
import os
from pathlib import Path
import sys
import time
import tracemalloc
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.schedule import (
    ScheduledTask,
    ScheduledTaskDispatchIndex,
    ScheduledTaskRun,
    ScheduledWorkspaceCounter,
)
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository, TERMINAL_RUN_STATUSES
from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork
from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.schedule.spi import ErrorBucket, ExecutorRegistry, ScheduledExecutionResult
from tests.integration.persistence import test_postgres_multi_instance_isolation as pg

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv('LANGBOT_SCHEDULE_SOAK') != '1', reason='set LANGBOT_SCHEDULE_SOAK=1'),
]
manager_pair = pg.manager_pair


@pytest.fixture(scope='module')
def evidence(request):
    path = Path(os.getenv('LANGBOT_SCHEDULE_SOAK_EVIDENCE', '.qa/scheduled-tasks-soak/summary.json'))
    path.parent.mkdir(parents=True, exist_ok=True)
    cases = {}
    module = request.node.nodeid

    class Reports:
        def pytest_runtest_logreport(self, report):
            source, _, name = report.nodeid.partition('::')
            if source != module:
                return
            case = cases.setdefault(name, {})
            if report.failed:
                case['status'] = 'FAIL'
            elif report.skipped:
                case['status'] = 'SKIP'
            elif report.when == 'teardown':
                case.setdefault('status', 'PASS')
            statuses = [item.get('status') for item in cases.values()]
            verdict = 'PASS' if statuses.count('PASS') == 3 else 'INCOMPLETE'
            if 'FAIL' in statuses:
                verdict = 'FAIL'
            path.write_text(json.dumps({'status': verdict, 'cases': cases}, indent=2) + '\n', encoding='utf-8')

    request.config.pluginmanager.register(Reports())
    return cases


@pytest.fixture
def metrics(request, evidence):
    return evidence.setdefault(request.node.name, {})


@pytest.fixture
async def sqlite_db(tmp_path):
    # One writer connection, as in the SQLite scheduler path. PG exercises concurrent transactions.
    db = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/schedule.db', pool_size=1, max_overflow=0)
    try:
        async with db.begin() as conn:
            for table in (
                Workspace,
                ScheduledTask,
                ScheduledTaskDispatchIndex,
                ScheduledTaskRun,
                ScheduledWorkspaceCounter,
                ExecutionLeaseScope,
            ):
                await conn.run_sync(table.__table__.create)
        yield db
    finally:
        await db.dispose()


async def _workspaces(db, count):
    ids = [str(uuid.uuid4()) for _ in range(count)]
    for ws in ids:
        async with TenantUnitOfWork(db, ws) as uow:
            await uow.execute(sa.insert(Workspace).values(uuid=ws, instance_uuid=ws, name=ws, slug=ws, source='local'))
    return ids


def _scheduler(repository, clock, execute, claims, **kwargs):
    registry = ExecutorRegistry()
    registry.register('test', execute)
    return SchedulerEngine(repository, clock=clock, registry=registry, max_concurrent_claims=claims, **kwargs)


async def _verify_burst(db, expected, calls, metrics, workspaces, overflow_id=None):
    executions = Counter(calls)
    stored = Counter()
    counters = {}
    for ws in workspaces:
        async with TenantUnitOfWork(db, ws) as uow:
            query = sa.select(
                ScheduledTaskRun.task_uuid, ScheduledTaskRun.occurrence_key, ScheduledTaskRun.status
            ).where(ScheduledTaskRun.workspace_uuid == ws)
            if overflow_id is not None:
                query = query.where(ScheduledTaskRun.task_uuid != overflow_id)
            rows = (await uow.execute(query)).all()
            stored.update((row.task_uuid, row.occurrence_key) for row in rows)
            assert all(row.status == 'completed' for row in rows)
            counters[ws] = (
                await uow.execute(
                    sa.select(ScheduledWorkspaceCounter.running_count).where(
                        ScheduledWorkspaceCounter.workspace_uuid == ws
                    )
                )
            ).scalar_one()
    metrics.update(executions=executions.total(), persisted_runs=stored.total(), running_count=counters)
    assert executions == stored == Counter(expected)
    assert all(value == 0 for value in counters.values())


async def test_schedule_10k_scale_and_thundering_herd(sqlite_db, metrics):
    clock = FakeClock()
    now = clock.utc_now()
    workspaces = await _workspaces(sqlite_db, 100)
    rows, dispatch, expected = [], [], set()
    for i in range(10_000):
        task = str(uuid.uuid4())
        ws = workspaces[i % len(workspaces)]
        due = now if i < 500 else now + dt.timedelta(hours=1, seconds=i)
        rows.append(
            dict(
                uuid=task,
                workspace_uuid=ws,
                owner_type='user',
                name=task,
                action_type='test',
                action_spec_json={},
                schedule_type='once',
                run_at=due,
                next_run_at=due,
            )
        )
        dispatch.append(dict(task_uuid=task, workspace_uuid=ws, enabled=True, next_run_at=due, schedule_version=1))
        if i < 500:
            expected.add((task, f'sched:{due.isoformat()}'))
    async with sqlite_db.begin() as conn:
        await conn.execute(sa.insert(ScheduledTask), rows)
        await conn.execute(sa.insert(ScheduledTaskDispatchIndex), dispatch)
    calls = []

    def execute(ctx):
        calls.append((ctx.task_uuid, ctx.occurrence_key))
        return ScheduledExecutionResult.success()

    engine = _scheduler(SchedulerRepository(sqlite_db), clock, execute, claims=4)
    try:
        start = time.perf_counter()
        loaded = await engine.load_horizon()
        wheel = engine.wheel
        metrics.update(
            seeded=len(rows),
            loaded=loaded,
            scan_seconds=time.perf_counter() - start,
            wheel_entries=len(wheel),
            wheel_container_bytes=(
                sys.getsizeof(wheel.task_slot)
                + sys.getsizeof(wheel.slots)
                + sum(sys.getsizeof(slot) for slot in wheel.slots)
                + sum(sys.getsizeof(entry) for entry in wheel.entries())
            ),
        )
        assert loaded == len(wheel) == 500
        clock.advance(1)
        start = time.perf_counter()
        await asyncio.gather(*await engine.tick_once())
        metrics['burst_drain_seconds'] = time.perf_counter() - start
        await _verify_burst(sqlite_db, expected, calls, metrics, workspaces)
    finally:
        await engine.shutdown()


@pytest.fixture
def pg_required():
    if not os.getenv('TEST_POSTGRES_URL'):
        if os.getenv('LANGBOT_SCHEDULE_SOAK_REQUIRE_PG') == '1':
            pytest.fail('TEST_POSTGRES_URL is required for the scheduled tasks soak')
        pytest.skip('set TEST_POSTGRES_URL to run PG16 contention')


async def test_schedule_pg_multi_instance_cas_contention(metrics, pg_required, manager_pair):
    first, second, _ = manager_pair
    db = first.get_db_engine()
    async with db.connect() as conn:
        version = int(await conn.scalar(sa.text('SHOW server_version_num')))
        assert version // 10_000 == 16
        for table in (ScheduledTask, ScheduledTaskRun, ScheduledWorkspaceCounter):
            assert await conn.scalar(
                sa.text('SELECT row_security_active(CAST(:name AS regclass))'), {'name': table.__tablename__}
            )

    clock = FakeClock()
    due = clock.utc_now()
    workspaces = await _workspaces(db, 40)
    seed = SchedulerRepository(first)
    tasks = []
    for i in range(201):
        tasks.append(
            await seed.create_task(
                workspaces[i // 5 % len(workspaces)],
                name=f'task-{i}',
                action_type='test',
                action_spec_json={},
                schedule_type='once',
                run_at=due,
                next_run_at=due,
            )
        )
    overflow = tasks.pop()
    expected = {(task.uuid, f'sched:{due.isoformat()}') for task in tasks}
    claims, executed, attempts = Counter(), Counter(), Counter()

    class Contender(SchedulerRepository):
        def __init__(self, manager, instance):
            super().__init__(manager)
            self.instance = instance

        async def claim_due(self, *args, **kwargs):
            attempts[self.instance] += 1
            run = await super().claim_due(*args, **kwargs)
            if run is not None and run.status == 'running':
                claims[self.instance, run.task_uuid, run.occurrence_key] += 1
            return run

    peak, active, peak_counter = Counter(), Counter(), Counter()
    full, release = asyncio.Event(), asyncio.Event()

    def executor(instance):
        async def execute(ctx):
            executed[instance, ctx.task_uuid, ctx.occurrence_key] += 1
            ws = ctx.workspace_uuid
            active[ws] += 1
            try:
                peak[ws] = max(peak[ws], active[ws])
                async with first.tenant_uow(ws) as uow:
                    count = (await uow.execute(sa.select(ScheduledWorkspaceCounter.running_count))).scalar_one()
                peak_counter[ws] = max(peak_counter[ws], count)
                assert 1 <= count <= 5
                if ws == workspaces[0]:
                    if active[ws] == 5:
                        full.set()
                    await release.wait()
                return ScheduledExecutionResult.success()
            finally:
                active[ws] -= 1

        return execute

    engines = []
    try:
        # Deliver the same committed task snapshots to every wheel. Rotate the first claim
        # so all four hosts execute, then contend for all the other identical occurrences.
        for i, offset in enumerate((0, 2, 3, 4)):
            engine = _scheduler(Contender((first, second)[i % 2], i), clock, executor(i), 2 if i == 0 else 1)
            engines.append(engine)
            for task in tasks[offset:] + tasks[:offset]:
                await engine.on_task_changed(task)
        assert all(len(engine.wheel) == 200 for engine in engines)
        clock.advance(1)
        batches = await asyncio.gather(*(engine.tick_once() for engine in engines))
        await asyncio.wait_for(full.wait(), timeout=30)
        async with first.tenant_uow(workspaces[0]) as uow:
            assert (await uow.execute(sa.select(ScheduledWorkspaceCounter.running_count))).scalar_one() == 5
        denied = await seed.claim_due(
            overflow.workspace_uuid,
            overflow.uuid,
            overflow.schedule_version,
            due,
            max_concurrent_runs=5,
            now=clock.utc_now(),
        )
        assert (denied.status, denied.status_reason) == ('skipped', 'workspace_concurrency_limit')
        release.set()
        await asyncio.gather(*(task for batch in batches for task in batch))
        metrics.update(
            server_version_num=version,
            claim_attempts_by_instance=dict(attempts),
            wins_by_instance=dict(Counter(i for i, _, _ in claims.elements())),
            peak_executors=dict(peak),
            peak_running_count=dict(peak_counter),
        )
        assert attempts == {i: 200 for i in range(4)}
        assert claims == executed
        calls = [(task, occurrence) for _, task, occurrence in executed.elements()]
        assert max(peak.values()) == 5
        await _verify_burst(db, expected, calls, metrics, workspaces, overflow.uuid)
    finally:
        release.set()
        await asyncio.gather(*(engine.shutdown() for engine in engines))


def _rss_bytes():
    status = Path('/proc/self/status')
    if status.exists():
        return (
            int(next(line.split()[1] for line in status.read_text().splitlines() if line.startswith('VmRSS:'))) * 1024
        )
    import resource

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss if sys.platform == 'darwin' else rss * 1024


async def test_schedule_sustained_soak_and_memory_stability(sqlite_db, metrics, caplog):
    duration = int(os.getenv('LANGBOT_SCHEDULE_SOAK_SECONDS', '120'))
    assert duration >= 30, 'need warmup and at least two subsequent 10-second samples'
    ws, healthy_ws = await _workspaces(sqlite_db, 2)
    clock = FakeClock()
    repo = SchedulerRepository(sqlite_db)
    attempts = failures = retries = recoveries = deleted = alerts = 0
    backoff = 0.05
    last_failure = 0.0
    healthy_runs = 0
    failed_primary = None

    def alert(_ws, event, _details):
        nonlocal alerts
        assert event == 'circuit_open'
        alerts += 1

    def execute(ctx):
        nonlocal attempts, failures, retries, last_failure, healthy_runs, failed_primary
        if ctx.workspace_uuid == healthy_ws:
            healthy_runs += 1
            return ScheduledExecutionResult.success()
        attempts += 1
        if ctx.trigger_source == 'retry':
            retries += 1
            assert time.monotonic() - last_failure >= backoff
        # The fifth failure opens the circuit. Its already scheduled retry also fails before cooldown.
        if attempts % 40 in range(1, 7):
            failures += 1
            if ctx.trigger_source == 'schedule':
                failed_primary = ctx.occurrence_key
            last_failure = time.monotonic()
            return ScheduledExecutionResult.failure(ErrorBucket.TEMPORARY_UNAVAILABLE, reason='soak_fault')
        return ScheduledExecutionResult.success()

    engine = _scheduler(repo, clock, execute, claims=1, alert_notifier=alert)
    task = await repo.create_task(
        ws,
        name='recurring',
        schedule_type='interval',
        interval_seconds=60,
        misfire_policy='fire_once',
        next_run_at=clock.utc_now(),
        action_type='test',
        action_spec_json={},
        retry_policy_json={'max_attempts': 2, 'backoff_seconds': backoff},
    )
    await repo.create_task(
        healthy_ws,
        name='healthy',
        schedule_type='interval',
        interval_seconds=60,
        misfire_policy='fire_once',
        next_run_at=clock.utc_now(),
        action_type='test',
        action_spec_json={},
    )
    terminal = (
        sa.select(sa.func.count())
        .select_from(ScheduledTaskRun)
        .where(ScheduledTaskRun.status.in_(TERMINAL_RUN_STATUSES))
    )
    samples = metrics['samples'] = []
    start = time.monotonic()
    previous_open = False
    with ExitStack() as stack:
        if not tracemalloc.is_tracing():
            tracemalloc.start()
            stack.callback(tracemalloc.stop)
        try:
            while time.monotonic() - start < duration:
                # Accelerate calendar intervals and breaker cooldown only. Backoff and soak duration use wall time.
                clock.advance(300 if previous_open else 60)
                previous_healthy = healthy_runs
                failed_primary = None
                await asyncio.gather(*await engine.tick_once())
                assert healthy_runs == previous_healthy + 1, 'healthy recurring cursor stopped firing'
                if failed_primary is not None:
                    retry_status = sa.select(ScheduledTaskRun.status).where(
                        ScheduledTaskRun.task_uuid == task.uuid,
                        ScheduledTaskRun.occurrence_key == f'{failed_primary}:retry:2',
                    )
                    async with asyncio.timeout(10):
                        while True:
                            async with sqlite_db.connect() as conn:
                                if await conn.scalar(retry_status) in TERMINAL_RUN_STATUSES:
                                    break
                            await asyncio.sleep(backoff)
                await asyncio.gather(*list(engine._in_flight))
                state = await repo.get_task(ws, task.uuid)
                if previous_open and state.circuit_state == 'closed':
                    recoveries += 1
                previous_open = state.circuit_state == 'open'
                # Retain two logical minutes, independent of the requested wall duration.
                cutoff = clock.utc_now() - dt.timedelta(minutes=2)
                deleted += await repo.cleanup_terminal_runs(ws, cutoff)
                deleted += await repo.cleanup_terminal_runs(healthy_ws, cutoff)
                elapsed = time.monotonic() - start
                if elapsed >= 10 * (len(samples) + 1):
                    async with sqlite_db.connect() as conn:
                        rows = await conn.scalar(terminal)
                    current, peak = tracemalloc.get_traced_memory()
                    samples.append(
                        dict(
                            seconds=elapsed,
                            traced_bytes=current,
                            peak_bytes=peak,
                            rss_bytes=_rss_bytes(),
                            wheel=len(engine.wheel),
                            in_flight=len(engine._in_flight),
                            terminal_rows=rows,
                            attempts=attempts,
                        )
                    )
                    assert samples[-1]['wheel'] == 2 and samples[-1]['in_flight'] == 0
                    assert rows <= 9
            metrics.update(
                duration_seconds=time.monotonic() - start,
                attempts=attempts,
                healthy_runs=healthy_runs,
                failures=failures,
                retries=retries,
                circuit_alerts=alerts,
                recoveries=recoveries,
                deleted_rows=deleted,
            )
            assert not [record for record in caplog.records if record.levelno >= 40]
            assert retries and alerts and recoveries and deleted
            assert len(samples) >= 3 and all(b['attempts'] > a['attempts'] for a, b in zip(samples, samples[1:]))
            # Growth budgets are measured from the first post-warmup sample, including all later samples.
            for field, budget in [('traced_bytes', 8 << 20), ('rss_bytes', 32 << 20)]:
                assert max(s[field] for s in samples) - samples[0][field] <= budget, field
            async with sqlite_db.connect() as conn:
                unexpected = await conn.scalar(
                    sa.select(sa.func.count())
                    .select_from(ScheduledTaskRun)
                    .where(ScheduledTaskRun.status == 'failed', ScheduledTaskRun.status_reason != 'soak_fault')
                )
                assert unexpected == 0
                assert (await conn.execute(sa.select(ScheduledWorkspaceCounter.running_count))).scalars().all() == [
                    0,
                    0,
                ]
        finally:
            await engine.shutdown()
