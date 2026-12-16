"""Regression coverage for the OpenCode Go requester manifest and transport rules."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import langbot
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

MANIFEST_PATH = 'pkg/provider/modelmgr/requesters/opencodegochatcmpl.yaml'
REQUESTER_NAME = 'opencode-go-chat-completions'
BASE_URL = 'https://opencode.ai/inference/go/openai/v1'


def test_opencode_go_manifest():
    component = ComponentDiscoveryEngine(SimpleNamespace()).load_component_manifest(MANIFEST_PATH)

    assert component is not None
    assert component.kind == 'LLMAPIRequester'
    assert component.metadata.name == REQUESTER_NAME
    assert component.metadata.label.en_US == 'OpenCode Go'
    assert component.spec['litellm_provider'] == 'openai'
    assert component.spec['support_type'] == ['llm', 'text-embedding']
    assert component.spec['provider_category'] == 'maas'
    assert component.execution is None
    assert (Path(__file__).parents[4] / 'src/langbot' / component.icon_rel_path).is_file()

    fields = {field['name']: field for field in component.spec['config']}
    assert fields.keys() == {'base_url', 'timeout'}
    assert fields['base_url']['default'] == BASE_URL


@pytest.mark.asyncio
async def test_opencode_go_routes_through_litellm_with_session(mock_app_for_modelmgr, monkeypatch):
    app = mock_app_for_modelmgr
    app.discover = ComponentDiscoveryEngine(app)
    app.discover.load_component_manifest(MANIFEST_PATH)

    model_mgr = ModelManager(app)
    await model_mgr.initialize()
    for model_type in ('llm', 'text-embedding'):
        assert REQUESTER_NAME in {entry['name'] for entry in model_mgr.get_available_requesters_info(model_type)}

    model = await model_mgr.init_temporary_runtime_llm_model(
        TEST_EXECUTION_CONTEXT,
        {
            'name': 'kimi-k3',
            'provider': {
                'name': 'OpenCode Go',
                'requester': REQUESTER_NAME,
                'base_url': BASE_URL,
                'api_keys': ['oc_sk_test'],
            },
        },
    )
    adapter = model.provider.requester
    try:
        completion = AsyncMock(
            return_value=litellm.ModelResponse(
                model='kimi-k3',
                choices=[{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
            )
        )
        monkeypatch.setattr(litellmchat, 'acompletion', completion)
        result, _ = await adapter.invoke_llm(None, model, [Message(role='user', content='hello')])

        assert result.content == 'ok'
        kwargs = completion.call_args.kwargs
        assert kwargs['model'] == 'openai/kimi-k3'
        assert kwargs['api_base'] == BASE_URL
        assert kwargs['api_key'] == 'oc_sk_test'
        headers = kwargs['extra_headers']
        assert headers['User-Agent'] == 'LangBot/' + langbot.__version__
        assert headers['x-opencode-session'].startswith('lb-')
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
async def test_conversation_id_is_the_opencode_session():
    headers = await _headers(BASE_URL, CallState(RequestPolicy(), 'lb-conversation'))
    assert headers['x-opencode-session'] == 'lb-conversation'


@pytest.mark.asyncio
async def test_session_without_conversation_is_stable_across_retries():
    state = CallState(RequestPolicy(retries=1))
    first = await _headers(BASE_URL, state)
    second = await _headers(BASE_URL, state)
    assert first['x-opencode-session'] == second['x-opencode-session']
    other = await _headers(BASE_URL, CallState(RequestPolicy()))
    assert other['x-opencode-session'] != first['x-opencode-session']


@pytest.mark.asyncio
async def test_caller_headers_win():
    headers = await _headers(
        BASE_URL,
        CallState(RequestPolicy(), 'lb-conversation'),
        {'X-OpenCode-Session': 'ses_custom', 'user-agent': 'my-agent/1.0'},
    )
    assert headers == {'X-OpenCode-Session': 'ses_custom', 'user-agent': 'my-agent/1.0'}


@pytest.mark.asyncio
@pytest.mark.parametrize('url', ['https://api.openai.com/v1', 'https://opencode.ai.evil.example/v1'])
async def test_no_opencode_headers_elsewhere(url):
    headers = await _headers(url, CallState(RequestPolicy(), 'lb-conversation'))
    assert 'x-opencode-session' not in headers
    assert 'User-Agent' not in headers


@pytest.mark.asyncio
async def test_scan_uses_opencode_metadata():
    # Trimmed from the live https://opencode.ai/inference/go/v1/models payload (2026-12-16).
    payload = {
        'data': [
            {
                'id': 'kimi-k3',
                'type': 'chat',
                'modalities': {'input': ['text', 'image/jpeg'], 'output': ['text']},
                'capabilities': {'tools': {'supported': True}, 'reasoning': {'supported': True}},
                'limit': {'context': 262144, 'output': 65536},
            },
            {
                'id': 'glm-5.3',
                'type': 'chat',
                'modalities': {'input': ['text'], 'output': ['text']},
                'capabilities': {'tools': {'supported': True}, 'reasoning': {'supported': False}},
                'limit': {'context': 200000},
            },
            {'id': 'jev-1.14', 'type': 'decision', 'capabilities': {'tools': {'supported': False}}},
            {'id': 'qwen3-embedding-8b', 'type': 'embedding'},
        ]
    }
    requester = LiteLLMRequester(ap=Mock(), config={'base_url': BASE_URL, 'requester_name': REQUESTER_NAME})
    response = Mock()
    response.json.return_value = payload
    client = Mock()
    client.get = AsyncMock(return_value=response)
    with patch('httpx.AsyncClient') as factory:
        factory.return_value.__aenter__ = AsyncMock(return_value=client)
        result = await requester.scan_models(api_key='oc_sk_test')

    client.get.assert_awaited_once_with(BASE_URL + '/models', headers={'Authorization': 'Bearer oc_sk_test'})
    models = {model['id']: model for model in result['models']}
    assert set(models) == {'kimi-k3', 'glm-5.3', 'qwen3-embedding-8b'}
    assert set(models['kimi-k3']['abilities']) == {'func_call', 'vision', 'reasoning'}
    assert models['kimi-k3']['context_length'] == 262144
    assert 'func_call' in models['glm-5.3']['abilities']
    assert 'vision' not in models['glm-5.3']['abilities']
    assert models['qwen3-embedding-8b']['type'] == 'embedding'
