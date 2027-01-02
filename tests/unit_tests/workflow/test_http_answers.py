"""The HTTP step reads the answers that servers really send."""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from langbot.pkg.workflow import steps

WEATHER = '{"city": "北京", "temp": 21}'
PAGE = '<html><head><meta charset="gbk"></head><body>北京</body></html>'


@pytest.fixture
def answer(monkeypatch):
    # The server is on this machine, which the step refuses to call.
    monkeypatch.setattr(steps, 'assert_safe_outbound_url', lambda url: url)

    async def ask(body, content_type):
        async def handler(_):
            return web.Response(body=body, headers={'Content-Type': content_type})

        app = web.Application()
        app.router.add_get('/', handler)
        async with TestServer(app) as server:
            return await steps.request({'url': str(server.make_url('/'))})

    return ask


@pytest.mark.parametrize(
    ('body', 'content_type'),
    [
        (WEATHER.encode(), 'application/json'),
        (WEATHER.encode('utf-8-sig'), 'application/json'),
        (WEATHER.encode('utf-8-sig'), 'application/json; charset=utf-8'),
        (WEATHER.encode('utf-16'), 'application/json'),
        (WEATHER.encode('gbk'), 'application/json; charset=GBK'),
        (WEATHER.encode(), 'application/json; charset=unknown'),
    ],
)
async def test_json_is_read_whatever_its_encoding(answer, body, content_type):
    result = await answer(body, content_type)

    assert result == {'status': 200, 'body': WEATHER, 'json': {'city': '北京', 'temp': 21}}


async def test_a_page_is_read_in_the_charset_it_declares(answer):
    assert (await answer(PAGE.encode('gbk'), 'text/html'))['body'] == PAGE


@pytest.mark.parametrize('body', ['北京'.encode('gbk'), b'\x89PNG\r\n\x1a\n\xff'])
async def test_bytes_that_are_not_utf8_do_not_fail_the_step(answer, body):
    result = await answer(body, 'application/octet-stream')

    assert result['status'] == 200
    assert result['json'] is None
