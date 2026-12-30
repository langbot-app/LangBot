import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from langbot.pkg.api.application import render_operations as renderer
from langbot.pkg.render import client, service


FIXED = '<main style="height:12000px">{{ content }}</main>'


@pytest.mark.parametrize(
    ('strategy', 'template', 'custom'),
    [
        ('html', '', False),
        ('html', '<article>{{ content_html }}</article>', True),
        ('image', '<article>{{ content_html }}</article>', False),
    ],
)
async def test_bot_reply_is_markdown_not_html(monkeypatch, strategy, template, custom):
    import langbot.pkg.pipeline.pipelinemgr  # noqa: F401
    from langbot.pkg.message_policy import schema
    from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

    monkeypatch.setattr(service, 'connection', AsyncMock(return_value=(object(), None)))
    request = AsyncMock(return_value=(b'png', 800, 32))
    monkeypatch.setattr(service, 'request', request)
    policy = schema.neutral_policy()
    policy['output']['message-conversion'].update(strategy=strategy, template=template, threshold=0)
    guard = MessagePolicyRuntime(SimpleNamespace(logger=Mock()), policy)
    await guard.process_long_text(
        SimpleNamespace(_execution_context=None), MessageChain([Plain(text='**标题**\n\n- 第一项\n- <b>第二项</b>')])
    )
    document = request.await_args.args[1]
    assert '<strong>标题</strong>' in document and '<li>第一项</li>' in document
    assert '&lt;b&gt;第二项&lt;/b&gt;' in document and '<b>' not in document
    assert ('<article>' if custom else '<style>') in document


@pytest.fixture
def oversized(monkeypatch):
    calls = []

    def screenshot(request):
        body = json.loads(request.content)
        assert 'height:12000px' in body['html']
        calls.append(body)
        return httpx.Response(413)

    make_client = httpx.AsyncClient
    monkeypatch.setattr(
        client.httpx, 'AsyncClient', lambda **kw: make_client(transport=httpx.MockTransport(screenshot), **kw)
    )
    monkeypatch.setattr(service, 'connection', AsyncMock(return_value=(client.Endpoint('http://renderer', ''), None)))
    return calls


async def test_fixed_html_api_reports_budget_without_splitting(oversized):
    from langbot.pkg.api.application.errors import error_from_exception

    with pytest.raises(client.RenderError) as caught:
        await renderer.render(None, None, renderer.Html(html='abcd', template=FIXED, width=1000))
    error = error_from_exception(caught.value)
    assert (error.code, error.status_code) == ('too_large', 413)
    assert '8,000,000 pixels' in error.message and '8,000 CSS px' in error.message
    assert [page['device_scale_factor'] for page in oversized] == [2, 1]


@pytest.mark.parametrize('pil_fails', [False, True])
async def test_fixed_template_message_fallback(oversized, pil_fails, monkeypatch):
    import langbot.pkg.pipeline.pipelinemgr  # noqa: F401
    from langbot.pkg.message_policy import schema
    from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
    from langbot_plugin.api.entities.builtin.platform.message import Image, MessageChain, Plain

    app = SimpleNamespace(logger=Mock())
    policy = schema.neutral_policy()
    policy['output']['message-conversion'].update(
        strategy='html', threshold=0, template=FIXED, **{'font-path': 'DejaVuSans.ttf'}
    )
    guard = MessagePolicyRuntime(app, policy)
    record = AsyncMock()
    monkeypatch.setattr(guard, 'record_output', record)
    if pil_fails:
        monkeypatch.setattr(service, 'pil', Mock(side_effect=OSError('no font')))
    chain = MessageChain([Plain(text='abcd')])
    result = await guard.process_long_text(SimpleNamespace(_execution_context=None), chain)
    if pil_fails:
        assert result is chain
    else:
        assert isinstance(result[0], Image)
    assert [page['device_scale_factor'] for page in oversized] == [2, 1, 1, 1]
    assert oversized[-1]['html'] == '<main style="height:12000px">a</main>'
    record.assert_awaited_once()
    (event,) = record.await_args.args[1]
    assert event['kind'] == 'too_large' and '10,000 CSS px' in event['reason']


async def test_workflow_replies_with_original_when_pil_fails(oversized, monkeypatch):
    from langbot.pkg.workflow.flow import execute_flow

    ap = SimpleNamespace(logger=Mock())
    sent = []
    monkeypatch.setattr(service, 'pil', Mock(side_effect=OSError('no font')))

    async def api(action, args, message):
        if action == 'reply_message':
            sent.extend(args['message_chain'])
            return {}
        assert args['operation_id'] == 'render.convert'
        return {'ok': True, 'result': await renderer.convert(ap, None, renderer.Conversion(**args['arguments']))}

    graph = {
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {'type': 'message'}},
            {'id': 'card', 'type': 'convert', 'config': {'mode': 'html', 'input': 'abcd', 'template': FIXED}},
            {'id': 'reply', 'type': 'reply', 'config': {'content': [{'type': 'image', 'ref': '{{ card.image }}'}]}},
        ],
        'edges': [{'from': 'start', 'to': 'card'}, {'from': 'card', 'to': 'reply'}],
    }
    steps, error = await execute_flow(
        graph,
        {},
        ap=ap,
        runtime=SimpleNamespace(api=api),
        memory={},
        save_memory=None,
        history=[],
        models=[],
        targets=[],
    )
    assert not error
    assert steps[1]['outputs']['code'] == 'too_large'
    assert '10,000 CSS px' in steps[1]['outputs']['reason']
    assert len(sent) == 1 and sent[0]['text'] == 'abcd'


async def test_message_reduces_scale_then_reflows_without_losing_content(monkeypatch):
    monkeypatch.setattr(service, 'connection', AsyncMock(return_value=(object(), None)))
    calls = []

    async def screenshot(endpoint, document, width, fmt, *, dsf):
        calls.append((document, dsf))
        if len(document) > 2:
            raise renderer.RenderError('too_large', 413)
        return document.encode(), width, 20

    monkeypatch.setattr(service, 'request', screenshot)
    text = 'abcd'
    pages = await service.pictures(None, None, text, service.Card(template='{{ content }}'), message=True)
    assert calls == [('abcd', 2), ('abcd', 1), ('ab', 1), ('cd', 1)]
    assert b''.join(page[0] for page in pages) == text.encode()
