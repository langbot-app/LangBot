"""LANG-318. A reload must publish a complete workspace without interrupting existing traffic."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.service.model import LLMModelsService
from langbot.pkg.cloud.model_catalog import (
    LANGBOT_MODELS_PROVIDER_REQUESTER,
    CloudModelCatalogSnapshot,
    CloudModelCatalogSyncService,
    system_model_uuid,
)
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.model import LLMModel, ModelProvider
from langbot.pkg.persistence.mgr import PersistenceMode
from langbot.pkg.provider.modelmgr.requester import RuntimeLLMModel
from langbot.pkg.workspace.entities import WorkspaceExecutionBinding
from tests.unit_tests.api.service.model_catalog import LocalRequester, open_catalog

A, B, C = (f'00000000-0000-0000-0000-00000000000{letter}' for letter in 'abc')


def binding(ws):
    return WorkspaceExecutionBinding('instance', ws, 1, False, 'active')


def provider(ws=A, key='main', requester='local'):
    return dict(
        workspace_uuid=ws,
        uuid=key,
        name=key,
        requester=requester,
        base_url='https://local.invalid',
        api_keys=['initial'],
    )


def chat(ws=A, key='chat', source='main'):
    return dict(workspace_uuid=ws, uuid=key, name=key, provider_uuid=source)


async def commit(app, *statements):
    """A second writer, independent of the running manager and its cache."""
    async with app.persistence_mgr.get_db_engine().begin() as conn:
        for statement in statements:
            await conn.execute(statement)


@pytest.fixture
async def app(tmp_path):
    async with open_catalog(f'sqlite+aiosqlite:///{tmp_path / "catalog.db"}') as app:
        app.logger = logging.getLogger(__name__)
        app.instance_config.data['space'] = {'disable_models_service': True}
        app.persistence_mgr.mode = PersistenceMode.CLOUD_RUNTIME
        component = SimpleNamespace(
            metadata=SimpleNamespace(name='local'), spec={}, get_python_component_class=lambda: LocalRequester
        )
        app.discover = SimpleNamespace(get_components_by_kind=lambda kind: [component])

        async def bindings():
            return [binding(ws) for ws in (A, B, C)]

        app.workspace_service.list_active_execution_bindings = bindings
        async with app.persistence_mgr.get_db_engine().begin() as conn:
            await conn.run_sync(WorkspaceMetadata.__table__.create)
            await conn.execute(sa.insert(ModelProvider), [provider(), provider(B, 'b'), provider(C, 'c')])
            await conn.execute(sa.insert(LLMModel), [chat(), chat(B, 'two', 'b'), chat(C, 'three', 'c')])
        yield app


@asynccontextmanager
async def staged(app, reload, monkeypatch):
    """Hold only the reload task after its read transaction, before publication."""
    ready, release = asyncio.Event(), asyncio.Event()
    transaction = app.persistence_mgr.tenant_uow

    @asynccontextmanager
    async def pause(ws):
        async with transaction(ws) as uow:
            yield uow
        if ws == A and asyncio.current_task() is worker:
            ready.set()
            await release.wait()

    with monkeypatch.context() as patch:
        patch.setattr(app.persistence_mgr, 'tenant_uow', pause)
        worker = asyncio.create_task(reload)
        try:
            async with asyncio.timeout(10):
                await ready.wait()
                yield worker
        finally:
            release.set()
            await worker


async def test_first_reads_share_one_snapshot_and_a_later_miss_can_find_a_peer_write(app):
    mgr = app.model_mgr
    await commit(app, sa.insert(LLMModel).values(**chat(key='second')))
    await mgr.initialize()
    assert mgr.loaded_workspaces == 0
    assert not await mgr.refresh_workspace_models(binding(A))
    model, source, models = await asyncio.gather(
        mgr.get_model_by_uuid(A, 'chat'),
        mgr.get_provider_by_uuid(A, 'main'),
        mgr.runtime_llm_models_for_workspace(A),
    )
    assert set(models) == {'chat', 'second'}
    assert models['chat'] is model and model.provider is models['second'].provider is source
    assert mgr.lazy_loads_total == mgr.loaded_workspaces == 1
    for key in ('absent', 'two'):
        with pytest.raises(ValueError, match='not found'):
            await mgr.get_model_by_uuid(A, key)

    await commit(app, sa.insert(LLMModel).values(**chat(key='peer')))
    peer = await mgr.get_model_by_uuid(A, 'peer')
    assert peer.provider is source
    updated = await mgr.runtime_llm_models_for_workspace(A)
    assert set(updated) == {'chat', 'second', 'peer'}
    assert updated['peer'] is peer and all(m.provider is source for m in updated.values())
    assert mgr.lazy_loads_total == mgr.loaded_workspaces == 1
    assert set(await mgr.runtime_llm_models_for_workspace(B)) == {'two'}
    assert mgr.lazy_loads_total == 2


async def test_full_reload_keeps_serving_and_adopts_only_unchanged_providers(app, monkeypatch):
    mgr = app.model_mgr
    await mgr.load_models_from_db()
    assert mgr.loaded_workspaces == 3 and mgr.lazy_loads_total == 0
    old = await mgr.get_model_by_uuid(A, 'chat')
    other = await mgr.get_model_by_uuid(C, 'three')
    await commit(
        app,
        sa.update(ModelProvider).where(ModelProvider.uuid == 'main').values(api_keys=['changed']),
        sa.update(LLMModel).where(LLMModel.uuid == 'chat').values(name='renamed'),
    )
    async with staged(app, mgr.load_models_from_db(), monkeypatch):
        assert await mgr.get_model_by_uuid(A, 'chat') is old
        assert await mgr.get_model_by_uuid(C, 'three') is other
        assert not app.closed

    current = await mgr.get_model_by_uuid(A, 'chat')
    assert current.model_entity.name == 'renamed'
    assert current.provider is not old.provider
    assert current.provider.token_mgr.get_token() == 'changed'
    assert (await mgr.get_model_by_uuid(C, 'three')).provider is other.provider
    assert app.closed == [old.provider.requester]


@pytest.mark.parametrize('full', [True, False])
async def test_concurrent_commits_win_over_the_staged_snapshot(app, monkeypatch, full):
    mgr = app.model_mgr
    retired = asyncio.Event()

    class ObservedRequester(LocalRequester):
        async def aclose(self):
            await super().aclose()
            retired.set()

    mgr.requester_dict['local'] = ObservedRequester
    await mgr.load_models_from_db()
    service = LLMModelsService(app)
    before = await mgr.get_model_by_uuid(A, 'chat')
    other = await mgr.get_model_by_uuid(B, 'two')
    reload = mgr.load_models_from_db() if full else mgr.refresh_workspace_models(binding(A))
    async with staged(app, reload, monkeypatch):
        assert await mgr.get_model_by_uuid(A, 'chat') is before
        async with app.persistence_mgr.tenant_uow(A):
            await service.delete_llm_model(A, 'chat')
            key = await service.create_llm_model(
                A, {'name': 'added', 'provider_uuid': 'main'}, auto_set_to_default_pipeline=False
            )
            await app.provider_service.update_provider(A, 'main', {'api_keys': ['new']})
        # Committed provider edits publish asynchronously. Wait for the old requester to retire.
        await retired.wait()
        added = await mgr.get_model_by_uuid(A, key)
        source = await mgr.get_provider_by_uuid(A, 'main')
        assert source.token_mgr.get_token() == 'new'

    assert await mgr.runtime_llm_models_for_workspace(A) == {key: added}
    assert added.provider is source is await mgr.get_provider_by_uuid(A, 'main')
    assert app.closed == [before.provider.requester]
    with pytest.raises(ValueError, match='not found'):
        await mgr.get_model_by_uuid(A, 'chat')
    if not full:
        assert await mgr.get_model_by_uuid(B, 'two') is other


async def test_unavailable_workspace_is_recoverable_without_interfering_with_other_loads(app, monkeypatch, caplog):
    mgr = app.model_mgr
    transaction = app.persistence_mgr.tenant_uow

    def unavailable(ws):
        if ws == A:
            raise RuntimeError('private detail')
        return transaction(ws)

    with monkeypatch.context() as patch:
        patch.setattr(app.persistence_mgr, 'tenant_uow', unavailable)
        await mgr.load_models_from_db()
        assert mgr.loaded_workspaces == 2 and A in caplog.text and 'private detail' not in caplog.text
        assert set(await mgr.runtime_llm_models_for_workspace(B)) == {'two'}
        assert set(await mgr.runtime_llm_models_for_workspace(C)) == {'three'}
    assert set(await mgr.runtime_llm_models_for_workspace(A)) == {'chat'}
    assert mgr.lazy_loads_total == 1


@pytest.mark.parametrize('broken', ['provider', 'model'])
async def test_build_failure_is_local_and_diagnostics_exclude_exception_text(app, monkeypatch, caplog, broken):
    class BrokenRequester(LocalRequester):
        async def initialize(self):
            raise ValueError('private detail')

    source = 'main'
    if broken == 'provider':
        app.model_mgr.requester_dict['broken'] = BrokenRequester
        source = 'bad-provider'
        await commit(app, sa.insert(ModelProvider).values(**provider(key=source, requester='broken')))
    else:
        build = RuntimeLLMModel.__init__

        def reject(self, execution_context, model_entity, provider, **kwargs):
            if model_entity.uuid == 'bad-model':
                raise ValueError('private detail')
            build(self, execution_context, model_entity, provider, **kwargs)

        monkeypatch.setattr(RuntimeLLMModel, '__init__', reject)
    await commit(
        app,
        sa.insert(LLMModel).values(**chat(key='bad-model', source=source)),
        sa.insert(LLMModel).values(**chat(key='second')),
    )
    models = await app.model_mgr.runtime_llm_models_for_workspace(A)
    assert set(models) == {'chat', 'second'}
    assert models['chat'].provider is models['second'].provider
    assert any(f'bad-{broken}' in msg and 'ValueError' in msg for msg in caplog.messages)
    assert 'private detail' not in caplog.text


async def test_committed_catalog_retries_runtime_failure_without_publishing_a_partial_snapshot(app):
    mgr = app.model_mgr
    old = await mgr.get_model_by_uuid(A, 'chat')
    engine = app.persistence_mgr.get_db_engine()
    published = system_model_uuid(A, 'chat', 'upstream')

    async def active():
        return [A]

    async def snapshot(instance_uuid):
        return CloudModelCatalogSnapshot.model_validate(
            {
                'instance_uuid': instance_uuid,
                'generated_at': datetime.now(UTC),
                'base_url': 'https://catalog.invalid',
                'workspaces': [{'workspace_uuid': A}],
                'models': [{'uuid': 'upstream', 'model_id': 'published', 'category': 'chat'}],
            }
        )

    class InterruptedRequester(LocalRequester):
        async def initialize(self):
            # The catalog is already committed. Interrupt the next runtime query once.
            @sa.event.listens_for(engine.sync_engine, 'before_cursor_execute', once=True)
            def interrupt(*args):
                raise sa.exc.OperationalError('SELECT', {}, RuntimeError('private detail'))

    app.workspace_service.list_active_execution_workspace_uuids = active
    service = CloudModelCatalogSyncService(app, SimpleNamespace(fetch_model_catalog=snapshot), 'instance')
    mgr.requester_dict[LANGBOT_MODELS_PROVIDER_REQUESTER] = InterruptedRequester
    with pytest.raises(RuntimeError, match='reload failed .*OperationalError') as error:
        await service.sync_once()
    assert 'private detail' not in str(error.value)
    assert await mgr.runtime_llm_models_for_workspace(A) == {'chat': old}
    assert len(app.closed) == 1 and isinstance(app.closed[0], InterruptedRequester)
    async with engine.connect() as conn:
        assert await conn.scalar(sa.select(LLMModel.name).where(LLMModel.uuid == published)) == 'published'

    mgr.requester_dict[LANGBOT_MODELS_PROVIDER_REQUESTER] = LocalRequester
    assert await service.sync_once(incremental=True) == {'workspaces': 1, 'created': 0, 'updated': 0, 'deleted': 0}
    current = await mgr.runtime_llm_models_for_workspace(A)
    assert set(current) == {'chat', published}
    assert current[published].model_entity.name == 'published'
    assert current['chat'].provider is old.provider and old.provider.requester not in app.closed

    await commit(app, sa.delete(LLMModel).where(LLMModel.uuid == 'chat'))
    assert await mgr.refresh_workspace_models(binding(A))
    assert set(await mgr.runtime_llm_models_for_workspace(A)) == {published}


async def test_background_refresh_does_not_change_recency_and_evicted_models_reload_from_storage(app):
    mgr = app.model_mgr
    app.instance_config.data['system'] = {'model_cache': {'max_workspaces': 2}}
    first = await mgr.get_provider_by_uuid(A, 'main')
    old = await mgr.get_model_by_uuid(B, 'two')
    assert (await mgr.get_model_by_uuid(A, 'chat')).provider is first
    assert await mgr.refresh_workspace_models(binding(B))
    assert set(await mgr.runtime_llm_models_for_workspace(C)) == {'three'}
    assert app.closed == [old.provider.requester]
    assert (mgr.loaded_workspaces, mgr.evictions_total, mgr.lazy_loads_total) == (2, 1, 3)

    await commit(app, sa.update(LLMModel).where(LLMModel.uuid == 'two').values(name='updated'))
    reloaded = await mgr.get_model_by_uuid(B, 'two')
    assert reloaded.provider is not old.provider
    assert reloaded.model_entity.name == 'updated' and old.model_entity.name == 'two'
    assert app.closed == [old.provider.requester, first.requester]
    assert (mgr.evictions_total, mgr.lazy_loads_total) == (2, 4)
    await mgr.shutdown()
    assert mgr.loaded_workspaces == 0 and len(set(app.closed)) == len(app.closed) == 4


async def test_eviction_during_refresh_cannot_republish_a_closed_provider(app, monkeypatch):
    mgr = app.model_mgr
    app.instance_config.data['system'] = {'model_cache': {'max_workspaces': 1}}
    old = await mgr.get_provider_by_uuid(A, 'main')
    async with staged(app, mgr.refresh_workspace_models(binding(A)), monkeypatch) as refresh:
        current = await mgr.get_provider_by_uuid(B, 'b')
    assert not refresh.result()
    assert await mgr.get_provider_by_uuid(B, 'b') is current
    assert app.closed == [old.requester]
    assert await mgr.get_provider_by_uuid(A, 'main') is not old
    assert app.closed == [old.requester, current.requester]


async def test_oss_preloads_every_workspace_even_with_a_small_runtime_limit(app):
    app.persistence_mgr.mode = PersistenceMode.OSS_COMPAT
    app.instance_config.data['system'] = {'model_cache': {'max_workspaces': 1}}
    mgr = app.model_mgr
    await mgr.initialize()
    assert mgr.loaded_workspaces == 3
    for ws, key in ((A, 'chat'), (B, 'two'), (C, 'three')):
        assert set(await mgr.runtime_llm_models_for_workspace(ws)) == {key}
    assert mgr.lazy_loads_total == mgr.evictions_total == 0
