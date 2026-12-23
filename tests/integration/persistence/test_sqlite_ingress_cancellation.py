"""A disconnected OneBot peer must not prevent an independent workflow write."""

import asyncio
from types import SimpleNamespace

import aiosqlite
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app  # noqa: F401 - register database managers
from langbot.pkg.persistence.databases.sqlite import SQLiteDatabaseManager
from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork
from langbot.pkg.persistence.write_admission import write_slot


@pytest.mark.integration
@pytest.mark.asyncio
async def test_cancel_ingress_during_read_after_write_releases_sqlite_writer(tmp_path, monkeypatch):
    config = {'database': {'sqlite': {'path': str(tmp_path / 'ingress.db')}}}
    manager = SQLiteDatabaseManager(SimpleNamespace(instance_config=SimpleNamespace(data=config)))
    await manager.initialize()
    engine = manager.get_engine()
    records = sa.Table('ingress_probe', sa.MetaData(), sa.Column('id', sa.Integer, primary_key=True))
    opened = asyncio.Event()
    execute = aiosqlite.Cursor.execute
    invalidated = []

    @sa.event.listens_for(engine.sync_engine, 'invalidate')
    def on_invalidate(connection, record, error):
        invalidated.append((isinstance(error, asyncio.CancelledError), connection.driver_connection.in_transaction))

    async def hold_select(cursor, sql, *args, **kwargs):
        result = await execute(cursor, sql, *args, **kwargs)
        if 'FROM ingress_probe' in sql and not opened.is_set():
            # The driver has a live cursor, but the awaiting request has not received it yet.
            opened.set()
            await asyncio.Event().wait()
        return result

    async def record_ingress():
        async with (
            write_slot(engine, 'monitoring.ingress'),
            TenantUnitOfWork(engine, workspace_uuid='workspace') as uow,
        ):
            await uow.session.execute(records.insert().values(id=1))
            await uow.session.execute(sa.select(records.c.id).with_for_update())

    try:
        async with engine.begin() as conn:
            await conn.run_sync(records.metadata.create_all)
        monkeypatch.setattr(aiosqlite.Cursor, 'execute', hold_select)
        task = asyncio.create_task(record_ingress())
        try:
            await asyncio.wait_for(opened.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        async with engine.begin() as conn:
            await conn.exec_driver_sql('PRAGMA busy_timeout=300')
            await conn.execute(records.insert().values(id=2))
            assert (await conn.execute(sa.select(records.c.id))).scalars().all() == [2]
        assert invalidated == [(True, False)]
    finally:
        await engine.dispose()
