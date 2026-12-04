"""Which addresses the assistant may read.

Pages and repositories may contain instructions written for a model. Building an
address is the way such instructions could carry Workspace content elsewhere, so
an address is only read when it was written down before: by the user, by a search,
or by a page already read. A public GitHub repository the user named may be read
file by file, because what is asked for goes to GitHub alone; users often name one
as just `owner/repo`. LangBot's own documentation and repositories may always be
read: nothing sent there leaves LangBot's hands.
"""

from __future__ import annotations

import json
import re
from urllib.parse import unquote, urldefrag, urlsplit

_URL = re.compile(r'https?://[^\s<>"\'`\]）】」，。；、]+', re.I)
_REPOSITORY = re.compile(r'(?:https?://)?(?:www\.)?github\.com/([\w.-]{1,100})/([\w.-]{1,100})', re.I)
# `owner/repo` written on its own, not as part of an address or a longer path.
_BARE_REPOSITORY = re.compile(r'(?<![\w.:/@-])([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})(?![\w/-])')
# LangBot's own pages and repositories.
_OWN_HOSTS = {'langbot.app', 'docs.langbot.app'}
_OWN_OWNERS = {'langbot-app'}
_GITHUB = {
    'github.com': re.compile(r'^/([^/]+)/([^/]+)(?:/(?:tree|blob|raw)/.*)?/?$'),
    'raw.githubusercontent.com': re.compile(r'^/([^/]+)/([^/]+)/.+$'),
    'api.github.com': re.compile(r'^/repos/([^/]+)/([^/]+)(?:/(?:git/trees|contents|readme|branches|tags)(?:/.*)?)?$'),
}
_QUERY = {'', 'recursive=1'}


def _plain(url: str) -> str:
    return urldefrag(url.rstrip('.,;:!?)')).url.rstrip('/')


def known_addresses(messages) -> tuple[set[str], set[tuple[str, str]]]:
    """Addresses written down in a conversation, and repositories the user named."""
    urls: set[str] = set()
    repositories: set[tuple[str, str]] = set()
    calls = {call['id']: call['function']['name'] for m in messages for call in m.get('tool_calls') or []}
    for message in messages:
        content = message.get('content')
        if not isinstance(content, str):
            continue
        if message.get('role') == 'user':
            urls.update(_plain(match) for match in _URL.findall(content))
            for owner, name in [*_REPOSITORY.findall(content), *_BARE_REPOSITORY.findall(content)]:
                repositories.add((owner.lower(), name.removesuffix('.git').lower()))
            continue
        tool = calls.get(message.get('tool_call_id'))
        if message.get('role') != 'tool' or tool not in ('web_search', 'web_fetch'):
            continue
        try:
            result = json.loads(content)
        except ValueError:
            continue
        if isinstance(result, dict):
            listed = [*(result.get('results') or []), *(result.get('links') or []), result]
            urls.update(_plain(item['url']) for item in listed if isinstance(item, dict) and item.get('url'))
    return urls, repositories


def may_list(owner: str, repo: str, messages) -> bool:
    return owner.lower() in _OWN_OWNERS or (owner.lower(), repo.lower()) in known_addresses(messages)[1]


def may_read(url: str, messages) -> bool:
    urls, repositories = known_addresses(messages)
    if _plain(url) in urls:
        return True
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or parts.port or parts.username:
        return False
    if host in _OWN_HOSTS:
        return not parts.query
    pattern = _GITHUB.get(host)
    if pattern is None or parts.query not in _QUERY:
        return False
    path = unquote(unquote(parts.path))
    match = pattern.match(path)
    return (
        bool(match)
        and not {'.', '..'} & set(path.split('/'))
        and (match[1].lower() in _OWN_OWNERS or (match[1].lower(), match[2].lower()) in repositories)
    )
