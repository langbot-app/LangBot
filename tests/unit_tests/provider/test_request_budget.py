"""A negotiated bound is applied to the prepared attempt, not to the Runner's earlier estimate."""

from unittest.mock import AsyncMock, Mock, patch
import copy
import json

import httpx
import pytest
from aiohttp import web
from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message

from langbot.pkg.provider.modelmgr import reasoning, requester
from langbot.pkg.provider.modelmgr.errors import RequesterError
from langbot.pkg.provider.modelmgr.request_budget import MARKER, RequestBudget
from langbot.pkg.provider.modelmgr.requesters.codex import CodexRequester
from langbot.pkg.provider.modelmgr.requesters.litellmchat import _LeasedHTTPHandler
from langbot.pkg.rag.knowledge import vision
from tests.unit_tests.provider.test_reasoning_control import _requester, _runtime_model


def _host(provider, name):
    adapter = _requester(provider)
    model = _runtime_model(adapter, name=name)
    model.provider.token_mgr.get_token = Mock(return_value='test-token')
    model.provider = requester.RuntimeProvider(
        model.execution_context, model.provider.provider_entity, model.provider.token_mgr, adapter
    )
    model.provider._record_call = AsyncMock()
    return model, adapter


async def _call(model, messages, extra, *, stream=False):
    kwargs = dict(
        query=None, model=model, messages=messages, extra_args=extra, execution_context=model.execution_context
    )
    if stream:
        return [chunk async for chunk in model.provider.invoke_llm_stream(**kwargs)]
    return await model.provider.invoke_llm(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
async def test_actual_openai_wire_cap_and_post_injection_fit(stream, monkeypatch):
    """Real HTTP with local server: count and wire see the same image/tools, or no request at all."""
    bodies, counted = [], []
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')

    async def serve(request):
        body = await request.json()
        bodies.append(body)
        common = {'id': 'test', 'model': 'gpt-4o', 'created': 1}
        if body.get('stream'):
            chunk = {
                **common,
                'object': 'chat.completion.chunk',
                'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
            }
            return web.Response(
                text='data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n', content_type='text/event-stream'
            )
        return web.json_response(
            {
                **common,
                'object': 'chat.completion',
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
            }
        )

    app = web.Application()
    app.router.add_post('/v1/chat/completions', serve)
    server = web.AppRunner(app)
    await server.setup()
    site = web.TCPSite(server, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    model, adapter = _host('openai', 'gpt-4o')
    adapter.requester_cfg['base_url'] = f'http://127.0.0.1:{port}/v1'
    await adapter.initialize()
    try:
        # Cost oracle is controlled; HTTP bodies and the real host/provider conversion are not mocked.
        def counter(**kwargs):
            counted.append(copy.deepcopy(kwargs))
            return 13 if any(isinstance(m.get('content'), list) for m in kwargs['messages']) else 4

        model.model_entity.context_length = 40
        model.model_entity.extra_args = {'max_completion_tokens': 9, 'extra_body': {'max_tokens': 32}}
        extra = {
            MARKER: {'window_tokens': 200, 'max_output_tokens': 17},
            'max_tokens': 20,
            'tools': [{'type': 'function', 'function': {'name': 'f', 'parameters': {'type': 'object'}}}],
        }
        messages = [
            Message(
                role='user',
                content=[
                    ContentElement.from_text('my question'),
                    ContentElement.from_image_base64('data:image/png;base64,AAAA'),
                ],
            )
        ]
        with patch('litellm.token_counter', new=counter):
            await _call(model, messages, extra, stream=stream)
            assert len(bodies) == 1 and MARKER not in str(bodies[0])
            assert bodies[0]['max_completion_tokens'] == 9 and 'max_tokens' not in bodies[0]
            assert bodies[0]['messages'] == counted[-1]['messages']
            assert bodies[0]['tools'] == counted[-1]['tools']
            model.model_entity.context_length = 21  # text alone fit; new image pushes 13+9 above W.
            with pytest.raises(RequesterError, match='tokens exceed the context window'):
                await _call(model, messages, extra, stream=stream)
            assert len(bodies) == 1
        assert model.model_entity.extra_args['extra_body'] == {'max_tokens': 32}
    finally:
        await adapter.aclose()
        await server.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize('native_location', ['top_level', 'extra_body'])
async def test_real_anthropic_body_preserves_thinking_and_lower_cap(native_location):
    bodies = []

    async def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                'id': 'msg',
                'type': 'message',
                'role': 'assistant',
                'model': 'claude-sonnet-4-5',
                'content': [{'type': 'text', 'text': 'ok'}],
                'stop_reason': 'end_turn',
                'usage': {'input_tokens': 1, 'output_tokens': 1},
            },
        )

    model, adapter = _host('anthropic', 'claude-sonnet-4-5')
    model.model_entity.extra_args = {'max_tokens': 4000}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        args = {
            'client': _LeasedHTTPHandler(client, 10),
            'reasoning_config': {'budget_tokens': 1024},
            MARKER: {'window_tokens': 8000, 'max_output_tokens': 2048},
        }
        with patch('litellm.token_counter', return_value=40):
            await _call(model, [Message(role='user', content='test')], args)
            assert bodies[0]['max_tokens'] == 2048 and bodies[0]['thinking']['budget_tokens'] == 1024
            assert MARKER not in str(bodies[0])
            args[MARKER]['max_output_tokens'] = 1024
            with pytest.raises(RequesterError, match='thinking budget'):
                await _call(model, [], args)
            args['reasoning_config'] = {'level': 'high'}
            with pytest.raises(RequesterError, match='reasoning effort'):
                await _call(model, [], args)
        assert len(bodies) == 1

        # The selected level is provider_default (normal Runner wire). A legacy
        # raw thinking configuration remains effective under that override.
        model.model_entity.context_length = 8192
        native = {'thinking': {'type': 'enabled', 'budget_tokens': 4096}}
        model.model_entity.extra_args = {
            'max_tokens': 6144,
            **(native if native_location == 'top_level' else {'extra_body': native}),
        }
        hints = adapter.request_budget_hints(model)
        assert hints['max_output_tokens'] == 6144 and hints['min_output_tokens'] == 4097
        assert hints['min_output_tokens_by_reasoning_level'] == {'provider_default': 4097}
        scoped = reasoning.model_with_reasoning_level(model, 'provider_default')
        assert model.reasoning_config_override is None
        args = {
            'client': _LeasedHTTPHandler(client, 10),
            MARKER: {
                'window_tokens': 8192,
                'max_output_tokens': max(2048, hints['min_output_tokens_by_reasoning_level']['provider_default']),
            },
        }
        with patch('litellm.token_counter', return_value=40):
            await _call(scoped, [Message(role='user', content='test')], args)
            assert bodies[-1]['max_tokens'] == 4097 and bodies[-1]['thinking']['budget_tokens'] == 4096
            args[MARKER]['max_output_tokens'] = 4096
            with pytest.raises(RequesterError, match='thinking budget'):
                await _call(scoped, [Message(role='user', content='test')], args)
        assert len(bodies) == 2
        model.model_entity.extra_args = {
            'max_tokens': 6144,
            **native,
            'extra_body': {'thinking': {'type': 'enabled', 'budget_tokens': 3072}},
        }
        assert adapter.request_budget_hints(model)['min_output_tokens_by_reasoning_level'] == {}
        args[MARKER]['max_output_tokens'] = 4097
        with pytest.raises(RequesterError, match='Conflicting Anthropic thinking controls'):
            await _call(scoped, [Message(role='user', content='test')], args)
        assert len(bodies) == 2

        # The same model can select a named effort without raw conflicting args.
        # The model's persisted normalized reasoning is different from the
        # Runner's request-local provider_default or selected 'high'.
        model.model_entity.reasoning_config = {'level': 'enabled', 'budget_tokens': 3072}
        model.model_entity.extra_args = {'max_tokens': 6144}
        hints = adapter.request_budget_hints(model)
        assert hints['min_output_tokens'] == 3073
        levels = hints['min_output_tokens_by_reasoning_level']
        assert levels['provider_default'] == 1 and levels['high'] > 1
        scoped = reasoning.model_with_reasoning_level(model, 'high')
        args[MARKER]['max_output_tokens'] = levels['high']
        with patch('litellm.token_counter', return_value=40):
            await _call(scoped, [Message(role='user', content='test')], args)
        assert bodies[-1]['max_tokens'] == levels['high']
        assert bodies[-1]['thinking']['budget_tokens'] == levels['high'] - 1
        assert model.reasoning_config_override is None
        assert model.model_entity.reasoning_config == {'level': 'enabled', 'budget_tokens': 3072}
        model.model_entity.extra_args = {'max_tokens': 2048}
        assert 'high' not in adapter.request_budget_hints(model)['min_output_tokens_by_reasoning_level']


@pytest.mark.parametrize(
    'values',
    [
        None,
        {'window_tokens': 30},
        {'window_tokens': True, 'max_output_tokens': 1},
        {'window_tokens': 1, 'max_output_tokens': 2},
        {'window_tokens': 5, 'max_output_tokens': 1, 'max_injection_tokens': -1},
    ],
)
def test_invalid_budget_does_not_disable_guard(values):
    model, _ = _host('openai', 'gpt-4o')
    with pytest.raises(RequesterError):
        RequestBudget.from_call(model, {MARKER: values})


@pytest.mark.asyncio
async def test_legacy_and_unsupported_do_not_forward_marker(runtime_provider, runtime_llm_model):
    assert CodexRequester.request_budget_hints(None, runtime_llm_model) == {}
    assert runtime_provider.requester.request_budget_hints(runtime_llm_model) == {}
    with patch.object(runtime_provider.requester, 'invoke_llm', new=AsyncMock()) as invoke:
        with pytest.raises(RequesterError, match='does not support request budgets'):
            await _call(runtime_llm_model, [], {MARKER: {'window_tokens': 64, 'max_output_tokens': 8}})
        invoke.assert_not_awaited()
    adapter = _requester('openai')
    model = _runtime_model(adapter, name='gpt-4o')
    model.provider.token_mgr.get_token = Mock(return_value='foo')
    with patch.object(adapter, '_count_prepared', new=AsyncMock()) as count:
        args = await adapter._build_completion_args(model, [], extra_args={'max_tokens': 19})
        assert args['max_tokens'] == 19 and MARKER not in args
        count.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('allowance', 'wanted'),
    [(0, []), (7, ['first', 'imgA', 'notice']), (20, ['first', 'imgA', 'second', 'imgB', 'notice'])],
)
async def test_shared_optional_allowance_preserves_whole_ranked_units(allowance, wanted):
    original = [Message(role='tool', tool_call_id='keep', content='verbatim')]
    parts = [
        [ContentElement.from_text(x) for x in pair] for pair in [['first', 'imgA'], ['second', 'imgB'], ['notice']]
    ]
    weights = {'first': 2, 'imgA': 4, 'second': 2, 'imgB': 5, 'notice': 1}

    async def count(messages):
        return 55 + sum(weights[x.text] for m in messages[1:] for x in m.content)

    result = await vision._fit_parts(original, parts, (RequestBudget(100, 20, allowance), count))
    assert result[0] is original[0] and len(original) == 1
    assert ([c.text for c in result[-1].content] if len(result) > 1 else []) == wanted


@pytest.mark.asyncio
async def test_exhausted_window_never_prunes_base_or_injects():
    base = [Message(role='user', content='protected')]
    output = await vision._fit_parts(
        base, [[ContentElement.from_text('extra')]], (RequestBudget(100, 20, 10000), AsyncMock(return_value=81))
    )
    assert output is base


@pytest.mark.asyncio
async def test_model_output_ceiling_and_inputs_beyond_count_contract():
    model, adapter = _host('openai', 'gpt-4o')
    model.model_entity.context_length = '4000'
    with patch.object(adapter, '_safe_model_info', return_value={'max_output_tokens': 64}):
        assert adapter.request_budget_hints(model) == {'request_budget_supported': True, 'max_output_tokens': 64}
        budget = RequestBudget.from_call(model, {MARKER: {'window_tokens': 8000, 'max_output_tokens': 256}})
        assert budget.window_tokens == 4000
        args = {'model': adapter._build_litellm_model_name('gpt-4o')}
        assert adapter._bound_completion_output(model, args, budget) == 64
        assert args['max_tokens'] == 64
        for shape in ({'extra_body': {'messages': []}}, {'response_format': {'type': 'json_schema'}}):
            with pytest.raises(RequesterError, match='overridden request shape'):
                adapter._bound_completion_output(model, {**args, **shape}, budget)
            model.model_entity.extra_args = shape
            assert adapter.request_budget_hints(model) == {}
            model.model_entity.extra_args = {}
