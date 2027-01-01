"""Exercise the shipped requester manifests through ModelManager and the LiteLLM SDK."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.discover.engine import Component
from langbot.pkg.entity.persistence import model as persistence_model
from langbot.pkg.provider.modelmgr.errors import RequesterError
from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr.request_budget import MARKER
from langbot.pkg.provider.modelmgr.requesters import litellmchat
from tests.unit_tests.provider.conftest import TEST_EXECUTION_CONTEXT, TEST_WORKSPACE_UUID


@asynccontextmanager
async def preset(app, file, name, *, base_url=None, level='provider_default'):
    path = Path(litellmchat.__file__).with_name(file + 'chatcmpl.yaml')
    component = Component(owner='core', manifest=yaml.safe_load(path.read_text()), rel_path=str(path))
    manager = ModelManager(app)
    manager.requester_components = [component]
    endpoint = next(field['default'] for field in component.spec['config'] if field['name'] == 'base_url')
    provider = await manager._build_provider(
        TEST_EXECUTION_CONTEXT,
        dict(
            uuid='provider',
            workspace_uuid=TEST_WORKSPACE_UUID,
            requester=component.metadata.name,
            base_url=base_url or endpoint,
            api_keys=['test'],
        ),
    )
    model = manager._build_llm_model(
        TEST_EXECUTION_CONTEXT,
        persistence_model.LLMModel(
            uuid='route-model',
            workspace_uuid=TEST_WORKSPACE_UUID,
            provider_uuid=provider.provider_entity.uuid,
            name=name,
            abilities=['reasoning'],
            reasoning_config={'level': level},
            extra_args={},
            context_length=8192,
        ),
        provider,
    )
    try:
        yield provider.requester, model
    finally:
        await provider.requester.aclose()


def capture_chat(monkeypatch, name, stream):
    requests = []

    async def send(client, request, **kwargs):
        requests.append((client, request))
        choice = {
            'index': 0,
            'finish_reason': 'stop',
            'delta' if stream else 'message': {'role': 'assistant', 'content': 'ok'},
        }
        response = {
            'id': 'test',
            'model': name,
            'object': 'chat.completion.chunk' if stream else 'chat.completion',
            'created': 1,
            'choices': [choice],
        }
        if stream:
            return httpx.Response(
                200,
                request=request,
                headers={'content-type': 'text/event-stream'},
                content=f'data: {json.dumps(response)}\n\ndata: [DONE]\n\n',
            )
        return httpx.Response(200, request=request, json=response)

    monkeypatch.setattr(httpx.AsyncClient, 'send', send)
    return requests


async def invoke_chat(model, messages, extra, stream):
    kwargs = dict(
        query=None, model=model, messages=messages, extra_args=extra, execution_context=TEST_EXECUTION_CONTEXT
    )
    if stream:
        return ''.join([c.content or '' async for c in model.provider.invoke_llm_stream(**kwargs)])
    return (await model.provider.invoke_llm(**kwargs)).content


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize(
    'file,name,provider,level,expected',
    [
        ('moonshot', 'kimi-k3', 'moonshot', 'high', {'reasoning_effort': 'high'}),
        ('moonshotcn', 'kimi-k2.5', 'moonshot', 'disabled', {'thinking': {'type': 'disabled'}}),
        ('bailian', 'qwen3-32b', 'dashscope', 'low', {'enable_thinking': True, 'thinking_budget': 1024}),
        ('bailian', 'kimi-k2.6', 'dashscope', 'disabled', {'thinking': {'type': 'disabled'}}),
        ('minimax', 'MiniMax-M3.1-Flash', 'minimax', 'high', {'reasoning_effort': 'high'}),
        ('xai', 'grok-4', 'xai', 'provider_default', {}),
        ('doubao', 'doubao-seed-1-6', 'openai', 'high', {'reasoning_effort': 'high'}),
        ('volcark', 'doubao-seed-1-6', 'openai', 'high', {'reasoning_effort': 'high'}),
        ('openrouter', 'openai/gpt-4o', 'openrouter', 'provider_default', {}),
    ],
)
async def test_chat_and_token_count_share_route(
    mock_app_for_modelmgr, monkeypatch, stream, file, name, provider, level, expected
):
    requests = capture_chat(monkeypatch, name, stream)
    tool = {'type': 'function', 'function': {'name': 'lookup', 'parameters': {'type': 'object'}}}
    mock_app_for_modelmgr.tool_mgr = SimpleNamespace(generate_tools_for_openai=AsyncMock(return_value=[tool]))
    counter = Mock(return_value=42)
    monkeypatch.setattr(litellmchat.litellm, 'token_counter', counter)
    async with preset(mock_app_for_modelmgr, file, name, level=level) as (adapter, model):
        messages = [Message(role='user', content='hello')]
        funcs = [object()]
        args = await adapter._build_completion_args(model, messages, funcs=funcs, stream=stream)
        assert args['model'] == f'{provider}/{name}'
        assert await adapter.count_tokens(model, messages, funcs=funcs) == 42
        assert counter.call_args.kwargs['model'] == args['model']
        assert counter.call_args.kwargs['tools'] == [tool]
        async with adapter._http_pool.lease() as leased:
            if stream:
                chunks = [chunk async for chunk in adapter.invoke_llm_stream(None, model, messages, funcs=funcs)]
                assert ''.join(chunk.content or '' for chunk in chunks) == 'ok'
            else:
                reply, _ = await adapter.invoke_llm(None, model, messages, funcs=funcs)
                assert reply.content == 'ok'
            assert len(requests) == 1
            client, request = requests[0]
            assert client is leased
            assert str(request.url) == model.provider.provider_entity.base_url + '/chat/completions'
            assert request.headers['Authorization'] == 'Bearer test'
            body = json.loads(request.content)
            assert body['model'] == name
            assert body['tools'][0]['function']['name'] == 'lookup'
            assert body['tool_choice'] == 'auto'
            assert {
                key: body[key]
                for key in ('thinking', 'enable_thinking', 'thinking_budget', 'reasoning_effort')
                if key in body
            } == expected


@pytest.mark.parametrize('file', ['moonshot', 'moonshotcn', 'bailian', 'minimax', 'xai'])
async def test_custom_routes_keep_their_openai_contract(mock_app_for_modelmgr, file):
    endpoint = 'https://gateway.test/tenant/custom'
    async with preset(mock_app_for_modelmgr, file, 'private', base_url=endpoint) as (adapter, model):
        args = await adapter._build_completion_args(model, [])
        assert args['model'] == 'openai/private'
        assert args['api_base'] == endpoint

    async with preset(mock_app_for_modelmgr, file, 'private') as (adapter, model):
        assert adapter._build_litellm_model_name('embed') == 'openai/embed'
        for override in (
            {'api_base': endpoint},
            {'client': object()},
            {'custom_llm_provider': 'other'},
            {'web_search_options': {}},
        ):
            args = await adapter._build_completion_args(model, [], extra_args=override)
            assert args['model'] == 'openai/private'
        model.model_entity.extra_args = {'base_url': endpoint}
        assert (await adapter._build_completion_args(model, []))['model'] == 'openai/private'
        model.model_entity.extra_args = {}
        model.model_entity.name = 'tenant/custom'
        assert (await adapter._build_completion_args(model, []))['model'] == 'openai/tenant/custom'


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('negotiate', [False, True])
@pytest.mark.parametrize(
    'file,name,provider',
    [
        ('bailian', 'qwen3-32b', 'dashscope'),
        ('moonshot', 'kimi-k3', 'moonshot'),
        ('moonshotcn', 'kimi-k2.5', 'moonshot'),
        ('minimax', 'MiniMax-M3.1-Flash', 'minimax'),
        ('xai', 'grok-4', 'xai'),
        ('doubao', 'doubao-seed-1-6', 'openai'),
    ],
)
async def test_manifest_budget_negotiation_dispatches_once(
    mock_app_for_modelmgr, monkeypatch, file, name, provider, negotiate, stream
):
    requests = capture_chat(monkeypatch, name, stream)
    counter = Mock(return_value=42)
    monkeypatch.setattr(litellmchat.litellm, 'token_counter', counter)
    async with preset(mock_app_for_modelmgr, file, name) as (adapter, model):
        model.provider._record_call = AsyncMock()
        hints = adapter.request_budget_hints(model)
        messages = [Message(role='user', content='hello')]
        assert await adapter.count_tokens(model, messages) == 42
        assert counter.call_args.kwargs['model'] == f'{provider}/{name}'
        supported = hints.get('request_budget_supported') is True
        extra = (
            {MARKER: {'window_tokens': 8192, 'max_output_tokens': 1024, 'max_injection_tokens': 0}}
            if supported and negotiate
            else {}
        )
        assert await invoke_chat(model, messages, extra, stream) == 'ok'
        assert len(requests) == 1
        request = requests[0][1]
        body = json.loads(request.content)
        assert str(request.url) == model.provider.provider_entity.base_url + '/chat/completions'
        assert body['model'] == name and MARKER not in body
        if negotiate:
            assert supported == (provider == 'openai')  # Only a proven output contract negotiates.
        if negotiate and supported:
            assert body['max_tokens'] == 1024
            assert all(c.kwargs['model'] == f'{provider}/{name}' for c in counter.call_args_list)


@pytest.mark.parametrize('stream', [False, True])
async def test_budget_on_redirected_preset_keeps_openai_contract_and_rejects_substitution(
    mock_app_for_modelmgr, monkeypatch, stream
):
    name = 'qwen3-32b'
    requests = capture_chat(monkeypatch, name, stream)
    monkeypatch.setattr(litellmchat.litellm, 'token_counter', Mock(return_value=42))
    async with preset(mock_app_for_modelmgr, 'bailian', name, base_url='https://gateway.test/v1') as (adapter, model):
        model.provider._record_call = AsyncMock()
        assert adapter.request_budget_hints(model)['request_budget_supported'] is True
        extra = {MARKER: {'window_tokens': 8192, 'max_output_tokens': 1024, 'max_injection_tokens': 0}}

        messages = [Message(role='user', content='hello')]
        for override in (
            {'model': 'openai/other'},
            {'custom_llm_provider': 'moonshot'},
            {'extra_body': {'messages': []}},
        ):
            with pytest.raises(RequesterError, match='overridden request shape'):
                await invoke_chat(model, messages, {**extra, **override}, stream)
        assert not requests
        assert await invoke_chat(model, messages, extra, stream) == 'ok'
        assert len(requests) == 1
        request = requests[0][1]
        assert str(request.url) == 'https://gateway.test/v1/chat/completions'
        assert json.loads(request.content)['max_tokens'] == 1024


@pytest.mark.parametrize('stream', [False, True])
async def test_per_call_redirect_cannot_promote_input_only_manifest(mock_app_for_modelmgr, monkeypatch, stream):
    name = 'qwen3-32b'
    requests = capture_chat(monkeypatch, name, stream)
    counter = Mock(return_value=42)
    monkeypatch.setattr(litellmchat.litellm, 'token_counter', counter)
    async with preset(mock_app_for_modelmgr, 'bailian', name) as (adapter, model):
        model.provider._record_call = AsyncMock()
        assert not adapter.request_budget_hints(model)
        messages = [Message(role='user', content='hello')]
        redirect = {'api_base': 'https://gateway.test/v1'}
        assert await adapter.count_tokens(model, messages, extra_args=redirect) == 42
        assert counter.call_args.kwargs['model'] == f'openai/{name}'
        budget = {MARKER: {'window_tokens': 8192, 'max_output_tokens': 1024}}
        with pytest.raises(RequesterError, match='does not support request budgets'):
            await invoke_chat(model, messages, {**redirect, **budget}, stream)
        assert not requests
        assert await invoke_chat(model, messages, redirect, stream) == 'ok'
        assert len(requests) == 1
        request = requests[0][1]
        assert str(request.url) == redirect['api_base'] + '/chat/completions'
        body = json.loads(request.content)
        assert body['model'] == name and MARKER not in body
