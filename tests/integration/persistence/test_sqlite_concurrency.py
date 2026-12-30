import asyncio
from contextlib import AsyncExitStack
import sqlite3
import threading
from importlib import resources
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
import yaml

from langbot.pkg.config.manager import load_yaml_config
from langbot.pkg.core import app  # noqa: F401 - initialize manager registration before database imports
from langbot.pkg.core.stages.load_config import _apply_env_overrides_to_config
from langbot.pkg.persistence.databases import sqlite
from langbot.pkg.persistence.databases.sqlite import SQLiteDatabaseManager
from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork
from langbot.pkg.persistence.write_admission import write_slot

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def reset_engine(tmp_path):
    config = {'path': str(tmp_path / 'checkin.db')}
    application = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'sqlite': config}}))
    manager = SQLiteDatabaseManager(application)
    await manager.initialize()
    engine = manager.get_engine()
    try:
        yield engine
    finally:
        await engine.dispose()


async def test_file_sqlite_reuses_workers_across_bursts_without_raising_capacity(reset_engine):
    engine = reset_engine

    async def burst():
        async with AsyncExitStack() as stack:
            connections = [await stack.enter_async_context(engine.connect()) for _ in range(15)]
            assert engine.pool.checkedout() == 15
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.1), engine.connect():
                    pytest.fail('SQLite admitted a sixteenth concurrent checkout')
            workers = set()
            for connection in connections:
                assert (await connection.exec_driver_sql('SELECT 1')).scalar_one() == 1
                workers.add((await connection.get_raw_connection()).driver_connection)
            return workers

    async with asyncio.timeout(10):
        first = await burst()
        second = await burst()
    assert len(first) == 15
    assert len(second - first) == 0
    assert engine.pool.checkedout() == 0
    await engine.dispose()
    assert engine.pool.checkedin() == 0


@pytest.fixture
async def burst_manager(tmp_path, monkeypatch, request):
    monkeypatch.setattr(sqlite, 'SQLITE_BURST_IDLE_SECONDS', 0.15)
    config = {'path': getattr(request, 'param', str(tmp_path / 'burst.db'))}
    manager = SQLiteDatabaseManager(
        SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'sqlite': config}}))
    )
    await manager.initialize()
    try:
        await manager.enable_foreign_keys_after_migration()
        yield manager
    finally:
        await manager.shutdown()


async def _borrow_workers(engine, count):
    async with AsyncExitStack() as stack:
        connections = [await stack.enter_async_context(engine.connect()) for _ in range(count)]
        return {(await conn.get_raw_connection()).driver_connection for conn in connections}


def _driver_closed(driver):
    try:
        _ = driver.in_transaction
    except (ValueError, sqlite3.ProgrammingError):
        return True
    return False


async def test_sqlite_retires_burst_workers_only_after_the_last_checkout(burst_manager):
    engine = burst_manager.get_engine()
    pool = engine.pool
    warm = await _borrow_workers(engine, 5)
    await asyncio.sleep(2 * sqlite.SQLITE_BURST_IDLE_SECONDS)
    assert engine.pool is pool and await _borrow_workers(engine, 5) == warm

    burst = await _borrow_workers(engine, 6)
    assert len(burst) == 6 and warm < burst
    async with engine.begin() as held:
        await held.exec_driver_sql('CREATE TABLE retained (value INTEGER)')
        await held.exec_driver_sql('INSERT INTO retained VALUES (42)')
        await asyncio.sleep(2 * sqlite.SQLITE_BURST_IDLE_SECONDS)
        assert engine.pool is pool and pool.checkedout() == 1
        assert not any(map(_driver_closed, burst))

    async with asyncio.timeout(5):
        while engine.pool is pool or not all(map(_driver_closed, burst)):
            await asyncio.sleep(0.01)
    assert pool.checkedout() == pool.checkedin() == 0
    async with engine.connect() as conn:
        assert (await conn.exec_driver_sql('SELECT value FROM retained')).scalar_one() == 42
        assert (await conn.exec_driver_sql('PRAGMA journal_mode')).scalar_one() == 'wal'
        assert (await conn.exec_driver_sql('PRAGMA busy_timeout')).scalar_one() == sqlite.BUSY_TIMEOUT_MS
        assert (await conn.exec_driver_sql('PRAGMA journal_size_limit')).scalar_one() == sqlite.WAL_RETAIN_BYTES
        assert (await conn.exec_driver_sql('PRAGMA foreign_keys')).scalar_one() == 1


async def test_sqlite_dispose_cannot_retire_the_replacement_pool(burst_manager):
    engine = burst_manager.get_engine()
    before = asyncio.all_tasks()
    previous = await _borrow_workers(engine, 6)
    await engine.dispose()
    await asyncio.sleep(0)  # Let cancellation reach any pending retirement task.
    assert not asyncio.all_tasks() - before
    assert all(map(_driver_closed, previous))
    replacement = engine.pool
    workers = await _borrow_workers(engine, 1)
    await asyncio.sleep(2 * sqlite.SQLITE_BURST_IDLE_SECONDS)
    assert engine.pool is replacement and await _borrow_workers(engine, 1) == workers


@pytest.mark.parametrize('burst_manager', ['file::memory:?cache=shared&uri=true'], indirect=True)
async def test_shared_memory_sqlite_keeps_data_across_idle_timeout(burst_manager):
    engine = burst_manager.get_engine()
    pool = engine.pool
    async with engine.begin() as conn:
        assert (await conn.exec_driver_sql('PRAGMA journal_mode')).scalar_one() == 'memory'
        await conn.exec_driver_sql('CREATE TABLE shared_memory (value INTEGER)')
        await conn.exec_driver_sql('INSERT INTO shared_memory VALUES (42)')
    workers = await _borrow_workers(engine, 6)
    await asyncio.sleep(2 * sqlite.SQLITE_BURST_IDLE_SECONDS)
    assert engine.pool is pool and not any(map(_driver_closed, workers))
    async with engine.connect() as conn:
        assert (await conn.exec_driver_sql('SELECT value FROM shared_memory')).scalar_one() == 42


async def test_sqlite_shutdown_drains_retiring_pool_before_returning(burst_manager):
    engine = burst_manager.get_engine()
    before = asyncio.all_tasks()
    old_pool = engine.pool
    entered, release = asyncio.Event(), asyncio.Event()

    @sa.event.listens_for(old_pool, 'close')
    def block_first_close(dbapi_connection, record):
        if not entered.is_set():
            entered.set()
            dbapi_connection.run_async(lambda _: release.wait())

    previous = await _borrow_workers(engine, 6)
    shutdown = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert engine.pool is not old_pool
        async with engine.connect() as conn:
            current = (await conn.get_raw_connection()).driver_connection
            assert current not in previous
            assert (await conn.exec_driver_sql('SELECT 42')).scalar_one() == 42

        shutdown = asyncio.create_task(burst_manager.shutdown())
        done, _ = await asyncio.wait({shutdown}, timeout=0.1)
        assert not done
    finally:
        release.set()
        if shutdown is not None:
            await asyncio.wait_for(shutdown, 5)
    assert all(map(_driver_closed, previous)) and _driver_closed(current)
    assert not asyncio.all_tasks() - before


@pytest.mark.parametrize('path', [':memory:', 'file:shared?mode=memory&uri=true'])
async def test_memory_sqlite_preserves_single_database(path):
    config = {'database': {'sqlite': {'path': path}}}
    manager = SQLiteDatabaseManager(SimpleNamespace(instance_config=SimpleNamespace(data=config)))
    await manager.initialize()
    engine = manager.get_engine()
    try:
        assert isinstance(engine.pool, sa.pool.StaticPool)
        async with engine.begin() as connection:
            await connection.exec_driver_sql('CREATE TABLE in_memory (value INTEGER)')
            await connection.exec_driver_sql('INSERT INTO in_memory VALUES (42)')
        async with engine.connect() as connection:
            assert (await connection.exec_driver_sql('SELECT value FROM in_memory')).scalar_one() == 42
    finally:
        await engine.dispose()


async def test_split_does_not_commit_another_writers_transaction_on_a_single_connection():
    config = {'database': {'sqlite': {'path': ':memory:', 'experimental_write_queue': 'split'}}}
    manager = SQLiteDatabaseManager(SimpleNamespace(instance_config=SimpleNamespace(data=config)))
    await manager.initialize()
    engine = manager.get_engine()
    started, admitted = asyncio.Event(), asyncio.Event()

    async def finish():
        started.set()
        async with write_slot(engine, 'ledger.finalize_run'):
            admitted.set()
            async with engine.begin() as conn:
                await conn.exec_driver_sql('INSERT INTO probe VALUES (2)')

    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql('CREATE TABLE probe (value INTEGER)')
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            async with write_slot(engine), engine.connect() as conn:
                await conn.exec_driver_sql('INSERT INTO probe VALUES (1)')
                other = tasks.create_task(finish())
                await started.wait()
                if admitted.is_set():
                    await other
                await conn.rollback()
        async with engine.connect() as conn:
            assert (await conn.exec_driver_sql('SELECT value FROM probe')).scalars().all() == [2]
    finally:
        await engine.dispose()


async def test_cancel_at_clean_sqlite_checkin_preserves_the_checkout(reset_engine, caplog):
    engine = reset_engine
    returned = []
    invalidated = []

    @sa.event.listens_for(engine.sync_engine, 'reset')
    def interrupt_on_return(connection, record, state):
        if not returned:
            returned.append((connection, connection.driver_connection.in_transaction))
            # Cancel as a page disconnects after the read transaction has committed.
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)

    @sa.event.listens_for(engine.sync_engine, 'invalidate')
    def record_invalidation(connection, record, error):
        invalidated.append(type(error).__name__)

    async def request():
        async with TenantUnitOfWork(engine, workspace_uuid='workspace') as uow:
            assert (await uow.execute(sa.select(sa.literal(1)))).scalar_one() == 1
        await asyncio.sleep(0)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(request())
    assert returned and not returned[0][1]
    assert not invalidated
    assert 'Exception during reset' not in caplog.text
    assert engine.pool.checkedout() == 0
    async with engine.connect() as connection:
        assert (await connection.get_raw_connection()).dbapi_connection is returned[0][0]
        assert (await connection.exec_driver_sql('SELECT 2')).scalar_one() == 2


async def test_sqlite_reset_drains_cancelled_driver_writes_before_reuse(reset_engine):
    # Cancelling the waiter does not remove an operation from aiosqlite's
    # worker queue. An idle-looking raw checkout still needs a rollback.
    loop = asyncio.get_running_loop()
    active = asyncio.Event()
    release = threading.Event()

    class BlockDuringBinding:
        # Pause the driver thread before sqlite3_step. A SQL function would hold
        # SQLite's mutex while the event loop reads driver.in_transaction.
        def __conform__(self, protocol):
            assert protocol is sqlite3.PrepareProtocol
            loop.call_soon_threadsafe(active.set)
            return int(release.wait(5))

    async with reset_engine.begin() as setup:
        await setup.exec_driver_sql('CREATE TABLE pending(value INTEGER)')
    async with reset_engine.connect() as connection:
        driver = (await connection.get_raw_connection()).driver_connection
        changes = driver.total_changes
        blocker = asyncio.create_task(driver.execute('SELECT ?', (BlockDuringBinding(),)))
        await asyncio.wait_for(active.wait(), 5)
        writer = asyncio.create_task(driver.execute('INSERT INTO pending VALUES (1)'))
        await asyncio.sleep(0)
        writer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writer
        assert not driver.in_transaction

        @sa.event.listens_for(reset_engine.sync_engine.pool, 'reset', insert=True, once=True)
        def release_after_reset_starts(*_):
            loop.call_soon(release.set)

    async with await blocker as cursor:
        assert await cursor.fetchone() == (1,), 'Driver was released by timeout instead of pool reset'
    assert release.is_set()
    async with reset_engine.connect() as following:
        reused = (await following.get_raw_connection()).driver_connection
        assert reused is driver
        assert reused.total_changes == changes + 1, 'The cancelled write never reached SQLite'
        assert not reused.in_transaction
        assert not (await following.exec_driver_sql('SELECT * FROM pending')).all()


@pytest.mark.parametrize('fail_reset', [False, True])
async def test_sqlite_pool_rolls_back_transactions_started_directly_on_driver(
    reset_engine, monkeypatch, caplog, fail_reset
):
    engine = reset_engine
    async with engine.begin() as connection:
        await connection.exec_driver_sql('CREATE TABLE records(value INTEGER UNIQUE)')
    async with engine.connect() as connection:
        driver = (await connection.get_raw_connection()).driver_connection
        async with driver.execute('INSERT INTO records VALUES (1)'):
            pass
        with pytest.raises(sqlite3.IntegrityError):
            await driver.execute('INSERT INTO records VALUES (1)')
        assert driver.in_transaction and not connection.in_transaction()
        if fail_reset:

            async def broken_rollback():
                raise sqlite3.OperationalError('rollback failed during checkin')

            monkeypatch.setattr(driver, 'rollback', broken_rollback)

    async with engine.connect() as connection:
        next_driver = (await connection.get_raw_connection()).driver_connection
        if fail_reset:
            assert 'rollback failed during checkin' in caplog.text
            assert next_driver is not driver
        else:
            assert next_driver is driver
        assert not next_driver.in_transaction
        assert not (await connection.exec_driver_sql('SELECT * FROM records')).all()


@pytest.mark.parametrize(
    'options,queued,monitoring',
    [
        ({}, True, True),
        ({'experimental_write_queue': True}, True, True),
        ({'experimental_write_queue': False}, False, False),
        ({'experimental_write_queue': 'artifact_ledger'}, True, False),
    ],
)
async def test_sqlite_write_admission_defaults_and_overrides(tmp_path, options, queued, monitoring):
    config = {'path': str(tmp_path / 'admission.db'), **options}
    manager = SQLiteDatabaseManager(
        SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'sqlite': config}}))
    )
    await manager.initialize()
    engine = manager.get_engine()
    try:
        settings = engine.sync_engine.get_execution_options()
        assert ('langbot_sqlite_write_queue' in settings) is queued
        assert settings.get('langbot_queue_monitoring', False) is monitoring
        assert (settings.get('langbot_status_queue') is not None) is (not options)
    finally:
        await engine.dispose()


@pytest.mark.parametrize('existing', [False, 'split', None])
@pytest.mark.parametrize(
    'override,expected,monitoring,separate_status',
    [
        ('true', True, True, False),
        ('on', True, True, False),
        ('false', False, False, False),
        ('split', 'split', True, True),
        ('artifact_ledger', 'artifact_ledger', False, False),
    ],
)
async def test_sqlite_queue_override_survives_config_reload(
    tmp_path, monkeypatch, existing, override, expected, monitoring, separate_status
):
    template = resources.files('langbot.templates').joinpath('config.yaml').read_text(encoding='utf-8')
    data = yaml.safe_load(template)
    sqlite = data['database']['sqlite']
    sqlite['path'] = str(tmp_path / 'queue-config.db')
    if existing is None:
        sqlite.pop('experimental_write_queue')
    else:
        sqlite['experimental_write_queue'] = existing
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(data), encoding='utf-8')

    key = 'DATABASE__SQLITE__EXPERIMENTAL_WRITE_QUEUE'
    monkeypatch.setenv(key, override)
    for _ in range(2):
        config = await load_yaml_config(str(path), 'config.yaml', completion=False)
        config.data = _apply_env_overrides_to_config(config.data)
        await config.dump_config()
        saved = yaml.safe_load(path.read_text(encoding='utf-8'))['database']['sqlite']['experimental_write_queue']
        assert type(saved) is type(expected)
        assert saved == expected
        manager = SQLiteDatabaseManager(SimpleNamespace(instance_config=config))
        await manager.initialize()
        engine = manager.get_engine()
        try:
            settings = engine.sync_engine.get_execution_options()
            assert ('langbot_sqlite_write_queue' in settings) is (expected is not False)
            assert settings.get('langbot_queue_monitoring', False) is monitoring
            assert (settings.get('langbot_status_queue') is not None) is separate_status
        finally:
            await engine.dispose()
        monkeypatch.delenv(key, raising=False)


async def test_status_updates_can_progress_while_ledger_slot_is_taken(tmp_path):
    config = {'path': str(tmp_path / 'status.db'), 'experimental_write_queue': 'split'}
    manager = SQLiteDatabaseManager(
        SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'sqlite': config}}))
    )
    await manager.initialize()
    engine = manager.get_engine()
    status = 'monitoring.update_message_status'

    async def finish():
        async with write_slot(engine, status):
            with pytest.raises(RuntimeError, match='same task'):
                async with write_slot(engine):
                    pytest.fail('independent write bypassed status ownership')

    try:
        async with write_slot(engine):
            await asyncio.wait_for(asyncio.create_task(finish()), 2)
            with pytest.raises(RuntimeError, match='same task'):
                async with write_slot(engine, status):
                    pytest.fail('status write bypassed ledger ownership')
    finally:
        await engine.dispose()


async def test_writer_commits_while_independent_reader_is_open(tmp_path):
    application = SimpleNamespace(
        instance_config=SimpleNamespace(data={'database': {'sqlite': {'path': str(tmp_path / 'concurrency.db')}}})
    )
    manager = SQLiteDatabaseManager(application)
    await manager.initialize()
    engine = manager.get_engine()
    try:
        async with engine.begin() as connection:
            await connection.execute(sa.text('CREATE TABLE probe (id INTEGER PRIMARY KEY, value TEXT)'))
            await connection.execute(sa.text("INSERT INTO probe VALUES (1, 'old')"))
        async with engine.connect() as reader:
            await reader.execute(sa.text('BEGIN'))
            assert (await reader.execute(sa.text('SELECT value FROM probe'))).scalar_one() == 'old'
            async with engine.connect() as writer:
                await writer.execute(sa.text('PRAGMA busy_timeout=250'))
                await writer.execute(sa.text("UPDATE probe SET value='new' WHERE id=1"))
                await writer.commit()
            await reader.rollback()
        async with engine.connect() as connection:
            assert (await connection.execute(sa.text('SELECT value FROM probe'))).scalar_one() == 'new'
    finally:
        await engine.dispose()


async def test_queued_ledger_waits_before_checkout_and_cancelled_writer_does_not_block(tmp_path):
    from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
    from langbot.pkg.entity.persistence.base import Base
    from langbot.pkg.persistence.mgr import PersistenceManager

    config = {'path': str(tmp_path / 'queue.db'), 'experimental_write_queue': True}
    application = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'sqlite': config}}))
    persistence = PersistenceManager(application)
    persistence.db = SQLiteDatabaseManager(application)
    await persistence.db.initialize()
    engine = persistence.get_db_engine()
    ledger = RunLedgerStore(engine)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await ledger.create_run(run_id='queue-test', event_id=None, binding_id=None, runner_id='test')

        entered = asyncio.Event()

        async def hold():
            async with persistence.tenant_write_uow('workspace') as outer:
                async with persistence.tenant_write_uow('workspace') as inner:
                    assert outer.session is inner.session
                with pytest.raises(RuntimeError, match='independent write transaction'):
                    await ledger.append_event(run_id='queue-test', sequence=3, event_type='test')
                entered.set()
                await asyncio.Future()

        async def append(sequence, started):
            started.set()
            return await ledger.append_event(run_id='queue-test', sequence=sequence, event_type='test')

        holder = asyncio.create_task(hold())
        await asyncio.wait_for(entered.wait(), 5)
        tasks = []
        for sequence in (1, 2):
            started = asyncio.Event()
            tasks.append(asyncio.create_task(append(sequence, started)))
            await started.wait()
        assert not any(task.done() for task in tasks)
        assert engine.pool.checkedout() == 0
        assert (await asyncio.wait_for(ledger.get_run('queue-test'), 5))['status'] == 'running'
        for task in (tasks[0], holder):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert (await asyncio.wait_for(tasks[1], 5))['sequence'] == 2
        events, *_ = await ledger.page_run_events(run_id='queue-test')
        assert [event['sequence'] for event in events] == [2]
    finally:
        await engine.dispose()


async def test_write_timing_uses_committed_connection_and_ignores_rollback(tmp_path, caplog, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    from langbot.pkg.persistence import write_admission as admission

    config = {'path': str(tmp_path / 'timing.db'), 'experimental_write_timing': True}
    application = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'sqlite': config}}))
    manager = SQLiteDatabaseManager(application)
    await manager.initialize()
    engine = manager.get_engine()
    table = sa.Table('timing_example', sa.MetaData(), sa.Column('id', sa.Integer, primary_key=True))
    now = 0
    monkeypatch.setattr(admission, 'perf_counter', lambda: now)
    caplog.set_level('INFO', logger=admission.__name__)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(table.metadata.create_all)
        async with admission.write_slot(engine, 'monitoring.example'), AsyncSession(engine) as session:
            now = 1
            async with engine.begin() as other:
                await other.execute(table.insert().values(id=1))
            now = 3
            await session.execute(table.insert().values(id=2))
            now = 5
            await admission.commit_write(session)
            now = 8  # Post-commit result handling must not inflate the hold time.
        async with admission.write_slot(engine, 'monitoring.rolled_back'), AsyncSession(engine) as session:
            await session.execute(table.insert().values(id=3))
            await session.rollback()
        timings = [r.message for r in caplog.records if r.message.startswith('sqlite_write_timing')]
        assert len(timings) == 1
        assert 'op=monitoring.example queue_ms=0.000 before_write_ms=3000.000 through_commit_ms=2000.000' in timings[0]
    finally:
        await engine.dispose()
