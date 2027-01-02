"""Behavioral unit tests for PersistenceManager against real SQLite."""

from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest
import sqlalchemy
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import declarative_base

from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import TransactionRollbackOnlyError, TenantScopeRequiredError


class _SilentLogger:
    def debug(self, *_args, **_kwargs) -> None:
        pass

    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass

    def error(self, *_args, **_kwargs) -> None:
        pass


_DemoBase = declarative_base()


class _DemoItem(_DemoBase):
    __tablename__ = 'demo_items'

    id = sqlalchemy.Column(sqlalchemy.Integer, primary_key=True)
    name = sqlalchemy.Column(sqlalchemy.String(64), nullable=False)
    created_at = sqlalchemy.Column(sqlalchemy.DateTime, nullable=False)


async def _make_manager(
    tmp_path,
    *,
    mode: PersistenceMode = PersistenceMode.OSS_COMPAT,
    create_table: bool = True,
):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "mgr_methods.db"}')
    if create_table:
        async with engine.begin() as conn:
            await conn.run_sync(_DemoBase.metadata.create_all)
    ap = SimpleNamespace(logger=_SilentLogger())
    mgr = PersistenceManager(ap, mode=mode)
    mgr.db = SimpleNamespace(get_engine=lambda: engine)
    return mgr, engine


@pytest.mark.asyncio
async def test_execute_async_commits_and_returns_real_rows_in_oss_mode(tmp_path):
    mgr, engine = await _make_manager(tmp_path)
    try:
        created = datetime.datetime(2026, 5, 1, 12, 30, 0)
        await mgr.execute_async(
            sqlalchemy.insert(_DemoItem).values(id=1, name='alpha', created_at=created),
        )

        # Verify persistence across an independent connection (proves commit happened).
        async with engine.connect() as verify_conn:
            persisted = (
                await verify_conn.execute(sqlalchemy.select(_DemoItem.name).where(_DemoItem.id == 1))
            ).scalar_one()
        assert persisted == 'alpha'

        result = await mgr.execute_async(sqlalchemy.select(_DemoItem.id, _DemoItem.name).where(_DemoItem.id == 1))
        assert result.one() == (1, 'alpha')
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_execute_async_in_active_tenant_uow_commits_and_marks_rollback_only_on_error(tmp_path):
    mgr, engine = await _make_manager(tmp_path, mode=PersistenceMode.CLOUD_RUNTIME)
    try:
        created = datetime.datetime(2026, 5, 1, 12, 30, 0)
        async with mgr.tenant_uow('ws-a'):
            await mgr.execute_async(
                sqlalchemy.insert(_DemoItem).values(id=1, name='committed', created_at=created),
            )
            in_tx = await mgr.execute_async(sqlalchemy.select(_DemoItem.name).where(_DemoItem.id == 1))
            assert in_tx.scalar_one() == 'committed'

        async with engine.connect() as verify_conn:
            assert (await verify_conn.execute(sqlalchemy.select(_DemoItem.name))).scalars().all() == ['committed']

        # Even if caller catches a DB error inside tenant_uow, the transaction must fail closed and roll back.
        with pytest.raises(TransactionRollbackOnlyError):
            async with mgr.tenant_uow('ws-a'):
                await mgr.execute_async(
                    sqlalchemy.insert(_DemoItem).values(id=2, name='must-roll-back', created_at=created),
                )
                with pytest.raises(IntegrityError):
                    await mgr.execute_async(
                        sqlalchemy.insert(_DemoItem).values(id=1, name='duplicate-pk', created_at=created),
                    )

        async with engine.connect() as verify_conn:
            assert (await verify_conn.execute(sqlalchemy.select(_DemoItem.id))).scalars().all() == [1]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_execute_async_cloud_runtime_requires_explicit_scope_and_honors_tenant_scope(tmp_path):
    mgr, engine = await _make_manager(tmp_path, mode=PersistenceMode.CLOUD_RUNTIME)
    try:
        created = datetime.datetime(2026, 5, 1, 12, 30, 0)
        with pytest.raises(TenantScopeRequiredError):
            await mgr.execute_async(
                sqlalchemy.insert(_DemoItem).values(id=10, name='unscoped', created_at=created),
            )

        async with engine.connect() as verify_conn:
            assert (await verify_conn.execute(sqlalchemy.select(_DemoItem.id))).scalars().all() == []

        async with mgr.tenant_scope('ws-a'):
            await mgr.execute_async(
                sqlalchemy.insert(_DemoItem).values(id=10, name='scoped', created_at=created),
            )
            fetched = await mgr.execute_async(sqlalchemy.select(_DemoItem.name).where(_DemoItem.id == 10))
            assert fetched.scalar_one() == 'scoped'

        async with engine.connect() as verify_conn:
            assert (await verify_conn.execute(sqlalchemy.select(_DemoItem.name))).scalars().all() == ['scoped']
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_table_exists_checks_actual_sqlite_schema(tmp_path):
    mgr, engine = await _make_manager(tmp_path, create_table=False)
    try:
        assert await mgr.table_exists('demo_items') is False

        async with engine.begin() as conn:
            await conn.run_sync(_DemoBase.metadata.create_all)

        assert await mgr.table_exists('demo_items') is True
        assert await mgr.table_exists('nonexistent_table') is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_get_db_engine_returns_bound_engine_and_raises_when_uninitialized(tmp_path):
    mgr, engine = await _make_manager(tmp_path, create_table=False)
    try:
        assert mgr.get_db_engine() is engine
        mgr.db = None
        with pytest.raises(AttributeError):
            mgr.get_db_engine()
    finally:
        await engine.dispose()


def test_serialize_model_formats_datetimes_and_respects_masked_columns():
    mgr = PersistenceManager(SimpleNamespace(logger=_SilentLogger()))
    ts = datetime.datetime(2026, 5, 1, 12, 30, 45)
    item = _DemoItem(id=7, name='secret-name', created_at=ts)

    assert mgr.serialize_model(_DemoItem, item) == {
        'id': 7,
        'name': 'secret-name',
        'created_at': '2026-05-01T12:30:45',
    }
    assert mgr.serialize_model(_DemoItem, item, masked_columns=['name']) == {
        'id': 7,
        'created_at': '2026-05-01T12:30:45',
    }
    assert mgr.serialize_model(_DemoItem, item, masked_columns=['id', 'name', 'created_at']) == {}
