"""Model runtime cache reload and cache-miss recovery (LANG-318).

A Cloud catalog refresh used to empty all
runtime caches first, so any concurrent message failed with "No authorized
model" although its model was configured.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.cloud.model_catalog import CloudModelCatalogSyncService
from langbot.pkg.entity.persistence import model as persistence_model
from langbot.pkg.workspace.entities import WorkspaceExecutionBinding
from tests.unit_tests.provider.conftest import _make_mock_result

INSTANCE = 'instance-test'
WORKSPACES = ['ws-a', 'ws-b', 'ws-c']


def _binding(workspace_uuid: str, generation: int = 1) -> WorkspaceExecutionBinding:
    return WorkspaceExecutionBinding(
        instance_uuid=INSTANCE,
        workspace_uuid=workspace_uuid,
        placement_generation=generation,
        write_fenced=False,
        state='active',
    )


def _context(workspace_uuid: str) -> ExecutionContext:
    return ExecutionContext(instance_uuid=INSTANCE, workspace_uuid=workspace_uuid, placement_generation=1)


def _provider(workspace_uuid: str, api_keys=None) -> persistence_model.ModelProvider:
    return persistence_model.ModelProvider(
        workspace_uuid=workspace_uuid,
        uuid=f'provider-{workspace_uuid}',
        name='Provider',
        requester='fake-requester',
        base_url='https://example.com',
        api_keys=api_keys or ['key'],
    )


def _llm(workspace_uuid: str) -> persistence_model.LLMModel:
    return persistence_model.LLMModel(
        workspace_uuid=workspace_uuid,
        uuid=f'model-{workspace_uuid}',
        name='chat-model',
        provider_uuid=f'provider-{workspace_uuid}',
        abilities=[],
        extra_args={},
    )


class _FakeDB:
    """Workspace-scoped fake persistence for the Cloud loading path."""

    def __init__(self):
        self.providers = {ws: [_provider(ws)] for ws in WORKSPACES}
        self.llm_models = {ws: [_llm(ws)] for ws in WORKSPACES}
        self.active_workspace: str | None = None
        self.uow_delay = 0.0
        self.failing_workspaces: set[str] = set()

    @contextlib.asynccontextmanager
    async def tenant_uow(self, workspace_uuid):
        if workspace_uuid in self.failing_workspaces:
            raise RuntimeError('tenant transaction failed')
        await asyncio.sleep(self.uow_delay)
        previous, self.active_workspace = self.active_workspace, workspace_uuid
        try:
            yield SimpleNamespace()
        finally:
            self.active_workspace = previous

    def tenant_scope(self, workspace_uuid):
        return self.tenant_uow(workspace_uuid)

    async def execute_async(self, query):
        text = str(query)
        workspace = self.active_workspace
        params = query.compile().params
        workspace = next((v for k, v in params.items() if k.startswith('workspace_uuid')), workspace)
        uuid = next((v for k, v in params.items() if k.startswith('uuid')), None)
        if 'model_providers' in text:
            rows = self.providers.get(workspace, [])
        elif 'llm_models' in text:
            rows = self.llm_models.get(workspace, [])
        else:
            rows = []
        if uuid is not None:
            rows = [row for row in rows if row.uuid == uuid]
        return _make_mock_result(rows, first_item=rows[0] if rows else None)


@pytest.fixture
def cloud_mgr(fake_requester_registry):
    model_mgr = fake_requester_registry
    db = _FakeDB()
    persistence = model_mgr.ap.persistence_mgr
    persistence.mode = SimpleNamespace(value='cloud_runtime')
    persistence.tenant_uow = db.tenant_uow
    persistence.tenant_scope = db.tenant_scope
    persistence.execute_async = db.execute_async
    model_mgr.ap.workspace_service.list_active_execution_bindings = AsyncMock(
        return_value=[_binding(ws) for ws in WORKSPACES]
    )
    model_mgr.ap.workspace_service.get_execution_binding = AsyncMock(side_effect=lambda ws, **kwargs: _binding(ws))
    model_mgr.requester_components = model_mgr.ap.discover.get_components_by_kind('LLMAPIRequester')
    model_mgr.requester_dict = {
        component.metadata.name: component.get_python_component_class() for component in model_mgr.requester_components
    }
    return model_mgr, db


@pytest.mark.asyncio
async def test_configured_model_stays_resolvable_during_full_reload(cloud_mgr):
    model_mgr, db = cloud_mgr
    await model_mgr.load_models_from_db()
    target = _context('ws-c')
    before = await model_mgr.get_model_by_uuid(target, 'model-ws-c')

    db.uow_delay = 0.05
    reload_task = asyncio.create_task(model_mgr.load_models_from_db())
    await asyncio.sleep(0.02)
    assert not reload_task.done()
    during = await model_mgr.get_model_by_uuid(target, 'model-ws-c')
    await reload_task
    after = await model_mgr.get_model_by_uuid(target, 'model-ws-c')

    assert during is before
    assert after.model_entity.uuid == 'model-ws-c'
    # Unchanged providers are adopted instead of being retired and rebuilt.
    assert after.provider is before.provider


@pytest.mark.asyncio
async def test_reload_rebuilds_provider_when_configuration_changes(cloud_mgr):
    model_mgr, db = cloud_mgr
    await model_mgr.load_models_from_db()
    before = await model_mgr.get_model_by_uuid(_context('ws-a'), 'model-ws-a')

    db.providers['ws-a'] = [_provider('ws-a', api_keys=['rotated-key'])]
    await model_mgr.load_models_from_db()
    after = await model_mgr.get_model_by_uuid(_context('ws-a'), 'model-ws-a')

    assert after.provider is not before.provider
    assert after.provider.token_mgr.get_token() == 'rotated-key'


@pytest.mark.asyncio
async def test_one_failing_workspace_does_not_unload_the_others(cloud_mgr):
    model_mgr, db = cloud_mgr
    db.failing_workspaces = {'ws-a'}
    await model_mgr.load_models_from_db()

    assert (await model_mgr.get_model_by_uuid(_context('ws-b'), 'model-ws-b')).model_entity.uuid == 'model-ws-b'
    assert (await model_mgr.get_model_by_uuid(_context('ws-c'), 'model-ws-c')).model_entity.uuid == 'model-ws-c'
    model_mgr.ap.logger.error.assert_called()

    # Once the tenant recovers, its model is loaded on first use.
    db.failing_workspaces = set()
    assert (await model_mgr.get_model_by_uuid(_context('ws-a'), 'model-ws-a')).model_entity.uuid == 'model-ws-a'


@pytest.mark.asyncio
async def test_cache_miss_loads_persisted_model_and_missing_model_still_fails(cloud_mgr):
    model_mgr, db = cloud_mgr
    # Nothing loaded yet: e.g. written on another replica after startup.
    model = await model_mgr.get_model_by_uuid(_context('ws-b'), 'model-ws-b')
    assert model.model_entity.uuid == 'model-ws-b'
    assert await model_mgr.get_model_by_uuid(_context('ws-b'), 'model-ws-b') is model

    with pytest.raises(ValueError, match='not found'):
        await model_mgr.get_model_by_uuid(_context('ws-b'), 'deleted-model')
    # A model of another Workspace is never resolved through this scope.
    with pytest.raises(ValueError, match='not found'):
        await model_mgr.get_model_by_uuid(_context('ws-b'), 'model-ws-a')


@pytest.mark.asyncio
async def test_writes_racing_with_reload_are_not_overwritten_by_stale_rows(cloud_mgr):
    model_mgr, db = cloud_mgr
    await model_mgr.load_models_from_db()

    db.uow_delay = 0.05
    reload_task = asyncio.create_task(model_mgr.load_models_from_db())
    await asyncio.sleep(0.01)
    # The model is deleted while the reload is staging the previous rows.
    db.llm_models['ws-a'] = []
    await model_mgr.remove_llm_model(_context('ws-a'), 'model-ws-a')
    await reload_task

    with pytest.raises(ValueError, match='not found'):
        await model_mgr.get_model_by_uuid(_context('ws-a'), 'model-ws-a')
    assert (await model_mgr.get_model_by_uuid(_context('ws-b'), 'model-ws-b')).model_entity.uuid == 'model-ws-b'


@pytest.mark.asyncio
async def test_workspace_refresh_publishes_only_committed_scope(cloud_mgr):
    mgr, db = cloud_mgr
    await mgr.load_models_from_db()
    ctx = _context('ws-a')
    before = await mgr.get_model_by_uuid(ctx, 'model-ws-a')
    before.provider.requester.aclose = AsyncMock()
    other = await mgr.get_model_by_uuid(_context('ws-b'), 'model-ws-b')
    renamed, added = _llm('ws-a'), _llm('ws-a')
    renamed.name = 'renamed'
    added.uuid = 'added'
    db.llm_models['ws-a'] = [renamed, added]
    db.providers['ws-a'] = [_provider('ws-a', ['rotated'])]
    db.failing_workspaces.add('ws-a')
    with pytest.raises(RuntimeError):
        await mgr.refresh_workspace_models(_binding('ws-a'))
    assert await mgr.get_model_by_uuid(ctx, 'model-ws-a') is before
    before.provider.requester.aclose.assert_not_awaited()

    db.failing_workspaces.clear()
    await mgr.refresh_workspace_models(_binding('ws-a'))
    after = await mgr.get_model_by_uuid(ctx, 'model-ws-a')
    assert after.model_entity.name == 'renamed'
    assert after.provider.token_mgr.get_token() == 'rotated'
    before.provider.requester.aclose.assert_awaited_once()
    assert (await mgr.get_model_by_uuid(ctx, 'added')).provider is after.provider
    db.llm_models['ws-a'] = [added]
    await mgr.refresh_workspace_models(_binding('ws-a'))
    assert mgr._cache_key(ctx, 'model-ws-a') not in mgr.llm_model_dict
    assert mgr._llm_keys_by_scope[(INSTANCE, 'ws-a')] == {mgr._cache_key(ctx, 'added')}
    assert await mgr.get_model_by_uuid(_context('ws-b'), 'model-ws-b') is other


@pytest.mark.asyncio
async def test_workspace_refresh_preserves_writes_during_staging(cloud_mgr):
    mgr, db = cloud_mgr
    await mgr.load_models_from_db()
    ctx = _context('ws-a')
    before = await mgr.get_model_by_uuid(ctx, 'model-ws-a')
    staged, release = asyncio.Event(), asyncio.Event()

    @contextlib.asynccontextmanager
    async def paused_uow(ws):
        async with db.tenant_uow(ws):
            yield
            staged.set()
            await release.wait()

    mgr.ap.persistence_mgr.tenant_uow = paused_uow
    refresh = asyncio.create_task(mgr.refresh_workspace_models(_binding('ws-a')))
    await asyncio.wait_for(staged.wait(), 5)
    assert await mgr.get_model_by_uuid(ctx, 'model-ws-a') is before
    await mgr.remove_llm_model(ctx, 'model-ws-a')
    entity = _llm('ws-a')
    entity.uuid = 'written'
    written = mgr._build_llm_model(ctx, entity, before.provider)
    await mgr.cache_llm_model(ctx, written)
    db.providers['ws-a'] = [_provider('ws-a', ['new'])]
    await mgr.reload_provider(ctx, 'provider-ws-a')
    replacement = await mgr.get_provider_by_uuid(ctx, 'provider-ws-a')
    release.set()
    await refresh
    assert mgr._cache_key(ctx, 'model-ws-a') not in mgr.llm_model_dict
    assert await mgr.get_model_by_uuid(ctx, 'written') is written
    assert written.provider is replacement
    assert await mgr.get_provider_by_uuid(ctx, 'provider-ws-a') is replacement


@pytest.mark.asyncio
async def test_cloud_first_reads_share_one_complete_workspace_load(cloud_mgr):
    mgr, db = cloud_mgr
    db.uow_delay = 0.01
    extra = _llm('ws-a')
    extra.uuid = 'second'
    db.llm_models['ws-a'].append(extra)
    await mgr.initialize()
    mgr.ap.workspace_service.list_active_execution_bindings.assert_not_awaited()
    assert mgr.loaded_workspaces == 0
    assert not await mgr.refresh_workspace_models(_binding('ws-a'))
    mgr.ap.persistence_mgr.execute_async = AsyncMock(side_effect=db.execute_async)
    ctx = _context('ws-a')
    model, provider, models = await asyncio.gather(
        mgr.get_model_by_uuid(ctx, 'model-ws-a'),
        mgr.get_provider_by_uuid(ctx, 'provider-ws-a'),
        mgr.runtime_llm_models_for_workspace(ctx),
    )
    assert model is models['model-ws-a']
    assert model.provider is provider
    assert set(models) == {'model-ws-a', 'second'}
    assert mgr.ap.persistence_mgr.execute_async.await_count == 6
    assert mgr.lazy_loads_total == mgr.loaded_workspaces == 1
    assert set(await mgr.runtime_llm_models_for_workspace(_context('ws-b'))) == {'model-ws-b'}
    assert mgr.lazy_loads_total == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('broken', ['provider', 'model'])
async def test_cloud_skips_only_failed_builds(cloud_mgr, monkeypatch, broken):
    mgr, db = cloud_mgr
    ctx = _context('ws-a')
    bad, second = _llm('ws-a'), _llm('ws-a')
    bad.uuid, second.uuid = 'bad-model', 'second'
    db.llm_models['ws-a'] = [bad, *db.llm_models['ws-a'], second]
    if broken == 'provider':
        provider = _provider('ws-a')
        provider.uuid = bad.provider_uuid = 'bad-provider'
        provider.requester = 'another-fake-requester'
        db.providers['ws-a'].insert(0, provider)
        mgr.requester_dict[provider.requester] = Mock(side_effect=ValueError('synthetic-secret'))
    else:
        build = type(mgr)._build_llm_model

        def build_model(self, context, entity, provider):
            if entity.uuid == bad.uuid:
                raise ValueError('synthetic-secret')
            return build(self, context, entity, provider)

        monkeypatch.setattr(type(mgr), '_build_llm_model', build_model)

    model = await mgr.get_model_by_uuid(ctx, 'model-ws-a')
    models = await mgr.runtime_llm_models_for_workspace(ctx)
    assert set(models) == {'model-ws-a', 'second'}
    assert models['model-ws-a'] is model
    assert models['second'].provider is model.provider
    mgr.ap.logger.warning.assert_any_call(f'Skipping {broken} bad-{broken} (ValueError)')
    assert 'synthetic-secret' not in str(mgr.ap.logger.mock_calls)


@pytest.mark.asyncio
async def test_catalog_retries_failed_workspace_query_without_losing_snapshot(cloud_mgr):
    mgr, db = cloud_mgr
    ctx = _context('ws-a')
    original = await mgr.get_model_by_uuid(ctx, 'model-ws-a')
    replacement = _llm('ws-a')
    replacement.name = 'replacement'
    db.llm_models['ws-a'] = [replacement]
    mgr.ap.model_mgr = mgr
    mgr.ap.workspace_service.list_active_execution_bindings.return_value = [_binding('ws-a')]
    mgr.ap.workspace_service.list_active_execution_workspace_uuids = AsyncMock(return_value=['ws-a'])
    mgr.ap.workspace_service.get_execution_binding = AsyncMock(return_value=_binding('ws-a'))
    snapshot = SimpleNamespace(
        instance_uuid=INSTANCE,
        base_url='https://example.com',
        models=(),
        workspaces=[SimpleNamespace(workspace_uuid='ws-a', api_key=None, credits=None)],
    )
    catalog = SimpleNamespace(fetch_model_catalog=AsyncMock(return_value=snapshot))
    service = CloudModelCatalogSyncService(mgr.ap, catalog, INSTANCE)
    service._sync_workspace = AsyncMock(return_value={'created': 0, 'updated': 1, 'deleted': 0})

    async def fail_after_llms(query):
        if 'embedding_models' in str(query):
            raise sqlalchemy.exc.OperationalError('SELECT', {}, RuntimeError('synthetic-secret'))
        return await db.execute_async(query)

    mgr.ap.persistence_mgr.execute_async = fail_after_llms
    with pytest.raises(RuntimeError, match='reload failed .*OperationalError') as error:
        await service.sync_once()
    assert 'synthetic-secret' not in str(error.value)
    assert await mgr.get_model_by_uuid(ctx, 'model-ws-a') is original

    mgr.ap.persistence_mgr.execute_async = db.execute_async
    await service.sync_once(incremental=True)
    service._sync_workspace.assert_awaited_once()
    assert (await mgr.get_model_by_uuid(ctx, 'model-ws-a')).model_entity.name == 'replacement'


@pytest.mark.asyncio
async def test_cloud_lru_closes_evicted_provider_and_reloads_on_access(cloud_mgr):
    mgr, db = cloud_mgr
    mgr.ap.instance_config.data['system'] = {'model_cache': {'max_workspaces': 2}}
    a, b, c = map(_context, WORKSPACES)
    first = await mgr.get_provider_by_uuid(a, 'provider-ws-a')
    old = await mgr.get_model_by_uuid(b, 'model-ws-b')
    old.provider.requester.aclose = AsyncMock()
    assert (await mgr.get_model_by_uuid(a, 'model-ws-a')).provider is first
    await mgr.refresh_workspace_models(_binding('ws-b'))
    await mgr.runtime_llm_models_for_workspace(c)
    old.provider.requester.aclose.assert_awaited_once()
    assert old.model_entity.uuid == 'model-ws-b'
    assert mgr.loaded_workspaces == 2
    assert mgr.evictions_total == 1
    assert mgr.lazy_loads_total == 3
    assert (INSTANCE, 'ws-b') not in mgr._scope_generations
    for cache in (mgr.llm_model_dict, mgr.provider_dict):
        assert (INSTANCE, 'ws-b') not in mgr._cache_index(cache)
        assert all(key[1] != 'ws-b' for key in cache)
    db.llm_models['ws-b'][0].name = 'updated'
    reloaded = await mgr.get_model_by_uuid(b, 'model-ws-b')
    assert reloaded is not old
    assert reloaded.model_entity.name == 'updated'
    assert mgr.lazy_loads_total == 4
    assert mgr.evictions_total == 2
    await mgr.shutdown()
    assert mgr.loaded_workspaces == 0


@pytest.mark.asyncio
async def test_oss_preloads_without_eviction(cloud_mgr):
    mgr, db = cloud_mgr
    mgr.ap.persistence_mgr.mode = SimpleNamespace(value='oss')
    mgr.ap.instance_config.data['system'] = {'model_cache': {'max_workspaces': 1}}

    async def all_rows(query):
        text = str(query)
        if 'model_providers' in text:
            return _make_mock_result([_provider(ws) for ws in WORKSPACES])
        if 'llm_models' in text:
            return _make_mock_result([_llm(ws) for ws in WORKSPACES])
        return _make_mock_result([])

    mgr.ap.persistence_mgr.execute_async = all_rows
    await mgr.initialize()
    assert mgr.loaded_workspaces == len(WORKSPACES)
    for ws in WORKSPACES:
        assert set(await mgr.runtime_llm_models_for_workspace(ws)) == {f'model-{ws}'}
    assert mgr.lazy_loads_total == mgr.evictions_total == 0


@pytest.mark.asyncio
async def test_eviction_during_refresh_does_not_republish_closed_provider(cloud_mgr):
    mgr, db = cloud_mgr
    mgr.ap.instance_config.data['system'] = {'model_cache': {'max_workspaces': 1}}
    old = await mgr.get_provider_by_uuid('ws-a', 'provider-ws-a')
    old.requester.aclose = AsyncMock()
    staged, release = asyncio.Event(), asyncio.Event()

    @contextlib.asynccontextmanager
    async def paused_uow(ws):
        async with db.tenant_uow(ws):
            yield
            if ws == 'ws-a':
                staged.set()
                await release.wait()

    mgr.ap.persistence_mgr.tenant_uow = paused_uow
    refresh = asyncio.create_task(mgr.refresh_workspace_models(_binding('ws-a')))
    await asyncio.wait_for(staged.wait(), 5)
    current = await mgr.get_provider_by_uuid('ws-b', 'provider-ws-b')
    release.set()
    assert not await refresh
    assert list(mgr.provider_dict.values()) == [current]
    old.requester.aclose.assert_awaited_once()
    assert await mgr.get_provider_by_uuid('ws-a', 'provider-ws-a') is not old


@pytest.mark.asyncio
async def test_cloud_miss_recovers_model_written_on_another_replica(cloud_mgr):
    mgr, db = cloud_mgr
    ctx = _context('ws-a')
    original = await mgr.get_provider_by_uuid(ctx, 'provider-ws-a')
    second = _llm('ws-a')
    second.uuid = 'replica-write'
    db.llm_models['ws-a'].append(second)
    assert (await mgr.get_model_by_uuid(ctx, second.uuid)).provider is original
    assert set(await mgr.runtime_llm_models_for_workspace(ctx)) == {'model-ws-a', second.uuid}
    assert mgr.loaded_workspaces == 1
