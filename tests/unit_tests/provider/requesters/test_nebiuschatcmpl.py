"""Exercise the Token Factory preset through discovery and the shared requester."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import litellm
import pytest

from langbot.pkg.discover.engine import ComponentDiscoveryEngine
from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr.requesters import litellmchat
from langbot.pkg.provider.modelmgr.requesters.litellmchat import LiteLLMRequester
from langbot_plugin.api.entities.builtin.provider.message import Message
from tests.unit_tests.provider.conftest import TEST_EXECUTION_CONTEXT

MANIFEST_PATH = 'pkg/provider/modelmgr/requesters/nebiuschatcmpl.yaml'
REQUESTER_NAME = 'nebius-chat-completions'
BASE_URL = 'https://api.tokenfactory.nebius.com/v1'


def test_nebius_is_available_for_chat_and_embeddings():
    app = SimpleNamespace()
    app.discover = ComponentDiscoveryEngine(app)
    component = app.discover.load_component_manifest(MANIFEST_PATH)
    manager = ModelManager(app)
    manager.requester_components = [component]

    for model_type in ('llm', 'text-embedding'):
        assert REQUESTER_NAME in {item['name'] for item in manager.get_available_requesters_info(model_type)}
    assert REQUESTER_NAME not in {item['name'] for item in manager.get_available_requesters_info('rerank')}
    assert component.metadata.label.en_US == 'Nebius Token Factory'
    assert component.spec['litellm_provider'] == 'nebius'
    assert 'nebius' in component.spec['alias'].lower()
    assert 'token factory' in component.spec['alias'].lower()
    assert component.execution is None
    fields = {item['name']: item for item in component.spec['config']}
    assert fields['base_url']['default'] == BASE_URL


@pytest.mark.asyncio
@pytest.mark.parametrize('base_url', [BASE_URL, 'https://dedicated.example.test/v1'])
async def test_nebius_selection_preserves_endpoint_model_and_key(mock_app_for_modelmgr, monkeypatch, base_url):
    app = mock_app_for_modelmgr
    app.discover = ComponentDiscoveryEngine(app)
    app.discover.load_component_manifest(MANIFEST_PATH)
    manager = ModelManager(app)
    await manager.initialize()
    model_id = 'openai/gpt-oss-120b'
    model = await manager.init_temporary_runtime_llm_model(
        TEST_EXECUTION_CONTEXT,
        {
            'name': model_id,
            'provider': {
                'name': 'Nebius Token Factory',
                'requester': REQUESTER_NAME,
                'base_url': base_url,
                'api_keys': ['test-nebius-key'],
            },
        },
    )
    adapter = model.provider.requester
    try:
        assert isinstance(adapter, LiteLLMRequester)
        completion = AsyncMock(
            return_value=litellm.ModelResponse(
                model=model_id,
                choices=[{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
            )
        )
        monkeypatch.setattr(litellmchat, 'acompletion', completion)
        result, _ = await adapter.invoke_llm(None, model, [Message(role='user', content='hello')])
        assert result.content == 'ok'
        kwargs = completion.call_args.kwargs
        assert litellm.get_llm_provider(model=kwargs['model'])[:2] == (model_id, 'nebius')
        assert kwargs['api_base'] == base_url
        assert kwargs['api_key'] == 'test-nebius-key'
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_nebius_embedding_selection_uses_native_route(mock_app_for_modelmgr, monkeypatch):
    app = mock_app_for_modelmgr
    app.discover = ComponentDiscoveryEngine(app)
    app.discover.load_component_manifest(MANIFEST_PATH)
    manager = ModelManager(app)
    await manager.initialize()
    model_id = 'BAAI/bge-m3'
    model = await manager.init_temporary_runtime_embedding_model(
        TEST_EXECUTION_CONTEXT,
        {
            'name': model_id,
            'provider': {
                'name': 'Nebius Token Factory',
                'requester': REQUESTER_NAME,
                'base_url': BASE_URL,
                'api_keys': ['test-nebius-key'],
            },
        },
    )
    adapter = model.provider.requester
    try:
        embedding = AsyncMock(
            return_value=litellm.EmbeddingResponse(
                model=model_id,
                data=[{'object': 'embedding', 'index': 0, 'embedding': [0.1, 0.2]}],
                usage={'prompt_tokens': 1, 'total_tokens': 1},
            )
        )
        monkeypatch.setattr(litellmchat, 'aembedding', embedding)
        vectors, _ = await adapter.invoke_embedding(model=model, input_text=['hello'])
        assert vectors == [[0.1, 0.2]]
        kwargs = embedding.call_args.kwargs
        assert litellm.get_llm_provider(model=kwargs['model'])[:2] == (model_id, 'nebius')
        assert kwargs['api_base'] == BASE_URL
        assert kwargs['api_key'] == 'test-nebius-key'
    finally:
        await adapter.aclose()
