"""Read image and voice content from QWPad unified events."""

import asyncio
import base64
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import aiohttp

from langbot_plugin.api.entities.builtin.platform import message as msg

from ....utils import audio, httpclient
from .client import QWPadClient, QWPadError, decimal_id

IMAGE_TYPES = frozenset({1, 7, 14, 19, 48, 63, 101})
VOICE_TYPES = frozenset({9, 16, 21, 50, 216})
MEDIA_TYPES = IMAGE_TYPES | VOICE_TYPES


def object_fields(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def value_from(sources: tuple[dict, ...], *keys: str) -> str:
    return next(
        (
            value.strip()
            for source in sources
            for key in keys
            if isinstance(value := source.get(key), str) and value.strip()
        ),
        '',
    )


def positive_int(value: object) -> int:
    uid = decimal_id(value)
    return int(uid) if uid and int(uid) < 2**64 else 0


def size_from(sources: tuple[dict, ...], *keys: str) -> int:
    return next((size for source in sources for key in keys if (size := positive_int(source.get(key)))), 0)


def message_parts(item: dict) -> tuple[dict, dict, int | None]:
    native = object_fields(item.get('message'))
    structured = object_fields(native.get('structured'))
    kind = native.get('msgType')
    return native, structured, kind if kind is not None else structured.get('msgType')


def public_socket(address_info):
    family, kind, protocol, _, address = address_info
    ip = ipaddress.ip_address(address[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise OSError('QWPad storage address is not public')
    return socket.socket(family, kind, protocol)


async def download_storage(url: str) -> bytes:
    """Download the returned storage object without forwarding account credentials."""
    timeout = aiohttp.ClientTimeout(total=8)
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(socket_factory=public_socket), timeout=timeout
        ) as session:
            for _ in range(4):
                parsed = urlsplit(url)
                if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username is not None:
                    raise QWPadError('Invalid QWPad storage URL')
                async with session.get(url, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308) and (location := response.headers.get('Location')):
                        url = urljoin(url, location)
                        continue
                    if response.status != 200:
                        raise QWPadError(f'QWPad storage returned HTTP {response.status}')
                    return await httpclient.read_limited(response)
    except (aiohttp.ClientError, ValueError, OSError, TimeoutError):
        raise QWPadError('QWPad storage download failed') from None
    raise QWPadError('QWPad storage returned too many redirects')


def image_type(data: bytes) -> str:
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpeg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if data.startswith(b'BM'):
        return 'bmp'
    return ''


def download_requests(kind: int, sources: tuple[dict, ...]):
    aes = value_from(sources, 'fileAeskey', 'fileAesKey', 'fileKey', 'aesKey', 'fileaeskey', 'openimCdnLdAesKey')
    size = size_from(sources, 'fileSize', 'size', 'sizeBytes')
    file_id = value_from(sources, 'fileId', 'fileid', 'cdnFileId', 'thumbnailFileId')
    if file_id and aes:
        file_type = 5 if kind in VOICE_TYPES else 1
        if kind in IMAGE_TYPES and any(source.get('imageHasHd') in (0, False, '0') for source in sources):
            file_type = 2
        yield '/cloud/wxWorkDownload', {'fileId': file_id, 'fileAeskey': aes, 'fileSize': size, 'fileType': file_type}

    if kind not in (101, 216) or not aes or not (auth := value_from(sources, 'fileAuthKey', 'fileAuthkey', 'authKey')):
        return
    candidates = (
        [
            (value_from(sources, 'fileBigHttpUrl'), size_from(sources, 'fileBigSize'), 1),
            (value_from(sources, 'fileMiddleHttpUrl'), size_from(sources, 'fileMiddleSize'), 2),
            (value_from(sources, 'fileThumbHttpUrl'), size_from(sources, 'fileThumbSize'), 3),
        ]
        if kind == 101
        else [(value_from(sources, 'fileHttpUrl', 'fileUrl'), size, 5)]
    )
    for url, file_size, file_type in candidates:
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if (
            parsed.scheme in ('http', 'https')
            and parsed.hostname == 'imunion.weixin.qq.com'
            and parsed.username is None
        ):
            yield (
                '/cloud/wxDownload',
                {
                    'fileUrl': url,
                    'fileAeskey': aes,
                    'fileAuthkey': auth,
                    'fileSize': file_size,
                    'fileType': file_type,
                },
            )


async def transcribe_voice(client: QWPadClient, message_id: int, seq: int) -> str:
    async with asyncio.timeout(12):
        task = await client.request('/msg/voiceToTextApply', body={'msgServerId': message_id}, timeout=5)
        voice_id = task.get('voiceId')
        if not isinstance(voice_id, str) or not voice_id.strip():
            return ''
        payload = {'msgServerId': message_id, 'voiceId': voice_id}
        if seq:
            payload['seq'] = seq
        while True:
            result = await client.request('/msg/voiceToTextQuery', body=payload, timeout=5)
            if result.get('isEnd') is True:
                return value_from((result,), 'text')
            await asyncio.sleep(0.8)


async def receive_media(client: QWPadClient, item: dict) -> msg.MessageComponent | None:
    native, structured, kind = message_parts(item)
    if kind not in MEDIA_TYPES:
        return None
    data = object_fields(structured.get('msgData')) or object_fields(native.get('msgData'))
    content = object_fields(object_fields(item.get('display')).get('content'))
    sources = (data, object_fields(data.get('fileInfo')), object_fields(content.get('media')))
    voice = kind in VOICE_TYPES
    if voice:
        if transcript := value_from((data, content), 'transcript', 'voiceText'):
            return msg.Plain(text=transcript)
        server_id = positive_int(structured.get('msgServerId')) or positive_int(native.get('msgServerId'))
        if server_id:
            try:
                transcript = await transcribe_voice(client, server_id, positive_int(structured.get('seq')))
                if transcript:
                    return msg.Plain(text=transcript)
            except (QWPadError, TimeoutError):
                pass

    try:
        async with asyncio.timeout(15):
            for path, payload in download_requests(kind, sources):
                try:
                    result = await client.request(path, body=payload, timeout=7)
                    url = value_from((result,), 'cloudUrl')
                    if not url:
                        continue
                    raw = await download_storage(url)
                except QWPadError:
                    continue
                if voice and audio.detect_audio_format(raw) != 'unknown':
                    seconds = size_from(sources, 'durationSeconds', 'voiceTime', 'duration', 'durationTime')
                    return msg.Voice(base64=base64.b64encode(raw).decode('ascii'), length=seconds)
                if not voice and (format_name := image_type(raw)):
                    encoded = base64.b64encode(raw).decode('ascii')
                    return msg.Image(base64=f'data:image/{format_name};base64,{encoded}')
    except TimeoutError:
        pass
    return None
