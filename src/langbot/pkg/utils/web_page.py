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
# Controls of a form. Their text is not text of the page.
_CONTROLS = ('title', 'label', 'legend', 'button', 'select', 'textarea')
_BUTTON_TYPES = ('hidden', 'submit', 'button', 'image', 'reset')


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


def _survey(element) -> tuple[int, set[str]]:
    """The number of characters under an element and what else is there, both without the forms in it.

    ``article`` is an article with text, ``field`` something to fill in and ``viewstate`` the mark
    of ASP.NET Web Forms. A ``field`` in an article is an ``article field`` as well.
    """
    from bs4.element import NavigableString, Tag

    size, found = 0, set()
    pending = [(element, True, element.name == 'article')]
    while pending:
        parent, is_text, in_article = pending.pop()
        for child in parent.children:
            if isinstance(child, Tag):
                if child.name == 'form':
                    continue
                if child.name == 'input' and child.get('name') == '__VIEWSTATE':
                    found.add('viewstate')
                elif child.name == 'textarea' or (
                    child.name == 'input' and str(child.get('type')).lower() not in _BUTTON_TYPES
                ):
                    found.update(('field', 'article field') if in_article else ('field',))
                pending.append((child, is_text and child.name not in _CONTROLS, in_article or child.name == 'article'))
            elif is_text and type(child) is NavigableString:  # and not a subclass of it, such as a comment
                length = len(''.join(child.split()))
                size += length
                if in_article and length:
                    found.add('article')
    return size, found


def _drop_widgets(root) -> None:
    """Remove the forms under an element, such as a search or a sign-up box, but not one around the page.

    ASP.NET Web Forms and similar systems put the whole page into one form.
    """
    beside, found_beside = _survey(root)
    forms = [(form, *_survey(form)) for form in root('form')]
    with_article = [found for _, _, found in forms if 'article' in found and 'article field' not in found]
    page_forms = root.find_parents('form')[-1:]
    for form, inside, found in forms:
        if 'viewstate' in found:
            is_page = True
        elif found in with_article and len(with_article) == 1 and 'article' not in found_beside:
            is_page = True
        elif 'field' in found:
            is_page = inside > 0 and not beside
        else:
            is_page = inside > beside
        if is_page:
            beside += inside
            page_forms.append(form)
        else:
            form.decompose()
    for form in page_forms:
        for choice in form('select'):
            choice.decompose()


def _with_text(element):
    return element if element and element.get_text(strip=True) else None


def _extract(html: str, base: str) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, 'html.parser')
    title = soup.title.get_text(' ', strip=True)[:300] if soup.title else ''
    for element in soup(_DROPPED):
        element.decompose()
    root = _with_text(soup.find('main')) or soup.body or soup
    _drop_widgets(root)
    body = root if root.name == 'main' else _with_text(root.find('article')) or root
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
