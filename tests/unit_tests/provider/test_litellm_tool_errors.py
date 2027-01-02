"""Explicit tool refusals must not silently turn a tool request into plain chat."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import litellm
import pytest
from aiohttp import web

from langbot.pkg.i18n import language_scope
from langbot.pkg.provider.modelmgr.errors import RequesterError
from langbot.pkg.provider.modelmgr.requesters.litellmchat import LiteLLMRequester
from tests.unit_tests.provider.test_reasoning_control import _runtime_model


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize(
    'body',
    [
        {'error': {'code': 'unsupported_tools', 'message': 'private diagnostic'}},
        {'error': {'message': 'registry.local/private-model does not support tools'}},
        {'error': 'registry.local/private-model does not support tools'},
        {'error': {'message': "Unsupported parameter: 'tools' is not supported with this model."}},
    ],
)
async def test_explicit_tool_refusal_preserves_the_request_and_explains_the_failure(monkeypatch, stream, body):
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    received = []

    async def refuse(request):
        received.append(await request.json())
        return web.json_response(body, status=400)

    app = web.Application()
    app.router.add_post('/chat/completions', refuse)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    tools = [{'type': 'function', 'function': {'name': 'lookup', 'parameters': {'type': 'object', 'properties': {}}}}]
    host = SimpleNamespace(
        logger=Mock(), tool_mgr=SimpleNamespace(generate_tools_for_openai=AsyncMock(return_value=tools))
    )
    requester = LiteLLMRequester(
        host, {'custom_llm_provider': 'openai', 'base_url': f'http://127.0.0.1:{runner.addresses[0][1]}'}
    )
    try:
        await requester.initialize()
        model = _runtime_model(requester, name='custom-alias')
        model.provider.token_mgr.get_token = lambda: 'fixture'
        with language_scope('zh_Hans'), pytest.raises(RequesterError) as caught:
            if stream:
                [chunk async for chunk in requester.invoke_llm_stream(None, model, [], [Mock()])]
            else:
                await requester.invoke_llm(None, model, [], [Mock()])
    finally:
        await requester.aclose()
        await runner.cleanup()

    assert [request.get('tools') for request in received] == [tools]
    error = caught.value
    assert error.code == 'unsupported_tools'
    assert error.status_code == 400 and not error.retryable
    assert '工具调用' in str(error) and 'private' not in str(error)


@pytest.mark.parametrize('message', ['invalid tools schema', 'model does not support tool_choice', 'tools required'])
def test_invalid_tool_parameters_keep_bad_request(message):
    requester = LiteLLMRequester(Mock(), {})
    with pytest.raises(RequesterError) as caught:
        requester._handle_litellm_error(litellm.BadRequestError(message=message, llm_provider='openai', model='m'))
    assert caught.value.code == 'bad_request'


def test_tool_text_does_not_hide_an_outage_or_a_policy_refusal():
    requester = LiteLLMRequester(Mock(), {})
    message = 'model does not support tools'
    outage = litellm.InternalServerError(message=message, llm_provider='openai', model='m')
    with pytest.raises(RequesterError) as caught:
        requester._handle_litellm_error(outage)
    assert caught.value.code == 'internal_error' and caught.value.retryable

    refusal = litellm.BadRequestError(message=message, llm_provider='openai', model='m')
    refusal.body = {'error': {'code': 'content_policy_violation'}}
    with pytest.raises(RequesterError) as caught:
        requester._handle_litellm_error(refusal)
    assert caught.value.code == 'content_policy'
