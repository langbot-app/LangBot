"""Inbound file messages from the WeCom self-built app adapter."""

from __future__ import annotations

import pytest

import langbot_plugin.api.entities.builtin.platform.events as platform_events
import langbot_plugin.api.entities.builtin.platform.message as platform_message
from langbot.libs.wecom_api.api import WecomClient
from langbot.libs.wecom_api.wecomevent import WecomEvent
from langbot.pkg.platform.adapters.wecom.adapter import WecomAdapter
from langbot.pkg.platform.adapters.wecom.event_converter import WecomEventConverter

FILE_XML = """<xml>
   <ToUserName><![CDATA[corp1]]></ToUserName>
   <FromUserName><![CDATA[USER1]]></FromUserName>
   <CreateTime>1700000000</CreateTime>
   <MsgType><![CDATA[file]]></MsgType>
   <MediaId><![CDATA[MEDIA_ID_1]]></MediaId>
   <FileName><![CDATA[report.pdf]]></FileName>
   <FileSize>1498</FileSize>
   <MsgId>123456789</MsgId>
   <AgentID>1000001</AgentID>
</xml>"""


def file_event() -> WecomEvent:
    return WecomEvent(
        {
            'ToUserName': 'corp1',
            'FromUserName': 'USER1',
            'CreateTime': 1700000000,
            'MsgType': 'file',
            'MediaId': 'MEDIA_ID_1',
            'FileName': 'report.pdf',
            'FileSize': 1498,
            'MsgId': 123456789,
            'AgentID': 1000001,
        }
    )


class StubWecomClient:
    async def get_user_info(self, user_id):
        return {'name': 'Tester', 'alias': 'tester'}

    async def stream_media(self, media_id):
        assert media_id == 'MEDIA_ID_1'
        yield b'%PDF-1.4'


@pytest.mark.asyncio
async def test_get_message_parses_file_metadata() -> None:
    client = object.__new__(WecomClient)

    data = await client.get_message(FILE_XML)

    assert data['MediaId'] == 'MEDIA_ID_1'
    assert data['FileName'] == 'report.pdf'
    assert data['FileSize'] == 1498


@pytest.mark.asyncio
async def test_file_event_becomes_message_received() -> None:
    eba_event = await WecomEventConverter.target2yiri(file_event(), StubWecomClient())

    assert isinstance(eba_event, platform_events.MessageReceivedEvent)
    file_part = next(part for part in eba_event.message_chain if isinstance(part, platform_message.File))
    assert (file_part.id, file_part.name, file_part.size) == ('MEDIA_ID_1', 'report.pdf', 1498)


class HandlerRecordingBot:
    def __init__(self):
        self.handlers = {}

    def on_message(self, msg_type):
        def decorator(handler):
            self.handlers[msg_type] = handler
            return handler

        return decorator


def test_adapter_subscribes_file_handler() -> None:
    adapter = WecomAdapter.model_construct(bot=HandlerRecordingBot(), listeners={})

    adapter._register_native_handlers()

    assert {'text', 'image', 'file'} <= set(adapter.bot.handlers)


@pytest.mark.asyncio
async def test_open_file_stream_reads_media_id() -> None:
    adapter = WecomAdapter.model_construct(bot=StubWecomClient(), listeners={})

    assert [chunk async for chunk in adapter.open_file_stream('MEDIA_ID_1')] == [b'%PDF-1.4']


class _FakeResponse:
    headers = {'Content-Type': 'application/octet-stream'}

    def raise_for_status(self):
        return None

    async def aiter_bytes(self):
        yield b'hello '
        yield b'world'


class _FakeStream:
    async def __aenter__(self):
        return _FakeResponse()

    async def __aexit__(self, *exc):
        return False


class _FakeHTTPClient:
    def __init__(self):
        self.requests = []

    def stream(self, method, url):
        self.requests.append((method, url))
        return _FakeStream()


@pytest.mark.asyncio
async def test_stream_media_requests_media_get(monkeypatch) -> None:
    client = object.__new__(WecomClient)
    client.access_token = 'TOKEN'
    client.base_url = 'https://qyapi.weixin.qq.com/cgi-bin'
    http_client = _FakeHTTPClient()

    class _Context:
        async def __aenter__(self):
            return http_client

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(WecomClient, '_http_client_context', lambda self, **kwargs: _Context())

    chunks = [chunk async for chunk in client.stream_media('MEDIA_ID_1')]

    assert chunks == [b'hello ', b'world']
    assert http_client.requests == [
        ('GET', 'https://qyapi.weixin.qq.com/cgi-bin/media/get?access_token=TOKEN&media_id=MEDIA_ID_1')
    ]
