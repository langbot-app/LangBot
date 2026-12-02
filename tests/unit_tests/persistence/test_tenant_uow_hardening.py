"""Task ownership, transaction outcome and scope setup at the persistence boundary."""

import asyncio
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import (
    CrossScopeTransactionError,
    ScopedSessionTransactionError,
    TenantScopedAsyncSession,
    TenantScopeRequiredError,
    TransactionRollbackOnlyError,
)


@pytest.fixture
async def database(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "rows.db"}', pool_size=1, max_overflow=0)
    manager = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    rows = sa.Table('rows', sa.MetaData(), sa.Column('id', sa.Integer, primary_key=True))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(rows.metadata.create_all)
            await connection.execute(rows.insert().values(id=1))
        yield manager, engine, rows
    finally:
        await engine.dispose()


@pytest.mark.parametrize('method', ['execute', 'flush'])
async def test_rejected_child_operation_leaves_owner_free_to_commit(database, method):
    manager, engine, rows = database
    async with manager.tenant_uow('workspace-a') as uow:
        await uow.execute(rows.insert().values(id=2))
        gate = manager.create_after_commit_gate()
        with pytest.raises(CrossScopeTransactionError):
            async with manager.tenant_uow('workspace-b'):
                pytest.fail('joined another workspace')
        operation = uow.execute(rows.delete()) if method == 'execute' else uow.flush()
        with pytest.raises(CrossScopeTransactionError):
            await asyncio.create_task(operation)
        assert not gate.done()

    assert gate.result() is None
    async with engine.connect() as connection:
        assert (await connection.execute(sa.select(rows.c.id).order_by(rows.c.id))).scalars().all() == [1, 2]


async def test_cloud_rejects_unscoped_statements_and_blank_workspaces(database):
    manager, engine, rows = database
    for statement in (sa.select(rows), rows.update().values(id=2), rows.delete()):
        with pytest.raises(TenantScopeRequiredError):
            await manager.execute_async(statement)

    for scope in (manager.tenant_scope, manager.tenant_uow):
        for value, error in ((None, TypeError), ('', ValueError), ('  ', ValueError)):
            with pytest.raises(error):
                scope(value)

    assert manager.current_scope() is None
    async with engine.connect() as connection:
        assert (await connection.execute(sa.select(rows.c.id))).scalars().all() == [1]


async def test_nested_cancellation_rolls_back_outer_writes_and_restores_scope(database):
    manager, engine, rows = database
    async with manager.tenant_scope('workspace-a'):
        scope = manager.current_scope()
        with pytest.raises(TransactionRollbackOnlyError) as caught:
            async with manager.tenant_uow('workspace-a') as outer:
                gate = manager.create_after_commit_gate()
                await outer.execute(rows.delete())
                with pytest.raises(asyncio.CancelledError) as cancelled:
                    async with manager.tenant_uow('workspace-a') as inner:
                        assert inner.session is outer.session
                        raise asyncio.CancelledError
        assert caught.value.__cause__ is cancelled.value
        assert gate.cancelled()
        assert manager.current_session() is None
        assert manager.current_scope() is scope
    assert manager.current_scope() is None
    assert engine.pool.checkedout() == 0
    async with engine.connect() as connection:
        assert (await connection.execute(sa.select(rows.c.id))).scalars().all() == [1]


@pytest.mark.parametrize('dialect_name', ['sqlite', 'postgresql'])
async def test_workspace_setting_is_transaction_local_and_postgres_only(database, monkeypatch, dialect_name):
    manager, engine, _ = database
    settings = []
    # Observe the PostgreSQL setup call on a local connection before the UoW yields.
    async with engine.connect() as connection:

        def register(sync_connection):
            def set_config(name, value, local):
                settings.append((name, value, local))
                return value

            sync_connection.connection.dbapi_connection.create_function('set_config', 3, set_config)

        await connection.run_sync(register)
    monkeypatch.setattr(engine.dialect, 'name', dialect_name)
    async with manager.tenant_uow(' workspace-a '):
        expected = [('langbot.workspace_uuid', 'workspace-a', 1)] if dialect_name == 'postgresql' else []
        assert settings == expected


@pytest.mark.parametrize('failure', ['rollback', 'close', 'metric'])
async def test_failed_admission_releases_connection_despite_secondary_failure(database, monkeypatch, failure):
    manager, engine, rows = database
    timeout = sa.exc.TimeoutError('scope setup timed out')
    captured = []

    async def fail_setup(session, capability, name, value):
        captured.append(session)
        await session.execute(rows.delete())
        raise timeout

    async def fail_rollback(session, capability, transaction):
        raise RuntimeError('rollback failed')

    def fail_metric():
        raise RuntimeError('metric failed')

    monkeypatch.setattr(engine.dialect, 'name', 'postgresql')
    monkeypatch.setattr(TenantScopedAsyncSession, '_apply_owned_scope_setting', fail_setup)
    if failure == 'rollback':
        monkeypatch.setattr(TenantScopedAsyncSession, '_rollback_owned_transaction', fail_rollback)
    elif failure == 'close':
        original_close = TenantScopedAsyncSession._close_owned_session

        async def fail_close(session, capability):
            await original_close(session, capability)
            raise RuntimeError('close failed')

        monkeypatch.setattr(TenantScopedAsyncSession, '_close_owned_session', fail_close)
    else:
        manager.db.record_pool_timeout = fail_metric
    uow = manager.tenant_uow('workspace-a')
    with pytest.raises(sa.exc.TimeoutError) as caught:
        async with uow:
            pytest.fail('failed scope setup admitted the body')

    assert caught.value is timeout
    assert any(f'{failure} failed' in note for note in timeout.__notes__)
    with pytest.raises(RuntimeError, match='not active'):
        _ = uow.session
    with pytest.raises(ScopedSessionTransactionError, match='no longer active'):
        captured[0].in_transaction()
    assert manager.current_scope() is None
    assert engine.pool.checkedout() == 0
    async with engine.connect() as connection:
        assert (await connection.execute(sa.select(rows.c.id))).scalars().all() == [1]


@pytest.mark.parametrize('failure', ['rollback', 'close'])
async def test_cleanup_error_preserves_body_cancellation(database, monkeypatch, failure):
    manager, engine, rows = database
    method = '_rollback_owned_transaction' if failure == 'rollback' else '_close_owned_session'
    original = getattr(TenantScopedAsyncSession, method)

    async def fail_cleanup(session, *args):
        await original(session, *args)
        raise RuntimeError('cleanup failed')

    monkeypatch.setattr(TenantScopedAsyncSession, method, fail_cleanup)
    cancellation = asyncio.CancelledError('request cancelled')
    with pytest.raises(asyncio.CancelledError) as caught:
        async with manager.tenant_uow('workspace-a') as uow:
            gate = manager.create_after_commit_gate()
            await uow.execute(rows.delete())
            raise cancellation

    assert caught.value is cancellation
    assert any('cleanup failed' in note for note in cancellation.__notes__)
    assert gate.cancelled()
    assert manager.current_scope() is None
    assert engine.pool.checkedout() == 0
    async with engine.connect() as connection:
        assert (await connection.execute(sa.select(rows.c.id))).scalars().all() == [1]
