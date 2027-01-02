"""Model catalog lifecycle through SQLite, runtime lookup and an offline Space feed."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from langbot.pkg.discover.engine import Component
from langbot.pkg.entity.dto.space_model import SpaceModel
from langbot.pkg.entity.errors.provider import ProviderNotFoundError, RequesterNotFoundError
from langbot.pkg.entity.persistence.model import LLMModel, ModelProvider, TTSModel
from langbot.pkg.persistence.mgr import PersistenceMode
from langbot.pkg.workspace.errors import WorkspaceGenerationMismatchError, WorkspaceInvariantError
from tests.unit_tests.api.service.model_catalog import CTX, FAMILIES, LocalRequester, open_catalog

OTHER = replace(CTX, workspace_uuid='other')
SPACE = 'space-chat-completions'
URL = 'https://provider.invalid/v1'


class OfflineComponent(Component):
    def get_python_component_class(self):
        return LocalRequester


def component(name, support):
    return OfflineComponent(
        owner='test',
        rel_path='local.yaml',
        manifest={
            'apiVersion': 'v1',
            'kind': 'LLMAPIRequester',
            'metadata': {'name': name, 'label': {'en_US': name}, 'description': {'en_US': name}},
            'spec': {'support_type': support},
        },
    )


@pytest.fixture
async def app():
    async with open_catalog('sqlite+aiosqlite://') as app:
        app.instance_config.data['space'] = {'disable_models_service': True}
        components = [
            component('local', ['llm', 'text-embedding']),
            component(SPACE, ['llm', 'text-embedding', 'rerank', 'tts', 'asr']),
        ]
        app.discover = SimpleNamespace(
            get_components_by_kind=lambda kind: components if kind == 'LLMAPIRequester' else []
        )
        app.remote_models = []
        app.external = []

        async def local(workspace=CTX.workspace_uuid, *, expected_generation=1):
            app.external.append('local workspace')
            return replace(CTX, workspace_uuid=workspace, placement_generation=expected_generation)

        async def fetch():
            app.external.append('catalog')
            return app.remote_models

        app.workspace_service.get_local_execution_binding = local
        app.space_service = SimpleNamespace(get_models=fetch)
        for service, kind, _ in FAMILIES:
            setattr(app, 'llm_model_service' if kind == 'llm' else f'{kind}_models_service', service(app))
        yield app


async def seed_provider(app, key, requester='local', scope=CTX):
    await app.persistence_mgr.execute_async(
        sa.insert(ModelProvider).values(
            uuid=key,
            workspace_uuid=scope.workspace_uuid,
            name=key,
            requester=requester,
            base_url=URL,
            api_keys=['fixture'],
        )
    )


def lookup(manager, kind):
    return getattr(manager, 'get_model_by_uuid' if kind == 'llm' else f'get_{kind}_model_by_uuid')


async def test_discovery_respects_capabilities_and_disabled_space_sync(app):
    manager = app.model_mgr
    await manager.initialize()
    assert not app.external
    assert {entry['name'] for entry in manager.get_available_requesters_info('llm')} == {'local', SPACE}
    assert [entry['name'] for entry in manager.get_available_requesters_info('tts')] == [SPACE]
    assert manager.get_available_requester_info_by_name('local')['name'] == 'local'
    assert manager.get_available_requester_manifest_by_name('local').metadata.name == 'local'
    assert manager.get_available_requester_info_by_name('missing') is None
    assert manager.get_available_requester_manifest_by_name('missing') is None
    app.discover.get_components_by_kind = lambda kind: []
    await manager.initialize()
    assert manager.get_available_requesters_info('') == []
    with pytest.raises(RequesterNotFoundError) as error:
        await manager.load_provider(
            CTX, dict(uuid='absent', name='absent', requester='local', base_url=URL, api_keys=[])
        )
    assert error.value.requester_name == 'local' and 'local' in str(error.value)


async def test_cloud_startup_is_lazy_and_does_not_run_legacy_space_sync(app):
    await seed_provider(app, 'main')
    app.persistence_mgr.mode = PersistenceMode.CLOUD_RUNTIME
    app.instance_config.data['space']['disable_models_service'] = False
    manager = app.model_mgr
    await manager.initialize()
    assert not app.external and manager.loaded_workspaces == 0
    provider = await manager.get_provider_by_uuid(CTX, 'main')
    assert provider.provider_entity.name == 'main'
    assert manager.loaded_workspaces == 1
    assert not app.external


async def test_empty_workspace_does_not_retain_generation(app):
    manager = app.model_mgr
    await manager._load_workspace_models(CTX)
    await manager.resolve_execution_context(CTX)
    assert manager.loaded_workspaces == 0


async def test_space_sync_persists_every_family_and_preserves_user_overrides(app):
    manager = app.model_mgr
    await seed_provider(app, 'remote', SPACE)
    await seed_provider(app, 'custom')
    app.remote_models = [
        SpaceModel(
            uuid=kind,
            model_id=f'{kind}-v1',
            category='chat' if kind == 'llm' else kind,
            default_voice='cosy:alex' if kind == 'tts' else None,
            provider='custom',
            status='active',
            featured_order=10,
        )
        for _, kind, _ in FAMILIES
    ]
    app.remote_models.append(
        SpaceModel(uuid='plain', model_id='plain', category='tts', provider='custom', status='active', featured_order=2)
    )
    removed = {'abilities', 'llm_abilities'}
    assert all(removed.isdisjoint(entry.model_dump()) for entry in app.remote_models)
    await manager.initialize()
    await manager.sync_new_models_from_space(CTX)
    for _, kind, _ in FAMILIES:
        item = (await lookup(manager, kind)(CTX, kind)).model_entity
        assert (item.name, item.provider_uuid, item.prefered_ranking) == (f'{kind}-v1', 'remote', 10)
        assert item.extra_args == ({'voice': 'cosy:alex'} if kind == 'tts' else {})
    assert (await manager.get_tts_model_by_uuid(CTX, 'plain')).model_entity.extra_args == {}
    assert removed.isdisjoint(await app.llm_model_service.get_llm_model(CTX, 'llm'))

    async def writes():
        # The fixture uses a single in-memory SQLite connection.
        async with app.persistence_mgr.get_db_engine().connect() as connection:
            return await connection.scalar(sa.select(sa.func.total_changes()))

    # Preserve a saved policy even when this requester cannot rediscover the alias.
    settings = {'reasoning_config': {'level': 'high'}, 'extra_args': {'temperature': 0.1}, 'context_length': 32000}
    await app.persistence_mgr.execute_async(sa.update(LLMModel).where(LLMModel.uuid == 'llm').values(**settings))
    await manager.load_models_from_db()
    baseline = await writes()
    await manager.sync_new_models_from_space(CTX)
    assert await writes() == baseline
    next(entry for entry in app.remote_models if entry.category == 'chat').featured_order = 15
    await manager.sync_new_models_from_space(CTX)
    assert await writes() == baseline + 1
    assert (await manager.get_model_by_uuid(CTX, 'llm')).model_entity.prefered_ranking == 15

    await app.tts_models_service.update_tts_model(CTX, 'tts', {'extra_args': {'voice': 'user-choice'}})
    await app.persistence_mgr.execute_async(
        sa.update(TTSModel).where(TTSModel.uuid == 'plain').values(name='mine', provider_uuid='custom')
    )
    for remote in app.remote_models:
        remote.model_id += '-new'
        remote.featured_order = 20
    await manager.sync_new_models_from_space(CTX)

    synced = await writes()
    await manager.sync_new_models_from_space(CTX)
    assert await writes() == synced
    await manager.load_models_from_db()
    saved = await app.llm_model_service.get_llm_model(CTX, 'llm')
    assert removed.isdisjoint(saved)
    assert {name: saved[name] for name in settings} == settings
    for _, kind, _ in FAMILIES:
        item = (await lookup(manager, kind)(CTX, kind)).model_entity
        assert (item.name, item.prefered_ranking) == (f'{kind}-v1-new', 20)
    assert (await manager.get_tts_model_by_uuid(CTX, 'tts')).model_entity.extra_args == {'voice': 'user-choice'}
    custom = (await manager.get_tts_model_by_uuid(CTX, 'plain')).model_entity
    assert (custom.name, custom.provider_uuid, custom.prefered_ranking) == ('mine', 'custom', 2)


async def test_reload_rebinds_all_families_and_removal_allows_a_fresh_read(app):
    manager = app.model_mgr
    await seed_provider(app, 'main')
    await seed_provider(app, 'other', scope=OTHER)
    for _, kind, table in FAMILIES:
        await app.persistence_mgr.execute_async(
            sa.insert(table).values(uuid=kind, workspace_uuid=CTX.workspace_uuid, provider_uuid='main', name=kind)
        )
    await manager.initialize()
    old = await manager.get_provider_by_uuid(CTX, 'main')
    neighbor = await manager.get_provider_by_uuid(OTHER, 'other')
    assert old.token_mgr.tokens == ['fixture']

    # A lazy cache miss must not disguise a missing family during OSS startup.
    engine = app.persistence_mgr.get_db_engine()

    cold_reads = 0

    def cold_read(*args):
        nonlocal cold_reads
        cold_reads += 1

    sa.event.listen(engine.sync_engine, 'checkout', cold_read)
    try:
        for _, kind, _ in FAMILIES:
            assert (await lookup(manager, kind)(CTX, kind)).provider is old
    finally:
        sa.event.remove(engine.sync_engine, 'checkout', cold_read)
    assert not cold_reads, 'a preloaded model needed a database connection'

    for _, kind, _ in FAMILIES:
        with pytest.raises(ValueError, match='not found'):
            await lookup(manager, kind)(OTHER, kind)

    await app.persistence_mgr.execute_async(
        sa.update(ModelProvider).where(ModelProvider.uuid == 'main').values(base_url=URL + '/next')
    )
    await manager.reload_provider(CTX, 'main')
    current = await manager.get_provider_by_uuid(CTX, 'main')
    assert current.provider_entity.base_url == URL + '/next'
    assert app.closed == [old.requester]
    for _, kind, table in FAMILIES:
        get = lookup(manager, kind)
        assert (await get(CTX, kind)).provider is current
        await app.persistence_mgr.execute_async(
            sa.update(table).where(table.uuid == kind).values(name=f'edited-{kind}')
        )
        remove = getattr(manager, f'remove_{kind}_model')
        await remove(CTX, kind)
        await remove(CTX, kind)
        assert (await get(CTX, kind)).model_entity.name == f'edited-{kind}'

    with pytest.raises(ProviderNotFoundError) as missing:
        await manager.reload_provider(CTX, 'unknown')
    assert missing.value.provider_name == 'unknown' and 'unknown' in str(missing.value)
    await manager.remove_provider(CTX, 'main')
    with pytest.raises(ValueError):
        await manager.get_provider_by_uuid(CTX, 'main')
    assert await manager.get_provider_by_uuid(OTHER, 'other') is neighbor
    assert app.closed == [old.requester, current.requester]
    await manager.shutdown()
    await manager.shutdown()
    assert app.closed == [old.requester, current.requester, neighbor.requester]
    assert manager.loaded_workspaces == 0
    assert not await manager.runtime_llm_models_for_workspace(CTX)


async def test_unavailable_requester_and_missing_provider_do_not_hide_valid_siblings(app):
    manager = app.model_mgr
    await seed_provider(app, 'broken', requester='missing')
    await seed_provider(app, 'good')
    for owner in ('broken', 'missing', 'good'):
        await app.persistence_mgr.execute_async(
            sa.insert(LLMModel).values(uuid=owner, workspace_uuid=CTX.workspace_uuid, name=owner, provider_uuid=owner)
        )
    await manager.initialize()
    assert set(await manager.runtime_llm_models_for_workspace(CTX)) == {'good'}
    assert (await manager.get_model_by_uuid(CTX, 'good')).model_entity.name == 'good'
    for name in ('broken', 'missing', 'unknown'):
        with pytest.raises(ValueError, match=name):
            await manager.get_model_by_uuid(CTX, name)


@pytest.mark.parametrize('kind', ['llm', 'embedding', 'rerank', 'asr', 'tts'])
async def test_preview_uses_the_inline_provider_without_publishing_a_model(app, kind):
    manager = app.model_mgr
    await manager.initialize()
    build = getattr(manager, f'init_temporary_runtime_{kind}_model')
    info = dict(
        uuid='preview',
        name='Preview',
        provider=dict(uuid='inline', name='Inline', requester='local', base_url=URL, api_keys=['fixture']),
        extra_args={'option': 1},
        context_length=128000,
    )
    preview = await build(CTX, info)
    assert preview.model_entity.uuid == 'preview' and preview.model_entity.name == 'Preview'
    assert preview.model_entity.extra_args == {'option': 1}
    assert preview.provider.provider_entity.uuid == 'inline'
    assert preview.provider.token_mgr.tokens == ['fixture']
    if kind == 'llm':
        assert preview.model_entity.context_length == 128000
    with pytest.raises(ValueError, match='preview'):
        await lookup(manager, kind)(CTX, 'preview')


async def test_same_runtime_ids_remain_independent_until_their_placement_is_retired(app):
    manager = app.model_mgr
    await manager.initialize()
    for scope in (CTX, OTHER):
        provider = await manager.load_provider(
            scope, dict(uuid='same', name=scope.workspace_uuid, requester='local', base_url=URL, api_keys=[])
        )
        await manager.cache_provider(scope, provider)
        for _, kind, table in FAMILIES:
            model = table(
                uuid='same',
                workspace_uuid=scope.workspace_uuid,
                name=scope.workspace_uuid,
                provider_uuid='same',
                extra_args={},
            )
            runtime = await getattr(manager, f'load_{kind}_model_with_provider')(scope, model, provider)
            await getattr(manager, f'cache_{kind}_model')(scope, runtime)
    old = await manager.get_provider_by_uuid(CTX, 'same')
    for _, kind, _ in FAMILIES:
        get = lookup(manager, kind)
        assert (await get(CTX, 'same')).model_entity.name == CTX.workspace_uuid
        assert (await get(OTHER, 'same')).provider.provider_entity.name == OTHER.workspace_uuid

    async def moved(workspace_uuid, *, expected_generation=None):
        generation = 2 if workspace_uuid == CTX.workspace_uuid else 1
        if expected_generation not in (None, generation):
            raise WorkspaceGenerationMismatchError('stale generation')
        return replace(CTX, workspace_uuid=workspace_uuid, placement_generation=generation)

    app.workspace_service.get_execution_binding = moved
    with pytest.raises(WorkspaceGenerationMismatchError):
        await manager.get_model_by_uuid(CTX, 'same')
    await manager.resolve_execution_context(replace(CTX, placement_generation=2))
    assert app.closed == [old.requester]
    assert manager.loaded_workspaces == 1
    for _, kind, _ in FAMILIES:
        assert (await lookup(manager, kind)(OTHER, 'same')).model_entity.name == OTHER.workspace_uuid


def test_generation_advance_does_not_scan_unrelated_models():
    from langbot.pkg.provider.modelmgr.modelmgr import ModelManager

    class NoGlobalScan(dict):
        def __iter__(self):
            raise AssertionError('generation advance scanned every runtime')

        items = keys = __iter__

    manager = ModelManager(SimpleNamespace())
    manager._observe_execution_context(CTX)
    names = ['provider_dict', *(f'{kind}_model_dict' for _, kind, _ in FAMILIES)]
    for name in names:
        cache = getattr(manager, name)
        for scope in (CTX, OTHER):
            manager._cache_set(cache, (scope.instance_uuid, scope.workspace_uuid, 1, 'one'), scope.workspace_uuid)
        setattr(manager, name, NoGlobalScan(cache))
    manager._observe_execution_context(replace(CTX, placement_generation=2))
    for name in names:
        assert list(getattr(manager, name).values()) == [OTHER.workspace_uuid]
    with pytest.raises(WorkspaceInvariantError, match='rolled back'):
        manager._observe_execution_context(CTX)
