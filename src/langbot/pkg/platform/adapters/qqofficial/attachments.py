"""Convert inbound QQ attachments and quoted images in delivery order."""

import asyncio
import mimetypes
from urllib.parse import urlsplit

from langbot_plugin.api.entities.builtin.platform import message

from langbot.pkg.utils import image
from langbot.pkg.utils.outbound_url import UnsafeOutboundUrlError, assert_safe_outbound_url


async def _attachment(item: dict) -> message.MessageComponent:
    mime = item.get('content_type')
    mime = mime.partition(';')[0].strip().lower() if isinstance(mime, str) else ''
    is_voice = mime == 'voice' or mime.startswith('audio/')
    is_file = mime == 'file' or mime.startswith(('video/', 'application/', 'text/'))
    if not (is_voice or is_file or mime == 'image' or mime.startswith('image/')):
        raise ValueError('Unsupported QQ attachment type')
    url = item.get('url')
    if is_voice:
        url = item.get('voice_wav_url') or url
    if not isinstance(url, str) or not url.strip():
        raise ValueError('Missing QQ attachment URL')
    url = url.strip()
    if url.startswith('//'):
        url = 'https:' + url
    elif not urlsplit(url).scheme:
        url = 'https://' + url
    # Check both inline downloads and links handed off for deferred reads.
    await asyncio.to_thread(assert_safe_outbound_url, url)

    if mime == 'image':
        # Older single-image events may not specify the media subtype.
        return message.Image(url=url)
    if mime.startswith('image/'):
        try:
            data = await image.get_qq_official_image_base64(pic_url=url, content_type=mime)
        except UnsafeOutboundUrlError:
            raise
        except Exception:
            # A transient download error must not discard this or later images.
            return message.Image(url=url)
        return message.Image(url=url, base64=data)
    if is_voice:
        return message.Voice(url=url)
    name = item.get('filename')
    name = name.replace('\\', '/').rsplit('/', 1)[-1] if isinstance(name, str) else ''
    if not name:
        name = 'attachment' + (mimetypes.guess_extension(mime) or '')
    size = item.get('size')
    return message.File(url=url, name=name, size=size if type(size) is int and size > 0 else 0)


async def qqofficial_attachments(items: list) -> list[message.MessageComponent]:
    """Keep one component per entry, without exposing rejected URLs in diagnostics."""
    components = []
    for item in items:
        try:
            components.append(await _attachment(item if isinstance(item, dict) else {}))
        except ValueError:
            components.append(message.Plain(text='[QQ attachment unavailable]'))
    return components
