"""Outbound media URLs in Lark messages are validated before the server fetches them."""

from __future__ import annotations

import asyncio
import socket
from unittest.mock import AsyncMock

import pytest

import langbot.pkg.platform.adapters.lark.message_converter as message_converter
from langbot.pkg.utils.outbound_url import UnsafeOutboundUrlError
from langbot_plugin.api.entities.builtin.platform import message as platform_message


def _forbid_client_session(monkeypatch):
    session_calls = []

    def factory(*args, **kwargs):
        session_calls.append((args, kwargs))
        raise AssertionError('no HTTP session should be created for an unsafe URL')

    monkeypatch.setattr(message_converter.aiohttp, 'ClientSession', factory)
    return session_calls


def _spy_guard(monkeypatch):
    calls = []
    real_guard = message_converter.assert_safe_outbound_url

    def guard(url, **kwargs):
        calls.append(url)
        return real_guard(url, **kwargs)

    monkeypatch.setattr(message_converter, 'assert_safe_outbound_url', guard)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'url',
    [
        'http://127.0.0.1:8080/secret.png',
        'http://169.254.169.254/latest/meta-data/',
        'http://100.64.0.1/internal',
    ],
)
async def test_private_literal_urls_are_rejected_without_request(monkeypatch, url):
    calls = _spy_guard(monkeypatch)
    session_calls = _forbid_client_session(monkeypatch)
    file_component = platform_message.File(url=url, name='secret.txt')
    assert await message_converter.LarkMessageConverter._get_component_bytes(file_component) is None
    assert calls == [url]
    assert session_calls == []


@pytest.mark.asyncio
async def test_hostname_resolving_to_private_address_is_rejected(monkeypatch):
    calls = _spy_guard(monkeypatch)
    session_calls = _forbid_client_session(monkeypatch)
    monkeypatch.setattr(
        'langbot.pkg.utils.outbound_url.socket.getaddrinfo',
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.5', 80))],
    )
    url = 'http://internal.example/secret.txt'
    component = platform_message.File(url=url, name='secret.txt')
    assert await message_converter.LarkMessageConverter._get_component_bytes(component) is None
    assert calls == [url]
    assert session_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('url', ['http://[::1', 'http://example.com:99999/x.png'])
async def test_malformed_urls_are_skipped_without_request(monkeypatch, url):
    calls = _spy_guard(monkeypatch)
    session_calls = _forbid_client_session(monkeypatch)
    component = platform_message.File(url=url, name='x.png')
    assert await message_converter.LarkMessageConverter._get_component_bytes(component) is None
    assert calls == [url]
    assert session_calls == []


@pytest.mark.asyncio
async def test_malformed_markdown_image_url_is_skipped(monkeypatch):
    calls = _spy_guard(monkeypatch)
    session_calls = _forbid_client_session(monkeypatch)
    upload = AsyncMock(return_value='img-key')
    monkeypatch.setattr(message_converter.LegacyLarkMessageConverter, 'upload_image_to_lark', upload)
    chain = platform_message.MessageChain([platform_message.Plain(text='hello ![x](http://[::1)')])
    elements, media = await message_converter.LarkMessageConverter.yiri2target(chain, None)
    assert media == []
    upload.assert_not_awaited()
    assert calls == ['http://[::1']
    assert session_calls == []
    assert elements == [[{'tag': 'md', 'text': 'hello'}]]


@pytest.mark.asyncio
async def test_public_resolver_rejects_private_addresses(monkeypatch):
    resolver = message_converter._PublicResolver()

    async def resolve(host, port=0, family=0):
        return [
            {
                'hostname': host,
                'host': '127.0.0.1',
                'port': port,
                'family': socket.AF_INET,
                'proto': socket.IPPROTO_TCP,
                'flags': socket.AI_NUMERICHOST,
            }
        ]

    monkeypatch.setattr(resolver._resolver, 'resolve', resolve)
    with pytest.raises(UnsafeOutboundUrlError):
        await resolver.resolve('example.test', 443)
    await resolver.close()


@pytest.mark.asyncio
async def test_public_resolver_allows_public_addresses(monkeypatch):
    resolver = message_converter._PublicResolver()

    async def resolve(host, port=0, family=0):
        return [
            {
                'hostname': host,
                'host': '93.184.216.34',
                'port': port,
                'family': socket.AF_INET,
                'proto': socket.IPPROTO_TCP,
                'flags': socket.AI_NUMERICHOST,
            }
        ]

    monkeypatch.setattr(resolver._resolver, 'resolve', resolve)
    found = await resolver.resolve('example.test', 443)
    assert found[0]['host'] == '93.184.216.34'
    await resolver.close()


@pytest.mark.asyncio
async def test_connect_time_resolver_blocks_hostname_resolving_to_loopback(monkeypatch):
    hits = []

    async def handle(reader, writer):
        hits.append(await reader.readline())
        writer.close()

    server = await asyncio.start_server(handle, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    # Even if the pre-fetch guard is bypassed, the connector must refuse loopback.
    monkeypatch.setattr(message_converter, 'assert_safe_outbound_url', lambda url: url)
    try:
        data = await message_converter.LarkMessageConverter._get_component_bytes(
            platform_message.File(url=f'http://localhost:{port}/x.bin', name='x.bin')
        )
    finally:
        server.close()
        await server.wait_closed()
    assert data is None
    assert hits == []


class _FakeContent:
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks
        self.yielded = 0

    async def iter_chunked(self, size: int):
        for chunk in self._chunks:
            self.yielded += 1
            yield chunk


class _FakeResponse:
    def __init__(self, status: int, *, headers: dict[str, str] | None = None, chunks: list[bytes] | None = None):
        self.status = status
        self.headers = headers or {}
        self.content = _FakeContent(chunks or [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse], requests: list[tuple[str, bool]]):
        self._responses = list(responses)
        self._requests = requests
        self._connector = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        if self._connector is not None:
            await self._connector.close()
        return False

    def get(self, url: str, *, allow_redirects: bool = True):
        self._requests.append((url, allow_redirects))
        return self._responses.pop(0)


def _install_session(monkeypatch, responses: list[_FakeResponse]):
    requests: list[tuple[str, bool]] = []

    def factory(*args, **kwargs):
        session = _FakeSession(responses, requests)
        session._connector = kwargs.get('connector')
        return session

    monkeypatch.setattr(message_converter.aiohttp, 'ClientSession', factory)
    return requests


@pytest.mark.asyncio
async def test_redirect_to_private_destination_is_rejected(monkeypatch):
    requests = _install_session(
        monkeypatch,
        [_FakeResponse(302, headers={'Location': 'http://169.254.169.254/latest/meta-data/'})],
    )
    component = platform_message.File(url='https://93.184.216.34/image.png', name='image.png')
    assert await message_converter.LarkMessageConverter._get_component_bytes(component) is None
    assert requests == [('https://93.184.216.34/image.png', False)]


@pytest.mark.asyncio
async def test_redirect_to_hostname_resolving_private_is_rejected(monkeypatch):
    requests = _install_session(
        monkeypatch,
        [_FakeResponse(302, headers={'Location': 'http://internal.example/secret.txt'})],
    )
    monkeypatch.setattr(
        'langbot.pkg.utils.outbound_url.socket.getaddrinfo',
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.5', 80))],
    )
    component = platform_message.File(url='https://93.184.216.34/image.png', name='image.png')
    assert await message_converter.LarkMessageConverter._get_component_bytes(component) is None
    assert requests == [('https://93.184.216.34/image.png', False)]


@pytest.mark.asyncio
async def test_relative_redirect_location_is_resolved(monkeypatch):
    requests = _install_session(
        monkeypatch,
        [
            _FakeResponse(302, headers={'Location': '/final.png'}),
            _FakeResponse(200, headers={'Content-Type': 'image/png'}, chunks=[b'ok']),
        ],
    )
    component = platform_message.File(url='https://93.184.216.34/start.png', name='image.png')
    assert await message_converter.LarkMessageConverter._get_component_bytes(component) == b'ok'
    assert requests == [
        ('https://93.184.216.34/start.png', False),
        ('https://93.184.216.34/final.png', False),
    ]


@pytest.mark.asyncio
async def test_redirect_limit_is_enforced(monkeypatch):
    responses = [_FakeResponse(302, headers={'Location': 'https://93.184.216.34/next.png'}) for _ in range(7)]
    requests = _install_session(monkeypatch, responses)
    component = platform_message.File(url='https://93.184.216.34/start.png', name='image.png')
    assert await message_converter.LarkMessageConverter._get_component_bytes(component) is None
    assert len(requests) == 6
    assert all(allow_redirects is False for _, allow_redirects in requests)


@pytest.mark.asyncio
async def test_oversized_response_is_rejected(monkeypatch):
    monkeypatch.setattr(message_converter, '_MAX_LARK_MEDIA_BYTES', 4)
    response = _FakeResponse(200, headers={'Content-Type': 'application/octet-stream'}, chunks=[b'ab'] * 50)
    _install_session(monkeypatch, [response])
    component = platform_message.File(url='https://93.184.216.34/big.bin', name='big.bin')
    assert await message_converter.LarkMessageConverter._get_component_bytes(component) is None
    # Read stops as soon as the limit is crossed (3 chunks = 6 bytes > 4), not after buffering everything.
    assert response.content.yielded == 3


@pytest.mark.asyncio
async def test_overall_timeout_is_enforced(monkeypatch):
    monkeypatch.setattr(message_converter, '_LARK_MEDIA_TIMEOUT_SECONDS', 0.05)

    class SlowResponse:
        status = 200
        headers = {}

        async def __aenter__(self):
            await asyncio.sleep(5)
            return self

        async def __aexit__(self, *args):
            return False

    class SlowSession:
        def __init__(self, *args, **kwargs):
            self._connector = kwargs.get('connector')

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            if self._connector is not None and not self._connector.closed:
                await self._connector.close()
            return False

        def get(self, url: str, **kwargs):
            return SlowResponse()

    monkeypatch.setattr(message_converter.aiohttp, 'ClientSession', SlowSession)
    component = platform_message.File(url='https://93.184.216.34/slow.png', name='slow.png')
    assert await asyncio.wait_for(message_converter.LarkMessageConverter._get_component_bytes(component), 2) is None


@pytest.mark.asyncio
async def test_public_url_is_fetched_with_bounded_read(monkeypatch):
    requests = _install_session(
        monkeypatch,
        [
            _FakeResponse(302, headers={'Location': 'https://93.184.216.34/final.png'}),
            _FakeResponse(200, headers={'Content-Type': 'image/png'}, chunks=[b'ab', b'cd']),
        ],
    )
    component = platform_message.File(url='https://93.184.216.34/start.png', name='image.png')
    assert await message_converter.LarkMessageConverter._get_component_bytes(component) == b'abcd'
    assert requests == [
        ('https://93.184.216.34/start.png', False),
        ('https://93.184.216.34/final.png', False),
    ]


@pytest.mark.asyncio
async def test_markdown_image_with_private_url_is_skipped(monkeypatch):
    calls = _spy_guard(monkeypatch)
    session_calls = _forbid_client_session(monkeypatch)
    upload = AsyncMock(return_value='img-key')
    monkeypatch.setattr(message_converter.LegacyLarkMessageConverter, 'upload_image_to_lark', upload)
    chain = platform_message.MessageChain([platform_message.Plain(text='hello ![x](http://127.0.0.1/a.png)')])
    elements, media = await message_converter.LarkMessageConverter.yiri2target(chain, None)
    assert media == []
    upload.assert_not_awaited()
    assert calls == ['http://127.0.0.1/a.png']
    assert session_calls == []
    assert elements == [[{'tag': 'md', 'text': 'hello'}]]


@pytest.mark.asyncio
async def test_markdown_image_with_public_url_uploads_guarded_bytes(monkeypatch):
    fetch = AsyncMock(return_value=(b'img', 'image/png'))
    upload = AsyncMock(return_value='img-key')
    monkeypatch.setattr(message_converter.LarkMessageConverter, '_fetch_url_limited', fetch)
    monkeypatch.setattr(message_converter.LegacyLarkMessageConverter, 'upload_image_to_lark', upload)
    chain = platform_message.MessageChain([platform_message.Plain(text='![x](https://cdn.example/a.png)')])
    elements, media = await message_converter.LarkMessageConverter.yiri2target(chain, None)
    assert elements == []
    assert media == [{'msg_type': 'image', 'content': {'image_key': 'img-key'}}]
    fetch.assert_awaited_once_with('https://cdn.example/a.png')
    uploaded = upload.await_args.args[0]
    assert isinstance(uploaded, platform_message.Image)
    assert uploaded.base64 == 'data:image/png;base64,aW1n'


@pytest.mark.asyncio
async def test_image_component_with_url_uses_guarded_fetch(monkeypatch):
    fetch = AsyncMock(return_value=(b'img', 'image/png'))
    upload = AsyncMock(return_value='img-key')
    monkeypatch.setattr(message_converter.LarkMessageConverter, '_fetch_url_limited', fetch)
    monkeypatch.setattr(message_converter.LegacyLarkMessageConverter, 'upload_image_to_lark', upload)
    chain = platform_message.MessageChain([platform_message.Image(url='https://cdn.example/a.png')])
    _, media = await message_converter.LarkMessageConverter.yiri2target(chain, None)
    assert media == [{'msg_type': 'image', 'content': {'image_key': 'img-key'}}]
    fetch.assert_awaited_once_with('https://cdn.example/a.png')


@pytest.mark.asyncio
async def test_upload_image_alias_guards_url_images(monkeypatch):
    calls = _spy_guard(monkeypatch)
    session_calls = _forbid_client_session(monkeypatch)
    legacy = AsyncMock(return_value='should-not-run')
    monkeypatch.setattr(message_converter.LegacyLarkMessageConverter, 'upload_image_to_lark', legacy)
    result = await message_converter.LarkMessageConverter.upload_image_to_lark(
        platform_message.Image(url='http://127.0.0.1/x.png'), None
    )
    assert result is None
    assert calls == ['http://127.0.0.1/x.png']
    assert session_calls == []
    legacy.assert_not_awaited()
