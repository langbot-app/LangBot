"""Opt-in database timings must leave driver errors, cancellation and data unchanged."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from langbot.pkg.persistence import mgr as _mgr  # noqa: F401  Register database managers first.
from langbot.pkg.persistence import perf_events
from langbot.pkg.persistence.databases import postgresql, sqlite
from langbot.pkg.persistence.write_admission import commit_write, run_write_transaction, write_slot
from langbot.pkg.utils import perf


@pytest.fixture
def observations(monkeypatch):
    events = []

    def record(name, started, *, operation=None, outcome='ok'):
        events.append((name, operation, outcome))

    @contextmanager
    def span(name, *, operation=None):
        try:
            yield
        except asyncio.CancelledError:
            record(name, 1, operation=operation, outcome='cancelled')
            raise
        except BaseException:
            record(name, 1, operation=operation, outcome='error')
            raise
        else:
            record(name, 1, operation=operation)

    monkeypatch.setattr(perf, 'enabled', lambda: True)
    monkeypatch.setattr(perf, 'start', lambda: 1)
    monkeypatch.setattr(perf, 'record', record)
    monkeypatch.setattr(perf, 'span', span)
    return events


@pytest.mark.asyncio
async def test_ready_sample_is_asynchronous_and_disabled_by_default(observations, monkeypatch):
    perf.sample_ready_delay()
    assert not observations
    await asyncio.sleep(0)
    assert observations == [('loop.ready_sample', None, 'ok')]
    monkeypatch.setattr(perf, 'start', lambda: 0)
    perf.sample_ready_delay()
    await asyncio.sleep(0)
    assert len(observations) == 1


@pytest.fixture
async def engine(tmp_path, observations):
    settings = {'database': {'sqlite': {'path': str(tmp_path / 'capture.db')}}}
    manager = sqlite.SQLiteDatabaseManager(SimpleNamespace(instance_config=SimpleNamespace(data=settings)))
    await manager.initialize()
    try:
        observations.clear()
        yield manager.engine
    finally:
        await manager.engine.dispose()


@pytest.mark.asyncio
async def test_sql_outcomes_omit_statement_and_parameters_across_disposal(engine, observations):
    async with engine.connect() as conn:
        assert await conn.scalar(sa.text('SELECT :secret'), {'secret': 'private'}) == 'private'
        with pytest.raises(sa.exc.OperationalError, match='missing_table'):
            await conn.exec_driver_sql('SELECT * FROM missing_table')
    await engine.dispose()
    async with engine.connect() as conn:
        await conn.exec_driver_sql('CREATE TABLE private_name (n INT)')
    assert observations == [
        ('db.sql', 'select', 'ok'),
        ('db.sql', 'select', 'error'),
        ('db.connection_hold', None, 'ok'),
        ('db.sql', 'other', 'ok'),
        ('db.connection_hold', None, 'ok'),
    ]


@pytest.mark.asyncio
async def test_disabled_does_not_install_sql_or_pool_events(monkeypatch, observations):
    monkeypatch.setattr(perf, 'enabled', lambda: False)
    engine = sa.ext.asyncio.create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        perf_events.install(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(sa.text('SELECT 1')) == 1
        assert not observations
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_writer_wait_cancelled_then_commit_succeeds(engine, observations):
    async with write_slot(engine):
        task = asyncio.create_task(run_write_transaction(engine, lambda session: session.scalar(sa.text('SELECT 1'))))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert ('db.write_queue', None, 'cancelled') in observations
    assert await run_write_transaction(engine, lambda session: session.scalar(sa.text('SELECT 2'))) == 2
    assert observations.count(('db.commit', None, 'ok')) == 1
    assert observations.count(('db.sql', 'pragma', 'ok')) == 3


@pytest.mark.asyncio
async def test_commit_failure_is_recorded_and_reraised(observations):
    failure = RuntimeError('private detail')

    async def fail():
        raise failure

    with pytest.raises(RuntimeError) as raised:
        await commit_write(SimpleNamespace(commit=fail))
    assert raised.value is failure
    assert observations == [('db.commit', None, 'error')]


def test_postgres_ping_preserves_disconnect_and_tenant_setup_has_fixed_label(observations):
    def disconnected(probe):
        raise RuntimeError('driver disconnected')

    connection = SimpleNamespace(run_async=disconnected, driver_connection=SimpleNamespace(is_closed=lambda: True))
    with pytest.raises(sa.exc.InvalidatePoolError) as failure:
        postgresql._ping_asyncpg(connection, None, None)
    assert str(failure.value.__cause__) == 'driver disconnected'
    assert observations == [('db.ping', None, 'error')]
    assert perf_events._operation('SELECT  set_config($1, $2, true)') == 'set_config'
    assert perf_events._operation('private_command') == 'other'
