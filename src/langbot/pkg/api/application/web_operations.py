"""Search through the Workspace provider and read pages directly."""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict, deque
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
import sqlalchemy
from pydantic import Field
from typing_extensions import TypedDict

from ...cloud.model_catalog import LANGBOT_MODELS_PROVIDER_REQUESTER
from ...entity.persistence.model import ModelProvider
from ...utils import httpclient
from ...utils.web_page import WebPage, WebPageError, read_page
from ..authz import Permission
from .contracts import Input, Operation
from . import search_settings
from ..context import PrincipalType
from ...telemetry import usage

#: Billed per call by the gateway; not a chat model, so it is in no catalog.
SEARCH_MODEL = 'langbot-web-search'
PAGE_CHARS = 10_000
#: Per Workspace and process; a runaway loop should not spend an account's credits.
SEARCHES_PER_MINUTE = 20
PAGES_PER_MINUTE = 60
CACHE_SECONDS = 300
CACHE_PAGES = 64
REPOSITORY_FILES = 200

_recent: dict[tuple[str, str], deque] = {}
_pages: OrderedDict[tuple[str, str], tuple[float, WebPage]] = OrderedDict()
_searches = OrderedDict()


class SearchInput(Input):
    query: str = Field(min_length=1, max_length=128, description='What to search for; site:, "..." and -word work.')
    count: int = Field(default=6, ge=1, le=10)


class SearchResult(TypedDict):
    results: list[dict[str, Any]]


class FetchInput(Input):
    url: str = Field(min_length=8, max_length=2000)
    start: int = Field(default=0, ge=0, description='Where to continue a long page: next_start of the previous call.')


class RepositoryInput(Input):
    owner: str = Field(pattern=r'^[A-Za-z0-9_.-]{1,100}$')
    repo: str = Field(pattern=r'^[A-Za-z0-9_.-]{1,100}$')
    ref: str = Field(default='HEAD', pattern=r'^[A-Za-z0-9_./-]{1,100}$', description='Branch, tag or commit.')
    path: str = Field(default='', max_length=300, description='Only files below this directory.')
    query: str = Field(default='', max_length=100, description='Only paths containing this text.')


class RepositoryResult(TypedDict):
    files: list[str]
    directories: list[str]
    matching: int
    raw_prefix: str


class FetchResult(TypedDict):
    url: str
    title: str
    content: str
    total_chars: int
    next_start: int | None
    links: list[dict[str, str]]


def _fail(code: str, message: str, status: int):
    from .plugin_operations import _fail as fail

    fail(code, message, status)


def _limit(workspace_uuid: str, kind: str, maximum: int) -> None:
    now = time.monotonic()
    calls = _recent.setdefault((workspace_uuid, kind), deque())
    while calls and calls[0] < now - 60:
        calls.popleft()
    if len(calls) >= maximum:
        _fail('web_rate_limited', 'Too many web requests; wait a minute', 429)
    calls.append(now)


async def _gateway(ap, context) -> tuple[str, str]:
    """Where the Workspace reaches LangBot Models, and its key there."""
    if ap.instance_config.data.get('space', {}).get('disable_models_service'):
        _fail('web_search_disabled', 'Web search is turned off on this instance', 503)
    rows = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(ModelProvider.base_url, ModelProvider.api_keys).where(
            ModelProvider.workspace_uuid == context.workspace_uuid,
            ModelProvider.requester == LANGBOT_MODELS_PROVIDER_REQUESTER,
        )
    )
    row = rows.first()
    keys = [key for key in (row.api_keys or []) if key] if row else []
    if not keys:
        _fail('web_search_needs_account', 'Web search needs a LangBot account; log in to LangBot Space', 409)
    return row.base_url.rstrip('/'), keys[0]


async def search(ap, context, payload):
    return await _search(ap, context, payload, cached=True)


async def test_connection(ap, context, payload):
    await _search(ap, context, SearchInput(query='LangBot', count=1), cached=False)
    return {'ok': True}


async def _search(ap, context, payload, *, cached):
    workspace = context.workspace_uuid
    settings = await search_settings.stored(ap, workspace)
    provider = settings['provider']
    gateway = await _gateway(ap, context) if provider == 'space' else None
    _limit(workspace, 'search', SEARCHES_PER_MINUTE)
    if provider == 'deepseek':
        try:
            key = search_settings.cipher(ap, workspace).decrypt(settings['api_key'].encode()).decode()
        except InvalidToken:
            _fail('web_search_invalid_key', 'Re-enter the DeepSeek search API key in Workspace settings', 401)
    index = (workspace, provider, settings['api_key'], payload.query, payload.count)
    entry = _searches.get(index)
    if cached and entry and time.monotonic() - entry[0] < CACHE_SECONDS:
        return entry[1]
    usage.inc(ap, workspace, 'web.search', provider=provider)
    if gateway:
        result = await _space_search(*gateway, payload)
    else:
        result = await _deepseek_search(key, payload)
    if cached:
        _searches[index] = time.monotonic(), result
        _searches.move_to_end(index)
        if len(_searches) > CACHE_PAGES:
            _searches.popitem(last=False)
    return result


async def _deepseek_search(key, payload):
    try:
        async with httpx.AsyncClient(timeout=30, event_hooks=httpclient.httpx_response_limit_hooks()) as client:
            response = await client.post(
                'https://api.deepseek.com/v1/tools/search',
                json=payload.model_dump(),
                headers={'Authorization': f'Bearer {key}'},
            )
            if response.status_code in (401, 403):
                _fail('web_search_invalid_key', 'DeepSeek rejected the search API key', 401)
            response.raise_for_status()
            items = (await httpclient.parse_json_response(response))['results']
            if not isinstance(items, list):
                raise ValueError
            return {
                'results': [
                    dict(
                        title=item.get('title') or '',
                        url=item['url'],
                        summary=(item.get('summary') or item.get('snippet') or '')[:800],
                        site=item.get('site_name') or '',
                        date=item.get('date') or '',
                    )
                    for item in items
                    if item.get('url', '').startswith(('https://', 'http://'))
                ][: payload.count]
            }
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        _fail('web_search_provider_error', 'DeepSeek search did not answer', 502)


async def _space_search(base_url, key, payload):
    body = {
        'model': SEARCH_MODEL,
        'stream': False,
        'messages': [{'role': 'user', 'content': json.dumps(payload.model_dump(), ensure_ascii=False)}],
    }
    status, data = 0, None
    try:
        async with httpx.AsyncClient(
            trust_env=True, timeout=30, event_hooks=httpclient.httpx_response_limit_hooks()
        ) as client:
            response = await client.post(
                f'{base_url}/chat/completions', json=body, headers={'Authorization': f'Bearer {key}'}
            )
            status = response.status_code
            data = await httpclient.parse_json_response(response)
    except (httpx.HTTPError, ValueError):
        pass
    if status in (402, 403) or 'quota' in str((data or {}).get('error') if isinstance(data, dict) else ''):
        _fail('web_search_no_credits', 'The LangBot account has no credits left for web search', 402)
    if status in (404, 503):
        _fail('web_search_unavailable', 'Web search is not available on LangBot Models yet', 503)
    try:
        found = json.loads(data['choices'][0]['message']['content'])['results']
        results = [
            {key: str(item.get(key) or '') for key in ('title', 'url', 'summary', 'site', 'date')}
            for item in found[: payload.count]
        ]
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        _fail('web_search_failed', 'Web search did not answer; try again later', 502)
    return {'results': [item for item in results if item['url'].startswith(('http://', 'https://'))]}


async def fetch(ap, context, payload):
    page = await _page(ap, context, payload.url)
    end = payload.start + PAGE_CHARS
    return {
        'url': page.url,
        'title': page.title,
        'content': page.text[payload.start : end],
        'total_chars': len(page.text),
        'next_start': end if end < len(page.text) else None,
        'links': [{'text': text, 'url': url} for text, url in page.links] if not payload.start else [],
    }


async def _page(ap, context, url, **limits):
    key = (context.workspace_uuid, url)
    cached = _pages.get(key)
    if cached and cached[0] > time.monotonic() - CACHE_SECONDS:
        return cached[1]
    _limit(context.workspace_uuid, 'fetch', PAGES_PER_MINUTE)
    try:
        page = await read_page(url, **limits)
    except WebPageError as exc:
        _fail(exc.code, str(exc), 422)
    _pages[key] = (time.monotonic(), page)
    _pages.move_to_end(key)
    while len(_pages) > CACHE_PAGES:
        _pages.popitem(last=False)
    return page


def _tree(text: str) -> list[str]:
    return [
        f'{item["path"]} ({item.get("size", 0)} B)' for item in json.loads(text)['tree'] if item.get('type') == 'blob'
    ]


async def repository(ap, context, payload):
    url = f'https://api.github.com/repos/{payload.owner}/{payload.repo}/git/trees/{payload.ref}?recursive=1'
    page = await _page(ap, context, url, max_bytes=8 * 1024 * 1024)
    try:
        files = await asyncio.to_thread(_tree, page.text)
    except (KeyError, TypeError, ValueError):
        _fail('repository_unreadable', 'The repository could not be listed', 502)
    prefix = payload.path.strip('/')
    prefix = f'{prefix}/' if prefix else ''
    below = [item for item in files if item.startswith(prefix) and payload.query.lower() in item.lower()]
    # Whatever is deeper than one level is summed up when there is too much to list.
    directories: dict[str, int] = {}
    shown = below
    if len(below) > REPOSITORY_FILES:
        shown = [item for item in below if '/' not in item[len(prefix) :]]
        for item in below:
            head, deeper, _ = item[len(prefix) :].partition('/')
            if deeper:
                directories[prefix + head] = directories.get(prefix + head, 0) + 1
    return {
        'files': shown[:REPOSITORY_FILES],
        'directories': [f'{name}/ ({count} files)' for name, count in sorted(directories.items())][:REPOSITORY_FILES],
        'matching': len(below),
        'raw_prefix': f'https://raw.githubusercontent.com/{payload.owner}/{payload.repo}/{payload.ref}/',
    }


def operations() -> list[Operation]:
    return [
        Operation(
            'services.search.get',
            Permission.WORKSPACE_VIEW,
            search_settings.get_settings,
            Input,
            search_settings.SettingsView,
        ),
        Operation(
            'services.search.update',
            Permission.WORKSPACE_UPDATE,
            search_settings.update_settings,
            search_settings.Settings,
            search_settings.SettingsView,
            True,
            principals=frozenset({PrincipalType.ACCOUNT}),
        ),
        Operation(
            'services.search.test',
            Permission.WORKSPACE_UPDATE,
            test_connection,
            Input,
            dict[str, bool],
            True,
            principals=frozenset({PrincipalType.ACCOUNT}),
        ),
        Operation('web.search', Permission.RUNTIME_OPERATE, search, SearchInput, SearchResult),
        Operation('web.fetch', Permission.RUNTIME_OPERATE, fetch, FetchInput, FetchResult),
        Operation('web.repository.files', Permission.RUNTIME_OPERATE, repository, RepositoryInput, RepositoryResult),
    ]
