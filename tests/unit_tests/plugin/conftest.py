"""Database fixture for plugin persistence behavior tests."""

import logging
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.bstorage import BinaryStorage
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV


@pytest.fixture(autouse=True)
def clean_file_transfer_env():
    original = os.environ.get(PLUGIN_FILE_STORAGE_DIR_ENV)
    yield
    if original is None:
        os.environ.pop(PLUGIN_FILE_STORAGE_DIR_ENV, None)
    else:
        os.environ[PLUGIN_FILE_STORAGE_DIR_ENV] = original


@pytest.fixture
async def plugin_db():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as connection:
            await connection.execute(text('PRAGMA foreign_keys=ON'))
            await connection.run_sync(
                Base.metadata.create_all,
                tables=[User.__table__, Workspace.__table__, PluginSetting.__table__, BinaryStorage.__table__],
            )
        async with AsyncSession(engine, expire_on_commit=False) as session:
            session.add_all(
                Workspace(
                    uuid=workspace,
                    instance_uuid='instance-a',
                    name=workspace,
                    slug=workspace,
                    source='cloud_projection',
                )
                for workspace in ('workspace-a', 'workspace-b')
            )
            await session.flush()
            yield session
    finally:
        await engine.dispose()


@pytest.fixture
async def projected_app(plugin_db):
    """Two active Cloud workspaces with real discovery and tenant reads."""
    from langbot.pkg.persistence.mgr import PersistenceManager
    from langbot.pkg.workspace.policy import CloudWorkspacePolicy
    from langbot.pkg.workspace.service import WorkspaceService

    connection = await plugin_db.connection()
    await connection.run_sync(WorkspaceExecutionState.__table__.create)
    for workspace in ('workspace-a', 'workspace-b'):
        plugin_db.add(WorkspaceExecutionState(workspace_uuid=workspace, instance_uuid='instance-a', source='cloud'))
    await plugin_db.commit()
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        logger=logging.getLogger(__name__),
    )
    app.persistence_mgr = PersistenceManager(app)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: plugin_db.bind)
    app.workspace_service = WorkspaceService(app, policy=CloudWorkspacePolicy(), instance_uuid='instance-a')
    return app
