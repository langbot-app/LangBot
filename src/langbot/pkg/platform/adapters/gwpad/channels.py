"""Download one verified Channels video without forwarding its short-lived URL."""

import asyncio
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

import aiofiles
import aiohttp
from langbot_plugin.api.entities.builtin.platform import message as msg

from langbot.pkg.utils import httpclient
from langbot.pkg.utils.paths import get_data_root
from .client import GWPadClient, GWPadError

CACHE = Path(get_data_root()) / 'temp' / 'gwpad-channels'


def _detail_body(feed: dict) -> dict:
    raw = (feed.get('download_context') or {}).get('body') or {}
    body = {}
    for key, field in (
        ('Id', 'object_id'),
        ('ObjectNonceId', 'object_nonce_id'),
        ('FinderUsername', 'finder_username'),
    ):
        value = raw.get(key) or feed.get(field)
        if not isinstance(value, str) or not value.strip() or feed.get(field, value) != value:
            raise GWPadError('Missing or inconsistent Channels card identity')
        body[key] = value
    if not re.fullmatch('[0-9]{1,20}', body['Id']) or not 0 < int(body['Id']) < 2**64:
        raise GWPadError('Invalid Channels object ID')
    return body


def _validate(path: Path, size: int):
    # Check top-level box extents, including 64-bit sizes and final open-ended mdat.
    found = set()
    offset = 0
    with path.open('rb') as stream:
        if os.fstat(stream.fileno()).st_size != size:
            raise GWPadError('Incomplete Channels file')
        while offset < size:
            stream.seek(offset)
            header = stream.read(8)
            if len(header) != 8:
                raise GWPadError('Truncated MP4 box')
            length = int.from_bytes(header[:4], 'big')
            kind = header[4:]
            minimum = 8
            if length == 1:
                minimum = 16
                length = int.from_bytes(stream.read(8), 'big')
            elif length == 0:
                length = size - offset
            if length < minimum or offset + length > size or (offset == 0 and kind != b'ftyp'):
                raise GWPadError('Invalid Channels MP4')
            if length > minimum:
                found.add(kind)
            offset += length
    if not {b'ftyp', b'moov', b'mdat'} <= found:
        raise GWPadError('Missing Channels MP4 boxes')


def _temporary():
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    for item in CACHE.glob('clip-*'):
        try:
            if item.suffix in ('.mp4', '.part') and item.stat().st_mtime < time.time() - 86400:
                item.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
    fd, name = tempfile.mkstemp(prefix='clip-', suffix='.part', dir=CACHE)
    os.close(fd)
    return Path(name)


async def _stream(client: GWPadClient, url: str, size: int, path: Path):
    parsed = urlsplit(url)
    params = parse_qs(parsed.query)
    if (
        (
            (parsed.scheme or parsed.netloc)
            and (parsed.scheme, parsed.netloc) != (urlsplit(client.api).scheme, urlsplit(client.api).netloc)
        )
        or parsed.path not in ('/api/Search/Channels/Media', '/v1/Search/Channels/Media')
        or params.get('download') != ['1']
        or len(params.get('media_token', [])) != 1
    ):
        raise GWPadError('Invalid Channels media route')
    offset = 0
    async with aiofiles.open(path, 'wb') as out:
        while offset < size:
            headers = {**client._headers, 'Range': f'bytes={offset}-', 'Accept-Encoding': 'identity'}
            async with httpclient.get_session().get(
                client.api + '/Search/Channels/Media',
                params={'download': '1', 'media_token': params['media_token'][0]},
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_read=60),
            ) as response:
                if response.content_type not in ('video/mp4', 'application/octet-stream'):
                    raise GWPadError('Unavailable Channels media')
                if response.status == 206:
                    match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range', ''))
                    if not match or int(match[1]) != offset or int(match[3]) != size:
                        raise GWPadError('Inconsistent Channels range')
                    stop = int(match[2]) + 1
                elif response.status == 200 and not offset:
                    stop = size
                else:
                    raise GWPadError('Unexpected Channels response')
                if not offset < stop <= size or response.content_length not in (None, stop - offset):
                    raise GWPadError('Invalid Channels length')
                async for chunk in response.content.iter_chunked(256 * 1024):
                    offset += len(chunk)
                    if offset > stop:
                        raise GWPadError('Oversized Channels range')
                    await out.write(chunk)
                if offset != stop:
                    raise GWPadError('Incomplete Channels range')


async def download(client: GWPadClient, feed: dict, mid: str) -> msg.File:
    body = _detail_body(feed)
    detail = await client.request('/Finder/GetCommentDetail', body)
    obj = detail.get('object_details') or {}
    if str(obj.get('object_id')) != body['Id']:
        raise GWPadError('Channels object mismatch')
    videos = [v for v in obj.get('media', []) if v.get('media_type') == 4]
    if len(videos) != 1 or videos[0].get('download_error_code'):
        raise GWPadError('Unavailable or ambiguous Channels video')
    video = videos[0]
    size = video.get('download_size_bytes') or video.get('file_size')
    if type(size) is not int or size <= 0 or not video.get('download_url'):
        raise GWPadError('Unverified Channels media')
    part = _temporary()
    try:
        async with asyncio.timeout(1800):
            await _stream(client, video['download_url'], size, part)
            await asyncio.to_thread(_validate, part, size)
        saved = part.with_suffix('.mp4')
        part.replace(saved)
        return msg.File(id=mid, name='channels-' + body['Id'] + '.mp4', size=size, path=str(saved))
    finally:
        part.unlink(missing_ok=True)
