"""QQ official attachment downloads may only reach public destinations (http or https)."""

from __future__ import annotations

import base64
import socket

import aiohttp
import aiohttp.resolver
import pytest
from aiohttp import web

from langbot.pkg.utils import image, outbound_url
from langbot.pkg.utils.outbound_url import UnsafeOutboundUrlError

BODY = b'\x89PNG\r\n\x1a\nfixture'


@pytest.mark.parametrize(
    'url',
    [
        '',
        'file:///etc/passwd',
        'gopher://example.com/',
        'https://127.0.0.1/secret',
        'https://[::1]/secret',
        'https://10.0.0.1/secret',
        'https://169.254.169.254/latest/meta-data/',
        'https://100.100.100.200/latest/meta-data/',
        'https://localhost/secret',
    ],
)
async def test_qq_official_attachment_refuses_non_public_or_unsupported_scheme_targets(url):
    with pytest.raises(UnsafeOutboundUrlError):
        await image.get_qq_official_image_base64(url, 'image/png')


async def test_qq_official_attachment_refuses_a_name_resolving_inward(monkeypatch):
    monkeypatch.setattr(
        outbound_url.socket,
        'getaddrinfo',
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.7', 443))],
    )
    with pytest.raises(UnsafeOutboundUrlError):
        await image.get_qq_official_image_base64('https://cdn.example.com/image.png', 'image/png')


async def test_qq_official_attachment_refuses_a_name_that_turns_inward_at_connect(monkeypatch):
    # The pre-check saw a public address; the connector sees an internal one.
    monkeypatch.setattr(image, 'assert_safe_outbound_url', lambda url, **kwargs: url)
    with pytest.raises(UnsafeOutboundUrlError):
        await image.get_qq_official_image_base64('https://localhost:9/image.png', 'image/png')


async def serve(monkeypatch, handler):
    application = web.Application()
    application.router.add_route('*', '/{tail:.*}', handler)
    runner = web.AppRunner(application)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    real = outbound_url.assert_safe_outbound_url

    def allow_local(url, **kwargs):
        if url.startswith(base):
            return url
        return real(url, **kwargs)

    monkeypatch.setattr(image, 'assert_safe_outbound_url', allow_local)
    # The local test server is on loopback, so use the default resolver here.
    monkeypatch.setattr(image, 'PublicResolver', aiohttp.resolver.DefaultResolver)
    return runner, base


async def test_qq_official_attachment_follows_only_validated_redirects(monkeypatch):
    async def handler(request):
        if request.path == '/redirect':
            return web.Response(status=302, headers={'Location': '/image.png'})
        if request.path == '/internal':
            return web.Response(status=302, headers={'Location': 'https://10.0.0.1/secret'})
        if request.path == '/plain-private':
            return web.Response(status=302, headers={'Location': 'http://10.0.0.1/secret'})
        if request.path == '/loop':
            return web.Response(status=302, headers={'Location': '/loop'})
        return web.Response(body=BODY, content_type='image/png')

    runner, base = await serve(monkeypatch, handler)
    try:
        expected = 'data:image/png;base64,' + base64.b64encode(BODY).decode()
        assert await image.get_qq_official_image_base64(base + '/redirect', 'image/png') == expected
        with pytest.raises(UnsafeOutboundUrlError):
            await image.get_qq_official_image_base64(base + '/internal', 'image/png')
        with pytest.raises(UnsafeOutboundUrlError):
            await image.get_qq_official_image_base64(base + '/plain-private', 'image/png')
        with pytest.raises(ValueError, match='redirect limit'):
            await image.get_qq_official_image_base64(base + '/loop', 'image/png')
    finally:
        await runner.cleanup()


async def test_qq_official_attachment_accepts_http_scheme_for_public_destinations(monkeypatch):
    # Legacy QQ attachment links are plain http, so http must pass the scheme
    # check (the destination checks still apply to every hop).
    captured = {}

    def spy(url, **kwargs):
        captured.update(kwargs)
        raise RuntimeError('stop-after-scheme-policy')

    monkeypatch.setattr(image, 'assert_safe_outbound_url', spy)
    with pytest.raises(RuntimeError, match='stop-after-scheme-policy'):
        await image.get_qq_official_image_base64('http://multimedia.nt.qq.com.cn/download?appid=1', 'image/png')
    assert set(captured['allowed_schemes']) == {'http', 'https'}


@pytest.mark.parametrize(
    'attachment_url, expected_url',
    [
        ('http://gchat.qpic.cn/gchatpic_new/0/0-0-legacy/0', 'http://gchat.qpic.cn/gchatpic_new/0/0-0-legacy/0'),
        ('multimedia.nt.qq.com.cn/download?appid=1', 'https://multimedia.nt.qq.com.cn/download?appid=1'),
    ],
)
async def test_ordinary_attachment_fixture_keeps_url_from_event_parser(attachment_url, expected_url):
    from langbot.libs.qq_official_api.api import QQOfficialClient
    from langbot.libs.qq_official_api.qqofficialevent import QQOfficialEvent

    client = QQOfficialClient('secret', 'token', 'app-id', None)
    event = QQOfficialEvent.from_payload(
        await client.get_message(
            {
                't': 'GROUP_AT_MESSAGE_CREATE',
                'id': 'event-1',
                'd': {
                    'id': 'message-1',
                    'group_openid': 'group-1',
                    'timestamp': '2026-12-29T08:00:00+0800',
                    'content': '',
                    'author': {'member_openid': 'member-1'},
                    'attachments': [{'url': attachment_url, 'content_type': 'image/png'}],
                },
            }
        )
    )

    assert event.attachments == expected_url
