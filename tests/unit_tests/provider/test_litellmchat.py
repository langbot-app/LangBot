"""Requester contracts at the LiteLLM and HTTP boundaries. No live provider calls."""

import asyncio
import base64
import json
import logging
from types import SimpleNamespace

import httpx
import litellm
import pytest
from openai.types import Embedding
from openai.types.chat import ChatCompletion, ChatCompletionChunk

from langbot.pkg.entity.persistence import model as entities
from langbot.pkg.provider.modelmgr import errors
from langbot.pkg.provider.modelmgr.requesters import litellmchat
from langbot.pkg.provider.modelmgr.token import TokenManager
from langbot.pkg.provider.tools.toolmgr import ToolManager
from langbot_plugin.api.entities.builtin.pipeline.query import Query
from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool
from tests.utils.artifact_media import text_pdf


# Also used by the request-policy, embedding retry and OpenCode route suites.
class MockRuntimeModel:
    def __init__(self, model_name='gpt-4o', api_key='test-key'):
        self.model_entity = entities.LLMModel(name=model_name, extra_args={})
        self.provider = SimpleNamespace(token_mgr=TokenManager('test', [api_key]))


class MockRuntimeEmbeddingModel:
    def __init__(self, model_name='text-embedding-3-small', api_key='test-key'):
        self.model_entity = entities.EmbeddingModel(name=model_name, extra_args={})
        self.provider = SimpleNamespace(token_mgr=TokenManager('test', [api_key]))


def adapter(**config):
    app = SimpleNamespace(logger=logging.getLogger(__name__))
    app.tool_mgr = ToolManager(app)
    return litellmchat.LiteLLMRequester(app, config)


def tool(name):
    return LLMTool(
        name=name, description='Lookup', human_desc='Lookup', parameters={'type': 'object'}, func=pytest.fail
    )


@pytest.fixture
def completion(monkeypatch):
    """Capture outgoing LiteLLM requests and supply SDK responses at the provider boundary."""

    def provide(response):
        requests = []

        async def complete(**kwargs):
            requests.append(kwargs)
            if isinstance(response, Exception):
                raise response
            return response

        monkeypatch.setattr(litellmchat, 'acompletion', complete)
        return requests

    return provide


def reply(content=None, *, usage=None, finish_reason='stop', **fields):
    return ChatCompletion(
        id='response',
        object='chat.completion',
        model='gpt-4o',
        created=1,
        choices=[
            {'index': 0, 'finish_reason': finish_reason, 'message': {'role': 'assistant', 'content': content, **fields}}
        ],
        usage=usage,
    )


def chunk(content=None, *, finish_reason=None, usage=None, has_choice=True, **fields):
    choice = {'index': 0, 'finish_reason': finish_reason, 'delta': {'content': content, **fields}}
    return ChatCompletionChunk(
        id='response',
        object='chat.completion.chunk',
        model='gpt-4o',
        created=1,
        choices=[choice] if has_choice else [],
        usage=usage,
    )


@pytest.fixture
def stream(completion):
    async def collect(*chunks, query=None, model='gpt-4o', funcs=None, remove_think=False):
        async def provider():
            for item in chunks:
                yield item

        requests = completion(provider())
        output = [
            part
            async for part in adapter(custom_llm_provider='openai').invoke_llm_stream(
                query,
                MockRuntimeModel(model),
                [Message(role='user', content='Hello')],
                funcs=funcs,
                remove_think=remove_think,
            )
        ]
        assert requests[0]['stream'] is True
        return output

    return collect


@pytest.mark.asyncio
async def test_closing_consumer_closes_provider_http_stream(completion):
    closed = asyncio.Event()

    async def provider():
        try:
            yield chunk('first')
            await asyncio.Event().wait()
        finally:
            closed.set()

    completion(provider())
    output = adapter().invoke_llm_stream(None, MockRuntimeModel(), [])
    assert (await anext(output)).content == 'first'
    await output.aclose()
    assert closed.is_set()


@pytest.mark.asyncio
async def test_does_not_swallow_transport_failure_after_content(completion):
    async def provider():
        yield chunk('partial')
        raise litellm.exceptions.MidStreamFallbackError(
            message='incomplete chunked response',
            model='test',
            llm_provider='openai',
            original_exception=Exception('transport disconnected'),
        )

    completion(provider())
    output = adapter().invoke_llm_stream(None, MockRuntimeModel(), [])
    assert (await anext(output)).content == 'partial'
    with pytest.raises(errors.RequesterError):
        await anext(output)


@pytest.mark.asyncio
@pytest.mark.parametrize('has_choice', [True, False], ids=['empty-delta', 'no-choices'])
async def test_stream_usage_survives_finish_marker(completion, has_choice):
    """Some gateways attach usage to an empty delta, others omit choices."""
    usage = {
        'prompt_tokens': 24,
        'completion_tokens': 48,
        'total_tokens': 72,
        'prompt_tokens_details': {'cached_tokens': 7},
        'completion_tokens_details': {'reasoning_tokens': 3},
    }

    async def provider():
        yield chunk('Hello')
        yield chunk(finish_reason='stop')
        yield chunk(usage=usage, has_choice=has_choice)

    requests = completion(provider())
    query = Query.model_construct(variables={})
    parts = [part async for part in adapter().invoke_llm_stream(query, MockRuntimeModel(), [])]
    assert requests[0]['stream_options']['include_usage'] is True
    assert ''.join(part.content or '' for part in parts) == 'Hello'
    assert [part.is_final for part in parts] == [False, True]
    assert query.variables['_stream_usage'] == usage


@pytest.mark.asyncio
@pytest.mark.parametrize('finish_reason', ['stop', 'length', 'content_filter', 'tool_calls'])
async def test_empty_final_delta_preserves_provider_finish_reason(stream, finish_reason):
    (final,) = await stream(chunk(finish_reason=finish_reason))
    assert final.is_final and not final.content
    assert final.provider_specific_fields['finish_reason'] == finish_reason


@pytest.mark.asyncio
@pytest.mark.parametrize('separate_reasoning', [False, True])
async def test_remove_think_preserves_incremental_plain_text(completion, separate_reasoning):
    """Visible text must arrive before the provider produces the next delta."""
    consumed = []

    async def provider():
        if separate_reasoning:
            yield chunk(reasoning_content='hidden reasoning')
        for text in ['Hello', ' world']:
            consumed.append(text)
            yield chunk(text)
        yield chunk(finish_reason='stop')

    completion(provider())
    received = []
    async for part in adapter().invoke_llm_stream(None, MockRuntimeModel(), [], remove_think=True):
        if part.content:
            received.append(part.content)
            assert received == consumed
            assert not part.is_final
    assert received == ['Hello', ' world']


@pytest.mark.asyncio
@pytest.mark.parametrize('reasoning_field', ['reasoning_content', 'thinking_blocks'])
async def test_stream_reopens_think_block_for_reasoning_after_content(stream, reasoning_field):
    def reasoning(text):
        value = text if reasoning_field == 'reasoning_content' else [{'type': 'thinking', 'thinking': text}]
        return chunk(**{reasoning_field: value})

    parts = await stream(
        reasoning('first'),
        chunk('Let me check.'),
        reasoning('second'),
        reasoning(' thought'),
        chunk('Done.'),
        reasoning('third'),
        chunk(finish_reason='stop'),
        model='claude-sonnet-4-5',
    )
    assert ''.join(part.content or '' for part in parts) == (
        '<think>\nfirst\n</think>\nLet me check.<think>\nsecond thought\n</think>\nDone.<think>\nthird\n</think>\n'
    )


@pytest.mark.asyncio
class TestStreamTools:
    async def test_stream_tool_call_delta_missing_id_and_name(self, stream):
        parts = await stream(
            chunk(
                tool_calls=[
                    {
                        'index': 0,
                        'id': 'call_123',
                        'type': 'function',
                        'function': {'name': 'qa_plugin_echo', 'arguments': ''},
                    }
                ]
            ),
            chunk(
                tool_calls=[{'index': 0, 'id': None, 'type': None, 'function': {'name': None, 'arguments': '{"text":'}}]
            ),
            chunk(tool_calls=[{'index': 0, 'function': {'arguments': '"plugin-tool-ok"}'}}]),
            chunk(finish_reason='tool_calls'),
            funcs=[tool('qa_plugin_echo')],
        )
        calls = [call for part in parts for call in part.tool_calls or []]
        assert [(call.id, call.function.name) for call in calls] == [('call_123', 'qa_plugin_echo')] * 3
        assert [call.function.arguments for call in calls] == ['', '{"text":', '"plugin-tool-ok"}']

    @pytest.mark.parametrize('late_name', [None, 'echo'], ids=['name-on-first-delta-only', 'repeated-name'])
    @pytest.mark.parametrize('first, last', [('{"text":"北', '京"}'), ('', '{"text":"北京"}')])
    async def test_stream_adopts_late_tool_id(self, stream, first, last, late_name):
        chunks = await stream(
            chunk(
                content='checking',
                tool_calls=[
                    {
                        'index': 0,
                        'function': {'name': 'echo', 'arguments': first},
                        'provider_specific_fields': {'thought_signature': 'sig'},
                    }
                ],
            ),
            chunk(
                tool_calls=[
                    {
                        'index': 0,
                        'id': 'provider-id',
                        'function': {'name': late_name, 'arguments': last},
                        'provider_specific_fields': {'extra': 'value'},
                    }
                ]
            ),
            chunk(finish_reason='tool_calls'),
        )

        assert chunks[0].content == 'checking'
        assert not chunks[0].tool_calls
        (call,) = chunks[1].tool_calls
        assert call.id == 'provider-id'
        assert call.function.name == 'echo'
        assert call.function.arguments == '{"text":"北京"}'
        assert call.provider_specific_fields == {'thought_signature': 'sig', 'extra': 'value'}
        assert chunks[-1].is_final and not chunks[-1].tool_calls

    async def test_stream_interleaved_tools_keep_order_and_distinct_ids(self, stream):
        chunks = await stream(
            chunk(tool_calls=[{'index': 0, 'function': {'name': 'one', 'arguments': '{"a":'}}]),
            chunk(tool_calls=[{'index': 1, 'id': 'call_0', 'function': {'name': 'two', 'arguments': '{}'}}]),
            chunk(tool_calls=[{'index': 0, 'function': {'arguments': '1}'}}], finish_reason='length'),
        )

        calls = [call for chunk in chunks for call in chunk.tool_calls or []]
        assert [(call.function.name, call.function.arguments) for call in calls] == [('one', '{"a":1}'), ('two', '{}')]
        assert calls[0].id and calls[0].id != calls[1].id
        assert calls[1].id == 'call_0'
        assert chunks[-1].is_final and chunks[-1].provider_specific_fields['finish_reason'] == 'length'

    @pytest.mark.parametrize('name', ['one', 'two'])
    async def test_stream_distinct_tools_reusing_index(self, stream, name):
        chunks = await stream(
            chunk(tool_calls=[{'index': 0, 'function': {'name': name, 'arguments': '{}'}}]),
            chunk(tool_calls=[{'index': 0, 'id': 'call_2', 'function': {'name': 'two', 'arguments': ''}}]),
            chunk(tool_calls=[{'index': 0, 'function': {'arguments': '{"x":'}}]),
            chunk(tool_calls=[{'index': 0, 'id': 'third', 'function': {'name': 'two', 'arguments': '{}'}}]),
            chunk(tool_calls=[{'index': 0, 'id': 'call_2', 'function': {'arguments': '1}'}}]),
            chunk(finish_reason='tool_calls'),
        )

        calls = [call for chunk in chunks for call in chunk.tool_calls or []]
        assert [(call.id, call.function.name, call.function.arguments) for call in calls] == [
            ('call_0', name, '{}'),
            ('call_2', 'two', '{"x":1}'),
            ('third', 'two', '{}'),
        ]

    async def test_stream_late_id_after_complete_arguments_is_not_an_empty_call(self, stream):
        chunks = await stream(
            chunk(tool_calls=[{'index': 0, 'function': {'name': 'echo', 'arguments': '{"x":1}'}}]),
            chunk(
                tool_calls=[{'index': 0, 'id': 'last', 'function': {'name': 'echo', 'arguments': ''}}],
                finish_reason='tool_calls',
            ),
        )
        (result,) = chunks
        (call,) = result.tool_calls
        assert result.is_final and call.id == 'last' and call.function.arguments == '{"x":1}'

    async def test_stream_idless_tool_at_eof_does_not_imply_success(self, stream):
        chunks = await stream(
            chunk(tool_calls=[{'index': 0, 'function': {'name': 'one', 'arguments': '{}'}}]),
        )
        (result,) = chunks
        assert result.tool_calls[0].id == 'call_0'
        assert not result.is_final

    @pytest.mark.parametrize('parallel', [False, True])
    async def test_idless_ollama_tools_survive_with_distinct_ids(self, stream, parallel):
        """#2261. A tool-only turn with no wire ID must still reach the caller."""
        names = ['zotero_search_items', 'zotero_get_notes'] if parallel else ['zotero_search_items']
        raw = [
            {'index': i, 'function': {'name': name, 'arguments': json.dumps({'q': i})}} for i, name in enumerate(names)
        ]
        parts = await stream(
            chunk(tool_calls=raw),
            chunk(finish_reason='tool_calls'),
            model='gpt-oss:20b',
            funcs=[tool(name) for name in names],
        )
        calls = [call for part in parts for call in part.tool_calls or []]
        assert [(call.id, call.function.name, json.loads(call.function.arguments)) for call in calls] == [
            (f'call_{i}', name, {'q': i}) for i, name in enumerate(names)
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'parts, expected',
    [
        (['<thi', 'nk>hidden', ' reasoning</thi', 'nk>Visible answer'], 'Visible answer'),
        (['Use <think>x</think> in the document.'], 'Use  in the document.'),
        (['<think>hidden</think> Keep <think>example</think>.'], 'Keep .'),
        (['CRETIRE_REASONING_BEGINkhiddenCRETIRE_REASONING_ENDk The answer is 42.'], 'The answer is 42.'),
    ],
)
async def test_hidden_reasoning_agrees_for_streamed_and_complete_answers(stream, completion, parts, expected):
    source = ''.join(parts)
    completion(reply(source))
    message, _ = await adapter(custom_llm_provider='openai').invoke_llm(
        None, MockRuntimeModel('minimax-m3'), [], remove_think=True
    )
    chunks = await stream(
        *(chunk(part) for part in parts), chunk(finish_reason='stop'), model='minimax-m3', remove_think=True
    )
    # Streaming preserves the space after a hidden span. Complete replies trim it.
    assert message.content == expected
    assert ''.join(c.content or '' for c in chunks).lstrip() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'content, reasoning, hide, expected',
    [
        ('hidden reasoning</think> Visible answer.', None, True, 'Visible answer.'),
        ('Answer', 'Think', True, 'Answer'),
        ('Answer', 'Think', False, '<think>\nThink\n</think>\nAnswer'),
        (
            'CRETIRE_REASONING_BEGINkhiddenCRETIRE_REASONING_ENDk Answer',
            None,
            False,
            'CRETIRE_REASONING_BEGINkhiddenCRETIRE_REASONING_ENDk Answer',
        ),
        ('', None, True, ''),
    ],
)
async def test_complete_answer_respects_reasoning_visibility(completion, content, reasoning, hide, expected):
    completion(reply(content, reasoning_content=reasoning))
    message, _ = await adapter().invoke_llm(None, MockRuntimeModel(), [], remove_think=hide)
    assert message.content == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'kind, code, retryable, text',
    [
        (litellm.BadRequestError, 'bad_request', False, 'Invalid request parameters'),
        (litellm.AuthenticationError, 'authentication', False, 'Invalid API key'),
        (litellm.RateLimitError, 'rate_limit', True, 'Rate limit exceeded'),
        (litellm.Timeout, 'timeout', True, 'Request timed out'),
        (litellm.ContextWindowExceededError, 'context_length', False, 'Context length exceeded'),
        (litellm.InternalServerError, 'internal_error', True, 'Internal server error'),
        (litellm.PermissionDeniedError, 'permission_denied', False, 'Permission denied'),
        (Exception, 'upstream_error', False, 'Unknown error'),
    ],
)
async def test_provider_failures_reach_callers_with_retry_policy(completion, kind, code, retryable, text):
    kwargs = {'message': 'upstream failure', 'model': 'gpt-4o', 'llm_provider': 'openai'}
    if kind is litellm.PermissionDeniedError:
        kwargs['response'] = httpx.Response(403, request=httpx.Request('POST', 'https://gateway.test'))
    completion(Exception('unknown') if kind is Exception else kind(**kwargs))

    with pytest.raises(errors.RequesterError) as caught:
        await adapter().invoke_llm(None, MockRuntimeModel(), [])
    assert text in str(caught.value)
    assert (caught.value.code, caught.value.retryable) == (code, retryable)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'usage',
    [
        None,
        {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0},
        {'prompt_tokens': 10, 'completion_tokens': 20, 'total_tokens': 30},
    ],
)
async def test_usage_distinguishes_missing_from_zero_and_billable_tokens(completion, usage):
    requests = completion(reply('Hello!', usage=usage))
    model = MockRuntimeModel('gpt-4o', 'test-api-key')
    config = dict(
        base_url='https://gateway.test/v1', timeout=60, drop_params=True, num_retries=3, api_version='2024-01-01'
    )
    result, actual = await adapter(**config).invoke_llm(
        None, model, [Message(role='user', content='Hi')], remove_think=True
    )
    assert (result.role, result.content, actual) == ('assistant', 'Hello!', usage)
    (request,) = requests
    assert request['api_key'] == 'test-api-key'
    assert request['api_base'] == config['base_url']
    assert request['messages'][0]['content'] == 'Hi'
    assert request['timeout'] == 60 and request['drop_params'] is True
    assert request['num_retries'] == 3 and request['api_version'] == '2024-01-01'


@pytest.mark.asyncio
@pytest.mark.parametrize('finish, choice', [('tool_calls', 'auto'), ('length', 'required')])
async def test_tool_request_and_replay_do_not_leak_finish_reason(completion, finish, choice):
    call = {'id': 'call_123', 'type': 'function', 'function': {'name': 'get_weather', 'arguments': '{}'}}
    requests = completion(reply(tool_calls=[call], finish_reason=finish))
    model = MockRuntimeModel()
    if choice == 'required':
        model.model_entity.extra_args = {'tool_choice': choice}
    requester = adapter()
    result, _ = await requester.invoke_llm(
        None, model, [Message(role='user', content='Weather?')], funcs=[tool('get_weather')]
    )
    assert result.tool_calls[0].id == 'call_123'
    if finish == 'length':
        assert result.provider_specific_fields['finish_reason'] == 'length'
    assert requests[0]['tools'] == [
        {
            'type': 'function',
            'function': {'name': 'get_weather', 'description': 'Lookup', 'parameters': {'type': 'object'}},
        }
    ]
    assert requests[0]['tool_choice'] == choice
    assert requests[0]['_skip_mcp_handler'] is True

    await requester.invoke_llm(None, model, [result])
    replay = requests[1]['messages'][0]
    assert replay['tool_calls'][0]['id'] == 'call_123'
    assert 'finish_reason' not in replay.get('provider_specific_fields', {})


@pytest.mark.asyncio
async def test_request_preserves_text_parts_and_image_data_url(completion):
    requests = completion(reply('ok'))
    image = 'data:image/png;base64,abc123'
    texts = [{'type': 'text', 'text': 'Hello'}, {'type': 'text', 'text': 'World'}]
    await adapter().invoke_llm(
        None,
        MockRuntimeModel(),
        [
            Message(role='user', content=texts),
            Message(
                role='user',
                content=[{'type': 'text', 'text': 'What is this?'}, {'type': 'image_base64', 'image_base64': image}],
            ),
        ],
    )
    first, second = requests[0]['messages']
    assert first['role'] == 'user' and first['content'] == texts
    assert second['content'][1] == {'type': 'image_url', 'image_url': {'url': image}}


@pytest.mark.asyncio
class TestInvokeEmbedding:
    @pytest.mark.parametrize(
        'usage, expected',
        [
            ({'prompt_tokens': 20, 'completion_tokens': 0, 'total_tokens': 20}, (20, 0, 20)),
            (SimpleNamespace(prompt_tokens=42, completion_tokens=10, total_tokens=0), (42, 10, 52)),
            (SimpleNamespace(prompt_tokens=5), (5, 0, 5)),
        ],
    )
    async def test_embedding_keeps_input_order_and_derives_missing_totals(self, monkeypatch, usage, expected):
        async def embed(**request):
            assert request['input'] == ['Hello', 'World']
            return SimpleNamespace(
                data=[Embedding(embedding=[0.1, 0.2], index=0, object='embedding'), {'embedding': [0.4, 0.5]}],
                usage=usage,
            )

        monkeypatch.setattr(litellmchat, 'aembedding', embed)
        vectors, counts = await adapter().invoke_embedding(MockRuntimeEmbeddingModel(), ['Hello', 'World'])
        assert vectors == [[0.1, 0.2], [0.4, 0.5]]
        assert (counts['prompt_tokens'], counts['completion_tokens'], counts['total_tokens']) == expected


@pytest.fixture
def gateway(monkeypatch):
    """Intercept HTTP only after HTTPX has serialized the request."""

    def respond(payload):
        requests = []

        async def send(client, request, **kwargs):
            requests.append(request)
            return httpx.Response(200, request=request, json=payload)

        monkeypatch.setattr(httpx.AsyncClient, 'send', send)
        return requests

    return respond


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['cohere', 'openai'])
@pytest.mark.parametrize(
    'rows, indices, scores',
    [
        ([{'relevance_score': 1.0}, {'index': 1, 'relevance_score': 0.7}], [1], [0.7]),
        ([{'index': 0, 'relevance_score': 0.5}], [0], [0.5]),
        (
            [
                {'index': 2, 'relevance_score': 0.95},
                {'index': 0, 'relevance_score': 0.3},
                {'index': 1, 'relevance_score': 0.8},
            ],
            [2, 0, 1],
            [1.0, 0.0, 0.76923076923],
        ),
    ],
)
async def test_rerank_preserves_indices_and_normalizes_valid_results(
    runtime_rerank_model, monkeypatch, gateway, provider, rows, indices, scores
):
    async def rerank(**args):
        assert provider == 'cohere'
        assert 'num_retries' not in args
        return SimpleNamespace(results=rows)

    monkeypatch.setattr(litellmchat, 'arerank', rerank)
    requests = gateway({'results': rows})
    requester = adapter(custom_llm_provider=provider, base_url='https://gateway.test/v1', num_retries=3)
    docs = ['a'] if len(rows) == 1 else ['a', 'b', 'c']
    results = await requester.invoke_rerank(runtime_rerank_model, 'rank these', docs)

    assert [r['index'] for r in results] == indices
    assert [r['relevance_score'] for r in results] == pytest.approx(scores)
    if provider == 'openai':
        (request,) = requests
        assert request.method == 'POST' and str(request.url) == 'https://gateway.test/v1/rerank'
        assert request.headers['authorization'] == f'Bearer {runtime_rerank_model.provider.provider_entity.api_keys[0]}'
        assert json.loads(request.content) == {
            'model': runtime_rerank_model.model_entity.name,
            'query': 'rank these',
            'documents': docs,
            'top_n': len(docs),
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'extra, url',
    [
        ({'rerank_path': 'reranks'}, 'https://gateway.test/v1/reranks'),
        ({'rerank_url': 'https://rerank.test/custom'}, 'https://rerank.test/custom'),
    ],
)
async def test_rerank_endpoint_controls_routing_only_and_accepts_score_alias(runtime_rerank_model, gateway, extra, url):
    requests = gateway({'results': [{'index': 0, 'score': 0.8}, {'index': 1, 'score': 0.2}]})
    runtime_rerank_model.model_entity.extra_args = extra
    requester = adapter(base_url='https://gateway.test/v1/', custom_llm_provider='openai')
    results = await requester.invoke_rerank(runtime_rerank_model, 'query', ['a', 'b'])
    assert [r['relevance_score'] for r in results] == [1.0, 0.0]
    (request,) = requests
    assert str(request.url) == url
    assert json.loads(request.content) == {
        'model': runtime_rerank_model.model_entity.name,
        'query': 'query',
        'documents': ['a', 'b'],
        'top_n': 2,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'provider, root, expected',
    [
        ('anthropic', 'https://api.anthropic.com', 'https://api.anthropic.com/v1/models?limit=1000'),
        ('anthropic', 'https://api.anthropic.com/v1/', 'https://api.anthropic.com/v1/models?limit=1000'),
        (
            'gemini',
            'https://generativelanguage.googleapis.com/v1beta/openai',
            'https://generativelanguage.googleapis.com/v1beta/openai/models',
        ),
        (
            'gemini',
            'https://generativelanguage.googleapis.com/v1beta',
            'https://generativelanguage.googleapis.com/v1beta/openai/models',
        ),
        (
            'gemini',
            'https://generativelanguage.googleapis.com',
            'https://generativelanguage.googleapis.com/v1beta/openai/models',
        ),
    ],
)
async def test_scan_models_uses_provider_endpoint_and_credentials(gateway, provider, root, expected):
    anthropic = provider == 'anthropic'
    name = 'claude-sonnet-4-6' if anthropic else 'models/gemini-2.5-flash'
    requests = gateway({'data': [{'id': name, 'type': 'model'}]})
    result = await adapter(
        base_url=root,
        custom_llm_provider=provider,
        requester_name='anthropic-messages' if anthropic else 'gemini-chat-completions',
    ).scan_models(api_key='test-key')

    (request,) = requests
    assert request.method == 'GET' and str(request.url) == expected
    if anthropic:
        assert request.headers['x-api-key'] == 'test-key'
        assert request.headers['anthropic-version'] == '2023-06-01'
        assert 'authorization' not in request.headers
    else:
        assert request.headers['authorization'] == 'Bearer test-key'
    assert [(m['id'], m['type']) for m in result['models']] == [(name.removeprefix('models/'), 'llm')]


@pytest.mark.asyncio
async def test_scan_models_orders_chat_first_and_uses_provider_and_catalog_metadata(gateway, monkeypatch):
    requests = gateway(
        {
            'data': [
                {'id': 'text-embedding-3-small'},
                {'id': 'bge-reranker-v2'},
                {'id': 'o3'},
                {'id': 'gpt-4o'},
                {'id': 'moonshot-v1-128k'},
                {'id': 'kimi-k2.6'},
                {'id': 'custom', 'supports_image_in': True, 'context_length': 131072},
                {'id': 'custom-web'},
            ]
        }
    )
    limits = {'moonshot/moonshot-v1-128k': 131072, 'custom': 128000, 'gpt-4o': 128000}
    monkeypatch.setattr(
        litellm,
        'get_model_info',
        lambda model: {
            'max_input_tokens': limits.get(model),
            'max_output_tokens': 16384,
            'max_tokens': 16384,
        },
    )
    monkeypatch.setattr(litellm, 'model_cost', {})
    monkeypatch.setattr(litellm, 'supports_web_search', lambda model, **kwargs: model in ('o3', 'custom-web'))
    monkeypatch.setattr(litellm, 'supports_url_context', lambda model, **kwargs: model in ('custom', 'custom-web'))

    result = await adapter(base_url='https://gateway.test/v1', custom_llm_provider='openai').scan_models(
        api_key='test-key'
    )
    (request,) = requests
    assert str(request.url) == 'https://gateway.test/v1/models'
    assert request.headers['authorization'] == 'Bearer test-key'
    models = result['models']
    assert len(models) == 8 and all(m['type'] == 'llm' for m in models[:6])
    by_id = {m['id']: m for m in models}
    assert by_id['text-embedding-3-small']['type'] == 'embedding'
    assert by_id['bge-reranker-v2']['type'] == 'rerank'
    assert all(not {'abilities', 'llm_abilities'}.intersection(item) for item in models)
    assert by_id['gpt-4o']['context_length'] == 128000
    assert {m['id'] for m in models if m.get('supports_web_search')} == {'o3', 'custom-web'}
    assert {m['id'] for m in models if m.get('supports_url_context')} == {'custom', 'custom-web'}
    assert by_id['custom']['context_length'] == 131072
    assert by_id['moonshot-v1-128k']['context_length'] == 131072


@pytest.mark.asyncio
async def test_only_native_pdf_checks_metadata_for_count_and_dispatch(monkeypatch, completion):
    probes, counted = [], []

    def supports_pdf_input(model, **kwargs):
        probes.append(model)
        return model == 'verified-gateway-alias'

    def count(messages, **kwargs):
        counted.append(messages)
        return 12

    monkeypatch.setattr(litellm, 'supports_pdf_input', supports_pdf_input, raising=False)
    monkeypatch.setattr(litellm, 'token_counter', count)
    requests = completion(reply('ok'))
    client = adapter(custom_llm_provider='openai')
    model = MockRuntimeModel('verified-gateway-alias')
    text = [Message(role='user', content='[attachment att-1: report.pdf]')]
    await client.count_tokens(model, text)
    await client.invoke_llm(None, model, text)
    assert probes == []

    data = 'data:application/pdf;base64,' + base64.b64encode(text_pdf('Native input')).decode()
    native = [Message(role='user', content=[ContentElement.from_file_base64(data, 'report.pdf')])]
    await client.count_tokens(model, native)
    await client.invoke_llm(None, model, native)
    assert probes == ['verified-gateway-alias']
    assert counted == [request['messages'] for request in requests]
    assert counted[-1][0]['content'] == [{'type': 'file', 'file': {'file_data': data, 'filename': 'report.pdf'}}]

    other = MockRuntimeModel('unknown-alias')
    with pytest.raises(errors.RequesterError) as count_error:
        await client.count_tokens(other, native)
    with pytest.raises(errors.RequesterError) as send_error:
        await client.invoke_llm(None, other, native)
    assert count_error.value.code == send_error.value.code == 'unsupported_pdf_input'
    assert len(counted) == len(requests) == 2


@pytest.mark.parametrize('code', ['unsupported_pdf_input', 'bad_request'])
def test_native_pdf_refusal_requires_explicit_upstream_code(code):
    error = litellm.BadRequestError(message='unsupported_pdf_input', model='alias', llm_provider='openai')
    error.body = {'error': {'code': code}}
    with pytest.raises(errors.RequesterError) as failure:
        adapter()._handle_litellm_error(error)
    assert failure.value.code == code


@pytest.mark.asyncio
async def test_scan_models_uses_exact_catalog_aliases_when_provider_resolution_fails(gateway, monkeypatch):
    def unavailable(model):
        raise ValueError('not mapped')

    monkeypatch.setattr(litellm, 'get_model_info', unavailable)
    # Check both shipped DeepSeek limits before substituting a distinctive catalog.
    names = ['deepseek-v4-pro', 'deepseek-v4-flash']
    gateway({'data': [{'id': name} for name in names]})
    result = await adapter(base_url='https://api.deepseek.com', custom_llm_provider='deepseek').scan_models()
    assert {m['id']: m['context_length'] for m in result['models']} == {name: 1_000_000 for name in names}

    catalog = {
        'deepseek/deepseek-v4-pro': 333333,
        'deepseek/deepseek-v4-flash': 123456,
        'moonshot/kimi-k2.6': 240000,
        'moonshot/moonshot-v1-8k': 8192,
    }
    monkeypatch.setattr(litellm, 'model_cost', {k: {'max_input_tokens': v} for k, v in catalog.items()})
    expected = {key.split('/')[1]: value for key, value in catalog.items()}
    expected.update({name + '-private': None for name in list(expected)})
    gateway({'data': [{'id': name} for name in expected]})
    result = await adapter(base_url='https://api.deepseek.com', custom_llm_provider='deepseek').scan_models()
    assert {m['id']: m.get('context_length') for m in result['models']} == expected


@pytest.mark.asyncio
async def test_scan_models_no_base_url():
    with pytest.raises(errors.RequesterError, match='Base URL required'):
        await adapter().scan_models()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'provider, name, expected',
    [
        ('', 'gpt-4o', 'gpt-4o'),
        ('openai', 'gpt-4o', 'openai/gpt-4o'),
        ('openai', 'openai/gpt-4o', 'openai/gpt-4o'),
        ('gemini', 'models/gemini-2.5-flash', 'gemini/gemini-2.5-flash'),
        ('gemini', 'gemini-2.5-flash', 'gemini/gemini-2.5-flash'),
        ('openai', 'models/gemini-2.5-flash', 'openai/models/gemini-2.5-flash'),
    ],
)
async def test_model_prefixes_sent_to_litellm(completion, provider, name, expected):
    requests = completion(reply('ok'))
    await adapter(custom_llm_provider=provider).invoke_llm(None, MockRuntimeModel(name), [])
    assert requests[0]['model'] == expected


@pytest.mark.asyncio
async def test_chat_route_can_override_default_provider(completion):
    requests = completion(reply('ok'))
    requester = adapter(custom_llm_provider='openai', litellm_chat={'provider': 'anthropic'})
    await requester.invoke_llm(None, MockRuntimeModel('claude-3'), [])
    assert requests[0]['model'] == 'anthropic/claude-3'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'opening,closing', [('<think>', '</think>'), ('CRETIRE_REASONING_BEGINk', 'CRETIRE_REASONING_ENDk')]
)
async def test_one_character_deltas_never_publish_hidden_text(stream, opening, closing):
    # Every character can arrive separately, even within a delimiter.
    output = await stream(
        chunk('Before '),
        *(chunk(char) for char in opening + 'hidden' + closing),
        chunk('Answer '),
        chunk(opening + 'more hidden' + closing + 'end'),
        remove_think=True,
    )
    assert [part.content for part in output if part.content] == ['Before ', 'Answer ', 'end']


@pytest.mark.asyncio
async def test_incomplete_reasoning_is_hidden_but_ordinary_text_survives_eof(stream):
    hidden = await stream(chunk('<think>hidden'), remove_think=True)
    assert not any(part.content for part in hidden)
    plain = await stream(chunk('Answer <thi'), chunk('ng>'), chunk(' <'), remove_think=True)
    assert ''.join(part.content or '' for part in plain) == 'Answer <thing> <'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'provider, root, expected',
    [
        (
            'gemini',
            'https://generativelanguage.googleapis.com/v1beta/openai',
            'https://generativelanguage.googleapis.com/v1beta',
        ),
        (
            'gemini',
            'https://generativelanguage.googleapis.com/v1beta/openai/',
            'https://generativelanguage.googleapis.com/v1beta',
        ),
        (
            'gemini',
            'https://generativelanguage.googleapis.com/v1beta',
            'https://generativelanguage.googleapis.com/v1beta',
        ),
        (
            'gemini',
            'https://generativelanguage.googleapis.com/v1beta/',
            'https://generativelanguage.googleapis.com/v1beta',
        ),
        ('gemini', 'https://generativelanguage.googleapis.com', 'https://generativelanguage.googleapis.com/v1beta'),
        ('gemini', 'https://gemini-proxy.example.com/google/v1beta', 'https://gemini-proxy.example.com/google/v1beta'),
        (
            'openai',
            'https://generativelanguage.googleapis.com/v1beta/openai/',
            'https://generativelanguage.googleapis.com/v1beta/openai/',
        ),
    ],
)
async def test_only_native_gemini_drops_openai_suffix(completion, provider, root, expected):
    requests = completion(reply('ok'))
    await adapter(base_url=root, custom_llm_provider=provider).invoke_llm(
        None, MockRuntimeModel('gemini-2.5-flash'), []
    )
    assert requests[0]['api_base'] == expected
