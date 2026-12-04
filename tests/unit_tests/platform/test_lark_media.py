"""Inbound Feishu videos and large files are deferred and streamed on demand."""

from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import lark_oapi
import pytest
from lark_oapi.api.im.v1 import EventMessage
from lark_oapi.core.token.manager import TokenManager

from langbot.pkg.agent.runner.input_media import render_input
from langbot.pkg.platform import lark_resource
from langbot.pkg.platform.adapters.lark.adapter import LarkAdapter
from langbot.pkg.platform.adapters.lark.event_converter import LarkEventConverter
from langbot.pkg.platform.adapters.lark.message_converter import LarkMessageConverter
from langbot.pkg.platform.sources.lark import LarkAdapter as LegacyLarkAdapter
from langbot.pkg.platform.sources.lark import LarkEventConverter as LegacyEventConverter
from langbot.pkg.platform.sources.lark import LarkMessageConverter as LegacyConverter
from langbot_plugin.api.entities.builtin.platform import message as platform_message

VIDEO = {'file_key': 'file_v3_a-b', 'image_key': 'img_v3_x', 'file_name': 'clip.mp4', 'duration': 136000}


def _message(message_type='media', content=None, message_id='om_1'):
    return EventMessage(
        {
            'message_id': message_id,
            'message_type': message_type,
            'create_time': '1700000000000',
            'content': json.dumps(content or VIDEO),
        }
    )


@contextlib.asynccontextmanager
async def _feishu(body=b'', *, status=200, headers=None, declared=None, delay_close=False):
    """A real local HTTP server in place of the Feishu open platform."""
    requests = []

    async def serve(reader, writer):
        head = await reader.readuntil(b'\r\n\r\n')
        requests.append(head.decode())
        lines = [f'HTTP/1.1 {status} X', 'Connection: close']
        if declared is not False:
            lines.append(f'Content-Length: {len(body) if declared is None else declared}')
        for key, value in (headers or {'Content-Disposition': 'attachment'}).items():
            lines.append(f'{key}: {value}')
        with contextlib.suppress(ConnectionError):
            writer.write(('\r\n'.join(lines) + '\r\n\r\n').encode() + body)
            await writer.drain()
            writer.close()

    server = await asyncio.start_server(serve, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield f'http://127.0.0.1:{port}', requests


def _client(domain, *, isv=False):
    builder = lark_oapi.Client.builder().app_id('a').app_secret('s').domain(domain)
    return (builder.app_type(lark_oapi.AppType.ISV) if isv else builder).build()


@pytest.fixture(autouse=True)
def token(monkeypatch):
    monkeypatch.setattr(TokenManager, 'get_self_tenant_token', staticmethod(lambda config: 't-self'))


@pytest.mark.asyncio
@pytest.mark.parametrize('converter', [LarkMessageConverter, LegacyConverter])
async def test_video_becomes_a_file_without_downloading(converter):
    chain = await converter.target2yiri(_message(), object())

    rendered = render_input(chain, include_quotes=True)
    assert rendered.text == '[attachment att-1: file clip.mp4]'
    component = rendered.media[0].component
    assert lark_resource.LarkResource.decode(component.id) == lark_resource.LarkResource('om_1', 'file_v3_a-b')
    assert not (component.base64 or component.path or component.url)
    assert rendered.media[0].mime_type == 'video/mp4'


@pytest.mark.asyncio
@pytest.mark.parametrize('converter', [LarkMessageConverter, LegacyConverter])
async def test_rich_text_video_keeps_the_text(converter):
    post = {'title': '', 'content': [[{'tag': 'text', 'text': 'review'}, {'tag': 'media', 'file_key': 'file_1'}]]}
    rendered = render_input(await converter.target2yiri(_message('post', post), object()), include_quotes=True)
    assert rendered.text == 'review[attachment att-1: file video.mp4]'


@pytest.mark.asyncio
@pytest.mark.parametrize('key', ['', '../x', 'a:b', 'a/b'])
async def test_invalid_file_key_is_not_addressable(key):
    chain = await LarkMessageConverter.target2yiri(_message(content={**VIDEO, 'file_key': key}), object())
    assert not any(isinstance(item, platform_message.File) for item in chain)
    assert '[File clip.mp4: not available]' in str(chain)


@pytest.mark.asyncio
@pytest.mark.parametrize('converter', [LarkMessageConverter, LegacyConverter])
async def test_small_file_is_still_inlined(converter):
    async with _feishu(b'small') as (domain, requests):
        message = _message('file', {'file_key': 'file_1', 'file_name': 'a.pdf'})
        chain = await converter.target2yiri(message, _client(domain))
    item = next(item for item in chain if isinstance(item, platform_message.File))
    assert (item.id, item.size, item.base64) == ('file_1', 5, 'data:application/pdf;base64,c21hbGw=')
    assert 'GET /open-apis/im/v1/messages/om_1/resources/file_1?type=file ' in requests[0]
    assert 'authorization: bearer t-self' in requests[0].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize('converter', [LarkMessageConverter, LegacyConverter])
@pytest.mark.parametrize('failure', ['large', 'large-chunked', 'http', 'json', 'truncated'])
async def test_unreadable_file_keeps_the_message(converter, failure, monkeypatch):
    monkeypatch.setattr(lark_resource, 'MAX_INLINE_FILE_BYTES', 4)
    options = {
        'large': dict(body=b'x' * 64),
        'large-chunked': dict(body=b'x' * 64, declared=False),
        'http': dict(body=b'{"code":234037,"msg":"too big"}', status=400),
        'json': dict(body=b'{"code":1,"msg":"x"}', headers={'Content-Type': 'application/json'}),
        'truncated': dict(body=b'x', declared=3),
    }[failure]
    async with _feishu(**options) as (domain, _):
        message = _message('file', {'file_key': 'file_1', 'file_name': 'a.bin'})
        chain = await converter.target2yiri(message, _client(domain))
    item = next(item for item in chain if isinstance(item, platform_message.File))
    assert lark_resource.LarkResource.decode(item.id) and not item.base64


@pytest.mark.asyncio
async def test_stream_reports_the_platform_code_without_credentials():
    async with _feishu(b'{"code":234037,"msg":"secret"}', status=400) as (domain, _):
        with pytest.raises(lark_resource.LarkResourceError) as error:
            async for _chunk in lark_resource.stream_resource(
                _client(domain), lark_resource.LarkResource('om_1', 'file_1')
            ):
                pass
    assert str(error.value) == 'HTTP 400 (code 234037)'


@pytest.mark.asyncio
async def test_quoted_video_is_attached_once_with_its_own_message_id():
    item = SimpleNamespace(
        message_id='om_video', msg_type='media', body=SimpleNamespace(content=json.dumps(VIDEO)), create_time='1'
    )
    response = SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[item]))
    client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(aget=AsyncMock(return_value=response))))
    )

    def event():
        message = _message('text', {'text': 'review it'}, 'om_reply')
        message.parent_id, message.chat_type = 'om_video', 'p2p'
        sender = SimpleNamespace(sender_id=SimpleNamespace(open_id='ou', union_id='on'))
        return SimpleNamespace(
            header=SimpleNamespace(tenant_key='tenant1'), event=SimpleNamespace(message=message, sender=sender)
        )

    for converted in (
        await LarkEventConverter.message_to_eba(event(), client),
        await LegacyEventConverter.target2yiri(event(), client),
    ):
        media = render_input(converted.message_chain, include_quotes=True).media
        assert [lark_resource.LarkResource.decode(m.component.id) for m in media] == [
            lark_resource.LarkResource('om_video', 'file_v3_a-b', 'tenant1')
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize('adapter_class', [LarkAdapter, LegacyLarkAdapter])
@pytest.mark.parametrize('app_type', ['self', 'isv'])
async def test_adapter_streams_with_the_right_tenant(adapter_class, app_type):
    async with _feishu(b'video-bytes') as (domain, requests):
        adapter = SimpleNamespace(
            config={'app_type': app_type},
            api_client=_client(domain, isv=app_type == 'isv'),
            get_tenant_access_token=lambda tenant: f't-{tenant}',
        )
        file_id = lark_resource.LarkResource('om_1', 'file_1', 'tenant1').encode()
        data = b''.join([c async for c in adapter_class.open_file_stream(adapter, file_id)])
        with pytest.raises(lark_resource.LarkResourceError):
            async for _chunk in adapter_class.open_file_stream(adapter, 'file_1'):
                pass
    assert data == b'video-bytes'
    expected = 't-tenant1' if app_type == 'isv' else 't-self'
    assert f'authorization: bearer {expected}' in requests[0].lower()


@pytest.mark.asyncio
async def test_store_app_without_a_tenant_never_uses_another_token():
    with pytest.raises(lark_resource.LarkResourceError, match='tenant access token'):
        async for _chunk in lark_resource.stream_resource(
            _client('http://127.0.0.1:9', isv=True), lark_resource.LarkResource('om_1', 'file_1')
        ):
            pass
