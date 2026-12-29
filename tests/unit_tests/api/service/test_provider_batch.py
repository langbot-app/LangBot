"""New providers and their first models share a transaction outcome."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.model import (
    ASRModelsService,
    EmbeddingModelsService,
    LLMModelsService,
    RerankModelsService,
    TTSModelsService,
)
from langbot.pkg.api.http.service.provider import ModelProviderService
from langbot.pkg.entity.persistence.model import (
    ASRModel,
    CodexCredential,
    EmbeddingModel,
    LLMModel,
    ModelProvider,
    RerankModel,
    TTSModel,
)
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr.requester import ProviderAPIRequester

pytestmark = pytest.mark.asyncio
CTX = ExecutionContext('instance', 'studio', 1)
FAMILIES = [
    (LLMModelsService, 'llm', LLMModel),
    (EmbeddingModelsService, 'embedding', EmbeddingModel),
    (RerankModelsService, 'rerank', RerankModel),
    (ASRModelsService, 'asr', ASRModel),
    (TTSModelsService, 'tts', TTSModel),
]


class LocalRequester(ProviderAPIRequester):
    async def invoke_llm(self, *args, **kwargs):
        raise AssertionError('Catalog operations must not call a model')

    async def aclose(self):
        self.ap.closed.append(self)


@pytest.fixture
async def catalog(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "catalog.db"}')
    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={}),
        closed=[],
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=CTX)),
    )
    db = ap.persistence_mgr = PersistenceManager(ap)
    db.db = SimpleNamespace(get_engine=lambda: engine)
    manager = ap.model_mgr = ModelManager(ap)
    manager.requester_dict['local'] = LocalRequester
    manager.requester_components = [SimpleNamespace(metadata=SimpleNamespace(name='local'), spec={})]
    ap.provider_service = ModelProviderService(ap)
    try:
        async with engine.begin() as conn:
            for table in (ModelProvider, CodexCredential, *(cls for _, _, cls in FAMILIES)):
                await conn.run_sync(table.__table__.create)
        yield ap
    finally:
        await manager.shutdown()
        await engine.dispose()


async def add_provider(ap, name='Local'):
    return await ap.provider_service.create_provider(
        CTX, {'name': name, 'requester': 'local', 'base_url': 'https://example.invalid'}
    )


@pytest.mark.parametrize('rollback', [True, False])
@pytest.mark.parametrize('mode', ['oss', 'cloud_warm', 'cloud_cold'])
async def test_new_provider_and_models_publish_together(catalog, rollback, mode):
    db, manager = catalog.persistence_mgr, catalog.model_mgr
    if mode != 'oss':
        db.mode = PersistenceMode.CLOUD_RUNTIME
    if mode == 'cloud_warm':
        await manager.ensure_workspace_loaded(CTX)

    class Abort(Exception):
        pass

    created = []
    try:
        async with db.tenant_uow('studio'):
            provider_id = await add_provider(catalog)
            runtime = await manager.get_provider_by_uuid(CTX, provider_id)
            for service, kind, entity in FAMILIES:
                create = getattr(service(catalog), f'create_{kind}_model')
                lookup = getattr(manager, 'get_model_by_uuid' if kind == 'llm' else f'get_{kind}_model_by_uuid')
                options = {'auto_set_to_default_pipeline': False} if kind == 'llm' else {}
                key = await create(CTX, {'provider_uuid': provider_id, 'name': kind}, **options)
                assert (await lookup(CTX, key)).provider is runtime
                created.append((lookup, key, entity))
                assert not getattr(manager, f'{kind}_model_dict')
            assert not manager.provider_dict
            if rollback:
                raise Abort
    except Abort:
        pass

    if rollback:
        with pytest.raises(ValueError, match='not found'):
            await manager.get_provider_by_uuid(CTX, provider_id)
    else:
        # This read happens immediately, before any explicit task drain.
        committed = await manager.get_provider_by_uuid(CTX, provider_id)
        for lookup, key, _ in created:
            assert (await lookup(CTX, key)).provider is committed

    async with db.get_db_engine().connect() as conn:
        for table in [ModelProvider, *(entity for _, _, entity in created)]:
            assert await conn.scalar(sa.select(sa.func.count()).select_from(table)) == int(not rollback)
    assert catalog.closed == [runtime.requester]
    catalog.logger.exception.assert_not_called()


@pytest.mark.parametrize('delete', [False, True])
async def test_new_provider_batch_publishes_only_the_final_rows(catalog, delete):
    db, manager, service = catalog.persistence_mgr, catalog.model_mgr, catalog.provider_service
    old = await add_provider(catalog, 'Existing')
    previous = await manager.get_provider_by_uuid(CTX, old)
    async with db.tenant_uow('studio'):
        key = await add_provider(catalog)
        await service.update_provider(CTX, key, {'name': 'Final'})
        if delete:
            await service.delete_provider(CTX, key)
        assert list(manager.provider_dict.values()) == [previous]
    # An existing requester stays live while this batch refreshes the catalog.
    assert await manager.get_provider_by_uuid(CTX, old) is previous
    await asyncio.gather(*tuple(service._deletion_tasks))
    if delete:
        with pytest.raises(ValueError, match='not found'):
            await manager.get_provider_by_uuid(CTX, key)
    else:
        assert (await manager.get_provider_by_uuid(CTX, key)).provider_entity.name == 'Final'
    assert previous.requester not in catalog.closed
    catalog.logger.exception.assert_not_called()


@pytest.mark.parametrize('close_early', [False, True])
async def test_shutdown_never_republishes_new_providers(catalog, close_early):
    db, manager = catalog.persistence_mgr, catalog.model_mgr
    async with db.tenant_uow('studio'):
        keys = [await add_provider(catalog, name) for name in ('first', 'second')]
        original = [(await manager.get_provider_by_uuid(CTX, key)).requester for key in keys]
        pending = tuple(manager._creation_tasks)
        if close_early:
            await asyncio.wait_for(manager.shutdown(), timeout=5)
    if not close_early:
        await asyncio.wait_for(manager.shutdown(), timeout=5)
    await asyncio.gather(*pending)
    assert not manager.provider_dict
    assert not manager._creation_views
    assert set(original) <= set(catalog.closed)
    assert len(set(catalog.closed)) == len(catalog.closed)
