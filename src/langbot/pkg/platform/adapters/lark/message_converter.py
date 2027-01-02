from __future__ import annotations

import base64
import asyncio

from langbot.pkg.platform.sources.lark import (
    LarkMessageConverter as LegacyLarkMessageConverter,
    _decode_lark_base64_limited,
    _read_lark_path_limited,
    _read_lark_response_file_limited,
    _MAX_LARK_MEDIA_BYTES,
)
import datetime
import ipaddress
import json
import mimetypes
import os
import re
import tempfile
import urllib.parse

import aiohttp
import aiohttp.abc
from aiohttp.resolver import DefaultResolver
import lark_oapi
from lark_oapi.api.im.v1 import (
    EventMessage,
    GetMessageResourceRequest,
    GetMessageResourceResponse,
)

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
from langbot.pkg.platform import lark_resource
from langbot.pkg.utils import httpclient
from langbot.pkg.utils.outbound_url import UnsafeOutboundUrlError, _reject_reason, assert_safe_outbound_url
from langbot_plugin.api.entities.builtin.platform import message as platform_message

_LARK_MARKDOWN_IMAGE_PATTERN = re.compile(r'!\[([^\]]*)\]\(([^)]+)\)')
_LARK_PARAGRAPH_PATTERN = re.compile(r'\n\s*\n')
_LARK_MULTIPLE_NEWLINES_PATTERN = re.compile(r'\n{3,}')
_LARK_MENTION_PATTERN = re.compile(r'@_user_\d+|@_all(?![0-9A-Za-z_])')
_LARK_MEDIA_MAX_REDIRECTS = 5
_LARK_MEDIA_TIMEOUT_SECONDS = 30


class _PublicResolver(aiohttp.abc.AbstractResolver):
    """Re-check the addresses a connection really resolves to (DNS rebinding guard)."""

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


class LarkMessageConverter(abstract_platform_adapter.AbstractMessageConverter):
    upload_file_to_lark = staticmethod(LegacyLarkMessageConverter.upload_file_to_lark)

    @staticmethod
    async def upload_image_to_lark(msg: platform_message.Image, api_client: lark_oapi.Client) -> str | None:
        if getattr(msg, 'url', None):
            return await LarkMessageConverter._upload_image_url_to_lark(str(msg.url), api_client)
        return await LegacyLarkMessageConverter.upload_image_to_lark(msg, api_client)

    @staticmethod
    async def _fetch_url_limited(url: str) -> tuple[bytes, str] | None:
        """Fetch an outbound media URL only when every hop is a public destination."""
        connector: aiohttp.TCPConnector | None = None
        resolver: _PublicResolver | None = None
        try:
            async with asyncio.timeout(_LARK_MEDIA_TIMEOUT_SECONDS):
                # Defensive: the guard normally raises UnsafeOutboundUrlError,
                # but treat any validation/parsing failure as unsafe.
                current = await asyncio.to_thread(assert_safe_outbound_url, url)
                resolver = _PublicResolver()
                connector = aiohttp.TCPConnector(resolver=resolver, ssl=httpclient.client_ssl_context())
                timeout = aiohttp.ClientTimeout(total=_LARK_MEDIA_TIMEOUT_SECONDS)
                async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                    for _ in range(_LARK_MEDIA_MAX_REDIRECTS + 1):
                        async with session.get(current, allow_redirects=False) as response:
                            if response.status in (301, 302, 303, 307, 308):
                                location = response.headers.get('Location')
                                if not location:
                                    return None
                                current = await asyncio.to_thread(
                                    assert_safe_outbound_url, urllib.parse.urljoin(current, location)
                                )
                                continue
                            if response.status != 200:
                                return None
                            data = await httpclient.read_limited(response, max_bytes=_MAX_LARK_MEDIA_BYTES)
                            return data, response.headers.get('Content-Type', 'application/octet-stream')
        except Exception:
            return None
        finally:
            if connector is not None and not connector.closed:
                await connector.close()
            if resolver is not None:
                await resolver.close()
        return None

    @staticmethod
    async def _upload_image_url_to_lark(url: str, api_client: lark_oapi.Client) -> str | None:
        fetched = await LarkMessageConverter._fetch_url_limited(url)
        if not fetched:
            return None
        data, content_type = fetched
        mime_type = (content_type or 'application/octet-stream').split(';', 1)[0].strip() or 'application/octet-stream'
        encoded = (await asyncio.to_thread(base64.b64encode, data)).decode()
        return await LegacyLarkMessageConverter.upload_image_to_lark(
            platform_message.Image(base64=f'data:{mime_type};base64,{encoded}'), api_client
        )

    @staticmethod
    async def _get_component_bytes(
        msg: platform_message.Image | platform_message.Voice | platform_message.File,
    ) -> bytes | None:
        if getattr(msg, 'base64', None):
            try:
                base64_data = msg.base64
                if ',' in base64_data:
                    base64_data = base64_data.split(',', 1)[1]
                return await asyncio.to_thread(_decode_lark_base64_limited, base64_data)
            except Exception:
                return None
        if getattr(msg, 'url', None):
            url = str(msg.url)
            if url.startswith('file://'):
                try:
                    return await asyncio.to_thread(_read_lark_path_limited, url[7:])
                except Exception:
                    return None
            fetched = await LarkMessageConverter._fetch_url_limited(url)
            return fetched[0] if fetched else None
        if getattr(msg, 'path', None):
            try:
                return await asyncio.to_thread(_read_lark_path_limited, str(msg.path))
            except Exception:
                return None
        return None

    @staticmethod
    def _lark_file_type(file_name: str) -> str:
        ext = os.path.splitext(file_name)[1].lstrip('.').lower()
        return {
            'opus': 'opus',
            'mp4': 'mp4',
            'pdf': 'pdf',
            'doc': 'doc',
            'docx': 'doc',
            'xls': 'xls',
            'xlsx': 'xls',
            'ppt': 'ppt',
            'pptx': 'ppt',
        }.get(ext, 'stream')

    @staticmethod
    async def yiri2target(
        message_chain: platform_message.MessageChain,
        api_client: lark_oapi.Client,
    ) -> tuple[list[list[dict]], list[dict]]:
        message_elements: list[list[dict]] = []
        media_items: list[dict] = []
        pending_paragraph: list[dict] = []

        async def process_text_with_images(text: str) -> tuple[str, list[str]]:
            matches = list(_LARK_MARKDOWN_IMAGE_PATTERN.finditer(text))
            if not matches:
                return text, []
            cleaned_text = text
            extracted_urls: list[str] = []
            for match in reversed(matches):
                extracted_urls.insert(0, match.group(2))
                cleaned_text = cleaned_text[: match.start()] + cleaned_text[match.end() :]
            cleaned_text = _LARK_MULTIPLE_NEWLINES_PATTERN.sub('\n\n', cleaned_text).strip()
            return cleaned_text, extracted_urls

        for msg in message_chain:
            if isinstance(msg, platform_message.Source):
                continue
            if isinstance(msg, platform_message.Plain):
                cleaned_text, extracted_urls = await process_text_with_images(msg.text)
                if cleaned_text:
                    segments = _LARK_PARAGRAPH_PATTERN.split(cleaned_text)
                    for i, segment in enumerate(segments):
                        segment = segment.strip()
                        if not segment:
                            continue
                        if i > 0 and pending_paragraph:
                            message_elements.append(pending_paragraph)
                            pending_paragraph = []
                        pending_paragraph.append({'tag': 'md', 'text': segment})
                for url in extracted_urls:
                    image_key = await LarkMessageConverter.upload_image_to_lark(
                        platform_message.Image(url=url), api_client
                    )
                    if image_key:
                        media_items.append({'msg_type': 'image', 'content': {'image_key': image_key}})
            elif isinstance(msg, platform_message.At):
                pending_paragraph.append({'tag': 'at', 'user_id': str(msg.target), 'style': []})
            elif isinstance(msg, platform_message.AtAll):
                pending_paragraph.append({'tag': 'at', 'user_id': 'all', 'style': []})
            elif isinstance(msg, platform_message.Image):
                image_key = await LarkMessageConverter.upload_image_to_lark(msg, api_client)
                if image_key:
                    media_items.append({'msg_type': 'image', 'content': {'image_key': image_key}})
            elif isinstance(msg, platform_message.Voice):
                data = await LarkMessageConverter._get_component_bytes(msg)
                if data:
                    from ....utils import audio as audio_utils

                    if audio_utils.is_ffmpeg_available():
                        try:
                            data = await audio_utils.transcode_audio(data, 'opus')
                        except Exception:
                            pass
                    duration = int(msg.length * 1000) if msg.length else None
                    file_key = await LarkMessageConverter.upload_file_to_lark(
                        data, api_client, file_type='opus', file_name='voice.opus', duration=duration
                    )
                    if file_key:
                        media_items.append({'msg_type': 'audio', 'content': {'file_key': file_key}})
            elif isinstance(msg, platform_message.File):
                data = await LarkMessageConverter._get_component_bytes(msg)
                if data:
                    file_name = msg.name or 'file'
                    file_key = await LarkMessageConverter.upload_file_to_lark(
                        data,
                        api_client,
                        file_type=LarkMessageConverter._lark_file_type(file_name),
                        file_name=file_name,
                    )
                    if file_key:
                        media_items.append({'msg_type': 'file', 'content': {'file_key': file_key}})
            elif isinstance(msg, platform_message.Quote):
                if msg.id:
                    pending_paragraph.append({'tag': 'md', 'text': f'[引用消息 {msg.id}] '})
                if msg.origin:
                    sub_elements, sub_media = await LarkMessageConverter.yiri2target(msg.origin, api_client)
                    message_elements.extend(sub_elements)
                    media_items.extend(sub_media)
            elif isinstance(msg, platform_message.Forward):
                for node in msg.node_list:
                    if node.sender_name or node.sender_id:
                        pending_paragraph.append({'tag': 'md', 'text': f'\n[{node.sender_name or node.sender_id}] '})
                    sub_elements, sub_media = await LarkMessageConverter.yiri2target(node.message_chain, api_client)
                    message_elements.extend(sub_elements)
                    media_items.extend(sub_media)

        if pending_paragraph:
            message_elements.append(pending_paragraph)

        return message_elements, media_items

    @staticmethod
    async def target2yiri(
        message: EventMessage,
        api_client: lark_oapi.Client,
    ) -> platform_message.MessageChain:
        message_content = json.loads(message.content or '{}')
        create_time = LarkMessageConverter._message_time(message)
        components: list[platform_message.MessageComponent] = [
            platform_message.Source(id=message.message_id, time=create_time)
        ]

        normalized = LarkMessageConverter._normalize_inbound_content(message, message_content)
        for ele in normalized:
            tag = ele.get('tag')
            if tag in {'text', 'md', 'code_block'}:
                text = ele.get('text') or ''
                if text:
                    components.append(platform_message.Plain(text=text))
            elif tag == 'at':
                user_id = ele.get('user_id') or ele.get('user_name') or ''
                display = ele.get('user_name') or user_id
                if user_id == 'all':
                    components.append(platform_message.AtAll())
                else:
                    components.append(platform_message.At(target=user_id, display=display))
            elif tag == 'img':
                image_key = ele.get('image_key') or ''
                image = await LarkMessageConverter._download_resource(
                    api_client, message.message_id, image_key, 'image'
                )
                components.append(platform_message.Image(image_id=image_key, **image))
            elif tag == 'audio':
                file_key = ele.get('file_key') or ''
                audio = await LarkMessageConverter._download_resource(api_client, message.message_id, file_key, 'file')
                components.append(
                    platform_message.Voice(
                        voice_id=file_key,
                        length=(ele.get('duration', 0) // 1000) if ele.get('duration') else None,
                        **audio,
                    )
                )
            elif tag == 'file':
                components.append(await LarkMessageConverter._inbound_file(api_client, message.message_id, ele))
            elif tag == 'media':
                components.append(
                    lark_resource.deferred_file(
                        message.message_id,
                        ele.get('file_key') or '',
                        ele.get('file_name') or '',
                        default_name='video.mp4',
                    )
                )

        return platform_message.MessageChain(components)

    @staticmethod
    def _normalize_inbound_content(message: EventMessage, content: dict) -> list[dict]:
        if message.message_type == 'text':
            text = content.get('text', '')
            return LarkMessageConverter._split_text_mentions(text, getattr(message, 'mentions', []) or [])
        if message.message_type == 'post':
            post_content = content.get('content', [])
            flattened: list[dict] = []
            for ele in post_content:
                if isinstance(ele, dict):
                    flattened.append(ele)
                elif isinstance(ele, list):
                    # Each list is one paragraph (line); keep paragraphs on separate lines.
                    paragraph = [item for item in ele if isinstance(item, dict)]
                    if not paragraph:
                        continue
                    if flattened:
                        flattened.append({'tag': 'text', 'text': '\n', 'style': []})
                    flattened.extend(paragraph)
            for index, ele in enumerate(flattened):
                if ele.get('tag') == 'at':
                    mentions = LarkMessageConverter._split_text_mentions(
                        ele.get('user_id') or '', getattr(message, 'mentions', []) or []
                    )
                    if len(mentions) == 1 and mentions[0].get('tag') == 'at':
                        flattened[index] = {**ele, **mentions[0]}
            return flattened
        if message.message_type == 'image':
            return [{'tag': 'img', 'image_key': content.get('image_key', ''), 'style': []}]
        if message.message_type == 'file':
            return [
                {
                    'tag': 'file',
                    'file_key': content.get('file_key', ''),
                    'file_name': content.get('file_name', 'file'),
                }
            ]
        if message.message_type == 'audio':
            return [
                {
                    'tag': 'audio',
                    'file_key': content.get('file_key', ''),
                    'duration': content.get('duration', 0),
                }
            ]
        if message.message_type == 'media':
            return [
                {
                    'tag': 'media',
                    'file_key': content.get('file_key', ''),
                    'file_name': content.get('file_name', ''),
                }
            ]
        if message.message_type == 'interactive':
            card_text = LarkMessageConverter._card_text(content)
            if card_text:
                return [{'tag': 'text', 'text': card_text, 'style': []}]
        return [{'tag': 'text', 'text': json.dumps(content, ensure_ascii=False), 'style': []}]

    @staticmethod
    def _card_text(content: dict) -> str:
        """Extract readable text from an interactive card.

        Handles the card send schema (``header``/``elements`` or 2.0 ``body.elements``)
        and the simplified shape returned by im.v1.message.get / receive events
        (``{"title": str, "elements": [[{"tag": "text", "text": ...}, ...], ...]}``).
        """
        if not isinstance(content, dict):
            return ''
        lines: list[str] = []

        title = content.get('title')
        if title is None:
            header = content.get('header')
            if isinstance(header, dict):
                title = header.get('title')
        title_text = LarkMessageConverter._card_node_text(title)
        if title_text:
            lines.append(title_text)

        elements = content.get('elements')
        if elements is None and isinstance(content.get('body'), dict):
            elements = content['body'].get('elements')
        if elements is None and isinstance(content.get('i18n_elements'), dict):
            elements = next(iter(content['i18n_elements'].values()), None)
        LarkMessageConverter._collect_card_lines(elements, lines)
        return '\n'.join(line for line in lines if line)

    @staticmethod
    def _card_node_text(node) -> str:
        if isinstance(node, str):
            return node.strip()
        if isinstance(node, dict):
            for key in ('content', 'text'):
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
                if isinstance(value, dict):
                    nested = LarkMessageConverter._card_node_text(value)
                    if nested:
                        return nested
        return ''

    @staticmethod
    def _card_inline_text(segment: dict) -> str:
        tag = segment.get('tag')
        if tag == 'at':
            name = segment.get('user_name') or segment.get('user_id') or ''
            return f'@{name}' if name else ''
        if tag in {'img', 'hr', 'emotion'}:
            return ''
        text = segment.get('text')
        if isinstance(text, str):
            return text
        return LarkMessageConverter._card_node_text(segment)

    @staticmethod
    def _collect_card_lines(node, lines: list[str]) -> None:
        if isinstance(node, list):
            for item in node:
                if isinstance(item, list):
                    # message.get shape: a list of inline segments forms one line.
                    line = ''.join(
                        LarkMessageConverter._card_inline_text(seg) for seg in item if isinstance(seg, dict)
                    ).strip()
                    if line:
                        lines.append(line)
                else:
                    LarkMessageConverter._collect_card_lines(item, lines)
            return
        if not isinstance(node, dict):
            return
        tag = node.get('tag')
        if tag in {'hr', 'img', 'image'}:
            return
        own_text = LarkMessageConverter._card_node_text(node)
        if own_text:
            lines.append(own_text)
        for key in ('fields', 'elements', 'columns', 'actions', 'extra'):
            child = node.get(key)
            if isinstance(child, (list, dict)):
                LarkMessageConverter._collect_card_lines(child, lines)

    @staticmethod
    async def _inbound_file(
        api_client: lark_oapi.Client, message_id: str, ele: dict
    ) -> platform_message.MessageComponent:
        file_key = ele.get('file_key') or ''
        file_name = ele.get('file_name') or 'file'
        data = await lark_resource.read_inline_file(api_client, message_id, file_key)
        if data is None:
            return lark_resource.deferred_file(message_id, file_key, file_name, default_name='file')
        mime_type = mimetypes.guess_type(file_name)[0] or 'application/octet-stream'
        encoded = (await asyncio.to_thread(base64.b64encode, data)).decode()
        return platform_message.File(
            id=file_key,
            name=file_name,
            size=len(data),
            base64=f'data:{mime_type};base64,{encoded}',
        )

    @staticmethod
    def _split_text_mentions(text: str, mentions: list) -> list[dict]:
        if not text:
            return []
        mention_by_key = {getattr(m, 'key', ''): m for m in mentions}
        result: list[dict] = []
        pos = 0
        for match in _LARK_MENTION_PATTERN.finditer(text):
            if match.start() > pos:
                result.append({'tag': 'text', 'text': text[pos : match.start()], 'style': []})
            mention = mention_by_key.get(match.group(0))
            if match.group(0) == '@_all':
                # Feishu keeps an @all as a bare @_all token and often omits it from
                # `mentions`, so the text token is the only reliable signal.
                result.append(
                    {
                        'tag': 'at',
                        'user_id': 'all',
                        'user_name': getattr(mention, 'name', ''),
                        'style': [],
                    }
                )
            elif mention:
                identity = getattr(mention, 'id', None)
                if isinstance(identity, dict):
                    identity = identity.get('open_id') or identity.get('user_id')
                elif identity is not None and not isinstance(identity, str):
                    identity = getattr(identity, 'open_id', None) or getattr(identity, 'user_id', None)
                result.append(
                    {
                        'tag': 'at',
                        'user_id': identity
                        or getattr(mention, 'open_id', None)
                        or getattr(mention, 'user_id', None)
                        or getattr(mention, 'key', match.group(0)),
                        'user_name': getattr(mention, 'name', ''),
                        'style': [],
                    }
                )
            else:
                result.append({'tag': 'text', 'text': match.group(0), 'style': []})
            pos = match.end()
        if pos < len(text):
            result.append({'tag': 'text', 'text': text[pos:], 'style': []})
        return result

    @staticmethod
    async def _download_resource(
        api_client: lark_oapi.Client,
        message_id: str,
        file_key: str,
        resource_type: str,
    ) -> dict:
        if not file_key:
            return {}
        request = (
            GetMessageResourceRequest.builder().message_id(message_id).file_key(file_key).type(resource_type).build()
        )
        response: GetMessageResourceResponse = await api_client.im.v1.message_resource.aget(request)
        if not response.success():
            return {}
        data = await asyncio.to_thread(_read_lark_response_file_limited, response)
        content_type = response.raw.headers.get('content-type', 'application/octet-stream')
        base64_data = (await asyncio.to_thread(base64.b64encode, data)).decode()
        ext = mimetypes.guess_extension(content_type.split(';')[0].strip()) or '.bin'
        temp_path = os.path.join(tempfile.gettempdir(), f'lark_{file_key}{ext}')
        with open(temp_path, 'wb') as f:
            f.write(data)
        return {
            'url': f'file://{temp_path}',
            'path': temp_path,
            'base64': f'data:{content_type};base64,{base64_data}',
            'size': len(data),
        }

    @staticmethod
    def _message_time(message: EventMessage) -> datetime.datetime:
        value = getattr(message, 'create_time', None)
        if isinstance(value, datetime.datetime):
            return value
        if isinstance(value, (int, float, str)):
            try:
                timestamp = float(value)
                if timestamp > 10_000_000_000:
                    timestamp = timestamp / 1000
                return datetime.datetime.fromtimestamp(timestamp)
            except ValueError:
                pass
        return datetime.datetime.now()
