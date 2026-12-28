"""Read public web pages: bounded, text only, and never inside the own network."""

from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
import urllib.parse

import aiohttp
import aiohttp.abc
from aiohttp.resolver import DefaultResolver

from .outbound_url import UnsafeOutboundUrlError, _reject_reason, assert_safe_outbound_url

MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUT = 20
MAX_LINKS = 60
_TEXT = ('text/', 'application/json', 'application/xml', 'application/xhtml', 'application/javascript', '+json', '+xml')
_DROPPED = ('script', 'style', 'noscript', 'template', 'svg', 'iframe', 'nav', 'footer', 'header', 'aside')
# What does not count as text of the page when a form is compared with the rest of it.
_NOT_PROSE = ('title', 'form', 'label', 'legend', 'button', 'select', 'textarea')


class WebPageError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclasses.dataclass(frozen=True)
class WebPage:
    url: str
    title: str
    text: str
    content_type: str
    links: tuple[tuple[str, str], ...]


class _PublicResolver(aiohttp.abc.AbstractResolver):
    """Checks the addresses a connection is really made to, so a name cannot change between check and use."""

    def __init__(self):
        self._resolver = DefaultResolver()

    async def resolve(self, host, port=0, family=0):
        found = await self._resolver.resolve(host, port, family)
        for item in found:
            if reason := _reject_reason(ipaddress.ip_address(item['host'])):
                raise UnsafeOutboundUrlError(f'refusing to fetch {host}: {reason}')
        return found

    async def close(self):
        await self._resolver.close()


def _decode(body: bytes, charset: str | None, is_html: bool) -> str:
    """The text of a page, found as a browser does: byte order mark, header, then the page's own declaration."""
    from bs4.dammit import EncodingDetector

    body, marked = EncodingDetector.strip_byte_order_mark(body)
    declared = EncodingDetector.find_declared_encoding(body, is_html=True) if is_html else None
    encoding = marked or charset or declared or 'utf-8'
    if encoding.lower() in ('gb2312', 'gbk'):
        # Browsers read both as their superset, so pages often go beyond the charset they name.
        encoding = 'gb18030'
    try:
        return body.decode(encoding, errors='replace')
    except LookupError:
        if charset:
            raise
        return body.decode('utf-8', errors='replace')


def _prose(element) -> int:
    """The number of characters under an element, without the forms and the controls in it."""
    from bs4.element import NavigableString, Tag

    size, pending = 0, [element]
    while pending:
        for child in pending.pop().children:
            if isinstance(child, Tag):
                if child.name not in _NOT_PROSE:
                    pending.append(child)
            elif type(child) is NavigableString:  # and not a subclass of it, such as a comment
                size += len(''.join(child.split()))
    return size


def _extract(html: str, base: str) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, 'html.parser')
    title = soup.title.get_text(' ', strip=True)[:300] if soup.title else ''
    for element in soup(_DROPPED):
        element.decompose()
    root = soup.find('main') or soup.body or soup
    # ASP.NET Web Forms and similar systems put the whole page into one form. Such a form has more
    # text than there is beside it. Any other form is a widget, such as a search or a sign-up box.
    page_forms, beside = root.find_parents('form')[-1:], _prose(root)
    for form in root('form'):
        if (inside := _prose(form)) > beside:
            beside += inside
            page_forms.append(form)
        else:
            form.decompose()
    for form in page_forms:
        for choice in form('select'):
            choice.decompose()
    body = root if root.name == 'main' else root.find('article') or root
    links, seen = [], set()
    for anchor in body.find_all('a', href=True):
        try:
            target = urllib.parse.urldefrag(urllib.parse.urljoin(base, anchor['href'].strip())).url
        except ValueError:
            # Not an address, such as http://[server-ip]:8080/: the page is read without this link.
            continue
        if target.startswith(('http://', 'https://')) and target not in seen and len(target) <= 500:
            seen.add(target)
            links.append((anchor.get_text(' ', strip=True)[:80], target))
            if len(links) >= MAX_LINKS:
                break
    lines = (' '.join(line.split()) for line in body.get_text('\n').splitlines())
    return title, '\n'.join(line for line in lines if line), tuple(links)


async def read_page(url: str, *, max_bytes: int = MAX_BYTES) -> WebPage:
    """A public page as text. Redirects are followed one by one, each checked like the first."""
    connector = aiohttp.TCPConnector(resolver=_PublicResolver())
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    headers = {
        'User-Agent': 'Mozilla/5.0 (compatible; LangBot)',
        'Accept': 'text/html,text/*,application/json,*/*;q=0.5',
    }
    try:
        async with aiohttp.ClientSession(connector=connector, timeout=timeout, headers=headers) as client:
            for _ in range(MAX_REDIRECTS + 1):
                await asyncio.to_thread(assert_safe_outbound_url, url)
                async with client.get(url, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308) and response.headers.get('Location'):
                        url = urllib.parse.urljoin(url, response.headers['Location'])
                        continue
                    if response.status != 200:
                        raise WebPageError('web_page_status', f'The page answered with HTTP {response.status}')
                    content_type = (response.content_type or '').lower()
                    if not any(part in content_type for part in _TEXT):
                        raise WebPageError('web_page_not_text', f'The address is not a text page ({content_type})')
                    body = b''
                    while len(body) <= max_bytes and (more := await response.content.read(max_bytes + 1 - len(body))):
                        body += more
                    if len(body) > max_bytes:
                        raise WebPageError(
                            'web_page_too_large', f'The page is larger than {max_bytes // (1024 * 1024)} MB'
                        )
                    text = await asyncio.to_thread(_decode, body, response.charset, 'html' in content_type)
                    break
            else:
                raise WebPageError('web_page_redirects', 'The page redirects too often')
    except UnsafeOutboundUrlError as exc:
        raise WebPageError('web_page_refused', str(exc)) from exc
    except (aiohttp.ClientError, TimeoutError, LookupError) as exc:
        if isinstance(exc.__cause__, UnsafeOutboundUrlError):
            raise WebPageError('web_page_refused', str(exc.__cause__)) from exc
        raise WebPageError('web_page_unreachable', 'The page could not be read') from exc
    if 'html' not in content_type:
        return WebPage(url, '', text, content_type, ())
    title, text, links = await asyncio.to_thread(_extract, text, url)
    return WebPage(url, title, text, content_type, links)
