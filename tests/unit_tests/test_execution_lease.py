import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence import user, workspace  # noqa: F401
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.monitoring import MonitoringError, MonitoringMessage
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork
from langbot.pkg.utils import execution_lease
from langbot.pkg.utils.execution_lease import (
    FOREIGN_SCOPE_RETRY_SECONDS,
    INTERRUPTED_REASON,
    LEASE_SECONDS,
    OWNER_ID,
    TICK_SECONDS,
    _check_workspace,
    _workspace_uow,
    host_execution_lease,
    maintain_execution_leases,
    reconcile_execution_leases,
    register_execution_scope,
    run_execution_lease_tick,
    terminal_run_outcome,
)
from langbot.pkg.workspace.errors import (
    WorkspaceExecutionUnavailableError,
    WorkspaceGenerationMismatchError,
    WorkspaceInvariantError,
    WorkspaceNotFoundError,
)


@pytest.mark.asyncio
async def test_host_lease_reaping_preserves_live_and_external_work():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    now = datetime.datetime(2026, 10, 10)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for name, owner, expiry, status, queue in (
            ('dead', 'dead-host', -1, 'running', None),
            ('other-tenant', 'dead-host', -1, 'running', None),
            ('ours', 'live-host', 30, 'running', None),
            ('other', 'other-host', 30, 'running', None),
            ('done', 'dead-host', -1, 'completed', None),
            ('legacy', None, None, 'running', None),
            ('remote', 'dead-host', -1, 'running', 'remote'),
        ):
            await conn.execute(
                sa.insert(AgentRun).values(
                    run_id=name,
                    runner_id='runner',
                    workspace_id='other-workspace' if name == 'other-tenant' else 'workspace',
                    status=status,
                    queue_name=queue,
                    execution_owner_id=owner,
                    execution_lease_expires_at=now + datetime.timedelta(seconds=expiry) if expiry else None,
                )
            )
        await conn.execute(
            sa.insert(MonitoringMessage).values(
                id='pipeline',
                workspace_uuid='workspace',
                timestamp=now,
                bot_id='bot',
                bot_name='bot',
                pipeline_id='pipeline',
                pipeline_name='pipeline',
                message_content='hello',
                session_id='session',
                status='pending',
                level='info',
                execution_owner_id='dead-host',
                execution_lease_expires_at=now - datetime.timedelta(seconds=1),
            )
        )
    assert await reconcile_execution_leases(engine, 'workspace', now=now, owner_id='live-host') == 2
    assert await reconcile_execution_leases(engine, 'workspace', now=now, owner_id='live-host') == 0
    async with engine.connect() as conn:
        rows = {r['run_id']: r for r in (await conn.execute(sa.select(AgentRun))).mappings()}
        assert rows['dead']['status'] == 'failed'
        assert rows['dead']['status_reason']
        assert rows['dead']['finished_at'] == now
        assert rows['ours']['execution_lease_expires_at'] == now + datetime.timedelta(seconds=120)
        for key in ('ours', 'other', 'legacy', 'remote', 'other-tenant'):
            assert rows[key]['status'] == 'running'
        assert rows['done']['status'] == 'completed'
        assert (await conn.execute(sa.select(MonitoringMessage.status))).scalar_one() == 'error'
        assert (await conn.execute(sa.select(sa.func.count()).select_from(MonitoringError))).scalar_one() == 1
    await engine.dispose()


@pytest.fixture(autouse=True)
def _clear_scope_caches():
    execution_lease._scope_written_at.clear()
    execution_lease._scope_used_at.clear()
    try:
        yield
    finally:
        execution_lease._scope_written_at.clear()
        execution_lease._scope_used_at.clear()


async def _create_sqlite_engine():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine


def _make_persistence_mgr(engine) -> PersistenceManager:
    mgr = PersistenceManager(SimpleNamespace())
    mgr.db = SimpleNamespace(engine=engine, get_engine=lambda: engine)
    return mgr


def test_host_execution_lease_returns_owner_and_naive_utc_expiry() -> None:
    before = execution_lease._utc_now()
    lease = host_execution_lease()
    after = execution_lease._utc_now()

    assert lease['execution_owner_id'] == OWNER_ID
    expires_at = lease['execution_lease_expires_at']
    assert expires_at.tzinfo is None
    assert before + datetime.timedelta(seconds=LEASE_SECONDS - 1) <= expires_at
    assert expires_at <= after + datetime.timedelta(seconds=LEASE_SECONDS + 1)


@pytest.mark.asyncio
async def test_check_workspace_classifies_ok_gone_foreign_and_propagates_unexpected() -> None:
    async def ok_binding(workspace_uuid: str):
        return SimpleNamespace(workspace_uuid=workspace_uuid)

    ap_ok = SimpleNamespace(workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(side_effect=ok_binding)))
    assert await _check_workspace(ap_ok, 'ws-ok') == 'ok'
    ap_ok.workspace_service.get_execution_binding.assert_awaited_once_with('ws-ok')

    ap_gone = SimpleNamespace(
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(side_effect=WorkspaceNotFoundError('gone')))
    )
    assert await _check_workspace(ap_gone, 'ws-gone') == 'gone'

    for exc in (
        WorkspaceExecutionUnavailableError('fenced elsewhere'),
        WorkspaceGenerationMismatchError('stale generation'),
        WorkspaceInvariantError('bad tenant invariant'),
    ):
        ap_foreign = SimpleNamespace(
            workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(side_effect=exc))
        )
        assert await _check_workspace(ap_foreign, 'ws-foreign') == 'foreign'

    ap_boom = SimpleNamespace(
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(side_effect=RuntimeError('db offline')))
    )
    with pytest.raises(RuntimeError, match='db offline'):
        await _check_workspace(ap_boom, 'ws-boom')


@pytest.mark.asyncio
async def test_workspace_uow_selects_persistence_mgr_or_direct_uow_and_reconciles() -> None:
    engine = await _create_sqlite_engine()
    try:
        direct_uow = _workspace_uow(engine, 'ws-direct')
        assert isinstance(direct_uow, TenantUnitOfWork)

        mgr = _make_persistence_mgr(engine)
        delegated_uow = _workspace_uow(engine, 'ws-mgr', persistence_mgr=mgr)
        assert isinstance(delegated_uow, TenantUnitOfWork)

        now = datetime.datetime(2026, 11, 29, 12, 0, 0)
        async with engine.begin() as conn:
            await conn.execute(
                sa.insert(AgentRun).values(
                    run_id='run-via-mgr',
                    runner_id='runner',
                    workspace_id='ws-mgr',
                    status='running',
                    execution_owner_id='dead-host',
                    execution_lease_expires_at=now - datetime.timedelta(seconds=5),
                )
            )
        reaped = await reconcile_execution_leases(engine, 'ws-mgr', now=now, owner_id='live-host', persistence_mgr=mgr)
        assert reaped == 1

        failing_mgr = SimpleNamespace(tenant_uow=MagicMock(side_effect=RuntimeError('uow unavailable')))
        with pytest.raises(RuntimeError, match='uow unavailable'):
            await reconcile_execution_leases(
                engine,
                'ws-mgr',
                now=now,
                owner_id='live-host',
                persistence_mgr=failing_mgr,
            )
        failing_mgr.tenant_uow.assert_called_once_with('ws-mgr')
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_register_execution_scope_deduplicates_within_tick_and_upserts_after_tick(monkeypatch) -> None:
    engine = await _create_sqlite_engine()
    now = datetime.datetime(2026, 11, 29, 12, 0, 0)
    clock = [100.0]
    monkeypatch.setattr(execution_lease.time, 'monotonic', lambda: clock[0])
    try:
        await register_execution_scope(engine, None, now=now, owner_id='host-a')
        await register_execution_scope(engine, '', now=now, owner_id='host-a')
        async with engine.connect() as conn:
            assert (await conn.execute(sa.select(sa.func.count()).select_from(ExecutionLeaseScope))).scalar_one() == 0

        await register_execution_scope(engine, 'ws-1', now=now, owner_id='host-a')
        clock[0] = 100.0 + TICK_SECONDS - 1
        await register_execution_scope(engine, 'ws-1', now=now, owner_id='host-a')
        async with engine.connect() as conn:
            row = (await conn.execute(sa.select(ExecutionLeaseScope))).one()
        assert (row.owner_id, row.workspace_uuid, row.generation) == ('host-a', 'ws-1', 0)

        clock[0] = 100.0 + TICK_SECONDS + 1
        later = now + datetime.timedelta(seconds=TICK_SECONDS + 1)
        await register_execution_scope(engine, 'ws-1', now=later, owner_id='host-a')
        async with engine.connect() as conn:
            row = (await conn.execute(sa.select(ExecutionLeaseScope))).one()
        assert row.generation == 1
        assert row.expires_at == later + datetime.timedelta(seconds=LEASE_SECONDS)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_run_execution_lease_tick_exercises_real_check_workspace_for_ok_gone_and_foreign(monkeypatch) -> None:
    engine = await _create_sqlite_engine()
    mgr = _make_persistence_mgr(engine)
    now = datetime.datetime(2026, 11, 29, 12, 0, 0)
    expired_at = now - datetime.timedelta(seconds=10)
    notified: list[str] = []
    monkeypatch.setattr(execution_lease.inflight_hub, 'notify', lambda ws: notified.append(ws))

    async def get_execution_binding(workspace_uuid: str):
        if workspace_uuid == 'ws-ok':
            return SimpleNamespace(workspace_uuid=workspace_uuid)
        if workspace_uuid == 'ws-gone':
            raise WorkspaceNotFoundError(workspace_uuid)
        if workspace_uuid == 'ws-foreign':
            raise WorkspaceExecutionUnavailableError(workspace_uuid)
        raise AssertionError(f'Unexpected workspace {workspace_uuid}')

    ap = SimpleNamespace(workspace_service=SimpleNamespace(get_execution_binding=get_execution_binding))

    try:
        async with engine.begin() as conn:
            for ws in ('ws-ok', 'ws-gone', 'ws-foreign'):
                await conn.execute(
                    sa.insert(ExecutionLeaseScope).values(
                        owner_id='dead-host',
                        workspace_uuid=ws,
                        expires_at=expired_at,
                        generation=0,
                    )
                )
            for run_id, ws in (('run-ok', 'ws-ok'), ('run-gone', 'ws-gone'), ('run-foreign', 'ws-foreign')):
                await conn.execute(
                    sa.insert(AgentRun).values(
                        run_id=run_id,
                        runner_id='runner',
                        workspace_id=ws,
                        status='running',
                        execution_owner_id='dead-host',
                        execution_lease_expires_at=expired_at,
                    )
                )

        reaped = await run_execution_lease_tick(
            engine,
            now=now,
            owner_id='live-host',
            check_workspace=lambda ws: _check_workspace(ap, ws),
            persistence_mgr=mgr,
        )
        assert reaped == 1
        assert notified == ['ws-ok']

        async with engine.connect() as conn:
            runs = {r['run_id']: r for r in (await conn.execute(sa.select(AgentRun))).mappings()}
            scopes = {r['workspace_uuid']: r for r in (await conn.execute(sa.select(ExecutionLeaseScope))).mappings()}

        assert runs['run-ok']['status'] == 'failed'
        assert runs['run-ok']['status_reason'] == INTERRUPTED_REASON
        assert runs['run-gone']['status'] == 'running'
        assert runs['run-foreign']['status'] == 'running'

        assert 'ws-ok' not in scopes
        assert 'ws-gone' not in scopes
        assert 'ws-foreign' in scopes
        assert scopes['ws-foreign']['expires_at'] == now + datetime.timedelta(seconds=FOREIGN_SCOPE_RETRY_SECONDS)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_run_execution_lease_tick_manages_own_scope_lifetime_and_cache_eviction(monkeypatch) -> None:
    engine = await _create_sqlite_engine()
    now = datetime.datetime(2026, 11, 29, 12, 0, 0)
    clock = [500.0]
    monkeypatch.setattr(execution_lease.time, 'monotonic', lambda: clock[0])

    try:
        # Register two own scopes: ws-recent (used recently, no rows yet) and ws-idle (stale, no rows).
        await register_execution_scope(engine, 'ws-recent', now=now, owner_id='live-host')
        await register_execution_scope(engine, 'ws-idle', now=now, owner_id='live-host')
        # Also seed a stale cache entry whose DB row was deleted externally.
        execution_lease._scope_written_at[('live-host', 'ws-vanished')] = 100.0
        execution_lease._scope_used_at[('live-host', 'ws-vanished')] = 100.0
        execution_lease._scope_used_at[('live-host', 'ws-idle')] = clock[0] - LEASE_SECONDS - 5

        # Add an expired dead-host scope whose run is still unexpired -> scope must be kept.
        async with engine.begin() as conn:
            await conn.execute(
                sa.insert(ExecutionLeaseScope).values(
                    owner_id='slow-host',
                    workspace_uuid='ws-still-live',
                    expires_at=now - datetime.timedelta(seconds=1),
                    generation=0,
                )
            )
            await conn.execute(
                sa.insert(AgentRun).values(
                    run_id='still-live-run',
                    runner_id='runner',
                    workspace_id='ws-still-live',
                    status='running',
                    execution_owner_id='slow-host',
                    execution_lease_expires_at=now + datetime.timedelta(seconds=30),
                )
            )

        reaped = await run_execution_lease_tick(engine, now=now, owner_id='live-host')
        assert reaped == 0

        async with engine.connect() as conn:
            scopes = {
                (r['owner_id'], r['workspace_uuid']): r
                for r in (await conn.execute(sa.select(ExecutionLeaseScope))).mappings()
            }

        assert ('live-host', 'ws-recent') in scopes
        assert ('live-host', 'ws-idle') not in scopes
        assert ('slow-host', 'ws-still-live') in scopes
        assert ('live-host', 'ws-vanished') not in execution_lease._scope_written_at
        assert ('live-host', 'ws-vanished') not in execution_lease._scope_used_at
        assert ('live-host', 'ws-idle') not in execution_lease._scope_written_at
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_maintain_execution_leases_logs_reaps_survives_errors_and_warns_on_slow_ticks(monkeypatch) -> None:
    engine = await _create_sqlite_engine()
    mgr = _make_persistence_mgr(engine)
    expired_at = execution_lease._utc_now() - datetime.timedelta(seconds=30)

    binding_calls = 0

    async def flaky_binding(workspace_uuid: str):
        nonlocal binding_calls
        binding_calls += 1
        if binding_calls == 1:
            raise RuntimeError('transient directory timeout')
        if workspace_uuid == 'ws-ok':
            return SimpleNamespace(workspace_uuid=workspace_uuid)
        raise WorkspaceInvariantError('foreign owner')

    logger = MagicMock()
    ap = SimpleNamespace(
        persistence_mgr=mgr,
        workspace_service=SimpleNamespace(get_execution_binding=flaky_binding),
        logger=logger,
    )

    sleep_durations: list[float] = []

    async def stop_after_two_ticks(delay: float) -> None:
        sleep_durations.append(delay)
        if len(sleep_durations) >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(execution_lease.asyncio, 'sleep', stop_after_two_ticks)

    try:
        async with engine.begin() as conn:
            for ws in ('ws-ok', 'ws-foreign'):
                await conn.execute(
                    sa.insert(ExecutionLeaseScope).values(
                        owner_id='dead-host',
                        workspace_uuid=ws,
                        expires_at=expired_at,
                        generation=0,
                    )
                )
            await conn.execute(
                sa.insert(AgentRun).values(
                    run_id='recover-on-tick-2',
                    runner_id='runner',
                    workspace_id='ws-ok',
                    status='running',
                    execution_owner_id='dead-host',
                    execution_lease_expires_at=expired_at,
                )
            )

        with pytest.raises(asyncio.CancelledError):
            await maintain_execution_leases(ap)

        # Tick 1 recorded exception and did not kill the loop; tick 2 succeeded and reaped the run.
        logger.exception.assert_called_once_with('Execution lease maintenance failed')
        logger.info.assert_called_once_with('Marked 1 interrupted executions as failed after host lease expiry')
        assert len(sleep_durations) == 2
        assert all(1.0 <= d <= TICK_SECONDS for d in sleep_durations)

        async with engine.connect() as conn:
            status = (
                await conn.execute(sa.select(AgentRun.status).where(AgentRun.run_id == 'recover-on-tick-2'))
            ).scalar_one()
        assert status == 'failed'

        # Verify slow-tick warning (> LEASE_SECONDS / 3) and 1.0s minimum sleep clamp.
        slow_logger = MagicMock()
        slow_ap = SimpleNamespace(
            persistence_mgr=mgr,
            workspace_service=SimpleNamespace(get_execution_binding=AsyncMock()),
            logger=slow_logger,
        )
        fake_now = [10.0]
        original_tick = execution_lease.run_execution_lease_tick

        async def slow_tick(*args, **kwargs):
            result = await original_tick(*args, **kwargs)
            fake_now[0] += 45.0
            return result

        monkeypatch.setattr(execution_lease, 'run_execution_lease_tick', slow_tick)
        monkeypatch.setattr(execution_lease.time, 'monotonic', lambda: fake_now[0])
        slow_sleeps: list[float] = []

        async def stop_first_tick(delay: float) -> None:
            slow_sleeps.append(delay)
            raise asyncio.CancelledError()

        monkeypatch.setattr(execution_lease.asyncio, 'sleep', stop_first_tick)
        with pytest.raises(asyncio.CancelledError):
            await maintain_execution_leases(slow_ap)

        assert slow_sleeps == [1.0]
        slow_logger.warning.assert_called_once_with(
            f'Execution lease maintenance took 45.0s; leases expire after {LEASE_SECONDS}s'
        )
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ('event_type', 'data', 'expected'),
    [
        (
            'run.failed',
            {'code': 'runner.timeout', 'error': 'Action call_tool call timed out'},
            ('timeout', 'Action call_tool call timed out'),
        ),
        (
            'run.failed',
            {'code': 'runner.timeout'},
            ('timeout', 'runner.timeout'),
        ),
        (
            'run.failed',
            {'code': ' runner.timeout ', 'error': 'Worker timed out'},
            ('timeout', 'Worker timed out'),
        ),
        (
            'run.failed',
            {'code': 'cancelled', 'error': 'Run cancelled'},
            ('cancelled', 'Run cancelled'),
        ),
        (
            'run.failed',
            {'code': 'runner.error', 'error': 'boom'},
            ('failed', 'boom'),
        ),
        (
            'run.cancelled',
            {'reason': 'user_stop'},
            ('cancelled', 'user_stop'),
        ),
        (
            'run.completed',
            {'finish_reason': 'stop'},
            ('completed', 'stop'),
        ),
    ],
)
def test_terminal_run_outcome_maps_reserved_failure_codes(event_type, data, expected) -> None:
    assert terminal_run_outcome(event_type, data) == expected
