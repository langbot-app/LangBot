"""Characterize persistence manager startup, scoped execution, and resource boundaries."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence import agent, model, workspace  # noqa: F401
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.persistence import mgr as persistence_mgr_module
from langbot.pkg.persistence.databases.sqlite import SQLiteDatabaseManager
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import (
    CrossScopeTransactionError,
    PersistenceScopeKind,
    TenantScopeRequiredError,
)
from langbot.pkg.persistence.write_admission import enable_sqlite_write_queue


def _application(tmp_path, *, database_use: str = 'sqlite') -> SimpleNamespace:
    return SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'database': {
                    'use': database_use,
                    'sqlite': {'path': str(tmp_path / 'manager.db')},
                },
            }
        ),
        logger=logging.getLogger('test-persistence-manager-boundaries'),
    )


@pytest.fixture(autouse=True)
def _runtime_instance(monkeypatch) -> None:
    monkeypatch.setattr(persistence_mgr_module.constants, 'instance_id', 'test-instance')


async def _sqlite_manager(tmp_path) -> tuple[PersistenceManager, object]:
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "scoped.db"}')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            sa.insert(workspace.Workspace).values(
                uuid='workspace-a',
                instance_uuid='instance-a',
                name='workspace-a',
                slug='workspace-a',
                source='cloud_projection',
            )
        )
    manager = PersistenceManager(SimpleNamespace())
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    return manager, engine


@pytest.mark.asyncio
async def test_initialize_bootstraps_sqlite_schema_and_updates_compatibility_provider(tmp_path) -> None:
    ap = _application(tmp_path)
    manager = PersistenceManager(ap)
    ap.persistence_mgr = manager
    try:
        await manager.initialize()

        assert await manager.table_exists('workspaces') is True
        assert await manager.table_exists('table_that_does_not_exist') is False
        workspace_uuids = (await manager.execute_async(sa.select(workspace.Workspace.uuid))).scalars().all()
        assert len(workspace_uuids) == 1

        row = (
            await manager.execute_async(
                sa.select(model.ModelProvider.base_url).where(model.ModelProvider.requester == 'space-chat-completions')
            )
        ).scalar_one()
        assert row == 'https://api.langbot.cloud/v1'

        ap.instance_config.data['space'] = {'models_gateway_api_url': 'https://models.example.invalid/v1'}
        await manager.write_space_model_providers()
        updated = (
            await manager.execute_async(
                sa.select(model.ModelProvider.base_url).where(model.ModelProvider.requester == 'space-chat-completions')
            )
        ).scalar_one()
        assert updated == 'https://models.example.invalid/v1'

        ap.deployment = SimpleNamespace(multi_workspace_enabled=True)
        ap.instance_config.data['space'] = {'models_gateway_api_url': 'https://ignored.example.invalid/v1'}
        await manager.write_space_model_providers()
        untouched = (
            await manager.execute_async(
                sa.select(model.ModelProvider.base_url).where(model.ModelProvider.requester == 'space-chat-completions')
            )
        ).scalar_one()
        assert untouched == 'https://models.example.invalid/v1'

        ap.deployment = SimpleNamespace()
        ap.instance_config.data['space'] = {'models_gateway_api_url': 'https://final.example.invalid/v1'}
        await manager.write_space_model_providers()
        final = (
            await manager.execute_async(
                sa.select(model.ModelProvider.base_url).where(model.ModelProvider.requester == 'space-chat-completions')
            )
        ).scalar_one()
        assert final == 'https://final.example.invalid/v1'
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_initialize_refuses_to_reuse_a_different_runtime_instance_uuid(tmp_path, monkeypatch) -> None:
    ap = _application(tmp_path)
    manager = PersistenceManager(ap)
    ap.persistence_mgr = manager
    try:
        await manager.initialize()
        monkeypatch.setattr(persistence_mgr_module.constants, 'instance_id', 'another-instance')
        with pytest.raises(RuntimeError, match='instance UUID'):
            await manager.create_tables()
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_create_tables_rejects_an_empty_runtime_instance_uuid(tmp_path, monkeypatch) -> None:
    ap = _application(tmp_path)
    manager = PersistenceManager(ap)
    ap.persistence_mgr = manager
    try:
        await manager.initialize()
        monkeypatch.setattr(persistence_mgr_module.constants, 'instance_id', '   ')
        with pytest.raises(RuntimeError, match='instance UUID is empty'):
            await manager.create_tables()
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_execute_async_commits_in_oss_mode_and_requires_a_scope_in_cloud_mode(tmp_path) -> None:
    manager, engine = await _sqlite_manager(tmp_path)
    try:
        await manager.execute_async(
            sa.insert(workspace.Workspace).values(
                uuid='workspace-b',
                instance_uuid='instance-a',
                name='workspace-b',
                slug='workspace-b',
                source='cloud_projection',
            )
        )
        async with engine.connect() as connection:
            persisted = await connection.scalar(
                sa.select(sa.func.count())
                .select_from(workspace.Workspace)
                .where(workspace.Workspace.uuid == 'workspace-b')
            )
        assert persisted == 1

        cloud = PersistenceManager(SimpleNamespace(), mode=PersistenceMode.CLOUD_RUNTIME)
        cloud.db = SimpleNamespace(get_engine=lambda: engine)
        with pytest.raises(TenantScopeRequiredError, match='explicit Workspace or discovery scope'):
            await cloud.execute_async(sa.text('SELECT 1'))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_workspace_read_grouping_preserves_scope_and_session_ownership(tmp_path, monkeypatch):
    manager, engine = await _sqlite_manager(tmp_path)
    try:
        assert not manager.can_group_workspace_reads('a')
        manager.db.name = 'postgresql'
        monkeypatch.delattr(engine.sync_engine.dialect, 'default_isolation_level')
        assert not manager.can_group_workspace_reads('a')
        monkeypatch.setattr(engine.sync_engine.dialect, 'default_isolation_level', 'READ COMMITTED', raising=False)
        with monkeypatch.context() as patch:
            patch.setattr(engine.sync_engine, 'get_execution_options', lambda: {'isolation_level': 'REPEATABLE READ'})
            assert not manager.can_group_workspace_reads('a')
        assert manager.can_group_workspace_reads('a')
        async with manager.tenant_scope('a'):
            assert manager.can_group_workspace_reads('a')
            assert not manager.can_group_workspace_reads('b')
            async with manager.tenant_uow('a'):
                assert not manager.can_group_workspace_reads('a')
        manager.mode = PersistenceMode.CLOUD_RUNTIME
        assert not manager.can_group_workspace_reads('a')
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_scope_helpers_track_the_transaction_and_release_the_after_commit_gate(tmp_path) -> None:
    manager, engine = await _sqlite_manager(tmp_path)
    try:
        assert manager.current_session() is None
        assert manager.current_scope() is None
        assert manager.create_after_commit_gate() is None

        async with manager.tenant_uow('workspace-a') as uow:
            assert manager.current_session() is uow.session
            assert manager.current_scope().kind is PersistenceScopeKind.WORKSPACE
            assert manager.require_current_session(PersistenceScopeKind.WORKSPACE) is uow.session
            with pytest.raises(CrossScopeTransactionError, match='is not valid here'):
                manager.require_current_session(PersistenceScopeKind.ACCOUNT_DISCOVERY)
            gate = manager.create_after_commit_gate()
            assert gate is not None and not gate.done()
            await uow.execute(sa.select(workspace.Workspace.uuid))

        assert gate.done() and gate.result() is None
        assert manager.current_session() is None
        assert manager.current_scope() is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_child_task_cannot_inherit_the_parent_scoped_transaction(tmp_path) -> None:
    manager, engine = await _sqlite_manager(tmp_path)
    try:
        async with manager.tenant_uow('workspace-a'):

            async def inspect_child_context() -> None:
                with pytest.raises(CrossScopeTransactionError, match='cannot be inherited by child tasks'):
                    manager.current_session()
                with pytest.raises(CrossScopeTransactionError, match='cannot be inherited by child tasks'):
                    manager.current_scope()
                with pytest.raises(CrossScopeTransactionError, match='cannot be inherited by child tasks'):
                    manager.create_after_commit_gate()

            await asyncio.create_task(inspect_child_context())
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_serialize_model_masks_columns_and_formats_datetimes() -> None:
    created_at = dt.datetime(2026, 11, 29, 12, 34, 56)
    instance = agent.Agent(
        workspace_uuid='workspace-a',
        uuid='agent-a',
        name='agent-a',
        description='boundary',
        created_at=created_at,
    )
    serialized = PersistenceManager(SimpleNamespace()).serialize_model(
        agent.Agent, instance, masked_columns=['description']
    )
    assert serialized['created_at'] == created_at.isoformat()
    assert serialized['uuid'] == 'agent-a'
    assert 'description' not in serialized


@pytest.mark.asyncio
async def test_resource_stats_and_shutdown_tolerate_partial_manager_state() -> None:
    without_database = PersistenceManager(SimpleNamespace())
    assert without_database.get_resource_stats() == {}
    assert await without_database.shutdown() is None

    failing = PersistenceManager(SimpleNamespace())
    failing.db = SimpleNamespace(resource_stats=lambda: (_ for _ in ()).throw(RuntimeError('pool closed')))
    assert failing.get_resource_stats() == {}

    healthy = PersistenceManager(SimpleNamespace())
    healthy.db = SimpleNamespace(resource_stats=lambda: {'pool_idle': 2})
    assert healthy.get_resource_stats() == {'pool_idle': 2}

    dispose = AsyncMock()
    disposed = PersistenceManager(SimpleNamespace())
    disposed.db = SimpleNamespace(engine=SimpleNamespace(dispose=dispose))
    await disposed.shutdown()
    dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_sqlite_foreign_keys_are_enabled_once_for_pooled_connections(tmp_path) -> None:
    manager, engine = await _sqlite_manager(tmp_path)
    try:
        # The post-migration hook must install the listener on its own; calling
        # _enable_sqlite_foreign_keys() first would mask a skipped installation.
        await manager._enable_sqlite_foreign_keys_after_migration()
        async with manager.get_db_engine().connect() as connection:
            assert await connection.scalar(sa.text('PRAGMA foreign_keys')) == 1

        manager._enable_sqlite_foreign_keys()
        manager._enable_sqlite_foreign_keys()
        await manager.get_db_engine().dispose()
        async with manager.get_db_engine().connect() as connection:
            assert await connection.scalar(sa.text('PRAGMA foreign_keys')) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_initialize_enables_foreign_keys_for_new_sqlite_connections(tmp_path) -> None:
    ap = _application(tmp_path)
    manager = PersistenceManager(ap)
    ap.persistence_mgr = manager
    try:
        await manager.initialize()

        await manager.get_db_engine().dispose()
        async with manager.get_db_engine().connect() as connection:
            assert await connection.scalar(sa.text('PRAGMA foreign_keys')) == 1

        await manager._enable_sqlite_foreign_keys_after_migration()
        async with manager.get_db_engine().connect() as connection:
            assert await connection.scalar(sa.text('PRAGMA foreign_keys')) == 1
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_empty_schema_probe_reports_true_before_bootstrap(tmp_path) -> None:
    ap = _application(tmp_path)
    database_manager = SQLiteDatabaseManager(ap)
    await database_manager.initialize()
    manager = PersistenceManager(ap)
    manager.db = database_manager
    try:
        assert await manager._is_empty_schema() is True
    finally:
        await database_manager.engine.dispose()


@pytest.mark.asyncio
async def test_tenant_write_uow_outside_a_transaction_uses_a_write_slot(tmp_path) -> None:
    manager, engine = await _sqlite_manager(tmp_path)
    try:
        async with manager.tenant_write_uow('workspace-a') as uow:
            assert (await uow.execute(sa.select(workspace.Workspace.uuid))).scalar_one() == 'workspace-a'
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_nested_tenant_write_uow_reuses_the_owned_transaction(tmp_path) -> None:
    manager, engine = await _sqlite_manager(tmp_path)
    enable_sqlite_write_queue(engine)
    try:
        async with manager.tenant_write_uow('workspace-a') as outer:
            assert (await outer.execute(sa.select(workspace.Workspace.uuid))).scalar_one() == 'workspace-a'
            async with manager.tenant_write_uow('workspace-a') as inner:
                assert (await inner.execute(sa.select(workspace.Workspace.uuid))).scalar_one() == 'workspace-a'
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_database_maintenance_hooks_use_only_the_sqlite_engine(tmp_path, monkeypatch):
    from langbot.pkg.persistence import sqlite_reclamation, sqlite_startup
    from langbot.pkg.persistence.databases.postgresql import PostgreSQLDatabaseManager

    checkpoint = AsyncMock()
    reclaim = AsyncMock()
    monkeypatch.setattr(sqlite_startup, 'checkpoint_after_migration', checkpoint)
    monkeypatch.setattr(sqlite_reclamation, 'reclaim_free_pages', reclaim)
    ap = _application(tmp_path)
    sqlite = SQLiteDatabaseManager(ap)
    await sqlite.initialize()
    try:
        postgres = PostgreSQLDatabaseManager(ap)
        for db in (sqlite, postgres):
            await db.checkpoint_after_migration()
            await db.enable_foreign_keys_after_migration()
            db.enable_foreign_keys()
            assert await db.reclaim_storage() is None
        checkpoint.assert_awaited_once_with(sqlite.engine)
        reclaim.assert_awaited_once_with(sqlite.engine)
        async with sqlite.engine.connect() as connection:
            assert await connection.scalar(sa.text('PRAGMA foreign_keys')) == 1
    finally:
        await sqlite.engine.dispose()


@pytest.mark.asyncio
async def test_reclaim_uses_the_overridden_engine(tmp_path, monkeypatch):
    from langbot.pkg.persistence import sqlite_reclamation
    from langbot.pkg.persistence.databases.postgresql import PostgreSQLDatabaseManager

    manager = PersistenceManager(_application(tmp_path))
    manager.db = PostgreSQLDatabaseManager(manager.ap)
    engine = create_async_engine('sqlite+aiosqlite://')
    monkeypatch.setattr(manager, 'get_db_engine', lambda: engine)
    reclaim = AsyncMock()
    monkeypatch.setattr(sqlite_reclamation, 'reclaim_free_pages', reclaim)
    try:
        await manager.reclaim_storage()
        reclaim.assert_awaited_once_with(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_spec_mock_database_preserves_verified_sqlite_migration_backup(tmp_path):
    from langbot.pkg.persistence import alembic_runner

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "legacy.db"}')
    manager = PersistenceManager(_application(tmp_path))
    manager.db = Mock(spec=SQLiteDatabaseManager)
    manager.db.engine = engine
    manager.db.get_engine.return_value = engine
    source = '0041_resource_urls'
    target = '0042_sqlite_incremental_vacuum'
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql('PRAGMA auto_vacuum=NONE')
        await alembic_runner.run_alembic_stamp(engine, source)
        await manager._run_alembic_migrations(target)

        assert await alembic_runner.get_alembic_current(engine) == target
        (backup,) = (tmp_path / 'migration-backups').glob('*.sqlite3')
        with closing(sqlite3.connect(f'{backup.as_uri()}?mode=ro', uri=True)) as snapshot:
            assert snapshot.execute('PRAGMA quick_check').fetchall() == [('ok',)]
            assert snapshot.execute('SELECT version_num FROM alembic_version').fetchall() == [(source,)]
    finally:
        await engine.dispose()
