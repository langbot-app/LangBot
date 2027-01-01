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
from langbot.pkg.core.task_boundary import create_detached_task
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
async def catalog(tmp_path, request):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "catalog.db"}', **getattr(request, 'param', {}))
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


@pytest.mark.parametrize('action', ['create', 'move', 'delete'])
@pytest.mark.parametrize('mode', ['oss', 'cloud'])
async def test_existing_providers_keep_model_edits_private_until_commit(catalog, action, mode):
    db, manager = catalog.persistence_mgr, catalog.model_mgr
    first, second = await add_provider(catalog, 'A'), await add_provider(catalog, 'B')
    if mode == 'cloud':
        db.mode = PersistenceMode.CLOUD_RUNTIME
        await manager.ensure_workspace_loaded(CTX)

    async def create(kind, service, provider):
        options = {'auto_set_to_default_pipeline': False} if kind == 'llm' else {}
        return await getattr(service, f'create_{kind}_model')(CTX, {'name': kind, 'provider_uuid': provider}, **options)

    services = {kind: service(catalog) for service, kind, _ in FAMILIES}
    keys = {}
    if action != 'create':
        async with db.tenant_scope('studio'):
            for kind, service in services.items():
                keys[kind] = await create(kind, service, first)

    async def bindings():
        result = {}
        for kind in services:
            lookup = getattr(manager, 'get_model_by_uuid' if kind == 'llm' else f'get_{kind}_model_by_uuid')
            try:
                model = await lookup(CTX, keys[kind])
            except ValueError as exc:
                assert 'not found' in str(exc)
            else:
                provider_id = model.provider.provider_entity.uuid
                assert model.provider is await manager.get_provider_by_uuid(CTX, provider_id)
                assert model.provider.requester not in catalog.closed
                result[kind] = provider_id
        return result

    before = {} if action == 'create' else dict.fromkeys(services, first)
    after = {} if action == 'delete' else dict.fromkeys(services, second)

    async def change(rollback):
        async with db.tenant_uow('studio'):
            for kind, service in services.items():
                if action == 'create':
                    keys[kind] = await create(kind, service, second)
                elif action == 'move':
                    await getattr(service, f'update_{kind}_model')(CTX, keys[kind], {'provider_uuid': second})
                else:
                    await getattr(service, f'delete_{kind}_model')(CTX, keys[kind])
            assert await bindings() == after
            assert set(await manager.runtime_llm_models_for_workspace(CTX)) == ({keys['llm']} if after else set())
            if rollback:
                raise RuntimeError('aborted batch')
            assert await create_detached_task(bindings()) == before

    with pytest.raises(RuntimeError, match='aborted batch'):
        await change(True)
    assert await bindings() == before
    await change(False)
    async with db.tenant_uow('studio'):
        assert await bindings() == after
    assert await bindings() == after
    catalog.logger.exception.assert_not_called()


async def _chat(catalog, provider, name):
    return await LLMModelsService(catalog).create_llm_model(
        CTX, {'provider_uuid': provider, 'name': name}, auto_set_to_default_pipeline=False
    )


@pytest.mark.parametrize('catalog', [{'pool_size': 1, 'max_overflow': 0, 'pool_timeout': 0.5}], indirect=True)
async def test_next_transaction_can_read_a_committed_model_while_holding_the_only_connection(catalog, monkeypatch):
    db, manager = catalog.persistence_mgr, catalog.model_mgr
    key = await _chat(catalog, await add_provider(catalog), 'old')
    checked_out = asyncio.Event()
    refresh = manager.refresh_workspace_models

    async def slow_refresh(*args, **kwargs):
        await checked_out.wait()
        return await refresh(*args, **kwargs)

    monkeypatch.setattr(manager, 'refresh_workspace_models', slow_refresh)
    try:
        async with db.tenant_uow('studio'):
            await LLMModelsService(catalog).update_llm_model(CTX, key, {'name': 'saved'})
        async with db.tenant_uow('studio'):
            await db.execute_async(sa.select(LLMModel.uuid))
            checked_out.set()
            assert (await manager.get_model_by_uuid(CTX, key)).model_entity.name == 'saved'
    finally:
        checked_out.set()
    catalog.logger.exception.assert_not_called()


@pytest.mark.parametrize('rollback', [False, True])
async def test_editing_another_model_preserves_held_models_for_future_provider_reloads(catalog, rollback):
    manager = catalog.model_mgr
    first, second = await add_provider(catalog, 'A'), await add_provider(catalog, 'B')
    a = await _chat(catalog, first, 'unchanged')
    b = await _chat(catalog, second, 'edit')
    held = await manager.get_model_by_uuid(CTX, a)
    previous = held.provider
    try:
        async with catalog.persistence_mgr.tenant_uow('studio'):
            await LLMModelsService(catalog).update_llm_model(CTX, b, {'name': 'saved'})
            if rollback:
                raise RuntimeError('cancel edit')
    except RuntimeError as exc:
        assert rollback and str(exc) == 'cancel edit'

    await catalog.provider_service.update_provider(CTX, first, {'base_url': 'https://updated.invalid'})
    current = await manager.get_provider_by_uuid(CTX, first)
    assert held.provider is current
    assert held is await manager.get_model_by_uuid(CTX, a)
    assert previous.requester in catalog.closed and current.requester not in catalog.closed
    assert current.requester.requester_cfg['base_url'] == 'https://updated.invalid'


async def test_existing_model_edit_can_be_followed_by_a_new_provider_in_the_same_batch(catalog):
    manager = catalog.model_mgr
    key = await _chat(catalog, await add_provider(catalog), 'original')
    async with catalog.persistence_mgr.tenant_uow('studio'):
        await LLMModelsService(catalog).update_llm_model(CTX, key, {'name': 'saved'})
        next_provider = await add_provider(catalog, 'new')
        await LLMModelsService(catalog).update_llm_model(CTX, key, {'provider_uuid': next_provider})
    model = await manager.get_model_by_uuid(CTX, key)
    assert (model.model_entity.name, model.provider.provider_entity.uuid) == ('saved', next_provider)


@pytest.mark.parametrize('service_type,kind', [(service, kind) for service, kind, _ in FAMILIES])
@pytest.mark.parametrize('operation', ['create', 'update'])
async def test_unavailable_runtime_provider_leaves_the_model_catalog_unchanged(catalog, service_type, kind, operation):
    service = service_type(catalog)
    manager = catalog.model_mgr
    create = getattr(service, f'create_{kind}_model')
    options = {'auto_set_to_default_pipeline': False} if kind == 'llm' else {}
    offline = await add_provider(catalog, 'Offline')
    # The provider still exists in the workspace but its runtime is unavailable.
    await manager.remove_provider(CTX, offline)
    proposed = {'name': 'Draft', 'provider_uuid': offline}

    if operation == 'update':
        original = await add_provider(catalog, 'Online')
        key = await create(CTX, {'name': 'Published', 'provider_uuid': original}, **options)

    # HTTP routes set the workspace scope without opening a transaction for the whole request.
    async with catalog.persistence_mgr.tenant_scope(CTX.workspace_uuid):
        with pytest.raises(Exception, match='^provider not found$'):
            if operation == 'create':
                await create(CTX, proposed, **options)
            else:
                await getattr(service, f'update_{kind}_model')(CTX, key, proposed)

    rows = await getattr(service, f'get_{kind}_models')(CTX)
    if operation == 'create':
        assert rows == []
    else:
        assert [(row['uuid'], row['name'], row['provider_uuid']) for row in rows] == [(key, 'Published', original)]
        lookup = getattr(manager, 'get_model_by_uuid' if kind == 'llm' else f'get_{kind}_model_by_uuid')
        model = await lookup(CTX, key)
        assert (model.model_entity.name, model.provider.provider_entity.uuid) == ('Published', original)
