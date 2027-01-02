"""Exercise model persistence, visible capabilities and runtime lookups without contacting a model."""

from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.model import LLMModelsService, RerankModelsService
from langbot.pkg.entity.persistence.model import CodexCredential, ModelProvider
from langbot.pkg.provider.modelmgr.requesters.codex import CodexRequester
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.unit_tests.api.service.model_catalog import CTX, FAMILIES, LocalRequester, model_catalog  # noqa: F401

pytestmark = pytest.mark.asyncio
MODELS = [(service, kind) for service, kind, _ in FAMILIES if kind in ('llm', 'embedding', 'rerank')]
URL = 'https://example.invalid/v1'


async def provider(catalog, name='Main', context=CTX):
    return await catalog.provider_service.create_provider(
        context, {'name': name, 'requester': 'local', 'base_url': URL, 'api_keys': ['one', 'two']}
    )


async def create_chat(catalog, data, **options):
    return await LLMModelsService(catalog).create_llm_model(CTX, data, auto_set_to_default_pipeline=False, **options)


@pytest.mark.parametrize('service_type,kind', MODELS)
async def test_catalog_edits_and_deletion_affect_only_the_selected_model(catalog, service_type, kind):
    service = service_type(catalog)
    create = getattr(service, f'create_{kind}_model')
    listing = getattr(service, f'get_{kind}_models')
    detail = getattr(service, f'get_{kind}_model')
    by_provider = getattr(service, f'get_{kind}_models_by_provider')
    runtime = getattr(catalog.model_mgr, 'get_model_by_uuid' if kind == 'llm' else f'get_{kind}_model_by_uuid')
    options = {'auto_set_to_default_pipeline': False} if kind == 'llm' else {}

    assert await listing(CTX) == []
    main = await provider(catalog)
    other = await provider(catalog, 'Other')
    neighbor = await create(CTX, {'name': 'Neighbor', 'provider_uuid': other}, **options)
    key = await create(
        CTX,
        {
            'name': 'Target',
            'provider_uuid': main,
            'prefered_ranking': -(2**31),
            'uuid': 'client',
            'workspace_uuid': 'other',
            'extra_args': {'headers': {'Authorization': 'Bearer original'}},
        },
        **options,
    )
    assert UUID(key).version == 4
    assert await listing('other') == []
    assert await detail('other', key) is None
    rows = {row['uuid']: row for row in await listing(CTX)}
    assert set(rows) == {key, neighbor}
    assert rows[key]['provider']['name'] == 'Main'
    assert rows[key]['provider']['api_keys'] == ['***', '***']
    assert rows[neighbor]['provider']['uuid'] == other
    (selected,) = await by_provider(CTX, main)
    assert selected['uuid'] == key
    assert selected['extra_args']['headers']['Authorization'] == '***'
    assert (await detail(CTX, key))['provider']['api_keys'] == ['***', '***']
    assert (await runtime(CTX, key)).provider.provider_entity.uuid == main

    await getattr(service, f'update_{kind}_model')(
        CTX,
        key,
        {
            'uuid': neighbor,
            'workspace_uuid': 'other',
            'name': 'Edited',
            'prefered_ranking': 2**31 - 1,
            'extra_args': {'headers': {'Authorization': '***', 'region': 'sg'}},
        },
    )
    edited = await detail(CTX, key, include_secret=True)
    assert edited['provider']['api_keys'] == ['one', 'two']
    assert edited['extra_args'] == {'headers': {'Authorization': 'Bearer original', 'region': 'sg'}}
    entity = (await runtime(CTX, key)).model_entity
    assert entity.uuid == key and entity.name == edited['name'] == 'Edited'
    assert entity.prefered_ranking == edited['prefered_ranking'] == 2**31 - 1
    assert entity.extra_args == edited['extra_args']
    await getattr(service, f'delete_{kind}_model')(CTX, key)
    assert await detail(CTX, key) is None
    with pytest.raises(ValueError, match='not found'):
        await runtime(CTX, key)
    (remaining,) = await listing(CTX)
    assert (remaining['uuid'], remaining['name']) == (neighbor, 'Neighbor')


@pytest.mark.parametrize('service_type,kind', MODELS)
async def test_model_requires_a_workspace_provider_available_at_runtime(catalog, service_type, kind):
    foreign = await provider(catalog, context='other')
    local = await provider(catalog)
    service = service_type(catalog)
    create = getattr(service, f'create_{kind}_model')
    options = {'auto_set_to_default_pipeline': False} if kind == 'llm' else {}
    with pytest.raises(WorkspaceNotFoundError, match='Provider not found'):
        await create(CTX, {'name': 'Model', 'provider_uuid': foreign}, **options)
    assert await getattr(service, f'get_{kind}_models')(CTX) == []

    await catalog.model_mgr.remove_provider(CTX, local)
    with pytest.raises(Exception, match='^provider not found$'):
        await create(CTX, {'name': 'Model', 'provider_uuid': local}, **options)


@pytest.mark.parametrize('service_type,kind', MODELS)
async def test_ranking_must_fit_the_database_integer_before_publication(catalog, service_type, kind):
    service = service_type(catalog)
    create = getattr(service, f'create_{kind}_model')
    options = {'auto_set_to_default_pipeline': False} if kind == 'llm' else {}
    local = await provider(catalog)
    with pytest.raises(ValueError, match='prefered_ranking must be between'):
        await create(CTX, {'name': 'Model', 'provider_uuid': local, 'prefered_ranking': 2**31}, **options)
    assert await getattr(service, f'get_{kind}_models')(CTX) == []


async def test_chat_edits_preserve_model_identity_and_context_window_in_storage_and_runtime(catalog):
    service = LLMModelsService(catalog)
    key = await create_chat(
        catalog,
        {
            'uuid': 'imported',
            'name': 'Chat',
            'provider': {'requester': 'local', 'base_url': URL},
            'context_length': 128000,
            'extra_args': {'temperature': 0.2},
        },
        preserve_uuid=True,
    )
    assert key == 'imported'
    runtime = catalog.model_mgr.get_model_by_uuid
    assert (await runtime(CTX, key)).model_entity.context_length == 128000
    (listed,) = await service.get_llm_models(CTX)
    assert not {'abilities', 'llm_abilities'} & listed.keys()
    assert (listed['provider']['name'], listed['context_length']) == ('example.invalid', 128000)
    await service.update_llm_model(CTX, key, {'context_length': 64000, 'extra_args': {'temperature': 0.4}})
    # A single-model lookup can repopulate a missing entry from storage and hide a bad publication.
    published = await catalog.model_mgr.runtime_llm_models_for_workspace(CTX)
    assert set(published) == {key}
    assert published[key].model_entity.context_length == 64000
    with pytest.raises(ValueError, match='context_length must be between'):
        await service.update_llm_model(CTX, key, {'context_length': 2**31})
    with pytest.raises(WorkspaceNotFoundError, match='Provider not found'):
        await service.update_llm_model(CTX, key, {'provider_uuid': 'missing'})
    stored = await service.get_llm_model(CTX, key)
    entity = (await runtime(CTX, key)).model_entity
    assert entity.uuid == stored['uuid'] == key
    assert entity.context_length == stored['context_length'] == 64000
    assert entity.extra_args == stored['extra_args'] == {'temperature': 0.4}


async def test_legacy_provider_keys_are_decoded_before_including_provider_details(catalog):
    key = await provider(catalog)
    service = LLMModelsService(catalog)
    model = await create_chat(catalog, {'name': 'Chat', 'provider_uuid': key})
    for encoded, expected in [('["first","second"]', ['first', 'second']), ('invalid', [])]:
        await catalog.persistence_mgr.execute_async(
            sa.update(ModelProvider).where(ModelProvider.uuid == key).values(api_keys=encoded)
        )
        (listed,) = await service.get_llm_models(CTX, include_secret=True)
        detail = await service.get_llm_model(CTX, model, include_secret=True)
        assert listed['provider']['api_keys'] == detail['provider']['api_keys'] == expected


async def test_reasoning_is_validated_against_the_requester_and_returned_to_the_editor(catalog):
    class Reasoning(LocalRequester):
        def get_reasoning_capabilities(self, model):
            return {'supported': True, 'levels': ['provider_default', 'high'], 'source': 'litellm'}

    data = {'name': 'Chat', 'reasoning_config': {'level': 'high'}}
    basic = await provider(catalog)
    with pytest.raises(ValueError, match='Available levels: provider_default'):
        await create_chat(catalog, {**data, 'provider_uuid': basic})
    service = LLMModelsService(catalog)
    assert await service.get_llm_models(CTX) == []
    catalog.model_mgr.requester_dict['local'] = Reasoning
    advanced = await provider(catalog, 'Advanced')
    key = await create_chat(catalog, {**data, 'provider_uuid': advanced})
    assert (await catalog.model_mgr.get_model_by_uuid(CTX, key)).model_entity.reasoning_config == {'level': 'high'}
    (listed,) = await service.get_llm_models(CTX)
    assert listed['reasoning_config'] == {'level': 'high'}
    assert listed['reasoning_capabilities'] == {
        'supported': True,
        'levels': ['provider_default', 'high'],
        'source': 'litellm',
    }


async def test_codex_editor_and_runtime_see_scans_from_another_worker(catalog):
    catalog.model_mgr.requester_components.append(
        SimpleNamespace(metadata=SimpleNamespace(name='openai-codex'), spec={})
    )
    catalog.model_mgr.requester_dict['openai-codex'] = CodexRequester
    service = LLMModelsService(catalog)
    key = await catalog.provider_service.create_provider(CTX, {'name': 'Codex', 'requester': 'openai-codex'})
    other = await catalog.provider_service.create_provider(CTX, {'name': 'Other', 'requester': 'openai-codex'})

    async def publish(levels):
        await catalog.persistence_mgr.execute_async(
            sa.update(CodexCredential)
            .where(CodexCredential.provider_uuid == key)
            .values(payload={'reasoning_levels': {'example': levels}})
        )

    await publish(['disabled', 'medium'])
    fields = {'name': 'example', 'provider_uuid': key}
    model_id = await create_chat(catalog, {**fields, 'reasoning_config': {'level': 'disabled'}})
    peer_id = await create_chat(catalog, {**fields, 'provider_uuid': other})
    assert (await service.get_llm_model(CTX, model_id))['reasoning_capabilities']['levels'] == [
        'provider_default',
        'disabled',
        'medium',
    ]
    await publish([])
    current = await catalog.model_mgr.get_model_by_uuid(CTX, model_id)
    assert current.provider.requester.get_reasoning_capabilities(current)['supported'] is False
    listed = {m['uuid']: m['reasoning_capabilities'] for m in await service.get_llm_models(CTX)}
    assert listed[model_id]['supported'] is False
    assert listed[peer_id]['supported'] is True
    with pytest.raises(ValueError, match='not supported'):
        await service.update_llm_model(CTX, model_id, {'reasoning_config': {'level': 'medium'}})


@pytest.mark.parametrize('original,invalid', [(1024, 1024.0), (1, True)])
async def test_budget_type_is_checked_even_when_the_value_compares_equal(catalog, original, invalid):
    class BudgetRequester(LocalRequester):
        def get_reasoning_capabilities(self, model):
            return {'supported': True, 'budget_tokens': {'min': 1, 'max': 32768}}

    catalog.model_mgr.requester_dict['local'] = BudgetRequester
    service = LLMModelsService(catalog)
    config = {'level': 'enabled', 'budget_tokens': original}
    key = await create_chat(
        catalog, {'name': 'Chat', 'provider_uuid': await provider(catalog), 'reasoning_config': config}
    )
    with pytest.raises(ValueError, match='budget_tokens must be a positive integer'):
        await service.update_llm_model(CTX, key, {'reasoning_config': {**config, 'budget_tokens': invalid}})

    (listed,) = await service.get_llm_models(CTX)
    assert listed['reasoning_config'] == config
    assert type(listed['reasoning_config']['budget_tokens']) is int
    assert (await service.get_llm_model(CTX, key))['reasoning_config'] == config
    await service.update_llm_model(CTX, key, {'reasoning_config': {'level': 'provider_default'}})
    assert (await service.get_llm_model(CTX, key))['reasoning_config'] == {'level': 'provider_default'}


async def test_manifest_restricts_new_models_to_supported_families(catalog):
    catalog.model_mgr.requester_components[0].spec['support_type'] = ['rerank']
    data = {'name': 'Ranking', 'provider_uuid': await provider(catalog)}
    with pytest.raises(ValueError, match='does not support llm'):
        await create_chat(catalog, data)
    key = await RerankModelsService(catalog).create_rerank_model(CTX, data)
    assert (await catalog.model_mgr.get_rerank_model_by_uuid(CTX, key)).model_entity.name == 'Ranking'
    assert await LLMModelsService(catalog).get_llm_models(CTX) == []


async def test_runtime_catalog_uses_the_latest_generation_in_each_workspace(catalog):
    manager = catalog.model_mgr
    for workspace, generation, key in [('a', 1, 'first'), ('a', 2, 'first'), ('b', 1, 'second')]:
        scope = ExecutionContext(CTX.instance_uuid, workspace, generation)
        model = SimpleNamespace(
            execution_context=scope, model_entity=SimpleNamespace(uuid=key, workspace_uuid=workspace)
        )
        await manager.cache_llm_model(scope, model)
    current = await manager.runtime_llm_models_for_workspace('a')
    assert {key: entry.execution_context.placement_generation for key, entry in current.items()} == {'first': 2}
    assert set(await manager.runtime_llm_models_for_workspace('b')) == {'second'}
    assert await manager.runtime_llm_models_for_workspace('empty') == {}
