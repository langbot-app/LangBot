"""Regression coverage for the Rapid-MLX requester manifest."""

from pathlib import Path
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

MANIFEST_PATH = 'pkg/provider/modelmgr/requesters/rapidmlxchatcmpl.yaml'
REQUESTER_NAME = 'rapid-mlx-chat-completions'
BASE_URL = 'http://127.0.0.1:8000/v1'
MODEL_NAME = 'mlx-community/Qwen3.5-4B-MLX-4bit'


def test_rapidmlx_manifest_is_self_hosted_requester():
    component = ComponentDiscoveryEngine(SimpleNamespace()).load_component_manifest(MANIFEST_PATH)

    assert component is not None
    assert component.kind == 'LLMAPIRequester'
    assert component.metadata.name == REQUESTER_NAME
    assert component.metadata.label.en_US == component.metadata.label.zh_Hans == 'Rapid-MLX'
    assert component.metadata.icon == 'rapidmlx.png'
    assert component.spec['litellm_provider'] == 'openai'
    assert component.spec['support_type'] == ['llm', 'text-embedding']
    assert component.spec['provider_category'] == 'self-hosted'
    assert component.execution is None
    assert (Path(__file__).parents[4] / 'src/langbot' / component.icon_rel_path).is_file()

    fields = {field['name']: field for field in component.spec['config']}
    assert fields.keys() == {'base_url', 'timeout'}
    assert fields['base_url']['default'] == BASE_URL
    assert fields['base_url']['type'] == 'string'
    assert fields['timeout']['default'] == 120
    assert fields['timeout']['type'] == 'integer'


@pytest.mark.asyncio
async def test_rapidmlx_provider_routes_through_litellm(mock_app_for_modelmgr, monkeypatch):
    app = mock_app_for_modelmgr
    app.discover = ComponentDiscoveryEngine(app)
    app.discover.load_component_manifest(MANIFEST_PATH)

    model_mgr = ModelManager(app)
    await model_mgr.initialize()
    assert REQUESTER_NAME not in model_mgr.requester_dict
    for model_type in ('llm', 'text-embedding'):
        assert REQUESTER_NAME in {entry['name'] for entry in model_mgr.get_available_requesters_info(model_type)}

    model = await model_mgr.init_temporary_runtime_llm_model(
        TEST_EXECUTION_CONTEXT,
        {
            'name': MODEL_NAME,
            'provider': {
                'name': 'Rapid-MLX',
                'requester': REQUESTER_NAME,
                'base_url': BASE_URL,
                'api_keys': ['test'],
            },
        },
    )
    adapter = model.provider.requester
    try:
        assert isinstance(adapter, LiteLLMRequester)
        assert adapter.requester_cfg['custom_llm_provider'] == 'openai'
        completion = AsyncMock(
            return_value=litellm.ModelResponse(
                model=MODEL_NAME,
                choices=[{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
            )
        )
        monkeypatch.setattr(litellmchat, 'acompletion', completion)
        result, _ = await adapter.invoke_llm(None, model, [Message(role='user', content='hello')])

        assert result.content == 'ok'
        completion.assert_awaited_once()
        assert completion.call_args.kwargs['model'] == f'openai/{MODEL_NAME}'
        assert completion.call_args.kwargs['api_base'] == BASE_URL
        assert completion.call_args.kwargs['api_key'] == 'test'
    finally:
        await adapter.aclose()
