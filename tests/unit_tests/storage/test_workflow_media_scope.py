"""Workflow trigger images are published under the run's Workspace scope."""

import base64
import logging
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.entity.persistence.content import ContentAlias, ContentObject
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import TenantScopeRequiredError
from langbot.pkg.storage.mgr import StorageMgr

WORKSPACE = '00000000-0000-0000-0000-000000000001'
PNG = base64.b64encode(b'\x89PNG\r\n\x1a\nimage').decode()


@pytest.fixture(params=[PersistenceMode.OSS_COMPAT, PersistenceMode.CLOUD_RUNTIME])
async def ap(tmp_path, request):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "content.db"}')

    async def binding(workspace, expected_generation=None):
        return SimpleNamespace(instance_uuid='instance', workspace_uuid=workspace, placement_generation=1)

    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'storage': {'use': 'persistent'}}),
        workspace_service=SimpleNamespace(instance_uuid='instance', get_execution_binding=binding),
        logger=logging.getLogger(__name__),
    )
    app.persistence_mgr = PersistenceManager(app, mode=request.param)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine, name='sqlite')
    async with engine.begin() as connection:
        workspaces = sa.Table('workspaces', sa.MetaData(), sa.Column('uuid', sa.String(36), primary_key=True))
        await connection.run_sync(lambda sync: workspaces.create(sync))
        await connection.execute(sa.insert(workspaces).values([{'uuid': WORKSPACE}]))
        await connection.run_sync(lambda sync: ContentObject.__table__.create(sync))
        await connection.run_sync(lambda sync: ContentAlias.__table__.create(sync))
    app.storage_mgr = StorageMgr(app)
    try:
        yield app
    finally:
        await app.storage_mgr.content_store.shutdown()
        await engine.dispose()


def _chain():
    return [{'type': 'Plain', 'text': 'look'}, {'type': 'Image', 'base64': f'data:image/png;base64,{PNG}'}]


@pytest.mark.asyncio
async def test_unscoped_externalize_fails_without_workspace_scope(ap):
    # The pre-fix workflow path: no Workspace scope is bound for self-hosted messages.
    with pytest.raises(TenantScopeRequiredError):
        await ap.storage_mgr.media_cache.externalize_chain_dump(_chain())


@pytest.mark.asyncio
async def test_workflow_externalizes_trigger_images_in_workspace_scope(ap):
    chain = await WorkflowService(ap)._externalize_message_chain(WORKSPACE, _chain())

    image = chain[1]
    assert image['url'].startswith('/api/v1/files/media/')
    assert 'base64' not in image or not image['base64']
    assert await ap.storage_mgr.content_store.get_public_media(image['storage_key']) is not None


@pytest.mark.asyncio
async def test_workflow_externalize_nests_inside_an_existing_workspace_scope(ap):
    async with ap.persistence_mgr.tenant_scope(WORKSPACE):
        chain = await WorkflowService(ap)._externalize_message_chain(WORKSPACE, _chain())
    assert chain[1]['url'].startswith('/api/v1/files/media/')
