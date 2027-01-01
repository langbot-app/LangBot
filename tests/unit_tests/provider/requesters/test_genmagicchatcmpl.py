"""Regression coverage for the GenMagic requester manifest."""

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

MANIFEST_PATH = 'pkg/provider/modelmgr/requesters/genmagicchatcmpl.yaml'
REQUESTER_NAME = 'genmagic-chat-completions'
BASE_URL = 'https://genmagic.co/api/v1'
MODEL_NAME = 'google/gemma-4-31b-it:free'


def test_genmagic_manifest_is_maas_requester():
    component = ComponentDiscoveryEngine(SimpleNamespace()).load_component_manifest(MANIFEST_PATH)

    assert component is not None
    assert component.kind == 'LLMAPIRequester'
    assert component.metadata.name == REQUESTER_NAME
    assert component.metadata.label.en_US == component.metadata.label.zh_Hans == 'GenMagic'
    assert component.metadata.icon == 'genmagic.svg'
    assert component.spec['litellm_provider'] == 'openai'
    assert component.spec['support_type'] == ['llm']
    assert component.spec['provider_category'] == 'maas'
    assert component.execution is None
    assert (Path(__file__).parents[4] / 'src/langbot' / component.icon_rel_path).is_file()

    fields = {field['name']: field for field in component.spec['config']}
    assert fields.keys() == {'base_url', 'timeout'}
    assert fields['base_url']['default'] == BASE_URL
    assert fields['base_url']['type'] == 'string'
    assert fields['timeout']['default'] == 120
    assert fields['timeout']['type'] == 'integer'


@pytest.mark.asyncio
async def test_genmagic_provider_routes_through_litellm(mock_app_for_modelmgr, monkeypatch):
    app = mock_app_for_modelmgr
    app.discover = ComponentDiscoveryEngine(app)
    app.discover.load_component_manifest(MANIFEST_PATH)

    model_mgr = ModelManager(app)
    await model_mgr.initialize()
    assert REQUESTER_NAME not in model_mgr.requester_dict
    assert REQUESTER_NAME in {entry['name'] for entry in model_mgr.get_available_requesters_info('llm')}

    model = await model_mgr.init_temporary_runtime_llm_model(
        TEST_EXECUTION_CONTEXT,
        {
            'name': MODEL_NAME,
            'provider': {
                'name': 'GenMagic',
                'requester': REQUESTER_NAME,
                'base_url': BASE_URL,
                'api_keys': ['gm_test_key'],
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
        assert completion.call_args.kwargs['api_key'] == 'gm_test_key'
    finally:
        await adapter.aclose()
