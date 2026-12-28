import asyncio
import sqlite3
import weakref
from time import monotonic
from uuid import uuid4
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest
from sqlalchemy import event, exc, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine

from langbot.pkg.persistence.write_admission import (
    PersistenceWriteTimeoutError,
    _keep_aiosqlite_connection_on_cancel,
    _write_timer,
    enable_sqlite_write_queue,
    persistence_write_deadline,
    run_write_transaction,
    write_slot,
)


@pytest.fixture
async def engine(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/writes.db', pool_size=1)
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql('CREATE TABLE writes (id INTEGER PRIMARY KEY)')
            await connection.exec_driver_sql('PRAGMA busy_timeout=7000')
        yield engine
    finally:
        await engine.dispose()


@pytest.mark.parametrize('code', [5, 6, 261, 517, 773, 1029, 262, 518, None])
async def test_retries_in_fresh_transaction_and_restores_timeout(engine, code):
    sessions = []

    async def insert(session):
        sessions.append(session)
        timeout = await session.scalar(text('PRAGMA busy_timeout'))
        assert 0 < timeout <= 250
        await session.execute(text('INSERT INTO writes VALUES (1)'))
        if len(sessions) == 1:
            driver = sqlite3.OperationalError('database table is locked: writes' if code is None else 'contention')
            if code is not None:
                driver.sqlite_errorcode = code
            raise exc.OperationalError('INSERT', (), driver)
        return 'written'

    assert await run_write_transaction(engine, insert, base_delay_seconds=0) == 'written'
    assert len(set(sessions)) == 2
    async with engine.connect() as connection:
        assert (await connection.exec_driver_sql('PRAGMA busy_timeout')).scalar_one() == 7000
        assert (await connection.exec_driver_sql('SELECT id FROM writes')).scalars().all() == [1]


def before_restore(monkeypatch, action):
    execute = aiosqlite.Connection.execute_fetchall

    async def intercept(driver, statement, *args, **kwargs):
        if statement == 'PRAGMA busy_timeout=7000':
            await action()
        return await execute(driver, statement, *args, **kwargs)

    monkeypatch.setattr(aiosqlite.Connection, 'execute_fetchall', intercept)


async def test_invalidates_connection_when_restoration_fails(engine, monkeypatch):
    invalidated = []
    before_restore(monkeypatch, AsyncMock(side_effect=RuntimeError('restore failed')))

    @event.listens_for(engine.sync_engine, 'invalidate')
    def invalidation(connection, record, exception):
        invalidated.append(True)

    await run_write_transaction(engine, lambda session: session.execute(text('INSERT INTO writes VALUES (1)')))
    assert invalidated == [True]
    async with engine.connect() as connection:
        assert (await connection.exec_driver_sql('SELECT id FROM writes')).scalar_one() == 1


@pytest.mark.parametrize(
    'failure', [ValueError('bad'), exc.IntegrityError('', (), Exception()), asyncio.CancelledError()]
)
async def test_failed_operation_rolls_back_without_replay(engine, failure):
    attempts = []

    async def fail(session):
        attempts.append(session)
        await session.execute(text('INSERT INTO writes VALUES (1)'))
        raise failure

    with pytest.raises(type(failure)) as raised:
        await run_write_transaction(engine, fail)
    assert raised.value is failure and len(attempts) == 1
    async with engine.connect() as connection:
        assert (await connection.exec_driver_sql('SELECT count(*) FROM writes')).scalar_one() == 0
        assert (await connection.exec_driver_sql('PRAGMA busy_timeout')).scalar_one() == 7000


async def test_budget_and_nested_queue_acquisition(engine):
    enable_sqlite_write_queue(engine)
    operation = AsyncMock()
    async with write_slot(engine):
        with pytest.raises(RuntimeError, match='same task'):
            await run_write_transaction(engine, operation)
        waiting = asyncio.create_task(run_write_transaction(engine, operation, budget_seconds=0.05))
        with pytest.raises(PersistenceWriteTimeoutError):
            await waiting
    operation.assert_not_awaited()
    await run_write_transaction(engine, operation)
    operation.assert_awaited_once()


async def test_attempt_limit_preserves_busy_cause(engine):
    failure = sqlite3.OperationalError('database is locked')
    operation = AsyncMock(side_effect=failure)
    with pytest.raises(PersistenceWriteTimeoutError) as raised:
        await run_write_transaction(engine, operation, max_attempts=2, base_delay_seconds=0)
    assert raised.value.__cause__ is failure
    assert operation.await_count == 2


@pytest.mark.parametrize('source', [None, 10.0, lambda: None], ids=['none', 'fixed', 'dynamic'])
async def test_completed_write_timer_does_not_retain_its_deadline(source):
    def deadline():
        return monotonic() + 10 if source is not None else None

    with persistence_write_deadline(source):
        ref = weakref.ref(deadline)
        async with _write_timer(deadline, 'test'):
            pass
        del deadline
        assert ref() is None


@pytest.mark.parametrize('failure', [None, RuntimeError('deadline getter')])
async def test_initially_unbounded_dynamic_write_still_checks_the_deadline(failure):
    armed = False

    def deadline():
        if not armed:
            return None
        if failure:
            raise failure
        return monotonic() - 1

    expected = type(failure) if failure else PersistenceWriteTimeoutError
    with persistence_write_deadline(deadline), pytest.raises(expected) as raised:
        async with asyncio.timeout(2), _write_timer(deadline, 'test'):
            armed = True
            await asyncio.Event().wait()
    if failure:
        assert raised.value is failure


async def test_deadline_scope_and_non_sqlite_execution():
    engine = SimpleNamespace(dialect=SimpleNamespace(name='postgresql'), sync_engine=MagicMock())
    engine.sync_engine.get_execution_options.return_value = {}
    session = MagicMock(spec=AsyncSession)
    session.in_transaction.return_value = True
    factory = MagicMock(return_value=session)
    operation = AsyncMock(return_value='ok')
    later = monotonic() + 10
    with persistence_write_deadline(monotonic() - 1):
        with persistence_write_deadline(later), pytest.raises(PersistenceWriteTimeoutError):
            await run_write_transaction(engine, operation, session_factory=factory)
        with persistence_write_deadline(later, override=True):
            assert await run_write_transaction(engine, operation, session_factory=factory) == 'ok'
        with pytest.raises(PersistenceWriteTimeoutError):
            await run_write_transaction(engine, operation, session_factory=factory)
    factory.assert_called_once_with()
    operation.assert_awaited_once_with(session)
    session.commit.assert_awaited_once()
    session.connection.assert_not_called()
    session.execute.assert_not_called()


@pytest.mark.parametrize(('original', 'budget', 'upper_ms'), [(10, 2, 10), (7000, 0.2, 200)])
async def test_slice_preserves_smaller_driver_and_deadline_limits(engine, original, budget, upper_ms):
    async with engine.begin() as connection:
        await connection.exec_driver_sql(f'PRAGMA busy_timeout={original}')

    async def read_timeout(session):
        return await session.scalar(text('PRAGMA busy_timeout'))

    timeout = await run_write_transaction(engine, read_timeout, budget_seconds=budget)
    assert 0 <= timeout <= upper_ms
    async with engine.connect() as connection:
        assert (await connection.exec_driver_sql('PRAGMA busy_timeout')).scalar_one() == original


@pytest.mark.parametrize('failure', [asyncio.CancelledError(), ValueError('primary')])
async def test_busy_rollback_preserves_primary(engine, failure, monkeypatch):
    rollback = AsyncMock(side_effect=sqlite3.OperationalError('database is locked'))
    monkeypatch.setattr(AsyncSession, 'rollback', rollback)
    operation = AsyncMock(side_effect=failure)
    with pytest.raises(type(failure)) as raised:
        await run_write_transaction(engine, operation)
    assert raised.value is failure
    operation.assert_awaited_once()
    rollback.assert_awaited_once()


async def test_restore_and_invalidation_failure_preserve_primary(engine, monkeypatch):
    invalidate = AsyncMock(side_effect=RuntimeError('already closed'))
    monkeypatch.setattr(AsyncConnection, 'invalidate', invalidate)

    before_restore(monkeypatch, AsyncMock(side_effect=sqlite3.OperationalError('database is locked')))

    failure = ValueError('primary')
    operation = AsyncMock(side_effect=failure)
    with pytest.raises(ValueError) as raised:
        await run_write_transaction(engine, operation)
    assert raised.value is failure
    operation.assert_awaited_once()
    invalidate.assert_awaited_once()
    async with engine.connect() as connection:
        assert (await connection.exec_driver_sql('PRAGMA busy_timeout')).scalar_one() > 250


async def test_stalled_restore_releases_slot_and_preserves_commit(engine, monkeypatch):
    enable_sqlite_write_queue(engine)
    invalidated = []
    before_restore(monkeypatch, asyncio.Event().wait)

    @event.listens_for(engine.sync_engine, 'invalidate')
    def record_invalidation(connection, record, exception):
        invalidated.append(True)

    async def insert(session):
        await session.execute(text('INSERT INTO writes VALUES (7)'))
        return 'committed'

    operation = AsyncMock(side_effect=insert)
    async with asyncio.timeout(2):
        assert await run_write_transaction(engine, operation) == 'committed'
        async with write_slot(engine), engine.connect() as connection:
            assert (await connection.exec_driver_sql('SELECT id FROM writes')).scalars().all() == [7]
    assert invalidated == [True]
    operation.assert_awaited_once()


async def test_cancel_during_timeout_change_restores_the_same_checkout(engine, monkeypatch):
    execute = aiosqlite.Connection.execute_fetchall
    changed = asyncio.Event()
    operation = AsyncMock()
    async with engine.connect() as connection:
        original = (await connection.get_raw_connection()).driver_connection

    async def pause_after_change(driver, statement, *args, **kwargs):
        result = await execute(driver, statement, *args, **kwargs)
        if statement == 'PRAGMA busy_timeout=250':
            changed.set()
            await asyncio.Future()
        return result

    monkeypatch.setattr(aiosqlite.Connection, 'execute_fetchall', pause_after_change)
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        write = tasks.create_task(run_write_transaction(engine, operation))
        await changed.wait()
        write.cancel()
    assert write.cancelled()
    operation.assert_not_awaited()
    async with engine.connect() as connection:
        assert (await connection.get_raw_connection()).driver_connection is original
        assert (await connection.exec_driver_sql('PRAGMA busy_timeout')).scalar_one() == 7000


async def test_tight_deadline_preserves_in_memory_database():
    import time

    memory = create_async_engine('sqlite+aiosqlite:///:memory:')

    @event.listens_for(memory.sync_engine, 'connect')
    def install_pause(connection, _):
        connection.create_function('pause', 0, lambda: time.sleep(0.03))

    try:
        async with memory.begin() as conn:
            await conn.exec_driver_sql('CREATE TABLE retained (id INTEGER PRIMARY KEY)')
            await conn.exec_driver_sql('INSERT INTO retained VALUES (42)')
        with pytest.raises(PersistenceWriteTimeoutError):
            await run_write_transaction(
                memory, lambda session: session.scalar(text('SELECT pause()')), budget_seconds=0.001
            )
        async with memory.connect() as conn:
            assert (await conn.exec_driver_sql('SELECT id FROM retained')).scalar_one() == 42
    finally:
        await memory.dispose()


async def test_live_deadline_extends_while_waiting_for_slot(engine):
    enable_sqlite_write_queue(engine)
    requested = asyncio.Event()
    deadline = monotonic() + 0.1

    def current_deadline():
        requested.set()
        return deadline

    async with write_slot(engine):
        with persistence_write_deadline(current_deadline):
            waiting = asyncio.create_task(
                run_write_transaction(engine, lambda session: session.scalar(text('SELECT 42')))
            )
        await requested.wait()
        old_deadline = deadline
        deadline += 5
        await asyncio.sleep(max(0, old_deadline - monotonic()) + 0.02)
    assert await waiting == 42


async def test_cold_scope_registration_reuses_monitoring_admission(engine):
    from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
    from langbot.pkg.utils.execution_lease import register_execution_scope

    async with engine.begin() as conn:
        await conn.run_sync(ExecutionLeaseScope.__table__.create)
    enable_sqlite_write_queue(engine)
    async with write_slot(engine, 'monitoring.record_message'):
        await register_execution_scope(engine, 'cold', owner_id=str(uuid4()))
        # The nested registration committed independently and left the outer slot owned.
        async with engine.connect() as conn:
            assert (
                await conn.exec_driver_sql('SELECT workspace_uuid FROM execution_lease_scopes')
            ).scalar_one() == 'cold'
        with pytest.raises(RuntimeError, match='same task'):
            async with write_slot(engine):
                pytest.fail('outer slot was released')


@pytest.mark.parametrize('stale_engine_key', [False, True])
async def test_cancelling_active_driver_call_retains_memory_checkout(monkeypatch, stale_engine_key):
    import threading

    memory = create_async_engine('sqlite+aiosqlite:///:memory:')
    if stale_engine_key:
        # Simulate reuse of a disposed Engine's id while its dialect still
        # owns the old listener. Leave the new dialect and real dispatch intact.
        contains = event.contains

        def stale_contains(target, identifier, fn):
            if (
                target is memory.sync_engine
                and identifier == 'handle_error'
                and fn is _keep_aiosqlite_connection_on_cancel
            ):
                return True
            return contains(target, identifier, fn)

        monkeypatch.setattr(event, 'contains', stale_contains)

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def pause():
        loop.call_soon_threadsafe(entered.set)
        release.wait(2)
        return 0

    @event.listens_for(memory.sync_engine, 'connect')
    def install_pause(connection, _):
        connection.create_function('pause', 0, pause)

    try:
        async with memory.begin() as conn:
            await conn.exec_driver_sql('CREATE TABLE retained (id INTEGER PRIMARY KEY)')
        task = asyncio.create_task(
            run_write_transaction(
                memory, lambda session: session.execute(text('INSERT INTO retained VALUES (pause())'))
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with memory.connect() as conn:
            assert (await conn.exec_driver_sql('SELECT count(*) FROM retained')).scalar_one() == 0
    finally:
        await memory.dispose()


async def test_independent_write_retry_does_not_poison_outer_tenant_uow(tmp_path):
    import sqlalchemy as sa
    from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork

    metadata = sa.MetaData()
    outer_rows = sa.Table('outer_rows', metadata, sa.Column('id', sa.Integer, primary_key=True))
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/uow_retry.db')
    try:
        async with engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
            await connection.exec_driver_sql('CREATE TABLE scope_rows (id INTEGER PRIMARY KEY)')

        attempts = 0

        @event.listens_for(engine.sync_engine, 'before_cursor_execute')
        def busy_once(conn, cursor, statement, parameters, context, many):
            nonlocal attempts
            if 'INSERT INTO scope_rows' in statement:
                attempts += 1
                if attempts == 1:
                    err = sqlite3.OperationalError('database is locked')
                    err.sqlite_errorcode = sqlite3.SQLITE_BUSY
                    raise err

        async with TenantUnitOfWork(engine, 'workspace-a') as uow:
            await run_write_transaction(
                engine,
                lambda session: session.execute(text('INSERT INTO scope_rows VALUES (1)')),
                operation_name='lease.register_scope',
                base_delay_seconds=0,
                reuse_owned_slot=True,
            )
            await uow.execute(sa.insert(outer_rows).values(id=1))

        assert attempts == 2
        async with engine.connect() as connection:
            assert (await connection.exec_driver_sql('SELECT id FROM scope_rows')).scalars().all() == [1]
            assert (await connection.exec_driver_sql('SELECT id FROM outer_rows')).scalars().all() == [1]
    finally:
        await engine.dispose()


async def test_nullpool_skips_redundant_busy_timeout_restore_on_close(tmp_path):
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/nullpool.db', poolclass=NullPool)
    try:
        statements = []

        @event.listens_for(engine.sync_engine, 'connect')
        def configure(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute('PRAGMA busy_timeout=7000')
            finally:
                cursor.close()
            dbapi_connection.run_async(lambda driver: driver.set_trace_callback(statements.append))

        async with engine.begin() as connection:
            await connection.exec_driver_sql('CREATE TABLE writes (id INTEGER PRIMARY KEY)')

        await run_write_transaction(engine, lambda session: session.execute(text('INSERT INTO writes VALUES (1)')))
        assert [sql for sql in statements if sql.startswith('PRAGMA busy_timeout=')] == ['PRAGMA busy_timeout=250']
    finally:
        await engine.dispose()


async def test_slow_cleanup_above_attempt_slice_completes_without_invalidation(engine, monkeypatch):
    invalidated = []
    delayed = asyncio.Event()

    async def slow_restore():
        await asyncio.sleep(0.35)
        delayed.set()

    before_restore(monkeypatch, slow_restore)

    @event.listens_for(engine.sync_engine, 'invalidate')
    def record_invalidation(connection, record, exception):
        invalidated.append(True)

    await run_write_transaction(engine, lambda session: session.execute(text('INSERT INTO writes VALUES (9)')))
    assert delayed.is_set()
    assert invalidated == []
    async with engine.connect() as connection:
        assert (await connection.exec_driver_sql('PRAGMA busy_timeout')).scalar_one() == 7000
        assert (await connection.exec_driver_sql('SELECT id FROM writes')).scalars().all() == [9]
