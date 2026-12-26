"""Regression coverage for the Ainestra Cloud requester manifest and transport rules."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import litellm
import pytest

from langbot.pkg.discover.engine import ComponentDiscoveryEngine
from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr.request_policy import CallState, RequestPolicy, current_call
from langbot.pkg.provider.modelmgr.requesters import litellmchat
from langbot.pkg.provider.modelmgr.requesters.litellmchat import LiteLLMRequester
from langbot_plugin.api.entities.builtin.provider.message import Message
from tests.unit_tests.provider.conftest import TEST_EXECUTION_CONTEXT
from tests.unit_tests.provider.test_litellmchat import MockRuntimeModel

MANIFEST_PATH = 'pkg/provider/modelmgr/requesters/ainestrachatcmpl.yaml'
REQUESTER_NAME = 'ainestra-chat-completions'
BASE_URL = 'https://api.ainestracloud.com/v1'


def test_ainestra_manifest():
    component = ComponentDiscoveryEngine(SimpleNamespace()).load_component_manifest(MANIFEST_PATH)

    assert component is not None
    assert component.kind == 'LLMAPIRequester'
    assert component.metadata.name == REQUESTER_NAME
    assert component.metadata.label.en_US == 'Ainestra Cloud'
    assert component.metadata.label.zh_Hans == 'Ainestra Cloud'
    assert component.metadata.label.ja_JP == 'Ainestra Cloud'
    assert component.spec['litellm_provider'] == 'openai'
    assert component.spec['support_type'] == ['llm']
    assert component.spec['provider_category'] == 'maas'
    assert component.execution is None
    assert (Path(__file__).parents[4] / 'src/langbot' / component.icon_rel_path).is_file()

    fields = {field['name']: field for field in component.spec['config']}
    assert fields.keys() == {'base_url', 'timeout'}
    assert fields['base_url']['default'] == BASE_URL
    assert fields['timeout']['default'] == 120


@pytest.mark.asyncio
async def test_ainestra_routes_through_litellm_with_attribution(mock_app_for_modelmgr, monkeypatch):
    app = mock_app_for_modelmgr
    app.discover = ComponentDiscoveryEngine(app)
    app.discover.load_component_manifest(MANIFEST_PATH)

    model_mgr = ModelManager(app)
    await model_mgr.initialize()
    assert REQUESTER_NAME in {entry['name'] for entry in model_mgr.get_available_requesters_info('llm')}

    model = await model_mgr.init_temporary_runtime_llm_model(
        TEST_EXECUTION_CONTEXT,
        {
            'name': 'claude-sonnet-5-6',
            'provider': {
                'name': 'Ainestra Cloud',
                'requester': REQUESTER_NAME,
                'base_url': BASE_URL,
                'api_keys': ['sk-ainestra-test'],
            },
        },
    )
    adapter = model.provider.requester
    try:
        completion = AsyncMock(
            return_value=litellm.ModelResponse(
                model='claude-sonnet-5-6',
                choices=[{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
            )
        )
        monkeypatch.setattr(litellmchat, 'acompletion', completion)
        result, _ = await adapter.invoke_llm(None, model, [Message(role='user', content='hello')])

        assert result.content == 'ok'
        kwargs = completion.call_args.kwargs
        assert kwargs['model'] == 'openai/claude-sonnet-5-6'
        assert kwargs['api_base'] == BASE_URL
        assert kwargs['api_key'] == 'sk-ainestra-test'
        headers = kwargs['extra_headers']
        assert headers['X-Title'] == 'LangBot'
        assert headers['HTTP-Referer'] == 'https://langbot.app'
    finally:
        await adapter.aclose()


async def _headers(base_url, state=None, extra_headers=None):
    adapter = LiteLLMRequester(Mock(), {'base_url': base_url})
    token = current_call.set(state) if state else None
    try:
        args = await adapter._build_completion_args(
            MockRuntimeModel(), [], extra_args={'extra_headers': extra_headers} if extra_headers else {}
        )
    finally:
        if token:
            current_call.reset(token)
    return args.get('extra_headers') or {}


@pytest.mark.asyncio
async def test_ainestra_caller_headers_win_case_insensitively():
    headers = await _headers(
        BASE_URL,
        CallState(RequestPolicy(), 'lb-conversation'),
        {'x-title': 'Custom Bot', 'http-referer': 'https://example.org'},
    )
    assert headers == {'x-title': 'Custom Bot', 'http-referer': 'https://example.org'}


@pytest.mark.asyncio
async def test_ainestra_custom_route_slug_preserves_attribution():
    headers = await _headers('https://api.ainestracloud.com/claude/v1', CallState(RequestPolicy(), 'lb-conversation'))
    assert headers['X-Title'] == 'LangBot'
    assert headers['HTTP-Referer'] == 'https://langbot.app'


@pytest.mark.asyncio
@pytest.mark.parametrize('url', ['https://api.openai.com/v1', 'https://api.ainestracloud.com.evil.example/v1'])
async def test_no_ainestra_headers_elsewhere(url):
    headers = await _headers(url, CallState(RequestPolicy(), 'lb-conversation'))
    assert 'X-Title' not in headers
    assert 'HTTP-Referer' not in headers


@pytest.mark.asyncio
async def test_ainestra_scan_filters_non_chat_multimodal_models():
    payload = {
        'data': [
            {
                'id': 'claude-opus-5-6',
                'type': 'chat',
                'support_apis': ['/v1/chat/completions', '/v1/messages'],
                'supports_function_calling': True,
                'supports_vision': True,
            },
            {'id': 'gpt-6.3-astra', 'type': 'llm'},
            {'id': 'deepseek-v4.1-flash'},
            {'id': 'responses-only-model', 'support_apis': ['/v1/responses']},
            {'id': 'kling-v3-pro', 'type': 'video_generation'},
            {'id': 'gpt-image-2.6-sunburst', 'type': 'image_generation'},
            {'id': 'suno-v6', 'type': 'music'},
            {'id': 'tripo-h-v3.1', 'type': '3d'},
        ]
    }
    requester = LiteLLMRequester(ap=Mock(), config={'base_url': BASE_URL, 'requester_name': REQUESTER_NAME})
    response = Mock()
    response.json.return_value = payload
    client = Mock()
    client.get = AsyncMock(return_value=response)
    with patch('httpx.AsyncClient') as factory:
        factory.return_value.__aenter__ = AsyncMock(return_value=client)
        result = await requester.scan_models(api_key='sk-ainestra-test')

    client.get.assert_awaited_once_with(BASE_URL + '/models', headers={'Authorization': 'Bearer sk-ainestra-test'})
    models = {model['id']: model for model in result['models']}
    assert set(models) == {'claude-opus-5-6', 'gpt-6.3-astra', 'deepseek-v4.1-flash'}
    assert 'func_call' in models['claude-opus-5-6']['abilities']
    assert 'vision' in models['claude-opus-5-6']['abilities']
