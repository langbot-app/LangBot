"""Characterize exact lease-expiry edges and non-owner exit for filesystem migration."""

from __future__ import annotations

import hashlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence import workspace  # noqa: F401
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.persistence.legacy_migration import MigrationBusyError, MigrationLeaseLostError, WorkspaceMigration
from langbot.pkg.persistence.mgr import PersistenceManager


async def _sqlite_application(context: ExecutionContext):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    binding = SimpleNamespace(
        instance_uuid=context.instance_uuid,
        workspace_uuid=context.workspace_uuid,
        placement_generation=context.placement_generation,
    )
    ap = SimpleNamespace(
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=binding)),
        logger=logging.getLogger('test-legacy-migration-lease-edges'),
        persistence_mgr=None,
    )
    manager = PersistenceManager(ap)
    manager.db = SimpleNamespace(engine=engine, get_engine=lambda: engine)
    ap.persistence_mgr = manager
    return ap, engine


def _state(instance_uuid: str, *, status: str, owner: str | None, lease_until: float, progress: dict | None = None):
    return {
        'schema': 1,
        'instance_uuid': instance_uuid,
        'status': status,
        'owner': owner,
        'lease_until': lease_until,
        'progress': {} if progress is None else progress,
    }


async def _seed(engine, key: str, workspace_uuid: str, state: dict) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            sa.insert(WorkspaceMetadata).values(
                workspace_uuid=workspace_uuid,
                key=key,
                value=WorkspaceMigration._encode(state),
            )
        )


@pytest.mark.asyncio
async def test_expired_lease_at_the_exact_current_second_can_be_taken_over(monkeypatch) -> None:
    context = ExecutionContext(instance_uuid='inst-1', workspace_uuid='ws-1', placement_generation=1)
    ap, engine = await _sqlite_application(context)
    clock = {'now': 5000.0}

    async def fixed_now(self, _uow):
        return clock['now']

    monkeypatch.setattr(WorkspaceMigration, '_now', fixed_now)
    key = f'skills-v1:{hashlib.sha256(context.instance_uuid.encode()).hexdigest()}'
    try:
        await _seed(
            engine,
            key,
            context.workspace_uuid,
            _state('inst-1', status='running', owner='old-owner', lease_until=5000.0),
        )

        takeover = WorkspaceMigration(ap, context, 'skills-v1')
        async with takeover:
            assert takeover._acquired is True
            assert takeover.owner != 'old-owner'
            running = await takeover.checkpoint()
            assert running is not None
            assert running['status'] == 'running'
            assert running['owner'] == takeover.owner
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_owner_lease_expiring_exactly_now_loses_its_transaction(monkeypatch) -> None:
    context = ExecutionContext(instance_uuid='inst-1', workspace_uuid='ws-1', placement_generation=1)
    ap, engine = await _sqlite_application(context)
    clock = {'now': 1000.0}

    async def fixed_now(self, _uow):
        return clock['now']

    monkeypatch.setattr(WorkspaceMigration, '_now', fixed_now)
    try:
        migration = WorkspaceMigration(ap, context, 'storage-v1')
        async with migration:
            running = await migration.checkpoint()
            assert running is not None
            clock['now'] = running['lease_until']
            with pytest.raises(MigrationLeaseLostError, match='expired or changed owner'):
                async with migration.transaction():
                    pytest.fail('An owner at the exact expiry instant must not keep the lease')
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_exit_without_acquired_lease_does_not_touch_the_checkpoint() -> None:
    context = ExecutionContext(instance_uuid='inst-1', workspace_uuid='ws-1', placement_generation=1)
    ap, engine = await _sqlite_application(context)
    try:
        migration = WorkspaceMigration(ap, context, 'storage-v1')
        assert await migration.__aexit__(None, None, None) is None
        assert await migration.checkpoint() is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_active_lease_blocks_a_second_owner_before_any_write(monkeypatch) -> None:
    context = ExecutionContext(instance_uuid='inst-1', workspace_uuid='ws-1', placement_generation=1)
    ap, engine = await _sqlite_application(context)
    clock = {'now': 2000.0}

    async def fixed_now(self, _uow):
        return clock['now']

    monkeypatch.setattr(WorkspaceMigration, '_now', fixed_now)
    try:
        first = WorkspaceMigration(ap, context, 'storage-v1')
        async with first:
            clock['now'] = 2000.001
            contender = WorkspaceMigration(ap, context, 'storage-v1')
            with pytest.raises(MigrationBusyError, match='Another Core owns this filesystem migration'):
                async with contender:
                    pytest.fail('A live lease must not be stolen')
    finally:
        await engine.dispose()
