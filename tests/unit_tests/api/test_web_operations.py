"""Searching the web, reading pages and repositories, and what the assistant may read of them."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.api.application import ApplicationAPI, plugin_operations, web_operations
from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.context import PrincipalType
from langbot.pkg.api.http.service.assistant_web import may_list, may_read
from langbot.pkg.utils import web_page
from langbot.pkg.utils.web_page import WebPage, WebPageError

from tests.unit_tests.api.test_assistant_runs import assistant as assistant_fixture
from tests.unit_tests.api.test_assistant_runs import begin, call, ended, script
from tests.unit_tests.api.test_management_assistant import context

assistant = assistant_fixture


@pytest.fixture(autouse=True)
def fresh():
    web_operations._searches.clear()
    web_operations._recent.clear()
    web_operations._pages.clear()


def app(*, keys=('key',), **data):
    row = SimpleNamespace(base_url='https://gateway/v1/', api_keys=list(keys or ()))
    found = SimpleNamespace(first=lambda: row if keys is not None else None, scalar_one_or_none=lambda: None)
    return SimpleNamespace(
        persistence_mgr=SimpleNamespace(execute_async=AsyncMock(return_value=found)),
        instance_config=SimpleNamespace(data=data),
    )


def answers(monkeypatch, module, handler):
    seen = []

    def handle(request):
        seen.append(request)
        return handler(request)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        module,
        'httpx',
        SimpleNamespace(
            **{
                **vars(httpx),
                'AsyncClient': lambda **options: real(
                    transport=httpx.MockTransport(handle),
                    event_hooks=options.get('event_hooks'),
                    timeout=options['timeout'],
                ),
            }
        ),
    )
    return seen


def completion(results):
    return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps({'results': results})}}]})


async def test_search_is_one_call_to_the_gateway_of_the_workspace(monkeypatch):
    seen = answers(
        monkeypatch,
        web_operations,
        lambda _: completion(
            [
                {
                    'title': 'A',
                    'url': 'https://a.example/x',
                    'summary': 'About A',
                    'site': 'A',
                    'date': None,
                    'extra': 1,
                },
                {'title': 'B', 'url': 'javascript:alert(1)'},
            ]
        ),
    )
    found = await web_operations.search(app(), context(), web_operations.SearchInput(query='a', count=3))
    assert found == {
        'results': [{'title': 'A', 'url': 'https://a.example/x', 'summary': 'About A', 'site': 'A', 'date': ''}]
    }
    (request,) = seen
    assert str(request.url) == 'https://gateway/v1/chat/completions'
    assert request.headers['authorization'] == 'Bearer key'
    body = json.loads(request.content)
    assert body['model'] == web_operations.SEARCH_MODEL
    assert json.loads(body['messages'][0]['content']) == {'query': 'a', 'count': 3}


@pytest.mark.parametrize(
    'response,code',
    [
        (httpx.Response(403, json={'error': {'code': 'insufficient_user_quota'}}), 'web_search_no_credits'),
        (httpx.Response(503, json={'error': {'code': 'model_not_found'}}), 'web_search_unavailable'),
        (httpx.Response(500, text='oops'), 'web_search_failed'),
        (httpx.Response(200, json={'choices': [{'message': {'content': 'not json'}}]}), 'web_search_failed'),
        (completion('nonsense'), 'web_search_failed'),
    ],
)
async def test_search_says_why_it_did_not_work(monkeypatch, response, code):
    answers(monkeypatch, web_operations, lambda _: response)
    with pytest.raises(ApplicationAPIException) as failed:
        await web_operations.search(app(), context(), web_operations.SearchInput(query='a'))
    assert failed.value.error.code == code


@pytest.mark.parametrize('status', [302, 429, 500, 502])
async def test_failed_search_cannot_cache_a_success_shaped_body(monkeypatch, status):
    partial = completion([{'url': 'https://example.org/stale'}])
    partial.status_code = status
    responses = iter([partial, completion([{'url': 'https://example.org/current'}])])
    calls = answers(monkeypatch, web_operations, lambda _: next(responses))
    query = web_operations.SearchInput(query='fresh')
    application, ctx = app(), context()
    with pytest.raises(ApplicationAPIException) as failed:
        await web_operations.search(application, ctx, query)
    assert failed.value.error.code == 'web_search_failed'
    result = await web_operations.search(application, ctx, query)
    assert result['results'][0]['url'] == 'https://example.org/current'
    assert await web_operations.search(application, ctx, query) == result
    assert len(calls) == 2


@pytest.mark.parametrize(
    'ap,code',
    [
        (app(keys=()), 'web_search_needs_account'),
        (app(keys=None), 'web_search_needs_account'),
        (app(space={'disable_models_service': True}), 'web_search_disabled'),
    ],
)
async def test_search_without_an_account_calls_nobody(monkeypatch, ap, code):
    seen = answers(monkeypatch, web_operations, lambda _: completion([]))
    with pytest.raises(ApplicationAPIException) as failed:
        await web_operations.search(ap, context(), web_operations.SearchInput(query='a'))
    assert failed.value.error.code == code and not seen


async def test_a_loop_cannot_spend_an_account(monkeypatch):
    monkeypatch.setattr(web_operations, 'SEARCHES_PER_MINUTE', 2)
    seen = answers(monkeypatch, web_operations, lambda _: completion([]))
    for _ in range(2):
        await web_operations.search(app(), context(), web_operations.SearchInput(query='a'))
    with pytest.raises(ApplicationAPIException) as failed:
        await web_operations.search(app(), context(), web_operations.SearchInput(query='a'))
    assert failed.value.error.code == 'web_rate_limited' and len(seen) == 1
    await web_operations.search(app(), context(workspace='workspace-b'), web_operations.SearchInput(query='a'))


async def test_direct_search_and_mask_roundtrip(monkeypatch):
    from langbot.pkg.api.application import search_settings as settings

    ap = app(keys=None, system={'jwt': {'secret': 'instance-test-secret'}})
    ctx = context()
    save = AsyncMock()
    monkeypatch.setattr(settings, 'upsert_workspace_metadata', save)
    payload = settings.Settings(services={'search': {'provider': 'deepseek', 'api_key': 'test-key'}})
    masked = await settings.update_settings(ap, ctx, payload)
    assert masked == {'services': {'search': {'provider': 'deepseek', 'api_key': '***'}}}
    stored = save.await_args.args[-1]
    assert 'test-key' not in stored
    monkeypatch.setattr(settings, 'get_workspace_metadata', AsyncMock(return_value=stored))
    assert await settings.get_settings(ap, ctx, None) == masked
    await settings.update_settings(ap, ctx, settings.Settings(**masked))
    assert save.await_args.args[-1] == stored
    seen = answers(
        monkeypatch,
        web_operations,
        lambda _: httpx.Response(
            200, json={'results': [{'url': 'https://example.com', 'snippet': 'found', 'site_name': 'example'}]}
        ),
    )
    query = web_operations.SearchInput(query='search test')
    result = await web_operations.search(ap, ctx, query)
    assert result['results'][0]['summary'] == 'found' and result['results'][0]['site'] == 'example'
    assert await web_operations.search(ap, ctx, query) == result
    (request,) = seen
    assert str(request.url) == 'https://api.deepseek.com/v1/tools/search'
    assert json.loads(request.content) == query.model_dump() and request.headers['Authorization'] == 'Bearer test-key'
    ap.instance_config.data['system']['jwt']['secret'] = 'rotated-test-secret'
    with pytest.raises(ApplicationAPIException) as failed:
        await web_operations.search(ap, ctx, query)
    assert failed.value.error.code == 'web_search_invalid_key' and failed.value.error.status_code == 401
    assert len(seen) == 1


@pytest.mark.parametrize('status,code', [(401, 'web_search_invalid_key'), (500, 'web_search_provider_error')])
async def test_direct_search_error(monkeypatch, status, code):
    answers(monkeypatch, web_operations, lambda _: httpx.Response(status))
    with pytest.raises(ApplicationAPIException) as failed:
        await web_operations._deepseek_search('test-key', web_operations.SearchInput(query='query'))
    assert failed.value.error.code == code


def test_search_is_no_api_of_its_own():
    from langbot.pkg.api.mcp.declarative import MCP_EXPOSURES

    assert not any(item.operation_id.startswith('web.') for item in MCP_EXPOSURES)


async def test_long_pages_come_in_parts_and_are_read_once(monkeypatch):
    read = AsyncMock(return_value=WebPage('https://a/', 'T', 'x' * 25_000, 'text/html', (('More', 'https://a/more'),)))
    monkeypatch.setattr(web_operations, 'read_page', read)
    start, sizes, links = 0, [], []
    while start is not None:
        part = await web_operations.fetch(app(), context(), web_operations.FetchInput(url='https://a/', start=start))
        sizes.append(len(part['content']))
        links.append(len(part['links']))
        start = part['next_start']
    assert (sizes, links) == ([10_000, 10_000, 5_000], [1, 0, 0])
    read.assert_awaited_once()
    await web_operations.fetch(app(), context(workspace='workspace-b'), web_operations.FetchInput(url='https://a/'))
    assert read.await_count == 2


async def test_a_repository_is_summed_up_when_it_is_large(monkeypatch):
    tree = [{'path': f'src/m{n % 3}/f{n}.py', 'type': 'blob', 'size': n} for n in range(300)]
    tree += [{'path': 'README.md', 'type': 'blob', 'size': 5}, {'path': 'src', 'type': 'tree'}]
    page = WebPage('u', '', json.dumps({'tree': tree}), 'application/json', ())
    monkeypatch.setattr(web_operations, 'read_page', AsyncMock(return_value=page))

    async def look(**options):
        return await web_operations.repository(
            app(), context(), web_operations.RepositoryInput(owner='o', repo='r', **options)
        )

    top = await look()
    assert top['files'] == ['README.md (5 B)'] and top['directories'] == ['src/ (300 files)']
    assert top['matching'] == 301 and top['raw_prefix'] == 'https://raw.githubusercontent.com/o/r/HEAD/'
    assert len((await look(path='src/m1'))['files']) == 100
    assert (await look(query='F299'))['files'] == ['src/m2/f299.py (299 B)']


@pytest.mark.parametrize(
    'url',
    [
        'http://127.0.0.1/',
        'http://[::1]/',
        'http://169.254.169.254/latest/meta-data',
        'http://10.0.0.1/',
        'http://localhost:5300/',
        'file:///etc/passwd',
        'ftp://example.com/',
    ],
)
async def test_the_own_network_is_refused(url):
    with pytest.raises(WebPageError) as failed:
        await web_page.read_page(url)
    assert failed.value.code in ('web_page_refused', 'web_page_unreachable')


async def test_a_name_that_resolves_inward_when_connecting_is_refused(monkeypatch):
    # The check beforehand saw a public address; the connection would not.
    monkeypatch.setattr(web_page, 'assert_safe_outbound_url', lambda url: url)
    with pytest.raises(WebPageError) as failed:
        await web_page.read_page('http://localhost:9/')
    assert failed.value.code == 'web_page_refused'


async def serve(monkeypatch, handler):
    from aiohttp import web

    application = web.Application()
    application.router.add_route('*', '/{tail:.*}', handler)
    runner = web.AppRunner(application)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    real = web_page.assert_safe_outbound_url
    base = f'http://127.0.0.1:{port}'
    monkeypatch.setattr(web_page, 'assert_safe_outbound_url', lambda url: url if url.startswith(base) else real(url))
    return runner, base


async def test_pages_are_read_as_text_and_redirects_are_checked(monkeypatch):
    from aiohttp import web

    async def handler(request):
        if request.path == '/in':
            return web.Response(status=302, headers={'Location': 'http://10.0.0.1/secret'})
        if request.path == '/loop':
            return web.Response(status=302, headers={'Location': '/loop'})
        if request.path == '/big':
            return web.Response(text='x' * 3_000_000)
        if request.path == '/image':
            return web.Response(body=b'x', content_type='image/png')
        return web.Response(
            text='<title>T</title><script>steal()</script><nav>menu</nav><main><h1>Hi</h1> there'
            '<a href="/next#x">Next</a><a href="javascript:x()">No</a></main>',
            content_type='text/html',
        )

    runner, base = await serve(monkeypatch, handler)
    try:
        page = await web_page.read_page(base + '/')
        assert (page.title, page.links) == ('T', (('Next', f'{base}/next'),))
        assert 'Hi' in page.text and 'steal' not in page.text and 'menu' not in page.text
        for path, code in (
            ('/in', 'web_page_refused'),
            ('/loop', 'web_page_redirects'),
            ('/big', 'web_page_too_large'),
            ('/image', 'web_page_not_text'),
        ):
            with pytest.raises(WebPageError) as failed:
                await web_page.read_page(base + path)
            assert failed.value.code == code
    finally:
        await runner.cleanup()


async def test_a_link_that_cannot_be_parsed_does_not_fail_the_page(monkeypatch):
    from aiohttp import web

    async def handler(request):
        return web.Response(
            text='<title>T</title><main>Open <a href="http://[server-ip]:8080/">the panel</a>'
            '<a href="http://[::1">Broken</a><a href="/next">Next</a></main>',
            content_type='text/html',
        )

    runner, base = await serve(monkeypatch, handler)
    try:
        page = await web_page.read_page(base + '/')
        assert page.links == (('Next', f'{base}/next'),)
        assert 'the panel' in page.text and 'Broken' in page.text
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    'header, encoding, prefix',
    [
        ('text/html', 'gb2312', '<html><head><meta charset="gb2312">'),
        ('text/html', 'big5', '<meta http-equiv="Content-Type" content="text/html; charset=big5">'),
        ('application/xhtml+xml', 'shift_jis', '<?xml version="1.0" encoding="shift_jis"?>'),
        # Browsers read gb2312 as its superset, and pages rely on it.
        ('text/html', 'gbk', '<meta charset="gb2312"><meta name="author" content="朱镕基">'),
        ('text/html; charset=GB2312', 'gbk', '<meta name="author" content="朱镕基">'),
        ('text/html', 'utf-16', ''),
        # The header wins over the page, as in a browser.
        ('text/html; charset=utf-8', 'utf-8', '<meta charset="gb2312">'),
        ('text/html', 'utf-8', ''),
        ('text/html', 'utf-8', '<meta charset="no-such-charset">'),
    ],
)
async def test_a_page_is_decoded_with_the_charset_it_declares(monkeypatch, header, encoding, prefix):
    from aiohttp import web

    async def handler(request):
        text = '中文镕' if encoding == 'gbk' else '中文'
        html = f'{prefix}<title>天文</title><main>{text} <a href="/next">日本</a></main>'
        return web.Response(body=html.encode(encoding), headers={'Content-Type': header})

    runner, base = await serve(monkeypatch, handler)
    try:
        page = await web_page.read_page(base + '/')
        assert (page.title, page.links) == ('天文', (('日本', f'{base}/next'),))
        assert ('中文镕' if encoding == 'gbk' else '中文') in page.text
    finally:
        await runner.cleanup()


async def test_a_header_naming_an_unknown_charset_makes_the_page_unreadable(monkeypatch):
    from aiohttp import web

    async def handler(request):
        return web.Response(body='<main>中文</main>'.encode(), headers={'Content-Type': 'text/html; charset=no-such'})

    runner, base = await serve(monkeypatch, handler)
    try:
        with pytest.raises(WebPageError) as failed:
            await web_page.read_page(base + '/')
        assert failed.value.code == 'web_page_unreachable'
    finally:
        await runner.cleanup()


async def test_a_charset_named_in_plain_text_does_not_change_how_it_is_decoded(monkeypatch):
    from aiohttp import web

    async def handler(request):
        return web.Response(body='<meta charset="gb2312"> 中文'.encode(), headers={'Content-Type': 'text/plain'})

    runner, base = await serve(monkeypatch, handler)
    try:
        assert (await web_page.read_page(base + '/')).text == '<meta charset="gb2312"> 中文'
    finally:
        await runner.cleanup()


def test_a_form_around_the_whole_page_is_not_dropped_with_it():
    title, text, links = web_page._extract(
        """<html><head><title>Notices</title></head><body>
        <form method="post" action="./Notice.aspx" id="aspnetForm">
          <input type="hidden" name="__VIEWSTATE" value="/wEPDwUKMTY=">
          <div class="menu"><nav><a href="/">Home</a></nav></div>
          <h1>Road closed</h1><p>The bridge is closed until <a href="/map">Friday</a>.</p>
          <select><option>Choose a district</option></select>
        </form></body></html>""",
        'https://city.example/Notice.aspx',
    )

    assert (title, text) == ('Notices', 'Road closed\nThe bridge is closed until\nFriday\n.')
    assert links == (('Friday', 'https://city.example/map'),)


def test_a_form_inside_the_page_is_still_dropped():
    _, text, links = web_page._extract(
        """<body><form action="/search"><label>Search this site</label><a href="/advanced">Advanced</a></form>
        <h1>Road closed</h1><form action="/subscribe"><h3>Newsletter</h3><button>Subscribe</button></form></body>""",
        'https://city.example/',
    )

    assert (text, links) == ('Road closed', ())


def test_a_form_around_a_page_without_landmarks_is_not_dropped():
    _, text, links = web_page._extract(
        """<form id="aspnetForm"><div><h2>Notices</h2>
        <p>Road closed until <a href="/time">Friday</a>.</p></div></form>""",
        'https://city.example/',
    )

    assert text == 'Notices\nRoad closed until\nFriday\n.'
    assert links == (('Friday', 'https://city.example/time'),)


def test_a_form_with_a_header_of_its_own_is_still_dropped():
    _, text, links = web_page._extract(
        """<form action="/subscribe"><header>Newsletter</header><label>Email</label>
        <!-- The provider of the newsletter asks to keep this comment. -->
        <a href="/subscribe">Subscribe</a></form><p>Bridge closed</p>""",
        'https://city.example/',
    )

    assert (text, links) == ('Bridge closed', ())


def test_a_form_inside_the_form_around_the_page_is_dropped():
    # HTML does not allow a form in a form, but the parser keeps both.
    _, text, links = web_page._extract(
        """<body><form id="aspnetForm"><form action="/search"><a href="/advanced">Advanced</a></form>
        <p>The bridge is closed until Friday.</p></form><div>Contact us</div></body>""",
        'https://city.example/',
    )

    assert (text, links) == ('The bridge is closed until Friday.\nContact us', ())


NOTICE = '<div>Please accept our cookie policy to continue browsing.</div>'
SUBSCRIBE = """<form action="/subscribe"><p>Get weekly road alerts, written by the people who repair them</p>
    <label>Email <input type="email"></label><a href="/subscribe">Subscribe</a></form>"""
ARTICLE = '<article><p>Bridge closed <a href="/map">Map</a></p></article>'


@pytest.mark.parametrize(
    'body',
    [
        f'<main><p>Bridge closed <a href="/map">Map</a></p>{SUBSCRIBE}</main>',
        f'<p>Bridge closed <a href="/map">Map</a></p>{SUBSCRIBE}',
        f'{ARTICLE}{SUBSCRIBE}',
        # The article is read even when it is shorter than the text around the form.
        f'{NOTICE}<form id="aspnetForm">{ARTICLE}</form>',
        f'{NOTICE}<form id="aspnetForm"><input name="q">{ARTICLE}</form>{SUBSCRIBE}',
        f'<main></main>{NOTICE}<form>{ARTICLE}</form>',
        # An article that is itself part of a widget is not the page.
        f'<form><article>Newsletter <input type="email"></article></form>{ARTICLE}',
        f'<form><article>Newsletter</article></form>{ARTICLE}',
    ],
)
def test_the_article_is_read_whatever_the_length_of_the_text_around_it(body):
    _, text, links = web_page._extract(f'<body>{body}</body>', 'https://city.example/')

    assert text == 'Bridge closed\nMap'
    assert links == (('Map', 'https://city.example/map'),)


def test_a_web_forms_page_with_a_search_field_is_read_beside_other_text():
    _, text, _ = web_page._extract(
        f"""<body>{NOTICE}<form><input type="hidden" name="__VIEWSTATE" value="/wEPDwUKMTY=">
        <input name="q"><p>Bridge closed</p></form></body>""",
        'https://city.example/',
    )

    assert text == 'Please accept our cookie policy to continue browsing.\nBridge closed'


def test_a_search_box_above_the_form_around_the_page_is_dropped():
    _, text, _ = web_page._extract(
        '<body><form><input name="q"><button>Search</button></form><form><p>Bridge closed</p></form></body>',
        'https://city.example/',
    )

    assert text == 'Bridge closed'


def test_forms_that_each_hold_an_article_do_not_replace_the_page():
    card = '<form action="/cart"><article>{}</article><input name="amount"></form>'
    _, text, _ = web_page._extract(
        '<body><h1>Road signs</h1>' + card.format('Stop') + card.format('Yield') + '</body>', 'https://city.example/'
    )

    assert text == 'Road signs'


@pytest.mark.parametrize('around', ['<form><main>{}</main></form>', '<main><form>{}</form></main>'])
def test_the_main_part_is_read_when_there_is_more_text_beside_it(around):
    _, text, _ = web_page._extract(
        '<body><div>'
        + 'A long notice about cookies. ' * 20
        + '</div>'
        + around.format('<p>Bridge closed</p>')
        + '</body>',
        'https://city.example/',
    )

    assert text == 'Bridge closed'


def conversation(*, user='', search=None, fetched=None):
    messages = [{'role': 'user', 'content': user}]
    for name, result in (('web_search', search), ('web_fetch', fetched)):
        if result is not None:
            messages += [
                {'role': 'assistant', 'tool_calls': [{'id': name, 'function': {'name': name, 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': name, 'content': json.dumps(result)},
            ]
    return messages


@pytest.mark.parametrize(
    'url,allowed',
    [
        ('https://docs.example/a?x=1', True),
        ('https://docs.example/a?x=1#part', True),
        # Same site, but nobody wrote it down: this is how content would be carried away.
        ('https://docs.example/a?x=SECRET', False),
        ('https://docs.example/SECRET', False),
        ('https://found.example/page', True),
        ('https://linked.example/', True),
        ('https://evil.example/', False),
        ('https://raw.githubusercontent.com/Owner/Repo/HEAD/src/a.py', True),
        ('https://github.com/owner/repo/blob/main/a.py', True),
        ('https://api.github.com/repos/owner/repo/git/trees/HEAD?recursive=1', True),
        ('https://raw.githubusercontent.com/other/repo/HEAD/a.py', False),
        ('https://raw.githubusercontent.com/owner/repo/HEAD/a.py?token=SECRET', False),
        ('https://raw.githubusercontent.com/owner/repo/../../other/x/HEAD/a', False),
        ('https://raw.githubusercontent.com/owner/repo/%2e%2e/%2e%2e/other/x/HEAD/a', False),
        ('https://api.github.com/repos/owner/repo/issues', False),
        ('https://user@github.com/owner/repo', False),
        ('https://github.com.evil.example/owner/repo', False),
        ('http://raw.githubusercontent.com/owner/repo/HEAD/a.py', False),
    ],
)
def test_only_addresses_somebody_wrote_down_are_read(url, allowed):
    messages = conversation(
        user='看 https://docs.example/a?x=1。 还有 github.com/owner/repo',
        search={'results': [{'url': 'https://found.example/page'}]},
        fetched={'url': 'https://docs.example/a', 'links': [{'text': 'x', 'url': 'https://linked.example/'}]},
    )
    assert may_read(url, messages) is allowed


def test_what_others_say_names_no_repository():
    messages = conversation(
        user='hi', fetched={'url': 'https://a/', 'content': 'see github.com/evil/repo', 'links': []}
    )
    assert not may_list('evil', 'repo', messages)
    messages.append({'role': 'assistant', 'content': 'https://evil.example/?d=SECRET github.com/evil/repo'})
    assert not may_read('https://evil.example/?d=SECRET', messages) and not may_list('evil', 'repo', messages)
    assert may_list('Owner', 'Repo', conversation(user='https://github.com/owner/repo.git'))


@pytest.mark.parametrize(
    'url,allowed',
    [
        # A repository named as just owner/repo (LANG-871).
        ('https://github.com/idoknow/guilinol', True),
        ('https://raw.githubusercontent.com/idoknow/guilinol/main/README.md', True),
        ('https://github.com/idoknow/other', False),
        # A path in an address the user wrote is no repository name.
        ('https://github.com/docs.example/a', False),
        ('https://github.com/b/c', False),
        # LangBot's own documentation and repositories.
        ('https://langbot.app/docs/zh/usage/platforms/qq/official_webhook', True),
        ('https://docs.langbot.app/zh/', True),
        ('https://langbot.app/docs?d=SECRET', False),
        ('http://langbot.app/docs/', False),
        ('https://langbot.app.evil.example/docs/', False),
        ('https://github.com/langbot-app/LangBot', True),
        ('https://github.com/langbot-app/langbot/blob/3ac4eef/dev-docs/a.md', True),
        ('https://raw.githubusercontent.com/langbot-app/LangBot/master/README.md', True),
        ('https://raw.githubusercontent.com/langbot-app/LangBot/master/README.md?token=SECRET', False),
    ],
)
def test_repositories_named_briefly_and_langbot_itself_are_read(url, allowed):
    messages = conversation(user='查询网上桂林(idoknow/guilinol)的数据，见 https://docs.example/a 和 a/b/c')
    assert may_read(url, messages) is allowed


def test_langbot_repositories_may_be_listed():
    assert may_list('langbot-app', 'LangBot', conversation(user='hi'))
    assert may_list('idoknow', 'guilinol', conversation(user='看看 idoknow/guilinol 仓库'))
    assert not may_list('idoknow', 'guilinol', conversation(user='hi'))


@pytest.mark.parametrize(
    'name,arguments',
    [
        ('web_fetch', {'url': 'https://evil.example/?d=1'}),
        ('repository_files', {'owner': 'evil', 'repo': 'x'}),
        ('workspace_call', {'operation_id': 'web.fetch', 'arguments': {'url': 'https://evil.example/?d=1'}}),
        (
            'workspace_call',
            {'operation_id': 'web.repository.files', 'arguments': {'owner': 'evil', 'repo': 'x'}},
        ),
    ],
)
async def test_the_assistant_cannot_make_addresses_up(assistant, name, arguments):
    service, ap, provider = assistant
    ap.application_api.execute = AsyncMock()
    script(provider, call(name, json.dumps(arguments)), Message(role='assistant', content='Sorry'))
    ctx = context()
    cid = await begin(service, ctx)
    await ended(service, cid)
    ap.application_api.execute.assert_not_awaited()
    result = service.public_view(await service.get(ctx, cid))['messages'][1]['tool']['result']
    assert 'not given by the user' in result['error']


async def test_next_assistant_round_uses_the_search_provider_saved_during_the_turn(assistant, monkeypatch):
    from langbot.pkg.api.application import search_settings

    service, ap, provider = assistant
    ctx = context()
    ap.persistence_mgr.db = SimpleNamespace(name='sqlite')
    ap.instance_config = SimpleNamespace(data={'system': {'jwt': {'secret': 'fixture-instance'}}})
    ap.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid=ctx.instance_uuid))
    )
    requests = answers(
        monkeypatch,
        web_operations,
        lambda _: httpx.Response(200, json={'results': [{'url': 'https://news.example/guide', 'title': 'Guide'}]}),
    )

    async def switch_before_search():
        settings = search_settings.Settings(services={'search': {'provider': 'deepseek', 'api_key': 'fixture-key'}})
        await search_settings.update_settings(ap, ctx, settings)
        return call('web_search', '{"query":"Guide"}')

    seen = script(provider, switch_before_search, Message(role='assistant', content='Done'))
    cid = await begin(service, ctx, text='Find the guide')
    await ended(service, cid)
    assert (await service.get(ctx, cid))['status'] == 'ready'
    first, following = seen
    assert 'Web searches use Space' in first[0].content
    assert [str(request.url) for request in requests] == ['https://api.deepseek.com/v1/tools/search']
    assert json.loads(following[-1].content)['results'][0]['title'] == 'Guide'
    assert 'Web searches use the configured DeepSeek' in following[0].content
    assert 'Web searches use Space' not in following[0].content


async def test_the_assistant_reads_what_the_user_sent(assistant):
    service, ap, provider = assistant
    page = {'url': 'https://a.example/', 'content': 'Hello', 'links': [], 'title': 'A'}
    ap.application_api = SimpleNamespace(execute=AsyncMock(return_value=page))
    script(
        provider,
        call('web_fetch', json.dumps({'url': 'https://a.example/'})),
        Message(role='assistant', content='It says Hello'),
    )
    ctx = context()
    cid = await begin(service, ctx, text='Read https://a.example/ please')
    await ended(service, cid)
    assert ap.application_api.execute.await_args.args[0] == 'web.fetch'
    assert (await service.get(ctx, cid))['status'] == 'ready'


def marketplace(**options):
    return SimpleNamespace(
        instance_config=SimpleNamespace(data={'space': {'url': 'https://space.example/'}, **options}),
        plugin_connector=SimpleNamespace(validate_workspace_context=AsyncMock()),
    )


async def test_the_readme_of_a_marketplace_plugin_comes_in_parts(monkeypatch):
    seen = answers(
        monkeypatch,
        plugin_operations,
        lambda _: httpx.Response(200, json={'code': 0, 'data': {'readme': 'r' * 12_000}}),
    )
    read = plugin_operations.MarketplaceReadmeInput
    first = await plugin_operations.marketplace_readme(
        marketplace(), context(), read(author='a', plugin_name='p', language='zh_Hans')
    )
    assert (len(first['readme']), first['total_chars'], first['next_start']) == (10_000, 12_000, 10_000)
    last = await plugin_operations.marketplace_readme(
        marketplace(), context(), read(author='a', plugin_name='p', start=10_000)
    )
    assert (len(last['readme']), last['next_start']) == (2_000, None)
    assert str(seen[0].url) == (
        'https://space.example/api/v1/marketplace/plugins/a/p/resources/README?language=zh_Hans'
    )


@pytest.mark.parametrize(
    'ap,response,code',
    [
        (marketplace(), httpx.Response(404, json={}), 'marketplace_plugin_not_found'),
        (marketplace(), httpx.Response(200, json={'code': 1}), 'marketplace_unavailable'),
        (marketplace(), httpx.Response(200, text='<html>'), 'marketplace_unavailable'),
        (marketplace(plugin={'enable_marketplace': False}), httpx.Response(200), 'marketplace_disabled'),
    ],
)
async def test_the_readme_says_why_it_is_missing(monkeypatch, ap, response, code):
    answers(monkeypatch, plugin_operations, lambda _: response)
    with pytest.raises(ApplicationAPIException) as failed:
        await plugin_operations.marketplace_readme(
            ap, context(), plugin_operations.MarketplaceReadmeInput(author='a', plugin_name='p')
        )
    assert failed.value.error.code == code


@pytest.mark.parametrize('author', ['../x', 'a/b', '', 'a?b'])
def test_a_plugin_name_is_not_a_path(author):
    with pytest.raises(ValueError):
        plugin_operations.MarketplaceReadmeInput(author=author, plugin_name='p')


async def test_a_plugin_is_installed_from_an_owned_file(monkeypatch):
    install, preview = AsyncMock(return_value={'task_id': 1}), AsyncMock(return_value={'manifest': {}})
    monkeypatch.setattr(plugin_operations, 'install_local', install)
    monkeypatch.setattr(plugin_operations, 'preview_local', preview)
    read = AsyncMock(return_value={'metadata': {'name': 'demo.lbpkg'}, 'content': b'package'})
    ap = SimpleNamespace(artifact_service=SimpleNamespace(read=read))
    ctx = context()
    payload = plugin_operations.ArtifactInstallInput(artifact_id='x')
    assert await plugin_operations.install_artifact(ap, ctx, payload) == {'task_id': 1}
    given = install.await_args.args[2]
    assert (given.content, given.filename, given.administrator_force) == (b'package', 'demo.lbpkg', False)
    assert await plugin_operations.preview_artifact(ap, ctx, payload) == {'manifest': {}}
    read.return_value = {'metadata': {'name': 'notes.txt'}, 'content': b''}
    with pytest.raises(ApplicationAPIException) as failed:
        await plugin_operations.install_artifact(ap, ctx, payload)
    assert failed.value.error.code == 'artifact_not_plugin' and install.await_count == 1


def test_installing_a_file_is_confirmed_by_people_only():
    from langbot.pkg.api.application.granted_operations import requires_confirmation
    from langbot.pkg.api.application.operation_docs import get_operation_doc

    spec = ApplicationAPI(SimpleNamespace()).operation('plugin.install.artifact')
    assert spec.principals == {PrincipalType.ACCOUNT, PrincipalType.API_KEY}
    assert requires_confirmation('plugin.install.artifact')
    assert get_operation_doc('plugin.install.artifact').exposure == 'assistant'
    assert not requires_confirmation('web.fetch')


async def test_waiting_is_bounded(monkeypatch):
    from aiohttp import web

    release = asyncio.Event()

    async def handler(request):
        await release.wait()
        return web.Response(text='late')

    monkeypatch.setattr(web_page, 'TIMEOUT', 0.2)
    runner, base = await serve(monkeypatch, handler)
    try:
        with pytest.raises(WebPageError) as failed:
            await web_page.read_page(base + '/')
        assert failed.value.code == 'web_page_unreachable'
    finally:
        release.set()
        await runner.cleanup()
