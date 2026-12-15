from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

# Persistence manager performs the package's database-manager registration;
# importing a concrete manager first would enter the historical app/mgr cycle.
from langbot.pkg.persistence import mgr as _persistence_mgr  # noqa: F401
from langbot.pkg.persistence.databases import postgresql


def test_checkout_preserves_live_driver_errors():
    failure = RuntimeError('query failed')

    def fail(probe):
        raise failure

    connection = SimpleNamespace(run_async=fail, driver_connection=SimpleNamespace(is_closed=lambda: False))
    with pytest.raises(RuntimeError) as error:
        postgresql._ping_asyncpg(connection, None, None)
    assert error.value is failure


@pytest.mark.asyncio
async def test_scope_probe_is_bound_to_the_engine_and_checkout_task(monkeypatch):
    app = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'postgresql': {}}}))
    manager = _persistence_mgr.PersistenceManager(app)
    db = manager.db = postgresql.PostgreSQLDatabaseManager(app)
    db.persistence_mode = 'oss_compat'
    await db.initialize()
    original = db.engine
    ping = Mock()
    monkeypatch.setattr(postgresql, '_ping_asyncpg', ping)
    connection = SimpleNamespace(driver_connection=SimpleNamespace(is_closed=lambda: False))

    @asynccontextmanager
    async def standard():
        yield 'standard'

    async def nested_checkout():
        db._checkout_asyncpg(connection, None, None)

    async def interrupted():
        await asyncio.create_task(nested_checkout())
        ping.assert_called_once()
        db._checkout_asyncpg(connection, None, None)
        ping.assert_called_once()
        db._checkout_asyncpg(connection, None, None)
        assert ping.call_count == 2
        raise asyncio.CancelledError

    try:
        db.engine = SimpleNamespace(connect=interrupted, begin=standard)
        manager._oss_scope_engine = original
        async with manager._ledger_read_transaction() as conn:
            assert conn == 'standard'
        manager._oss_scope_engine = db.engine
        db.max_overflow = 1
        async with manager._ledger_read_transaction() as conn:
            assert conn == 'standard'
        db.max_overflow = 0
        with pytest.raises(asyncio.CancelledError):
            async with manager._ledger_read_transaction():
                pytest.fail('interrupted checkout yielded a connection')
        db._checkout_asyncpg(connection, None, None)
        assert ping.call_count == 3
    finally:
        await original.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['setup', 'retry', 'live', 'timeout', 'cancelled', 'sql', 'exit', 'overflow'])
async def test_grouped_workspace_probe_retries_only_invalidated_setup(stage, monkeypatch):
    app = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'postgresql': {}}}))
    manager = _persistence_mgr.PersistenceManager(app)
    db = manager.db = postgresql.PostgreSQLDatabaseManager(app)
    db.persistence_mode = 'oss_compat'
    await db.initialize()
    manager._oss_scope_engine = db.engine
    if stage == 'overflow':
        db.max_overflow = 1
    failure = DBAPIError(None, None, RuntimeError('checkout'), connection_invalidated=stage != 'live')
    if stage == 'timeout':
        failure = PoolTimeout('timeout')
    elif stage == 'cancelled':
        failure = asyncio.CancelledError()
    checkouts = []
    operations = []

    @asynccontextmanager
    async def scoped(workspace):
        checkouts.append((workspace, db._read_checkout.get() is asyncio.current_task()))
        if stage not in ('sql', 'exit') and (stage != 'setup' or len(checkouts) == 1):
            raise failure
        yield 'scoped'
        if stage == 'exit':
            raise failure

    async def read():
        async with manager.grouped_read_uow('ws') as unit:
            assert db._read_checkout.get() is None
            operations.append(unit)
            if stage == 'sql':
                raise failure

    monkeypatch.setattr(manager, 'tenant_uow', scoped)
    try:
        if stage == 'setup':
            await read()
        else:
            with pytest.raises(type(failure)) as caught:
                await read()
            assert caught.value is failure
        expected = [('ws', stage != 'overflow')]
        if stage in ('setup', 'retry'):
            expected.append(('ws', False))
        assert checkouts == expected
        assert operations == (['scoped'] if stage in ('setup', 'sql', 'exit') else [])
        assert db._read_checkout.get() is None
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'mode,config,expected',
    [
        ('oss_compat', {}, (20, 0)),
        ('cloud_runtime', {}, (10, 10)),
        ('release_migration', {}, (10, 10)),
        ('oss_compat', {'pool_size': 5}, (5, 10)),
        ('oss_compat', {'max_overflow': 2}, (10, 2)),
        ('oss_compat', {'pool_size': 10, 'max_overflow': 10}, (10, 10)),
    ],
)
async def test_postgres_pool_defaults_are_mode_specific_and_preserve_overrides(mode, config, expected):
    ap = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'postgresql': config}}))
    manager = postgresql.PostgreSQLDatabaseManager(ap)
    manager.persistence_mode = mode
    await manager.initialize()
    try:
        assert (manager.pool_size, manager.max_overflow) == expected
        assert manager.engine.pool.size() == expected[0]
        assert manager.engine.pool.checkedout() == 0
    finally:
        await manager.engine.dispose()


@pytest.mark.asyncio
async def test_postgresql_manager_parses_explicit_url_without_string_reassembly(monkeypatch) -> None:
    captured = None
    captured_options = None
    sentinel_engine = object()

    def create_engine(url, **options):
        nonlocal captured, captured_options
        captured = url
        captured_options = options
        return sentinel_engine

    monkeypatch.setattr(postgresql.sqlalchemy_asyncio, 'create_async_engine', create_engine)
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'database': {
                    'postgresql': {
                        'url': 'postgresql://runtime:p%40ss@db.internal:5432/langbot?sslmode=require',
                    }
                }
            }
        )
    )

    manager = postgresql.PostgreSQLDatabaseManager(ap)
    await manager.initialize()

    assert captured.drivername == 'postgresql+asyncpg'
    assert captured.password == 'p@ss'
    assert captured.query['ssl'] == 'require'
    assert 'sslmode' not in captured.query
    assert captured_options == {
        'pool_size': 10,
        'max_overflow': 10,
        'pool_timeout': 30,
        'pool_recycle': 1800,
        'pool_pre_ping': True,
    }
    assert manager.engine is sentinel_engine


@pytest.mark.asyncio
async def test_postgresql_manager_builds_structured_url_with_special_password(monkeypatch) -> None:
    captured = None

    def create_engine(url, **_options):
        nonlocal captured
        captured = url
        return object()

    monkeypatch.setattr(postgresql.sqlalchemy_asyncio, 'create_async_engine', create_engine)
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'database': {
                    'postgresql': {
                        'host': 'db.internal',
                        'port': 5432,
                        'user': 'runtime',
                        'password': 'p@ss:/?#word',
                        'database': 'langbot',
                    }
                }
            }
        )
    )

    await postgresql.PostgreSQLDatabaseManager(ap).initialize()

    assert captured.password == 'p@ss:/?#word'
    assert captured.host == 'db.internal'
    assert captured.database == 'langbot'


@pytest.mark.asyncio
async def test_postgresql_manager_applies_explicit_bounded_pool_options(monkeypatch) -> None:
    captured_options = None

    def create_engine(_url, **options):
        nonlocal captured_options
        captured_options = options
        return object()

    monkeypatch.setattr(postgresql.sqlalchemy_asyncio, 'create_async_engine', create_engine)
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'database': {
                    'postgresql': {
                        'pool_size': 24,
                        'max_overflow': 0,
                        'pool_timeout_seconds': 7,
                        'pool_recycle_seconds': 600,
                    }
                }
            }
        )
    )

    await postgresql.PostgreSQLDatabaseManager(ap).initialize()

    assert captured_options == {
        'pool_size': 24,
        'max_overflow': 0,
        'pool_timeout': 7,
        'pool_recycle': 600,
        'pool_pre_ping': True,
    }


@pytest.mark.asyncio
async def test_cloud_postgresql_manager_applies_bounded_server_timeouts(monkeypatch) -> None:
    captured_options = None

    def create_engine(_url, **options):
        nonlocal captured_options
        captured_options = options
        return object()

    monkeypatch.setattr(postgresql.sqlalchemy_asyncio, 'create_async_engine', create_engine)
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'database': {
                    'postgresql': {
                        'statement_timeout_ms': 45_000,
                        'lock_timeout_ms': 4_000,
                        'idle_in_transaction_session_timeout_ms': 55_000,
                    }
                }
            }
        )
    )

    manager = postgresql.PostgreSQLDatabaseManager(ap)
    manager.persistence_mode = 'cloud_runtime'
    await manager.initialize()

    assert captured_options['connect_args'] == {
        'server_settings': {
            'statement_timeout': '45000',
            'lock_timeout': '4000',
            'idle_in_transaction_session_timeout': '55000',
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('name', 'value'),
    [
        ('pool_size', 0),
        ('pool_size', True),
        ('max_overflow', -1),
        ('pool_size', 101),
        ('max_overflow', 101),
        ('pool_timeout_seconds', 0),
        ('pool_timeout_seconds', 301),
        ('pool_recycle_seconds', '1800'),
        ('pool_recycle_seconds', 86401),
    ],
)
async def test_postgresql_manager_rejects_invalid_pool_options(name, value) -> None:
    ap = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'postgresql': {name: value}}}))

    with pytest.raises(ValueError, match=rf'database\.postgresql\.{name}'):
        await postgresql.PostgreSQLDatabaseManager(ap).initialize()


@pytest.mark.asyncio
async def test_postgresql_manager_rejects_combined_pool_capacity_above_hard_ceiling() -> None:
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'database': {
                    'postgresql': {
                        'pool_size': 60,
                        'max_overflow': 41,
                    }
                }
            }
        )
    )

    with pytest.raises(ValueError, match=r'pool_size \+ max_overflow'):
        await postgresql.PostgreSQLDatabaseManager(ap).initialize()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('name', 'value'),
    [
        ('statement_timeout_ms', 0),
        ('statement_timeout_ms', 300_001),
        ('lock_timeout_ms', 60_001),
        ('idle_in_transaction_session_timeout_ms', True),
        ('idle_in_transaction_session_timeout_ms', 300_001),
    ],
)
async def test_cloud_postgresql_manager_rejects_unsafe_server_timeouts(name, value) -> None:
    ap = SimpleNamespace(instance_config=SimpleNamespace(data={'database': {'postgresql': {name: value}}}))

    with pytest.raises(ValueError, match=rf'database\.postgresql\.{name}'):
        manager = postgresql.PostgreSQLDatabaseManager(ap)
        manager.persistence_mode = 'cloud_runtime'
        await manager.initialize()


@pytest.mark.asyncio
async def test_postgresql_manager_rejects_non_postgresql_url_without_echoing_secret() -> None:
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={'database': {'postgresql': {'url': 'sqlite:///operator-super-secret.db'}}}
        )
    )

    manager = postgresql.PostgreSQLDatabaseManager(ap)
    with pytest.raises(ValueError, match='valid PostgreSQL') as exc_info:
        await manager.initialize()
    assert 'operator-super-secret' not in str(exc_info.value)
