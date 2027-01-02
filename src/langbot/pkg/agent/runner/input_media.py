"""Single source of truth for the media of an inbound message.

Every Runner input is derived from one ordered list of media collected from the
platform message chain:

- ``contents`` are what the model sees; each media item is preceded by a text
  marker such as ``[attachment att-1: image photo.jpg]`` at its position.
- ``attachments`` describe the same media one-to-one as metadata only.
- Bytes are read on demand by ref (``read_input_attachment``) or imported into a
  Box. They never travel inside attachment descriptors.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import io
import mimetypes
import os
import typing

import langbot_plugin.api.entities.builtin.platform.message as platform_message
from langbot_plugin.api.entities.builtin.provider import message as provider_message
from langbot_plugin.api.entities.builtin.runner.input import InputAttachment

from ...entity.errors.platform import SafeAttachmentError
from ...platform.face_text import face_to_model_text
from ...utils import httpclient

MediaComponent = typing.Union[platform_message.Image, platform_message.Voice, platform_message.File]

MEDIA_TYPES = (platform_message.Image, platform_message.Voice, platform_message.File)
_MEDIA_CONTENT_TYPES = frozenset({'image_url', 'image_base64', 'file_url', 'file_base64'})

# Bounds every single attachment materialized into Host memory.
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
# Bounds the cumulative bytes one run may read through read_input_attachment.
MAX_RUN_READ_BYTES = 50 * 1024 * 1024

ORIGIN_MESSAGE = 'message'
ORIGIN_QUOTE = 'quote'


def _marker(ref, kind, name):
    label = f'{kind} {name}' if name else kind
    return f'[attachment {ref}: {label}]'


def append_artifacts(agent_input, files):
    """Render authorized metadata in caller order without embedding file content."""
    for item in files:
        attachment = InputAttachment(
            ref=item['id'],
            source='artifact',
            name=item['name'],
            size=item['size'],
            mime_type=item['mime_type'],
            type='image' if item['mime_type'].startswith('image/') else 'file',
        )
        agent_input.attachments.append(attachment)
        agent_input.contents.append(
            provider_message.ContentElement.from_text(_marker(attachment.ref, attachment.type, attachment.name))
        )


@dataclasses.dataclass(frozen=True)
class InputMedia:
    """One media component of the current message, addressed by ``ref``."""

    ref: str
    component: MediaComponent
    origin: str = ORIGIN_MESSAGE

    @property
    def kind(self) -> str:
        if isinstance(self.component, platform_message.Image):
            return 'image'
        if isinstance(self.component, platform_message.Voice):
            return 'voice'
        return 'file'

    @property
    def name(self) -> str | None:
        return getattr(self.component, 'name', None) or None

    @property
    def mime_type(self) -> str | None:
        return _data_url_mime(getattr(self.component, 'base64', None)) or (
            mimetypes.guess_type(self.name)[0] if self.name else None
        )

    @property
    def platform_id(self) -> str | None:
        component = self.component
        value = getattr(component, 'image_id', None) or getattr(component, 'voice_id', None)
        if isinstance(component, platform_message.File):
            value = component.id
        return str(value) if value else None

    @property
    def url(self) -> str | None:
        url = getattr(self.component, 'url', None)
        return url if isinstance(url, str) and url.startswith(('http://', 'https://')) else None

    def marker(self) -> str:
        """Text marker that places this media in the input text."""
        return _marker(self.ref, self.kind, self.name)

    def to_attachment(self, *, include_content: bool = False) -> dict[str, typing.Any]:
        """``InputAttachment`` payload for this media.

        ``include_content`` keeps the inline payload for Host-internal transport
        (event envelopes); ``prepare_input_files`` moves it into the run's
        registry before a Runner sees the descriptor.
        """
        size = getattr(self.component, 'size', None)
        attachment = {
            'ref': self.ref,
            'type': self.kind,
            'source': self.origin,
            'name': self.name,
            'mime_type': self.mime_type,
            'size': size if isinstance(size, int) and size > 0 else None,
            'id': self.platform_id,
            'url': self.url,
        }
        if include_content:
            attachment['content'] = getattr(self.component, 'base64', None) or None
        return attachment


@dataclasses.dataclass
class RenderedInput:
    """Runner input derived from a message chain."""

    contents: list[provider_message.ContentElement]
    media: list[InputMedia]
    # Plain text without markers, kept for the user_message_text variable.
    plain_text: str

    @property
    def text(self) -> str:
        return ''.join(item.text or '' for item in self.contents if item.type == 'text')

    def attachments(self, *, include_content: bool = False) -> list[dict[str, typing.Any]]:
        return [media.to_attachment(include_content=include_content) for media in self.media]


def _data_url_mime(value: typing.Any) -> str | None:
    if isinstance(value, str) and value.startswith('data:') and ';base64,' in value:
        return value[5 : value.index(';base64,')] or None
    return None


def render_input(
    chain: typing.Iterable[platform_message.MessageComponent] | None,
    *,
    include_quotes: bool,
    include_other_text: bool = False,
) -> RenderedInput:
    """Render a message chain into model contents and ordered media.

    Args:
        chain: Platform message chain of the current message.
        include_quotes: Render quoted messages and expose their media.
        include_other_text: Render non-media components without a dedicated
            projection (such as mentions) with their string form.
    """
    contents: list[provider_message.ContentElement] = []
    media: list[InputMedia] = []
    plain_parts: list[str] = []

    def add_text(text: str, *, plain: bool = True) -> None:
        if not text:
            return
        contents.append(provider_message.ContentElement.from_text(text))
        if plain:
            plain_parts.append(text)

    def add_media(component: MediaComponent, origin: str) -> None:
        item = InputMedia(ref=f'att-{len(media) + 1}', component=component, origin=origin)
        media.append(item)
        add_text(item.marker(), plain=False)
        if isinstance(component, platform_message.Image):
            if origin == ORIGIN_MESSAGE:
                plain_parts.append('[Image]')

    def render(components: typing.Iterable[platform_message.MessageComponent], origin: str, depth: int = 0) -> None:
        for component in components:
            # Quoted text stays out of the plain user_message_text variable.
            plain = origin == ORIGIN_MESSAGE
            if isinstance(component, platform_message.Plain):
                add_text(component.text, plain=plain)
            elif isinstance(component, platform_message.Face):
                add_text(face_to_model_text(component), plain=plain)
            elif isinstance(component, MEDIA_TYPES):
                add_media(component, origin)
            elif isinstance(component, platform_message.Forward):
                if not component.node_list:
                    if include_other_text:
                        add_text(str(component), plain=plain)
                    continue
                if depth >= 16:
                    add_text('[forwarded messages omitted: nesting limit]', plain=plain)
                    continue
                for node in component.node_list:
                    sender = node.sender_name or node.sender_id
                    label = f' from {sender}' if sender else ''
                    add_text(f'[forwarded message{label}]\n', plain=plain)
                    render(node.message_chain or [], origin, depth + 1)
                    add_text('\n[/forwarded message]', plain=plain)
            elif isinstance(component, platform_message.Quote):
                if include_quotes and origin == ORIGIN_MESSAGE:
                    start = len(contents)
                    sender = f' from {component.sender_id}' if component.sender_id else ''
                    add_text(f'[quoted message{sender}]\n', plain=False)
                    render(component.origin, ORIGIN_QUOTE, depth + 1)
                    if len(contents) == start + 1:
                        # Nothing quoted to show, such as a thread root reference.
                        del contents[start:]
                    else:
                        add_text('\n[/quoted message]', plain=False)
            elif include_other_text and not isinstance(component, platform_message.Source):
                add_text(str(component), plain=plain)

    try:
        components = list(chain or [])
    except TypeError:
        components = []
    render(components, ORIGIN_MESSAGE)
    return RenderedInput(contents=contents, media=media, plain_text=''.join(plain_parts))


def include_quoted_messages(query: typing.Any) -> bool:
    """Use the admitted message policy. Unbound legacy callers used to render quotes."""
    config = getattr(query, 'pipeline_config', None) or {}
    return bool(config.get('trigger', {}).get('misc', {}).get('combine-quote-message', True))


def query_input(query: typing.Any) -> RenderedInput:
    """Share one fallback projection across steering, run admission and file lookup."""
    pinned = getattr(query, '_runner_input', None)
    if not isinstance(pinned, RenderedInput):
        pinned = render_input(getattr(query, 'message_chain', None), include_quotes=include_quoted_messages(query))
        object.__setattr__(query, '_runner_input', pinned)
    return pinned


def media_by_ref(query: typing.Any) -> dict[str, InputMedia]:
    """Media addressable by ref for one execution query."""
    return {item.ref: item for item in query_input(query).media}


def has_attachments(agent_input) -> bool:
    """Check for media before steering, without allocating refs or opening the source."""
    return bool(agent_input.attachments) or any(
        content.type in _MEDIA_CONTENT_TYPES for content in getattr(agent_input, 'contents', ())
    )


def prepare_input_files(query, agent_input, previous) -> dict:
    """Register the media a Runner may read or import by ref, without any I/O.

    Platform media keep the refs they were rendered with. Attachments supplied
    by an event envelope are registered from their own payload under their ref,
    or a fresh one. Descriptors never carry inline bytes to Runners.
    Only platform-origin components may carry a Host-local path; a path in an
    event envelope is metadata, never permission to read the Host filesystem.
    """
    media = media_by_ref(query)
    components = {ref: item.component for ref, item in media.items()}
    components.update(previous or {})
    if not agent_input.attachments:
        agent_input.attachments = [InputAttachment.model_validate(item.to_attachment()) for item in media.values()]

    def source_key(item):
        return item.type, item.url, item.content, item.name

    by_source = None
    content_attachments = {}
    for index, content in enumerate(agent_input.contents):
        candidate = _content_attachment(content)
        if candidate is None:
            continue
        if by_source is None:
            by_source = {source_key(item): item for item in agent_input.attachments}
            # A plugin can echo admitted inline media while editing model content.
            # Match against the pinned source without carrying bytes in the envelope
            # or hashing them on ordinary text-only turns.
            for item in agent_input.attachments:
                source = media.get(item.ref)
                if source is not None and (inline := getattr(source.component, 'base64', None)):
                    by_source[(source.kind, None, inline, source.name)] = item
        key = source_key(candidate)
        attachment = by_source.get(key)
        if attachment is None:
            attachment = by_source[key] = candidate
            agent_input.attachments.append(attachment)
        content_attachments[index] = attachment

    for attachment in agent_input.attachments:
        attachment.path = None
        if attachment.ref and attachment.ref in components:
            attachment.content = None
            attachment.url = None
            continue
        kind = (attachment.type or 'file').lower()
        cls = {'image': platform_message.Image, 'voice': platform_message.Voice}.get(kind, platform_message.File)
        fields = {'url': attachment.url or '', 'base64': attachment.content or ''}
        if cls is platform_message.File:
            fields.update(name=attachment.name or '', id=attachment.id or '')
        elif cls is platform_message.Image:
            fields.update(image_id=attachment.id or '')
        else:
            fields.update(voice_id=attachment.id or '')
        ref = attachment.ref
        if not ref:
            index = len(components) + 1
            while f'att-{index}' in components:
                index += 1
            ref = f'att-{index}'
        components[ref] = cls(**fields)
        attachment.ref, attachment.content, attachment.url = ref, None, None

    normalized = []
    for index, content in enumerate(agent_input.contents):
        if content.type not in _MEDIA_CONTENT_TYPES:
            normalized.append(content)
            continue
        attachment = content_attachments.get(index)
        if attachment is not None:
            normalized.append(
                provider_message.ContentElement.from_text(_marker(attachment.ref, attachment.type, attachment.name))
            )
        else:
            normalized.append(provider_message.ContentElement.from_text('[attachment unavailable]'))
    agent_input.contents = normalized
    return components


def _content_attachment(content):
    """Describe one item carried only in an event envelope."""
    if content.type == 'image_url' and content.image_url and content.image_url.url:
        return InputAttachment(type='image', url=content.image_url.url)
    if content.type == 'image_base64' and content.image_base64:
        return InputAttachment(type='image', content=content.image_base64)
    if content.type == 'file_url' and content.file_url:
        return InputAttachment(type='file', url=content.file_url, name=content.file_name)
    if content.type == 'file_base64' and content.file_base64:
        return InputAttachment(type='file', content=content.file_base64, name=content.file_name)
    return None


def remembered_media(query: typing.Any) -> list[InputMedia] | None:
    """Media list pinned by ``remember_media``, if any."""
    pinned = getattr(query, '_runner_input', None)
    return pinned.media if isinstance(pinned, RenderedInput) else None


def remember_media(query: typing.Any, media: list[InputMedia]) -> None:
    """A processed prompt owns its text. Even an empty selection replaces the fallback."""
    object.__setattr__(query, '_runner_input', RenderedInput(contents=[], media=list(media), plain_text=''))


_TRANSFER_BLOCK = 64 * 1024
_BINARY = 'application/octet-stream'


async def copy_component(
    component: MediaComponent,
    adapter: typing.Any,
    max_bytes: int,
    write: typing.Callable[[bytes], typing.Awaitable[None]],
) -> str:
    """Resolve the source once and feed a bounded memory or file writer in order."""
    is_file = isinstance(component, platform_message.File)
    inline = getattr(component, 'base64', None)
    url = getattr(component, 'url', None)
    path = getattr(component, 'path', None)
    # Only streaming File sources use the larger transfer allowance. A local path
    # or inline value retains its original whole-file ceiling.
    direct = isinstance(url, str) and url.startswith(('http://', 'https://'))
    if not is_file or inline or (path and not direct):
        max_bytes = min(max_bytes, MAX_ATTACHMENT_BYTES)

    remaining = max_bytes

    async def emit(block: bytes):
        nonlocal remaining
        # Enforce decoded bytes as well as the wire limit, including compressed HTTP bodies.
        remaining -= len(block)
        if remaining < 0:
            raise SafeAttachmentError('Attachment exceeds the size limit')
        await write(block)

    if inline:
        data = inline.split(';base64,', 1)[1] if isinstance(inline, str) and ';base64,' in inline else inline
        if not isinstance(data, (str, bytes)) or len(data) > 4 * ((max_bytes + 2) // 3):
            raise ValueError('Invalid inline attachment')
        await emit(base64.b64decode(data))
        return _data_url_mime(inline) or _BINARY

    if direct:
        return await _download(url, max_bytes, emit)
    if path:
        import aiofiles

        if await asyncio.to_thread(os.path.getsize, path) > max_bytes:
            raise SafeAttachmentError('Attachment exceeds the size limit')
        async with aiofiles.open(path, 'rb') as handle:
            while block := await handle.read(_TRANSFER_BLOCK):
                await emit(block)
        return _BINARY

    key = getattr(component, 'id', None) or getattr(component, 'image_id', None) or getattr(component, 'voice_id', None)
    opener = getattr(adapter, 'open_file_stream', None)
    stream = opener(key) if is_file and key and callable(opener) and not url else None
    if stream is not None:
        async with contextlib.aclosing(stream):
            async for block in stream:
                await emit(block)
        return _BINARY

    resolve = getattr(adapter, 'get_file_url', None)
    url = await resolve(str(key)) if key and callable(resolve) else None
    if not isinstance(url, str) or not url.startswith(('http://', 'https://')):
        raise ValueError('No attachment source')
    return await _download(url, max_bytes, emit)


async def _download(url: str, max_bytes: int, emit) -> str:
    import httpx

    async with httpx.AsyncClient(timeout=30, event_hooks=httpclient.httpx_response_limit_hooks(max_bytes)) as client:
        async with client.stream('GET', url) as response:
            response.raise_for_status()
            async for block in response.aiter_bytes(chunk_size=_TRANSFER_BLOCK):
                await emit(block)
            return response.headers.get('Content-Type', _BINARY)


async def read_component_bytes(
    component: typing.Any,
    *,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
    adapter: typing.Any = None,
) -> tuple[bytes, str] | None:
    """Collect a bounded whole read using the same source selection as the spool."""
    body = io.BytesIO()

    async def append(block):
        body.write(block)

    try:
        mime = await copy_component(component, adapter, max_bytes, append)
        return body.getvalue(), mime
    except Exception:
        return None
