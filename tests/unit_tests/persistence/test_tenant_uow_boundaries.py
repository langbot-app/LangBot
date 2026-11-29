"""Trusted persistence scope boundaries: error propagation, cross-task isolation and identity."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import CrossScopeTransactionError


pytestmark = pytest.mark.asyncio


@pytest.fixture
async def manager(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "boundaries.db"}')
    instance = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    instance.db = SimpleNamespace(get_engine=lambda: engine)
    table = sa.Table('boundary_rows', sa.MetaData(), sa.Column('id', sa.Integer, primary_key=True))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(table.metadata.create_all)
        yield instance
    finally:
        await engine.dispose()


async def test_scope_boundary_propagates_body_error_and_clears_scope(manager) -> None:
    with pytest.raises(RuntimeError, match='boom'):
        async with manager.tenant_scope('workspace-a'):
            raise RuntimeError('boom')
    assert manager.current_scope() is None


async def test_nested_scope_boundary_propagates_body_error(manager) -> None:
    with pytest.raises(RuntimeError, match='nested boom'):
        async with manager.tenant_scope('workspace-a'):
            async with manager.tenant_scope('workspace-a'):
                raise RuntimeError('nested boom')
    assert manager.current_scope() is None


async def test_scope_boundary_rejects_other_workspace_during_active_transaction(manager) -> None:
    async with manager.tenant_uow('workspace-a'):
        with pytest.raises(CrossScopeTransactionError, match='while workspace scope is active'):
            async with manager.tenant_scope('workspace-b'):
                pass


async def test_scope_boundary_rejects_inherited_transaction_in_child_task(manager) -> None:
    async with manager.tenant_uow('workspace-a'):

        async def inherited_scope() -> None:
            async with manager.tenant_scope('workspace-a'):
                pass

        with pytest.raises(CrossScopeTransactionError, match='cannot be inherited by child tasks'):
            await asyncio.create_task(inherited_scope())


async def test_unit_of_work_exposes_workspace_only_for_workspace_scope(manager) -> None:
    async with manager.tenant_uow('workspace-a') as uow:
        assert uow.workspace_uuid == 'workspace-a'
    async with manager.account_discovery_uow('10000000-0000-0000-0000-000000000001') as uow:
        assert uow.workspace_uuid is None


async def test_unit_of_work_session_property_rejects_child_task(manager) -> None:
    async with manager.tenant_uow('workspace-a') as uow:

        async def inherited_session():
            return uow.session

        with pytest.raises(CrossScopeTransactionError, match='cannot be inherited by child tasks'):
            await asyncio.create_task(inherited_session())
