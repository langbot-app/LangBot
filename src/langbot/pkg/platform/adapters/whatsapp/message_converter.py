"""Message chain conversion for the WhatsApp Business Cloud API.

WhatsApp sends exactly one message type per request, so an outbound chain is
split into an ordered list of :class:`OutboundMessage` requests. Inbound media
is inlined as a base64 data URL while it fits the inline budget; anything
larger is handed to the adapter as an id-only ``File`` that
``WhatsAppAdapter.open_file_stream`` resolves lazily.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import datetime
import mimetypes
import typing

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
from langbot_plugin.api.entities.builtin.platform import message as platform_message

from langbot.pkg.utils import audio as audio_utils
from langbot.pkg.utils import httpclient

from .errors import NotSupportedError
from .types import (
    DEFAULT_MAX_MEDIA_BYTES,
    MAX_CAPTION_LENGTH,
    MAX_FILENAME_LENGTH,
    MAX_TEXT_LENGTH,
    MEDIA_SIZE_LIMITS,
)

# Audio containers Meta accepts for an audio message.
AUDIO_MIME_TYPES: dict[str, str] = {
    'aac': 'audio/aac',
    'amr': 'audio/amr',
    'mp3': 'audio/mpeg',
    'mpeg': 'audio/mpeg',
    'm4a': 'audio/mp4',
    'mp4': 'audio/mp4',
    'ogg': 'audio/ogg',
    'opus': 'audio/ogg',
}

DEFAULT_IMAGE_MIME = 'image/jpeg'

FALLBACK_EXTENSIONS: dict[str, str] = {
    'image': '.jpg',
    'sticker': '.webp',
    'audio': '.ogg',
    'video': '.mp4',
    'document': '.bin',
}


@dataclasses.dataclass
class MediaUpload:
    """Bytes that must be uploaded before the message that carries them."""

    content: bytes
    filename: str
    mime_type: str


@dataclasses.dataclass
class OutboundMessage:
    """One Cloud API message request, plus what has to happen before sending it."""

    type: str
    body: dict
    media: MediaUpload | None = None
    context_message_id: str | None = None


def split_text(text: str) -> list[str]:
    """Split a text body into WhatsApp-sized chunks so long answers still send."""
    if not text:
        return []
    return [text[index : index + MAX_TEXT_LENGTH] for index in range(0, len(text), MAX_TEXT_LENGTH)]


def _timestamp(message: dict) -> datetime.datetime:
    try:
        return datetime.datetime.fromtimestamp(int(message.get('timestamp') or 0))
    except (TypeError, ValueError):
        return datetime.datetime.now()


def _extension(mime_type: str, fallback: str) -> str:
    guessed = mimetypes.guess_extension((mime_type or '').split(';')[0].strip())
    return guessed or fallback


def _media_filename(media: dict, mime_type: str, fallback: str) -> str:
    name = str(media.get('filename') or '').strip()
    if name:
        return name[:MAX_FILENAME_LENGTH]
    return f'whatsapp-{str(media.get("id") or "media")}{_extension(mime_type, fallback)}'[:MAX_FILENAME_LENGTH]


def _data_url(content: bytes, mime_type: str) -> str:
    encoded = base64.b64encode(content).decode('ascii')
    return f'data:{mime_type};base64,{encoded}'


def _decode_data_url(value: str) -> tuple[bytes, str]:
    """Decode a base64 payload that may or may not carry a data-URL header."""
    mime_type = ''
    payload = value
    if value.startswith('data:'):
        header, _, payload = value.partition(',')
        mime_type = header[5:].split(';')[0]
    return base64.b64decode(payload), mime_type


def _read_path(path: str) -> bytes:
    with open(path, 'rb') as handle:
        return handle.read()


def _sniff_image_mime(content: bytes) -> str:
    """Best-effort MIME for inline image bytes that carry no data-URL header."""
    if content.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if content.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if content.startswith(b'RIFF') and content[8:12] == b'WEBP':
        return 'image/webp'
    return DEFAULT_IMAGE_MIME


async def component_bytes(component: typing.Any, *, max_bytes: int) -> tuple[bytes, str]:
    """Resolve an outbound media component to bytes and a MIME type."""
    raw_base64 = getattr(component, 'base64', '') or ''
    if raw_base64:
        return await asyncio.to_thread(_decode_data_url, raw_base64)
    url = str(getattr(component, 'url', '') or '')
    if url.startswith('data:'):
        # Some components carry a data URL in ``url`` instead of ``base64``.
        return await asyncio.to_thread(_decode_data_url, url)
    if url.startswith('file://'):
        path = url[len('file://') :]
        content = await asyncio.to_thread(_read_path, path)
        return content, mimetypes.guess_type(path)[0] or 'application/octet-stream'
    if url.startswith(('http://', 'https://')):
        async with httpclient.get_session(trust_env=True).get(url) as response:
            if response.status >= 400:
                raise ValueError(f'WhatsApp media download returned HTTP {response.status}')
            content = await httpclient.read_limited(response, max_bytes=max_bytes)
            return content, response.headers.get('Content-Type', 'application/octet-stream').split(';')[0]
    path = str(getattr(component, 'path', '') or '')
    if path:
        content = await asyncio.to_thread(_read_path, path)
        return content, mimetypes.guess_type(path)[0] or 'application/octet-stream'
    raise NotSupportedError(f'send_message:whatsapp_component_has_no_bytes:{type(component).__name__}')


def _check_media_size(kind: str, content: bytes) -> None:
    limit = MEDIA_SIZE_LIMITS.get(kind)
    if limit is not None and len(content) > limit:
        raise ValueError(f'WhatsApp {kind} messages are limited to {limit} bytes, got {len(content)}')


def interactive_reply_text(message: dict) -> str:
    """Readable text of an inbound interactive reply, or '' when it carries none."""
    interactive = message.get('interactive')
    if not isinstance(interactive, dict):
        return ''
    for key in ('button_reply', 'list_reply'):
        reply = interactive.get(key)
        if isinstance(reply, dict):
            return str(reply.get('title') or reply.get('id') or '')
    return ''


def _contacts_summary(contacts: typing.Any) -> str:
    if not isinstance(contacts, list):
        return ''
    names = []
    for contact in contacts:
        if not isinstance(contact, dict):
            continue
        name = contact.get('name')
        if isinstance(name, dict):
            names.append(str(name.get('formatted_name') or name.get('first_name') or '').strip())
    return ', '.join(item for item in names if item)


class WhatsAppMessageConverter(abstract_platform_adapter.AbstractMessageConverter):
    """Convert between LangBot message chains and WhatsApp Cloud API messages."""

    # ---- Inbound ----

    @staticmethod
    async def target2yiri(
        message: dict,
        *,
        client: typing.Any = None,
        max_media_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
        logger: typing.Any = None,
    ) -> platform_message.MessageChain:
        """Build a LangBot message chain from one inbound ``messages[]`` entry."""
        components: list[platform_message.MessageComponent] = [
            platform_message.Source(id=str(message.get('id') or ''), time=_timestamp(message))
        ]
        context = message.get('context')
        if isinstance(context, dict) and context.get('id'):
            components.append(platform_message.Quote(id=str(context['id']), origin=platform_message.MessageChain([])))

        kind = str(message.get('type') or '')
        content = message.get(kind) if isinstance(message.get(kind), dict) else {}
        caption = str(content.get('caption') or '')

        if kind == 'text':
            body = str(content.get('body') or '')
            if body:
                components.append(platform_message.Plain(text=body))
        elif kind in ('image', 'sticker', 'audio', 'video', 'document'):
            components.append(
                await _inbound_media(content, kind, client=client, max_media_bytes=max_media_bytes, logger=logger)
            )
        elif kind == 'location':
            components.append(
                platform_message.Unknown(
                    text='[location] {} {} ({}, {})'.format(
                        str(content.get('name') or '').strip(),
                        str(content.get('address') or '').strip(),
                        content.get('latitude'),
                        content.get('longitude'),
                    ).strip()
                )
            )
        elif kind == 'contacts':
            components.append(platform_message.Unknown(text=f'[contacts] {_contacts_summary(message.get("contacts"))}'))
        elif kind == 'button':
            text = str(content.get('text') or content.get('payload') or '')
            components.append(platform_message.Plain(text=text) if text else platform_message.Unknown(text='[button]'))
        elif kind == 'interactive':
            text = interactive_reply_text(message)
            components.append(
                platform_message.Plain(text=text) if text else platform_message.Unknown(text='[interactive]')
            )
        elif kind == 'reaction':
            components.append(platform_message.Unknown(text=f'[reaction] {content.get("emoji") or ""}'.strip()))
        elif kind == 'order':
            components.append(platform_message.Unknown(text='[order]'))
        elif kind == 'system':
            components.append(platform_message.Unknown(text=f'[system] {content.get("body") or ""}'.strip()))
        else:
            errors = message.get('errors')
            detail = f' {errors}' if errors else ''
            components.append(platform_message.Unknown(text=f'[unsupported whatsapp message: {kind}]{detail}'))

        if caption and kind in ('image', 'video', 'document'):
            components.append(platform_message.Plain(text=caption[:MAX_CAPTION_LENGTH]))
        if all(isinstance(item, (platform_message.Source, platform_message.Quote)) for item in components):
            components.append(platform_message.Unknown(text=f'[unsupported whatsapp message: {kind}]'))
        return platform_message.MessageChain(components)

    # ---- Outbound ----

    @staticmethod
    async def yiri2target(message_chain: platform_message.MessageChain) -> list[OutboundMessage]:
        """Split one chain into the ordered Cloud API requests that carry it."""
        messages: list[OutboundMessage] = []
        buffer: list[str] = []
        context_message_id: str | None = None

        def flush() -> None:
            # Adjacent text components travel as one message, split only at Meta's limit.
            if not buffer:
                return
            text = ''.join(buffer)
            buffer.clear()
            for chunk in split_text(text):
                messages.append(OutboundMessage(type='text', body={'body': chunk}))

        for component in message_chain:
            if isinstance(component, platform_message.Source):
                continue
            if isinstance(component, platform_message.Quote):
                # WhatsApp renders the quoted message itself, so only the reference travels.
                if context_message_id is None and component.id:
                    context_message_id = str(component.id)
                continue
            if isinstance(component, platform_message.Plain):
                buffer.append(component.text or '')
            elif isinstance(component, platform_message.At):
                buffer.append(f'@{component.display or component.target}')
            elif isinstance(component, platform_message.AtAll):
                buffer.append('@All')
            elif isinstance(component, platform_message.Face):
                buffer.append(f'[{component.face_name or component.face_id}]')
            elif isinstance(component, platform_message.Unknown):
                buffer.append(component.text or '')
            elif isinstance(component, platform_message.Image):
                flush()
                messages.append(await _outbound_media(component, 'image'))
            elif isinstance(component, platform_message.Voice):
                flush()
                messages.append(await _outbound_media(component, 'audio'))
            elif isinstance(component, platform_message.File):
                flush()
                messages.append(await _outbound_media(component, 'document'))
            elif isinstance(component, platform_message.Forward):
                flush()
                for node in component.node_list:
                    if node.message_chain:
                        messages.extend(await WhatsAppMessageConverter.yiri2target(node.message_chain))
            else:
                raise NotSupportedError(f'send_message:whatsapp_unsupported_component:{type(component).__name__}')
        flush()

        if messages and context_message_id and messages[0].context_message_id is None:
            messages[0].context_message_id = context_message_id
        return messages

    @staticmethod
    def template_body(name: str, language: str, body_parameters: list[str] | None = None) -> dict:
        """Build the ``template`` object of a template message."""
        body: dict[str, typing.Any] = {'name': name, 'language': {'code': language}}
        if body_parameters:
            body['components'] = [
                {'type': 'body', 'parameters': [{'type': 'text', 'text': value} for value in body_parameters]}
            ]
        return body


async def _inbound_media(
    media: dict,
    kind: str,
    *,
    client: typing.Any,
    max_media_bytes: int,
    logger: typing.Any = None,
) -> platform_message.MessageComponent:
    """Inline an inbound asset, or defer it to the adapter's file stream."""
    media_id = str(media.get('id') or '')
    mime_type = str(media.get('mime_type') or '')
    filename = _media_filename(media, mime_type, FALLBACK_EXTENSIONS[kind])

    if client is None or not media_id:
        return _deferred_media(kind, media_id, filename)

    try:
        content, resolved_mime = await client.download_media(media, max_bytes=max_media_bytes)
    except Exception as exc:
        # An expired URL, a revoked token or an oversized asset must not drop the message.
        # Only the exception type is logged: a transport error can carry a signed media URL.
        if logger is not None:
            await logger.warning(
                f'WhatsApp inbound {kind} download failed ({type(exc).__name__}), deferring by media id'
            )
        return _deferred_media(kind, media_id, filename)

    mime_type = resolved_mime or mime_type or DEFAULT_IMAGE_MIME
    encoded = await asyncio.to_thread(_data_url, content, mime_type)
    if kind in ('image', 'sticker'):
        return platform_message.Image(base64=encoded)
    if kind == 'audio':
        return platform_message.Voice(base64=encoded)
    return platform_message.File(id=media_id, name=filename, size=len(content), base64=encoded)


def _deferred_media(kind: str, media_id: str, filename: str) -> platform_message.MessageComponent:
    """An asset that was not inlined; the adapter streams it on demand by media id."""
    if not media_id:
        return platform_message.Unknown(text=f'[{kind}] {filename}'.strip())
    return platform_message.File(id=media_id, name=filename, size=0)


async def _outbound_media(component: typing.Any, kind: str) -> OutboundMessage:
    """Build one media request, by link, by media id or by upload."""
    body: dict[str, typing.Any] = {}

    if kind == 'audio':
        # Audio format detection is the only reliable MIME source for voice bytes.
        content, audio_format = await audio_utils.extract_voice_bytes(component)
        mime_type = AUDIO_MIME_TYPES.get((audio_format or '').lower())
        if mime_type is None:
            # Meta accepts aac, amr, mpeg, mp4 and ogg (opus); convert anything else.
            try:
                content = await audio_utils.transcode_audio(content, 'ogg', audio_format)
            except Exception as exc:
                raise ValueError(
                    'WhatsApp audio messages accept aac, amr, mpeg, mp4 and ogg (opus); converting '
                    f'{audio_format or "unknown"} audio failed ({type(exc).__name__})'
                ) from exc
            mime_type = 'audio/ogg'
        _check_media_size(kind, content)
        upload = MediaUpload(content=content, filename=f'voice{_extension(mime_type, ".ogg")}', mime_type=mime_type)
        return OutboundMessage(type=kind, body=body, media=upload)

    if kind == 'document':
        name = str(getattr(component, 'name', '') or '')
        if name:
            body['filename'] = name[:MAX_FILENAME_LENGTH]

    url = str(getattr(component, 'url', '') or '')
    if url.startswith(('http://', 'https://')):
        body['link'] = url
        return OutboundMessage(type=kind, body=body)

    if not any(getattr(component, attribute, '') for attribute in ('base64', 'path')):
        # An id-only component is an inbound asset this adapter deferred; send it back by id.
        media_id = str(
            getattr(component, 'id', '') or getattr(component, 'image_id', '') or getattr(component, 'voice_id', '')
        )
        if media_id:
            body['id'] = media_id
            return OutboundMessage(type=kind, body=body)

    content, mime_type = await component_bytes(
        component, max_bytes=MEDIA_SIZE_LIMITS.get(kind) or DEFAULT_MAX_MEDIA_BYTES
    )
    _check_media_size(kind, content)
    name = str(getattr(component, 'name', '') or '') or f'whatsapp-{kind}{_extension(mime_type, ".bin")}'
    if not mime_type:
        # Inline bytes without a data-URL header carry no MIME type. An image has no file name
        # to guess from, so its magic number decides; anything else falls back to the name.
        if kind == 'image':
            mime_type = _sniff_image_mime(content)
        else:
            mime_type = mimetypes.guess_type(name)[0] or 'application/octet-stream'
    return OutboundMessage(
        type=kind,
        body=body,
        media=MediaUpload(content=content, filename=name[:MAX_FILENAME_LENGTH], mime_type=mime_type),
    )
