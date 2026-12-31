"""Unit tests for LiteLLMRequester message/tool conversion.

This includes provider_specific_fields round-trip coverage for GitHub issue
#1899 and token counting preflight behavior for Runner context budgeting.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
import langbot_plugin.api.entities.builtin.provider.message as provider_message
import langbot_plugin.api.entities.builtin.resource.tool as resource_tool

from langbot.pkg.provider.modelmgr import errors, requester as model_requester
from langbot.pkg.provider.modelmgr.requesters.litellmchat import LiteLLMRequester, _LeasedHTTPHandler, _StreamToolCalls


def _make_requester() -> LiteLLMRequester:
    # _convert_messages and _normalize_stream_tool_calls do not touch instance config.
    return LiteLLMRequester.__new__(LiteLLMRequester)


def _make_configured_requester() -> LiteLLMRequester:
    req = LiteLLMRequester.__new__(LiteLLMRequester)
    req.requester_cfg = {
        'base_url': '',
        'timeout': 120,
        'custom_llm_provider': 'openai',
        'drop_params': False,
        'num_retries': 0,
        'api_version': '',
    }
    req.ap = SimpleNamespace(
        tool_mgr=SimpleNamespace(
            generate_tools_for_openai=AsyncMock(
                return_value=[
                    {
                        'type': 'function',
                        'function': {
                            'name': 'search',
                            'description': 'Search',
                            'parameters': {'type': 'object'},
                        },
                    }
                ]
            )
        )
    )
    return req


def _make_runtime_model() -> model_requester.RuntimeLLMModel:
    provider = SimpleNamespace(token_mgr=SimpleNamespace(get_token=Mock(return_value='sk-test')))
    return SimpleNamespace(
        model_entity=SimpleNamespace(
            name='gpt-4.1',
            extra_args={'temperature': 0.2},
            abilities=[],
        ),
        provider=provider,
    )


@pytest.mark.asyncio
async def test_count_tokens_uses_litellm_counter_with_request_messages_and_tools():
    """Token preflight uses the same LiteLLM request shape as chat completion."""
    req = _make_configured_requester()
    model = _make_runtime_model()
    tool = resource_tool.LLMTool(
        name='search',
        human_desc='Search',
        description='Search',
        parameters={'type': 'object'},
        func=lambda **kwargs: None,
    )

    with patch(
        'langbot.pkg.provider.modelmgr.requesters.litellmchat.litellm.token_counter', return_value=42
    ) as counter:
        tokens = await req.count_tokens(
            model=model,
            messages=[
                provider_message.Message(
                    role='user',
                    content=[
                        provider_message.ContentElement(type='text', text='hello'),
                        provider_message.ContentElement(type='file_url', file_url='https://example.test/a.pdf'),
                    ],
                )
            ],
            funcs=[tool],
            extra_args={'presence_penalty': 0.1},
        )

    assert tokens == 42
    counter.assert_called_once()
    kwargs = counter.call_args.kwargs
    assert kwargs['model'] == 'openai/gpt-4.1'
    assert kwargs['messages'] == [{'role': 'user', 'content': [{'type': 'text', 'text': 'hello'}]}]
    assert kwargs['tools'][0]['function']['name'] == 'search'
    assert kwargs['tool_choice'] == 'auto'


def test_convert_messages_preserves_tool_call_provider_specific_fields():
    """Tool calls should retain provider_specific_fields through _convert_messages."""
    req = _make_requester()
    msg = provider_message.Message(
        role='assistant',
        content=None,
        tool_calls=[
            provider_message.ToolCall(
                id='call_123',
                type='function',
                function=provider_message.FunctionCall(
                    name='search',
                    arguments='{"query": "test"}',
                ),
                provider_specific_fields={
                    'thought_signature': 'c2tpcF90aG91Z2h0X3NpZ25hdHVyZQ==',
                },
            ),
        ],
    )
    out = req._convert_messages([msg])
    assert len(out) == 1
    assert out[0]['tool_calls'] is not None
    assert len(out[0]['tool_calls']) == 1

    tc = out[0]['tool_calls'][0]
    assert tc['id'] == 'call_123'
    assert tc['function']['name'] == 'search'
    assert 'provider_specific_fields' in tc
    assert tc['provider_specific_fields']['thought_signature'] == 'c2tpcF90aG91Z2h0X3NpZ25hdHVyZQ=='


def test_convert_messages_preserves_message_provider_specific_fields():
    """Messages should retain provider_specific_fields through _convert_messages."""
    req = _make_requester()
    msg = provider_message.Message(
        role='assistant',
        content='Hello',
        provider_specific_fields={
            'thought_signatures': ['sig1', 'sig2'],
        },
    )
    out = req._convert_messages([msg])
    assert len(out) == 1
    assert 'provider_specific_fields' in out[0]
    assert out[0]['provider_specific_fields']['thought_signatures'] == ['sig1', 'sig2']


@pytest.mark.parametrize('family', ['', 'openai', 'gemini', 'groq'])
def test_response_finish_reason_is_not_replayed(family):
    req = _make_requester()
    msg = provider_message.Message(
        role='assistant', content='Hello', provider_specific_fields={'finish_reason': 'stop'}
    )

    assert req._convert_messages([msg], reasoning_family=family) == [{'role': 'assistant', 'content': 'Hello'}]
    assert msg.provider_specific_fields == {'finish_reason': 'stop'}


def test_response_metadata_removal_preserves_gemini_signatures():
    req = _make_requester()
    msg = provider_message.Message(
        role='assistant',
        content='Hello',
        provider_specific_fields={'finish_reason': 'stop', 'thought_signatures': ['signature']},
    )

    out = req._convert_messages([msg], reasoning_family='gemini')

    assert out[0]['provider_specific_fields'] == {'thought_signatures': ['signature']}


@pytest.fixture
def replayed_tool_message():
    return provider_message.Message(
        role='assistant',
        content='Hello',
        provider_specific_fields={'finish_reason': 'tool_calls', 'other_response_metadata': True},
        tool_calls=[
            provider_message.ToolCall(
                id='call-1',
                type='function',
                function=provider_message.FunctionCall(name='search', arguments='{}'),
                provider_specific_fields={'thought_signature': 'signature'},
            )
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('chat_provider,family', [('groq', 'openai'), ('gemini', 'groq'), ('openrouter', 'groq')])
async def test_completion_metadata_adaptation_uses_chat_provider(stream, chat_provider, family, replayed_tool_message):
    req = _make_configured_requester()
    req.requester_cfg['custom_llm_provider'] = chat_provider
    model = _make_runtime_model()
    model.model_entity.name = 'openai/gpt-oss-120b'
    msg = replayed_tool_message
    original = msg.model_dump()

    with patch.object(req, '_reasoning_family', return_value=family):
        args = await req._build_completion_args(model, [msg], None, {}, stream=stream)

    assert args['model'] == f'{chat_provider}/openai/gpt-oss-120b'
    expected = msg.model_dump(exclude_none=True)
    expected['provider_specific_fields'].pop('finish_reason')
    if chat_provider == 'groq':
        expected.pop('provider_specific_fields')
        expected['tool_calls'][0].pop('provider_specific_fields')
    assert args['messages'] == [expected]
    assert msg.model_dump() == original


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
async def test_groq_http_request_excludes_replayed_metadata(stream, replayed_tool_message):
    req = _make_configured_requester()
    req.requester_cfg.update(custom_llm_provider='groq', base_url='https://groq.test/openai/v1')
    model = _make_runtime_model()
    model.model_entity.name = 'openai/gpt-oss-120b'
    msg = replayed_tool_message
    original = msg.model_dump()
    bodies = []

    def handle(request):
        assert request.url == 'https://groq.test/openai/v1/chat/completions'
        bodies.append(json.loads(request.content))
        response = {
            'id': 'completion-1',
            'object': 'chat.completion',
            'created': 1,
            'model': 'openai/gpt-oss-120b',
            'service_tier': 'on_demand',
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'Done'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2},
        }
        if stream:
            response['object'] = 'chat.completion.chunk'
            response['choices'][0]['delta'] = response['choices'][0].pop('message')
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=f'data: {json.dumps(response)}\n\ndata: [DONE]\n\n',
            )
        return httpx.Response(200, json=response)

    messages = [
        provider_message.Message(role='user', content='Search'),
        msg,
        provider_message.Message(role='tool', tool_call_id='call-1', content='Found'),
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        extra_args = {'client': _LeasedHTTPHandler(client, 10)}
        if stream:
            chunks = [chunk async for chunk in req.invoke_llm_stream(None, model, messages, extra_args=extra_args)]
            assert ''.join(chunk.content or '' for chunk in chunks) == 'Done'
        else:
            result, _ = await req.invoke_llm(None, model, messages, extra_args=extra_args)
            assert result.content == 'Done'

    assert len(bodies) == 1
    assert bodies[0]['model'] == 'openai/gpt-oss-120b'
    assert bodies[0]['messages'] == [
        {'role': 'user', 'content': 'Search'},
        {
            'role': 'assistant',
            'content': 'Hello',
            'tool_calls': [{'id': 'call-1', 'type': 'function', 'function': {'name': 'search', 'arguments': '{}'}}],
        },
        {'role': 'tool', 'tool_call_id': 'call-1', 'content': 'Found'},
    ]
    assert msg.model_dump() == original


@pytest.fixture
def gemini_chat():
    req = _make_configured_requester()
    req.requester_cfg.update(custom_llm_provider='gemini', base_url='https://gemini.test/v1beta/openai')
    model = _make_runtime_model()
    model.model_entity.name = 'gemini-2.5-pro'
    return req, model


@pytest.mark.parametrize(
    ('search', 'url', 'expected'),
    [
        (False, False, []),
        (True, False, ['web_search']),
        (False, True, ['url_context']),
        (True, True, ['web_search', 'url_context']),
    ],
)
def test_web_capabilities_are_discovered_independently(gemini_chat, search, url, expected):
    req, model = gemini_chat
    with (
        patch('litellm.supports_web_search', return_value=search),
        patch('litellm.supports_url_context', return_value=url),
    ):
        scanned = req._enrich_scanned_model(model.model_entity.name)
    assert [a for a in scanned['abilities'] if a in ('web_search', 'url_context')] == expected


@pytest.mark.asyncio
async def test_web_capabilities_do_not_opt_in_to_network_access(gemini_chat):
    req, model = gemini_chat
    model.model_entity.abilities = ['web_search', 'url_context']
    args = await req._build_completion_args(model, [])
    assert 'tools' not in args and 'web_search_options' not in args
    args = await req._build_completion_args(model, [], funcs=[Mock()])
    assert args['tools'] == req.ap.tool_mgr.generate_tools_for_openai.return_value
    assert 'web_search_options' not in args


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('search, url', [(True, False), (False, True), (True, True)])
async def test_web_options_reach_litellm_and_gemini(gemini_chat, stream, search, url):
    req, model = gemini_chat
    if search:
        model.model_entity.extra_args['web_search_options'] = {}
    if url:
        # Supplied explicitly by the user until LiteLLM exposes a common URL option.
        model.model_entity.extra_args['tools'] = [{'url_context': {}}]
    requests = []

    def handle(request):
        requests.append(request)
        payload = {
            'candidates': [
                {
                    'index': 0,
                    'content': {'role': 'model', 'parts': [{'text': 'Done'}]},
                    'finishReason': 'STOP',
                }
            ],
            'usageMetadata': {'promptTokenCount': 5, 'candidatesTokenCount': 1, 'totalTokenCount': 6},
        }
        if stream:
            return httpx.Response(
                200, headers={'content-type': 'text/event-stream'}, text=f'data: {json.dumps(payload)}\n\n'
            )
        return httpx.Response(200, json=payload)

    messages = [provider_message.Message(role='user', content='Check https://example.org')]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        extra = {'client': _LeasedHTTPHandler(client, 10)}
        with patch('litellm.main._get_encoding'):
            if stream:
                results = [chunk async for chunk in req.invoke_llm_stream(None, model, messages, extra_args=extra)]
            else:
                result, _ = await req.invoke_llm(None, model, messages, extra_args=extra)
                results = [result]

    assert len(requests) == 1
    operation = 'streamGenerateContent' if stream else 'generateContent'
    assert requests[0].url.path == f'/v1beta/models/gemini-2.5-pro:{operation}'
    body = json.loads(requests[0].content)
    assert any('googleSearch' in tool or 'google_search' in tool for tool in body['tools']) is search
    assert any('urlContext' in tool or 'url_context' in tool for tool in body['tools']) is url
    assert 'web_search_options' not in body.get('generationConfig', {})
    assert ''.join(result.content or '' for result in results) == 'Done'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'options',
    [
        {'web_search_options': {}},
        {'tools': [{'url_context': {}}]},
        {'tools': [{'type': 'web_search'}]},
        {'tools': [{'type': 'web_search_preview'}]},
    ],
)
async def test_web_options_report_conflict_with_function_tools(gemini_chat, options):
    req, model = gemini_chat
    model.model_entity.extra_args.update(options)
    with pytest.raises(errors.RequesterError, match='function tools') as exc:
        await req._build_completion_args(model, [], funcs=[Mock()])
    assert exc.value.code == 'invalid_policy'
    assert not exc.value.retryable
    with pytest.raises(errors.RequesterError, match='tool_choice'):
        await req._build_completion_args(model, [], extra_args={'tool_choice': 'none'})


@pytest.mark.asyncio
async def test_web_search_respects_explicit_function_tools_and_provider_support(gemini_chat):
    req, model = gemini_chat
    options = {'web_search_options': {}, 'tools': req.ap.tool_mgr.generate_tools_for_openai.return_value}
    with pytest.raises(errors.RequesterError, match='function tools'):
        await req._build_completion_args(model, [], extra_args=options)
    req.requester_cfg['custom_llm_provider'] = 'openai'
    args = await req._build_completion_args(model, [], extra_args=options)
    assert args['tools'] == options['tools'] and args['web_search_options'] == {}


@pytest.mark.asyncio
async def test_web_options_preserve_explicit_mixed_tool_support(gemini_chat):
    req, model = gemini_chat
    model.model_entity.name = 'gemini-3-pro-preview'
    functions = req.ap.tool_mgr.generate_tools_for_openai.return_value
    options = {'include_server_side_tool_invocations': True, 'tools': [*functions, {'url_context': {}}]}
    args = await req._build_completion_args(model, [], extra_args=options)
    assert args['tools'] == options['tools']
    with pytest.raises(errors.RequesterError, match='function tools'):
        await req._build_completion_args(model, [], funcs=[Mock()], extra_args=options)


@pytest.mark.asyncio
async def test_web_tool_validation_leaves_unrelated_native_tools_alone(gemini_chat):
    req, model = gemini_chat
    extra = {'tools': [{'code_execution': {}}], 'tool_choice': 'none'}
    args = await req._build_completion_args(model, [], extra_args=extra)
    assert args['tools'] == extra['tools'] and args['tool_choice'] == 'none'


def test_normalize_stream_tool_calls_preserves_provider_specific_fields():
    """Streaming tool calls should retain provider_specific_fields."""
    req = _make_requester()
    tool_call_state = _StreamToolCalls()

    # Simulate first chunk with id and type
    raw_tool_calls_1 = [
        {
            'index': 0,
            'id': 'call_abc',
            'type': 'function',
            'function': {
                'name': 'get_weather',
                'arguments': '',
            },
            'provider_specific_fields': {
                'thought_signature': 'dGVzdF9zaWduYXR1cmU=',
            },
        },
    ]
    result_1 = req._normalize_stream_tool_calls(raw_tool_calls_1, tool_call_state)
    assert result_1 is not None
    assert len(result_1) == 1
    assert result_1[0]['provider_specific_fields']['thought_signature'] == 'dGVzdF9zaWduYXR1cmU='

    # Simulate second chunk without provider_specific_fields (should be retained from state)
    raw_tool_calls_2 = [
        {
            'index': 0,
            'function': {
                'arguments': '{"city": "Tokyo"}',
            },
        },
    ]
    result_2 = req._normalize_stream_tool_calls(raw_tool_calls_2, tool_call_state)
    assert result_2 is not None
    assert len(result_2) == 1
    # Should retain the provider_specific_fields from the first chunk
    assert result_2[0]['provider_specific_fields']['thought_signature'] == 'dGVzdF9zaWduYXR1cmU='
    assert result_2[0]['function']['arguments'] == '{"city": "Tokyo"}'


def test_normalize_stream_tool_calls_merges_function_level_psf():
    """Function-level provider_specific_fields should be merged into tool-level."""
    req = _make_requester()
    tool_call_state = _StreamToolCalls()

    raw_tool_calls = [
        {
            'index': 0,
            'id': 'call_xyz',
            'type': 'function',
            'function': {
                'name': 'search',
                'arguments': '{}',
                'provider_specific_fields': {
                    'thought_signature': 'ZnVuY19sZXZlbF9zaWc=',
                },
            },
        },
    ]
    result = req._normalize_stream_tool_calls(raw_tool_calls, tool_call_state)
    assert result is not None
    assert result[0]['provider_specific_fields']['thought_signature'] == 'ZnVuY19sZXZlbF9zaWc='


def test_tool_call_roundtrip_through_message_entity():
    """Full round-trip: LiteLLM response dict -> Message entity -> _convert_messages."""
    # Simulate what LiteLLM returns for a Gemini tool call response
    message_data = {
        'role': 'assistant',
        'content': None,
        'tool_calls': [
            {
                'id': 'call_gemini_123',
                'type': 'function',
                'function': {
                    'name': 'web_search',
                    'arguments': '{"query": "test"}',
                },
                'provider_specific_fields': {
                    'thought_signature': 'Z2VtaW5pX3NpZ25hdHVyZQ==',
                },
            },
        ],
        'provider_specific_fields': {
            'thought_signatures': ['Z2VtaW5pX3NpZ25hdHVyZQ=='],
        },
    }

    # Parse into Message entity (this is what invoke_llm does)
    msg = provider_message.Message(**message_data)

    # Verify the entity has the fields
    assert msg.tool_calls is not None
    assert len(msg.tool_calls) == 1
    assert msg.tool_calls[0].provider_specific_fields is not None
    assert msg.tool_calls[0].provider_specific_fields['thought_signature'] == 'Z2VtaW5pX3NpZ25hdHVyZQ=='
    assert msg.provider_specific_fields is not None
    assert msg.provider_specific_fields['thought_signatures'] == ['Z2VtaW5pX3NpZ25hdHVyZQ==']

    # Convert back to dict for LiteLLM (this is what _convert_messages does)
    req = _make_requester()
    out = req._convert_messages([msg])

    # Verify the fields are preserved in the output
    assert out[0]['tool_calls'][0]['provider_specific_fields']['thought_signature'] == 'Z2VtaW5pX3NpZ25hdHVyZQ=='
    assert out[0]['provider_specific_fields']['thought_signatures'] == ['Z2VtaW5pX3NpZ25hdHVyZQ==']
