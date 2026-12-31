"""
Unit tests for ModelManager in provider/modelmgr.

Tests model configuration management, requester selection, provider loading,
and error handling without calling real LLM APIs.
"""

from __future__ import annotations

import dataclasses
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr import requester
from langbot.pkg.entity.persistence import model as persistence_model
from langbot.pkg.entity.errors import provider as provider_errors
from langbot.pkg.provider.modelmgr import token
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.workspace.entities import WorkspaceExecutionBinding
from langbot.pkg.workspace.errors import WorkspaceGenerationMismatchError, WorkspaceInvariantError
from tests.unit_tests.provider.conftest import (
    TEST_EXECUTION_CONTEXT,
    TEST_WORKSPACE_UUID,
    _make_mock_result,
    _make_row_mock,
)


# ============================================================================
# ModelManager Initialization Tests
# ============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize('category,voice', [('tts', 'cosy:alex'), ('tts', None), ('asr', None)])
async def test_space_audio_sync_creates_updates_and_preserves_custom_models(mock_app_for_modelmgr, category, voice):
    app = mock_app_for_modelmgr
    provider = persistence_model.ModelProvider(uuid='space-provider', requester='space-chat-completions')
    app.persistence_mgr.execute_async = AsyncMock(return_value=_make_mock_result([provider], first_item=provider))
    app.space_service.get_models = AsyncMock(
        return_value=[
            SimpleNamespace(
                uuid='audio-model', model_id='audio-test', category=category, default_voice=voice, featured_order=10
            )
        ]
    )
    app.llm_model_service.get_llm_models = AsyncMock(return_value=[])
    app.embedding_models_service.get_embedding_models = AsyncMock(return_value=[])
    app.rerank_models_service = AsyncMock()
    app.rerank_models_service.get_rerank_models.return_value = []
    app.tts_models_service = AsyncMock()
    app.asr_models_service = AsyncMock()
    service = getattr(app, f'{category}_models_service')
    list_models = getattr(service, f'get_{category}_models')
    create_model = getattr(service, f'create_{category}_model')
    update_model = getattr(service, f'update_{category}_model')
    list_models.return_value = []
    manager = ModelManager(app)
    await manager.sync_new_models_from_space(TEST_EXECUTION_CONTEXT)
    values = {
        'uuid': 'audio-model',
        'name': 'audio-test',
        'provider_uuid': 'space-provider',
        'extra_args': {'voice': voice} if voice else {},
        'prefered_ranking': 10,
    }
    create_model.assert_awaited_once_with(TEST_EXECUTION_CONTEXT, values, preserve_uuid=True)

    list_models.return_value = [{**values, 'name': 'old-name', 'extra_args': {'voice': 'user-choice'}}]
    await manager.sync_new_models_from_space(TEST_EXECUTION_CONTEXT)
    update_model.assert_awaited_once_with(
        TEST_EXECUTION_CONTEXT,
        'audio-model',
        {
            'name': 'audio-test',
            'provider_uuid': 'space-provider',
            'prefered_ranking': 10,
        },
    )
    update_model.reset_mock()
    list_models.return_value = [values]
    await manager.sync_new_models_from_space(TEST_EXECUTION_CONTEXT)
    update_model.assert_not_awaited()
    list_models.return_value = [{**values, 'name': 'custom', 'provider_uuid': 'custom-provider'}]
    await manager.sync_new_models_from_space(TEST_EXECUTION_CONTEXT)
    update_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_manager_initialize_with_fake_requesters(fake_requester_registry):
    """Test ModelManager initializes with fake requester registry."""
    model_mgr = fake_requester_registry

    await model_mgr.initialize()

    assert 'fake-requester' in model_mgr.requester_dict
    assert 'another-fake-requester' in model_mgr.requester_dict
    assert model_mgr.requester_dict['fake-requester'] is not None
    assert len(model_mgr.requester_components) == 2


@pytest.mark.asyncio
async def test_model_manager_initialize_empty_registry(mock_app_for_modelmgr):
    """Test ModelManager handles empty requester registry."""
    app = mock_app_for_modelmgr
    app.discover.get_components_by_kind = Mock(return_value=[])

    model_mgr = ModelManager(app)
    await model_mgr.initialize()

    assert model_mgr.requester_dict == {}
    assert len(model_mgr.requester_components) == 0


@pytest.mark.asyncio
async def test_model_manager_skips_space_sync_when_disabled(mock_app_for_modelmgr):
    """Test ModelManager skips space sync when disabled in config."""
    app = mock_app_for_modelmgr
    app.instance_config.data = {'space': {'disable_models_service': True}}

    model_mgr = ModelManager(app)
    await model_mgr.initialize()

    # Should not call space_service if disabled
    app.space_service.get_models.assert_not_called()


@pytest.mark.asyncio
async def test_model_manager_skips_legacy_space_sync_in_cloud_runtime(mock_app_for_modelmgr):
    """Cloud startup must not resolve an OSS-local Workspace for legacy model sync."""
    app = mock_app_for_modelmgr
    app.instance_config.data = {'space': {'disable_models_service': False}}
    app.persistence_mgr.mode = SimpleNamespace(value='cloud_runtime')

    model_mgr = ModelManager(app)
    model_mgr.load_models_from_db = AsyncMock()
    await model_mgr.initialize()

    model_mgr.load_models_from_db.assert_not_awaited()
    app.workspace_service.get_local_execution_binding.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_new_models_from_space_creates_rerank_models(mock_app_for_modelmgr):
    """Space rerank entries are discovered and persisted under the shared provider."""
    app = mock_app_for_modelmgr
    provider = persistence_model.ModelProvider(
        uuid='space-provider',
        name='LangBot Space',
        requester='space-chat-completions',
        base_url='https://api.langbot.cloud/v1',
        api_keys=['space-key'],
    )
    app.persistence_mgr.execute_async = AsyncMock(return_value=_make_mock_result([provider], first_item=provider))
    app.space_service.get_models = AsyncMock(
        return_value=[
            SimpleNamespace(
                uuid='rerank-model-uuid',
                model_id='Qwen3-Reranker-8B',
                category='rerank',
                featured_order=10,
            )
        ]
    )
    app.llm_model_service.get_llm_models = AsyncMock(return_value=[])
    app.embedding_models_service.get_embedding_models = AsyncMock(return_value=[])
    app.rerank_models_service = AsyncMock()
    app.rerank_models_service.get_rerank_models = AsyncMock(return_value=[])
    app.tts_models_service = AsyncMock()
    app.asr_models_service = AsyncMock()

    model_mgr = ModelManager(app)
    await model_mgr.sync_new_models_from_space(TEST_EXECUTION_CONTEXT)

    app.rerank_models_service.create_rerank_model.assert_awaited_once_with(
        TEST_EXECUTION_CONTEXT,
        {
            'uuid': 'rerank-model-uuid',
            'name': 'Qwen3-Reranker-8B',
            'provider_uuid': 'space-provider',
            'extra_args': {},
            'prefered_ranking': 10,
        },
        preserve_uuid=True,
    )


# ============================================================================
# Model Loading Tests
# ============================================================================


@pytest.mark.asyncio
async def test_model_manager_load_models_from_db(fake_requester_registry, fake_persistence_data):
    """Test ModelManager loads models from database correctly."""
    model_mgr = fake_requester_registry

    # Setup fake persistence responses - return entities directly (code handles non-Row entities)
    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            return _make_mock_result(fake_persistence_data['providers'])
        elif 'llm_models' in query_str:
            return _make_mock_result(fake_persistence_data['llm_models'])
        elif 'embedding_models' in query_str:
            return _make_mock_result(fake_persistence_data['embedding_models'])
        elif 'rerank_models' in query_str:
            return _make_mock_result(fake_persistence_data['rerank_models'])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute

    await model_mgr.initialize()

    # Check providers loaded
    assert len(model_mgr.provider_dict) == 2
    assert {provider.provider_entity.uuid for provider in model_mgr.provider_dict.values()} == {
        fake_persistence_data['provider_uuid'],
        fake_persistence_data['provider_uuid2'],
    }

    # Check models loaded
    assert len(model_mgr.llm_model_dict) == 2
    assert len(model_mgr.embedding_model_dict) == 1
    assert len(model_mgr.rerank_model_dict) == 1


@pytest.mark.asyncio
async def test_empty_cloud_workspace_does_not_retain_generation(
    mock_app_for_modelmgr,
):
    model_mgr = ModelManager(mock_app_for_modelmgr)

    await model_mgr._load_workspace_models(TEST_EXECUTION_CONTEXT)

    assert model_mgr.provider_dict == {}
    assert model_mgr.llm_model_dict == {}
    assert model_mgr.embedding_model_dict == {}
    assert model_mgr.rerank_model_dict == {}
    assert model_mgr._scope_generations == {}

    await model_mgr.resolve_execution_context(TEST_EXECUTION_CONTEXT)
    assert model_mgr._scope_generations == {}


@pytest.mark.asyncio
async def test_model_manager_load_provider_unknown_requester(mock_app_for_modelmgr):
    """Test ModelManager raises RequesterNotFoundError for unknown requester."""
    app = mock_app_for_modelmgr
    app.discover.get_components_by_kind = Mock(return_value=[])

    model_mgr = ModelManager(app)
    await model_mgr.initialize()

    provider_info = {
        'uuid': 'unknown-provider',
        'name': 'Unknown Provider',
        'requester': 'non-existent-requester',
        'base_url': 'https://unknown.com',
        'api_keys': [],
    }

    with pytest.raises(provider_errors.RequesterNotFoundError) as exc_info:
        await model_mgr.load_provider(TEST_EXECUTION_CONTEXT, provider_info)

    assert exc_info.value.requester_name == 'non-existent-requester'


@pytest.mark.asyncio
async def test_model_manager_load_provider_from_dict(fake_requester_registry):
    """Test ModelManager loads provider from dict correctly."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    provider_info = {
        'uuid': 'dict-provider-uuid',
        'name': 'Dict Provider',
        'requester': 'fake-requester',
        'base_url': 'https://dict.example.com',
        'api_keys': ['dict-key'],
    }

    runtime_provider = await model_mgr.load_provider(TEST_EXECUTION_CONTEXT, provider_info)

    assert runtime_provider.provider_entity.uuid == 'dict-provider-uuid'
    assert runtime_provider.provider_entity.name == 'Dict Provider'
    assert runtime_provider.token_mgr.name == 'dict-provider-uuid'
    assert runtime_provider.token_mgr.tokens == ['dict-key']
    assert isinstance(runtime_provider.requester, requester.ProviderAPIRequester)


@pytest.mark.asyncio
async def test_model_manager_load_provider_from_entity(fake_requester_registry, fake_persistence_data):
    """Test ModelManager loads provider from persistence entity."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    provider_entity = fake_persistence_data['providers'][0]

    runtime_provider = await model_mgr.load_provider(TEST_EXECUTION_CONTEXT, provider_entity)

    assert runtime_provider.provider_entity.uuid == provider_entity.uuid
    assert runtime_provider.requester is not None


# ============================================================================
# Model Query Tests
# ============================================================================


@pytest.mark.asyncio
async def test_model_manager_get_model_by_uuid(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.get_model_by_uuid returns correct model."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            return _make_mock_result(fake_persistence_data['providers'])
        elif 'llm_models' in query_str:
            return _make_mock_result(fake_persistence_data['llm_models'])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    model = await model_mgr.get_model_by_uuid(TEST_EXECUTION_CONTEXT, 'test-llm-uuid-1')

    assert model.model_entity.uuid == 'test-llm-uuid-1'
    assert model.model_entity.name == 'TestLLM-1'


@pytest.mark.asyncio
async def test_model_manager_get_model_by_uuid_not_found(fake_requester_registry):
    """Test ModelManager.get_model_by_uuid raises ValueError for unknown model."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    with pytest.raises(ValueError) as exc_info:
        await model_mgr.get_model_by_uuid(TEST_EXECUTION_CONTEXT, 'unknown-model-uuid')

    assert 'unknown-model-uuid' in str(exc_info.value)


@pytest.mark.asyncio
async def test_model_manager_get_embedding_model_by_uuid(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.get_embedding_model_by_uuid returns correct model."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            return _make_mock_result(fake_persistence_data['providers'])
        elif 'embedding_models' in query_str:
            return _make_mock_result(fake_persistence_data['embedding_models'])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    model = await model_mgr.get_embedding_model_by_uuid(
        TEST_EXECUTION_CONTEXT,
        'test-embedding-uuid-1',
    )

    assert model.model_entity.uuid == 'test-embedding-uuid-1'


@pytest.mark.asyncio
async def test_model_manager_get_embedding_model_by_uuid_not_found(fake_requester_registry):
    """Test ModelManager.get_embedding_model_by_uuid raises ValueError."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    with pytest.raises(ValueError):
        await model_mgr.get_embedding_model_by_uuid(
            TEST_EXECUTION_CONTEXT,
            'unknown-embedding-uuid',
        )


@pytest.mark.asyncio
async def test_model_manager_get_rerank_model_by_uuid(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.get_rerank_model_by_uuid returns correct model."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            return _make_mock_result(fake_persistence_data['providers'])
        elif 'rerank_models' in query_str:
            return _make_mock_result(fake_persistence_data['rerank_models'])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    model = await model_mgr.get_rerank_model_by_uuid(TEST_EXECUTION_CONTEXT, 'test-rerank-uuid-1')

    assert model.model_entity.uuid == 'test-rerank-uuid-1'


@pytest.mark.asyncio
async def test_model_manager_get_rerank_model_by_uuid_not_found(fake_requester_registry):
    """Test ModelManager.get_rerank_model_by_uuid raises ValueError."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    with pytest.raises(ValueError):
        await model_mgr.get_rerank_model_by_uuid(TEST_EXECUTION_CONTEXT, 'unknown-rerank-uuid')


# ============================================================================
# Model Removal Tests
# ============================================================================


@pytest.mark.asyncio
async def test_model_manager_remove_llm_model(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.remove_llm_model removes model correctly."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            return _make_mock_result(fake_persistence_data['providers'])
        elif 'llm_models' in query_str:
            return _make_mock_result(fake_persistence_data['llm_models'])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    assert len(model_mgr.llm_model_dict) == 2

    await model_mgr.remove_llm_model(TEST_EXECUTION_CONTEXT, 'test-llm-uuid-1')

    assert len(model_mgr.llm_model_dict) == 1
    assert next(iter(model_mgr.llm_model_dict.values())).model_entity.uuid == 'test-llm-uuid-2'


@pytest.mark.asyncio
async def test_model_manager_remove_llm_model_not_found(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.remove_llm_model handles unknown model gracefully."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            return _make_mock_result(fake_persistence_data['providers'])
        elif 'llm_models' in query_str:
            return _make_mock_result(fake_persistence_data['llm_models'])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    original_count = len(model_mgr.llm_model_dict)

    # Removing unknown model should do nothing (no error)
    await model_mgr.remove_llm_model(TEST_EXECUTION_CONTEXT, 'unknown-model-uuid')

    assert len(model_mgr.llm_model_dict) == original_count


@pytest.mark.asyncio
async def test_model_manager_remove_embedding_model(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.remove_embedding_model removes model correctly."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            return _make_mock_result(fake_persistence_data['providers'])
        elif 'embedding_models' in query_str:
            return _make_mock_result(fake_persistence_data['embedding_models'])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    assert len(model_mgr.embedding_model_dict) == 1

    await model_mgr.remove_embedding_model(TEST_EXECUTION_CONTEXT, 'test-embedding-uuid-1')

    assert len(model_mgr.embedding_model_dict) == 0


@pytest.mark.asyncio
async def test_model_manager_remove_rerank_model(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.remove_rerank_model removes model correctly."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            return _make_mock_result(fake_persistence_data['providers'])
        elif 'rerank_models' in query_str:
            return _make_mock_result(fake_persistence_data['rerank_models'])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    assert len(model_mgr.rerank_model_dict) == 1

    await model_mgr.remove_rerank_model(TEST_EXECUTION_CONTEXT, 'test-rerank-uuid-1')

    assert len(model_mgr.rerank_model_dict) == 0


@pytest.mark.asyncio
async def test_model_manager_remove_provider(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.remove_provider removes provider correctly."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            return _make_mock_result(fake_persistence_data['providers'])
        elif 'llm_models' in query_str:
            return _make_mock_result(fake_persistence_data['llm_models'])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    assert any(
        provider.provider_entity.uuid == fake_persistence_data['provider_uuid']
        for provider in model_mgr.provider_dict.values()
    )

    await model_mgr.remove_provider(TEST_EXECUTION_CONTEXT, fake_persistence_data['provider_uuid'])

    assert all(
        provider.provider_entity.uuid != fake_persistence_data['provider_uuid']
        for provider in model_mgr.provider_dict.values()
    )


# ============================================================================
# Requester Info Tests
# ============================================================================


def test_model_manager_get_available_requesters_info(fake_requester_registry):
    """Test ModelManager.get_available_requesters_info returns correct info."""
    model_mgr = fake_requester_registry
    model_mgr.requester_components = []

    info = model_mgr.get_available_requesters_info('')

    assert info == []


def test_model_manager_get_available_requesters_info_with_type_filter(fake_requester_registry):
    """Test ModelManager.get_available_requesters_info filters by model type."""
    model_mgr = fake_requester_registry

    from langbot.pkg.discover import engine as discover_engine

    manifest = {
        'apiVersion': 'v1',
        'kind': 'LLMAPIRequester',
        'metadata': {'name': 'test-req', 'label': {'en_US': 'Test'}, 'description': {'en_US': 'Test'}},
        'spec': {'support_type': ['chat', 'embedding']},
        'execution': {'python': {'path': 'fake', 'attr': 'FakeClass'}},
    }
    component = discover_engine.Component(owner='test', manifest=manifest, rel_path='fake.yaml')
    model_mgr.requester_components = [component]

    # Filter by chat type
    info = model_mgr.get_available_requesters_info('chat')
    assert len(info) == 1
    assert info[0]['name'] == 'test-req'

    # Filter by unsupported type
    info = model_mgr.get_available_requesters_info('rerank')
    assert len(info) == 0


def test_model_manager_get_available_requester_info_by_name(fake_requester_registry):
    """Test ModelManager.get_available_requester_info_by_name returns correct info."""
    model_mgr = fake_requester_registry

    from langbot.pkg.discover import engine as discover_engine

    manifest = {
        'apiVersion': 'v1',
        'kind': 'LLMAPIRequester',
        'metadata': {'name': 'named-req', 'label': {'en_US': 'Named'}, 'description': {'en_US': 'Named'}},
        'spec': {'support_type': ['chat']},
        'execution': {'python': {'path': 'fake', 'attr': 'FakeClass'}},
    }
    component = discover_engine.Component(owner='test', manifest=manifest, rel_path='fake.yaml')
    model_mgr.requester_components = [component]

    info = model_mgr.get_available_requester_info_by_name('named-req')
    assert info is not None
    assert info['name'] == 'named-req'

    info = model_mgr.get_available_requester_info_by_name('unknown-req')
    assert info is None


def test_model_manager_get_available_requester_manifest_by_name(fake_requester_registry):
    """Test ModelManager.get_available_requester_manifest_by_name returns component."""
    model_mgr = fake_requester_registry

    from langbot.pkg.discover import engine as discover_engine

    manifest = {
        'apiVersion': 'v1',
        'kind': 'LLMAPIRequester',
        'metadata': {'name': 'manifest-req', 'label': {'en_US': 'Manifest'}, 'description': {'en_US': 'Manifest'}},
        'spec': {'support_type': ['chat']},
        'execution': {'python': {'path': 'fake', 'attr': 'FakeClass'}},
    }
    component = discover_engine.Component(owner='test', manifest=manifest, rel_path='fake.yaml')
    model_mgr.requester_components = [component]

    comp = model_mgr.get_available_requester_manifest_by_name('manifest-req')
    assert comp is not None
    assert comp.metadata.name == 'manifest-req'

    comp = model_mgr.get_available_requester_manifest_by_name('unknown-req')
    assert comp is None


# ============================================================================
# Temporary Runtime Model Tests
# ============================================================================


@pytest.mark.asyncio
async def test_model_manager_init_temporary_runtime_llm_model(fake_requester_registry):
    """Test ModelManager.init_temporary_runtime_llm_model creates model correctly."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    model_info = {
        'uuid': 'temp-model-uuid',
        'name': 'TempModel',
        'provider': {
            'uuid': 'temp-provider-uuid',
            'name': 'Temp Provider',
            'requester': 'fake-requester',
            'base_url': 'https://temp.example.com',
            'api_keys': ['temp-key'],
        },
        'context_length': 128000,
        'extra_args': {'temperature': 0.5},
    }

    runtime_model = await model_mgr.init_temporary_runtime_llm_model(TEST_EXECUTION_CONTEXT, model_info)

    assert runtime_model.model_entity.uuid == 'temp-model-uuid'
    assert runtime_model.model_entity.name == 'TempModel'
    assert runtime_model.model_entity.context_length == 128000
    assert runtime_model.model_entity.extra_args == {'temperature': 0.5}
    assert 'context_length' not in runtime_model.model_entity.extra_args
    assert runtime_model.provider.provider_entity.uuid == 'temp-provider-uuid'
    assert runtime_model.provider.token_mgr.tokens == ['temp-key']


@pytest.mark.asyncio
async def test_model_manager_init_temporary_runtime_embedding_model(fake_requester_registry):
    """Test ModelManager.init_temporary_runtime_embedding_model creates model correctly."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    model_info = {
        'uuid': 'temp-embedding-uuid',
        'name': 'TempEmbedding',
        'provider': {
            'uuid': 'temp-provider-uuid',
            'name': 'Temp Provider',
            'requester': 'fake-requester',
            'base_url': 'https://temp.example.com',
            'api_keys': [],
        },
        'extra_args': {'dimensions': 512},
    }

    runtime_model = await model_mgr.init_temporary_runtime_embedding_model(
        TEST_EXECUTION_CONTEXT,
        model_info,
    )

    assert runtime_model.model_entity.uuid == 'temp-embedding-uuid'
    assert runtime_model.model_entity.name == 'TempEmbedding'


@pytest.mark.asyncio
async def test_model_manager_init_temporary_runtime_rerank_model(fake_requester_registry):
    """Test ModelManager.init_temporary_runtime_rerank_model creates model correctly."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    model_info = {
        'uuid': 'temp-rerank-uuid',
        'name': 'TempRerank',
        'provider': {
            'uuid': 'temp-provider-uuid',
            'name': 'Temp Provider',
            'requester': 'fake-requester',
            'base_url': 'https://temp.example.com',
            'api_keys': [],
        },
        'extra_args': {},
    }

    runtime_model = await model_mgr.init_temporary_runtime_rerank_model(
        TEST_EXECUTION_CONTEXT,
        model_info,
    )

    assert runtime_model.model_entity.uuid == 'temp-rerank-uuid'
    assert runtime_model.model_entity.name == 'TempRerank'


# ============================================================================
# Provider Reload Tests
# ============================================================================


@pytest.mark.asyncio
async def test_model_manager_reload_provider(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.reload_provider reloads provider and updates model refs."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            # For initial load - return all providers
            rows = [_make_row_mock(p) for p in fake_persistence_data['providers']]
            return _make_mock_result(rows)
        elif 'llm_models' in query_str:
            rows = [_make_row_mock(m) for m in fake_persistence_data['llm_models']]
            return _make_mock_result(rows)
        elif 'embedding_models' in query_str:
            rows = [_make_row_mock(m) for m in fake_persistence_data['embedding_models']]
            return _make_mock_result(rows)
        elif 'rerank_models' in query_str:
            rows = [_make_row_mock(m) for m in fake_persistence_data['rerank_models']]
            return _make_mock_result(rows)
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    original_provider = await model_mgr.get_provider_by_uuid(
        TEST_EXECUTION_CONTEXT,
        fake_persistence_data['provider_uuid'],
    )
    original_base_url = original_provider.provider_entity.base_url

    # Setup for reload - return updated provider
    async def reload_execute(query):
        updated_provider = persistence_model.ModelProvider(
            workspace_uuid=TEST_WORKSPACE_UUID,
            uuid=fake_persistence_data['provider_uuid'],
            name='Updated Provider',
            requester='fake-requester',
            base_url='https://updated.example.com',
            api_keys=['updated-key'],
        )
        return _make_mock_result([_make_row_mock(updated_provider)], first_item=_make_row_mock(updated_provider))

    model_mgr.ap.persistence_mgr.execute_async = reload_execute

    await model_mgr.reload_provider(TEST_EXECUTION_CONTEXT, fake_persistence_data['provider_uuid'])

    updated_provider = await model_mgr.get_provider_by_uuid(
        TEST_EXECUTION_CONTEXT,
        fake_persistence_data['provider_uuid'],
    )
    assert updated_provider.provider_entity.base_url == 'https://updated.example.com'
    assert updated_provider.provider_entity.base_url != original_base_url


@pytest.mark.asyncio
async def test_model_manager_reload_provider_not_found(fake_requester_registry):
    """Test ModelManager.reload_provider raises ProviderNotFoundError."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    async def fake_execute(query):
        return _make_mock_result([], first_item=None)

    model_mgr.ap.persistence_mgr.execute_async = fake_execute

    with pytest.raises(provider_errors.ProviderNotFoundError) as exc_info:
        await model_mgr.reload_provider(TEST_EXECUTION_CONTEXT, 'unknown-provider-uuid')

    assert exc_info.value.provider_name == 'unknown-provider-uuid'


# ============================================================================
# Model Load with Provider Tests
# ============================================================================


@pytest.mark.asyncio
async def test_model_manager_load_llm_model_with_provider(
    fake_requester_registry, fake_persistence_data, runtime_provider
):
    """Test ModelManager.load_llm_model_with_provider creates RuntimeLLMModel."""
    model_mgr = fake_requester_registry

    model_entity = fake_persistence_data['llm_models'][0]

    runtime_model = await model_mgr.load_llm_model_with_provider(
        TEST_EXECUTION_CONTEXT,
        model_entity,
        runtime_provider,
    )

    assert runtime_model.model_entity.uuid == model_entity.uuid
    assert runtime_model.provider is runtime_provider


@pytest.mark.asyncio
async def test_model_manager_load_llm_model_with_provider_from_row(
    fake_requester_registry, fake_persistence_data, runtime_provider
):
    """Test ModelManager.load_llm_model_with_provider handles Row objects."""
    model_mgr = fake_requester_registry

    model_entity = fake_persistence_data['llm_models'][0]
    row_mock = _make_row_mock(model_entity)

    runtime_model = await model_mgr.load_llm_model_with_provider(
        TEST_EXECUTION_CONTEXT,
        row_mock,
        runtime_provider,
    )

    assert runtime_model.model_entity.uuid == model_entity.uuid


@pytest.mark.asyncio
async def test_model_manager_load_embedding_model_with_provider(
    fake_requester_registry, fake_persistence_data, runtime_provider
):
    """Test ModelManager.load_embedding_model_with_provider creates RuntimeEmbeddingModel."""
    model_mgr = fake_requester_registry

    model_entity = fake_persistence_data['embedding_models'][0]

    runtime_model = await model_mgr.load_embedding_model_with_provider(
        TEST_EXECUTION_CONTEXT,
        model_entity,
        runtime_provider,
    )

    assert runtime_model.model_entity.uuid == model_entity.uuid
    assert runtime_model.provider is runtime_provider


@pytest.mark.asyncio
async def test_model_manager_load_rerank_model_with_provider(fake_requester_registry, fake_persistence_data):
    """Test ModelManager.load_rerank_model_with_provider creates RuntimeRerankModel."""
    model_mgr = fake_requester_registry
    await model_mgr.initialize()

    provider_entity = fake_persistence_data['providers'][1]
    token_mgr = token.TokenManager(name=provider_entity.uuid, tokens=provider_entity.api_keys or [])
    requester_inst = model_mgr.requester_dict['another-fake-requester'](
        ap=model_mgr.ap, config={'base_url': provider_entity.base_url}
    )
    await requester_inst.initialize()
    provider = requester.RuntimeProvider(
        execution_context=TEST_EXECUTION_CONTEXT,
        provider_entity=provider_entity,
        token_mgr=token_mgr,
        requester=requester_inst,
    )

    model_entity = fake_persistence_data['rerank_models'][0]

    runtime_model = await model_mgr.load_rerank_model_with_provider(
        TEST_EXECUTION_CONTEXT,
        model_entity,
        provider,
    )

    assert runtime_model.model_entity.uuid == model_entity.uuid
    assert runtime_model.provider is provider


# ============================================================================
# Missing Provider Warning Tests
# ============================================================================


@pytest.mark.asyncio
async def test_model_manager_logs_warning_for_missing_provider(fake_requester_registry):
    """Test ModelManager logs warning when model's provider is missing."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            # Return empty providers
            return _make_mock_result([])
        elif 'llm_models' in query_str:
            # Return model with missing provider
            fake_model = persistence_model.LLMModel(
                workspace_uuid=TEST_WORKSPACE_UUID,
                uuid='model-with-missing-provider',
                name='MissingProviderModel',
                provider_uuid='missing-provider-uuid',
                extra_args={},
            )
            return _make_mock_result([_make_row_mock(fake_model)])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    # Should have logged warning and skipped the model
    assert len(model_mgr.llm_model_dict) == 0
    model_mgr.ap.logger.warning.assert_called()


@pytest.mark.asyncio
async def test_model_manager_handles_requester_not_found_gracefully(fake_requester_registry):
    """Test ModelManager handles RequesterNotFoundError during provider load."""
    model_mgr = fake_requester_registry

    async def fake_execute(query):
        query_str = str(query)
        if 'model_providers' in query_str:
            # Return provider with unknown requester
            fake_provider = persistence_model.ModelProvider(
                workspace_uuid=TEST_WORKSPACE_UUID,
                uuid='provider-with-unknown-requester',
                name='Unknown Requester Provider',
                requester='unknown-requester-name',
                base_url='https://unknown.com',
                api_keys=[],
            )
            return _make_mock_result([_make_row_mock(fake_provider)])
        elif 'llm_models' in query_str:
            fake_model = persistence_model.LLMModel(
                workspace_uuid=TEST_WORKSPACE_UUID,
                uuid='model-uuid',
                name='Model',
                provider_uuid='provider-with-unknown-requester',
                extra_args={},
            )
            return _make_mock_result([_make_row_mock(fake_model)])
        return _make_mock_result([])

    model_mgr.ap.persistence_mgr.execute_async = fake_execute
    await model_mgr.initialize()

    # Provider should be skipped
    assert len(model_mgr.provider_dict) == 0
    assert len(model_mgr.llm_model_dict) == 0
    model_mgr.ap.logger.warning.assert_called()


# ============================================================================
# Error Classes Tests
# ============================================================================


def test_requester_not_found_error_str():
    """Test RequesterNotFoundError string representation."""
    error = provider_errors.RequesterNotFoundError('test-requester')

    assert str(error) == 'Requester test-requester not found'
    assert error.requester_name == 'test-requester'


@pytest.mark.asyncio
async def test_runtime_cache_isolates_same_resource_uuid_between_workspaces(fake_requester_registry):
    """A UUID collision cannot select another Workspace's runtime object."""

    model_mgr = fake_requester_registry
    await model_mgr.initialize()
    contexts = {
        workspace_uuid: ExecutionContext(
            instance_uuid='test-instance',
            workspace_uuid=workspace_uuid,
            placement_generation=1,
        )
        for workspace_uuid in ('workspace-a', 'workspace-b')
    }

    async def resolve_binding(workspace_uuid, *, expected_generation=None):
        assert expected_generation in (None, 1)
        return WorkspaceExecutionBinding(
            instance_uuid='test-instance',
            workspace_uuid=workspace_uuid,
            placement_generation=1,
            write_fenced=False,
            state='active',
        )

    model_mgr.ap.workspace_service.get_execution_binding = AsyncMock(side_effect=resolve_binding)
    for workspace_uuid, context in contexts.items():
        provider = await model_mgr.load_provider(
            context,
            {
                'uuid': 'shared-provider',
                'name': f'Provider {workspace_uuid}',
                'requester': 'fake-requester',
                'base_url': f'https://{workspace_uuid}.example.com',
                'api_keys': [],
            },
        )
        await model_mgr.cache_provider(context, provider)
        runtime_model = await model_mgr.load_llm_model_with_provider(
            context,
            persistence_model.LLMModel(
                workspace_uuid=workspace_uuid,
                uuid='shared-model',
                name=f'Model {workspace_uuid}',
                provider_uuid='shared-provider',
                extra_args={},
            ),
            provider,
        )
        await model_mgr.cache_llm_model(context, runtime_model)

    workspace_a_model = await model_mgr.get_model_by_uuid(contexts['workspace-a'], 'shared-model')
    workspace_b_model = await model_mgr.get_model_by_uuid(contexts['workspace-b'], 'shared-model')

    assert workspace_a_model.model_entity.name == 'Model workspace-a'
    assert workspace_b_model.model_entity.name == 'Model workspace-b'
    assert workspace_a_model is not workspace_b_model


@pytest.mark.asyncio
async def test_runtime_cache_rejects_stale_placement_generation(fake_requester_registry):
    """A stale generation is fenced before any cached model can be returned."""

    model_mgr = fake_requester_registry
    await model_mgr.initialize()
    stale_context = TEST_EXECUTION_CONTEXT

    async def reject_stale(_workspace_uuid, *, expected_generation=None):
        if expected_generation == stale_context.placement_generation:
            raise WorkspaceGenerationMismatchError('stale generation')
        raise AssertionError('lookup must include the supplied generation')

    model_mgr.ap.workspace_service.get_execution_binding = AsyncMock(side_effect=reject_stale)

    with pytest.raises(WorkspaceGenerationMismatchError, match='stale generation'):
        await model_mgr.get_model_by_uuid(stale_context, 'any-model')


def test_generation_advance_prunes_superseded_model_runtime_objects():
    class NoGlobalIterationDict(dict):
        def __iter__(self):
            raise AssertionError('generation advance scanned every model runtime')

        def items(self):
            raise AssertionError('generation advance scanned every model runtime')

        def keys(self):
            raise AssertionError('generation advance scanned every model runtime')

    model_mgr = ModelManager(Mock())
    old_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    new_context = dataclasses.replace(old_context, placement_generation=2)
    model_mgr._observe_execution_context(old_context)
    for cache in (
        model_mgr.provider_dict,
        model_mgr.llm_model_dict,
        model_mgr.embedding_model_dict,
        model_mgr.rerank_model_dict,
    ):
        model_mgr._cache_set(
            cache,
            ('instance-a', 'workspace-a', 1, 'resource-a'),
            object(),
        )
        model_mgr._cache_set(
            cache,
            ('instance-a', 'workspace-b', 1, 'resource-b'),
            object(),
        )

    model_mgr.provider_dict = NoGlobalIterationDict(model_mgr.provider_dict)
    model_mgr.llm_model_dict = NoGlobalIterationDict(model_mgr.llm_model_dict)
    model_mgr.embedding_model_dict = NoGlobalIterationDict(model_mgr.embedding_model_dict)
    model_mgr.rerank_model_dict = NoGlobalIterationDict(model_mgr.rerank_model_dict)

    model_mgr._observe_execution_context(new_context)

    for cache in (
        model_mgr.provider_dict,
        model_mgr.llm_model_dict,
        model_mgr.embedding_model_dict,
        model_mgr.rerank_model_dict,
    ):
        assert ('instance-a', 'workspace-a', 1, 'resource-a') not in cache
        assert ('instance-a', 'workspace-b', 1, 'resource-b') in cache
    with pytest.raises(WorkspaceInvariantError, match='rolled back'):
        model_mgr._observe_execution_context(old_context)


@pytest.mark.asyncio
async def test_generation_advance_closes_retired_provider_requester(
    fake_requester_registry,
    runtime_provider,
):
    model_mgr = fake_requester_registry
    runtime_provider.requester.aclose = AsyncMock()
    await model_mgr.cache_provider(TEST_EXECUTION_CONTEXT, runtime_provider)

    next_context = dataclasses.replace(
        TEST_EXECUTION_CONTEXT,
        placement_generation=2,
    )
    model_mgr.ap.workspace_service.get_execution_binding = AsyncMock(
        return_value=WorkspaceExecutionBinding(
            instance_uuid=next_context.instance_uuid,
            workspace_uuid=next_context.workspace_uuid,
            placement_generation=next_context.placement_generation,
            write_fenced=False,
            state='active',
        )
    )

    await model_mgr.resolve_execution_context(next_context)

    runtime_provider.requester.aclose.assert_awaited_once_with()
    assert model_mgr.provider_dict == {}
    assert model_mgr._scope_generations == {}


@pytest.mark.asyncio
async def test_model_manager_shutdown_closes_all_requesters_once(
    fake_requester_registry,
    runtime_provider,
):
    model_mgr = fake_requester_registry
    runtime_provider.requester.aclose = AsyncMock()
    await model_mgr.cache_provider(TEST_EXECUTION_CONTEXT, runtime_provider)

    await model_mgr.shutdown()
    await model_mgr.shutdown()

    runtime_provider.requester.aclose.assert_awaited_once_with()
    assert model_mgr.provider_dict == {}
    assert model_mgr.llm_model_dict == {}
    assert model_mgr.embedding_model_dict == {}
    assert model_mgr.rerank_model_dict == {}


def test_provider_not_found_error_str():
    """Test ProviderNotFoundError string representation."""
    error = provider_errors.ProviderNotFoundError('test-provider')

    assert str(error) == 'Provider test-provider not found'
    assert error.provider_name == 'test-provider'


@pytest.mark.parametrize('legacy_first', [True, False])
async def test_space_chat_sync_ignores_legacy_metadata_across_restarts(mock_app_for_modelmgr, legacy_first):
    from langbot.pkg.entity.dto.space_model import SpaceModel

    app = mock_app_for_modelmgr
    provider = SimpleNamespace(uuid='space-provider')
    app.persistence_mgr.execute_async = AsyncMock(return_value=_make_mock_result([provider], first_item=provider))
    app.llm_model_service = AsyncMock()
    service = app.llm_model_service
    app.embedding_models_service.get_embedding_models = AsyncMock(return_value=[])
    app.rerank_models_service = AsyncMock()
    app.rerank_models_service.get_rerank_models.return_value = []
    app.tts_models_service = app.asr_models_service = AsyncMock()
    app.space_service.get_models = AsyncMock()
    service.get_llm_models.return_value = []

    for index, legacy in enumerate((legacy_first, not legacy_first, legacy_first, not legacy_first)):
        entry = dict(
            uuid='model',
            model_id='alias',
            category='chat',
            provider='custom',
            status='active',
            featured_order=10 if index < 2 else 20,
        )
        if legacy:
            entry.update(abilities=['func_call'], llm_abilities=['unknown'])
        model = SpaceModel.model_validate(entry)
        assert not {'abilities', 'llm_abilities'}.intersection(model.model_dump())
        app.space_service.get_models.return_value = [model]
        await ModelManager(app).sync_new_models_from_space(TEST_EXECUTION_CONTEXT)
        if index == 0:
            row = service.create_llm_model.await_args.args[1]
            assert not {'abilities', 'llm_abilities'}.intersection(row)
            service.get_llm_models.return_value = [
                {
                    **row,
                    'reasoning_config': {'level': 'high'},
                    'extra_args': {'temperature': 0.1},
                    'context_length': 32000,
                }
            ]
        if index == 2:
            service.get_llm_models.return_value[0].update(service.update_llm_model.await_args.args[2])
    service.create_llm_model.assert_awaited_once()
    service.update_llm_model.assert_awaited_once_with(
        TEST_EXECUTION_CONTEXT,
        'model',
        {'name': 'alias', 'provider_uuid': 'space-provider', 'prefered_ranking': 20},
        catalog_sync=True,
    )
