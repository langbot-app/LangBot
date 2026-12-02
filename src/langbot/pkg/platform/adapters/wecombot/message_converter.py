from __future__ import annotations

import datetime
import functools
import re

from langbot.libs.wecom_ai_bot_api.wecombotevent import WecomBotEvent
import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
from langbot_plugin.api.entities.builtin.platform import message as platform_message


@functools.lru_cache(maxsize=128)
def _bot_mention_pattern(bot_name: str) -> re.Pattern[str]:
    return re.compile(rf'(?<!\S)@{re.escape(bot_name)}(?=\s|$)')


def _strip_bot_mention(content: str, bot_name: str) -> str:
    try:
        pattern = _bot_mention_pattern(bot_name)
    except TypeError:
        # Keep the original re.escape/re.sub exception behavior for invalid names.
        return re.sub(rf'(?<!\S)@{re.escape(bot_name)}(?=\s|$)', '', content).strip()
    return pattern.sub('', content).strip()


class WecomBotMessageConverter(abstract_platform_adapter.AbstractMessageConverter):
    @staticmethod
    async def yiri2target(message_chain: platform_message.MessageChain) -> list[dict]:
        items: list[dict] = []
        for msg in message_chain:
            if isinstance(msg, platform_message.Source):
                continue
            if isinstance(msg, platform_message.Plain):
                items.append({'type': 'text', 'text': msg.text})
            elif isinstance(msg, (platform_message.Image, platform_message.Voice, platform_message.File)):
                kind = (
                    'image'
                    if isinstance(msg, platform_message.Image)
                    else ('voice' if isinstance(msg, platform_message.Voice) else 'file')
                )
                items.append({'type': kind, 'base64': msg.base64 or '', 'name': getattr(msg, 'name', '') or ''})
            elif isinstance(msg, platform_message.At):
                items.append({'type': 'text', 'text': f'@{msg.display or msg.target}'})
            elif isinstance(msg, platform_message.AtAll):
                items.append({'type': 'text', 'text': '@all'})
            elif isinstance(msg, platform_message.Quote):
                if msg.id is not None:
                    items.append({'type': 'text', 'text': f'[Quote {msg.id}]'})
                if msg.origin:
                    items.extend(await WecomBotMessageConverter.yiri2target(msg.origin))
            elif isinstance(msg, platform_message.Forward):
                for node in msg.node_list:
                    if node.message_chain:
                        items.extend(await WecomBotMessageConverter.yiri2target(node.message_chain))
            else:
                items.append({'type': 'text', 'text': str(msg)})
        return items

    @staticmethod
    async def target2yiri(event: WecomBotEvent, bot_name: str = '') -> platform_message.MessageChain:
        components: list[platform_message.MessageComponent] = [
            platform_message.Source(id=event.message_id, time=datetime.datetime.now()),
        ]
        if event.type == 'group' and event.ai_bot_id:
            # Group callbacks identify the mentioned bot by ID, independently
            # of its display name or the optional text-cleanup configuration.
            components.append(platform_message.At(target=event.ai_bot_id))

        if event.content:
            content = event.content
            if event.type == 'group' and bot_name:
                content = _strip_bot_mention(content, bot_name)
            if content:
                components.append(platform_message.Plain(text=content))

        WecomBotMessageConverter._append_images(components, event.images or ([event.picurl] if event.picurl else []))
        WecomBotMessageConverter._append_file(components, event.file)
        WecomBotMessageConverter._append_voice(components, event.voice)
        WecomBotMessageConverter._append_video(components, event.video)
        WecomBotMessageConverter._append_link(components, event.link)
        WecomBotMessageConverter._append_quote(components, event.quote)

        if not any(
            not isinstance(component, (platform_message.Source, platform_message.At)) for component in components
        ):
            components.append(
                platform_message.Unknown(text=f'[unsupported wecombot msgtype: {event.msgtype or "unknown"}]')
            )

        return platform_message.MessageChain(components)

    @staticmethod
    def _append_images(components: list[platform_message.MessageComponent], images: list[str]):
        for image_data in images:
            if image_data:
                components.append(platform_message.Image(base64=image_data))

    @staticmethod
    def _append_file(components: list[platform_message.MessageComponent], file_info: dict | None):
        if not file_info:
            return
        file_url = (
            file_info.get('download_url') or file_info.get('url') or file_info.get('fileurl') or file_info.get('path')
        )
        file_base64 = file_info.get('base64')
        file_name = file_info.get('filename') or file_info.get('name')
        file_size = file_info.get('filesize') or file_info.get('size')
        try:
            kwargs = {}
            if file_url:
                kwargs['url'] = file_url
            if file_base64:
                kwargs['base64'] = file_base64
            if file_name:
                kwargs['name'] = file_name
            if file_size is not None:
                kwargs['size'] = file_size
            if kwargs:
                components.append(platform_message.File(**kwargs))
        except Exception:
            components.append(platform_message.Unknown(text='[file message unsupported]'))

    @staticmethod
    def _append_voice(components: list[platform_message.MessageComponent], voice_info: dict | None):
        if not voice_info:
            return
        voice_payload = voice_info.get('base64') or voice_info.get('url')
        if not voice_payload:
            return
        length = voice_info.get('length')
        import base64
        from langbot.pkg.utils import audio as audio_utils

        if voice_info.get('base64') and not voice_payload.startswith('data:'):
            try:
                raw_bytes = base64.b64decode(voice_info.get('base64'), validate=False)
                fmt = audio_utils.detect_audio_format(raw_bytes)
                if length is None and raw_bytes:
                    length = int(round(audio_utils.estimate_audio_duration(raw_bytes, fmt)))
                if fmt in ('amr', 'silk') and audio_utils.is_ffmpeg_available():
                    try:
                        mp3_bytes = audio_utils.transcode_audio_sync(raw_bytes, 'mp3', fmt)
                        voice_payload = f'data:audio/mpeg;base64,{base64.b64encode(mp3_bytes).decode("utf-8")}'
                    except Exception:
                        voice_payload = f'data:audio/{fmt};base64,{voice_info.get("base64")}'
                else:
                    mime = 'audio/mpeg' if fmt == 'mp3' else ('audio/wav' if fmt == 'wav' else f'audio/{fmt}')
                    voice_payload = f'data:{mime};base64,{voice_info.get("base64")}'
            except Exception:
                voice_payload = f'data:audio/mpeg;base64,{voice_info.get("base64")}'
        elif voice_payload.startswith('data:'):
            header, _, b64_body = voice_payload.partition(',')
            if ('amr' in header or 'silk' in header or 'octet-stream' in header) and audio_utils.is_ffmpeg_available():
                try:
                    raw_bytes = base64.b64decode(b64_body, validate=False)
                    fmt = audio_utils.detect_audio_format(raw_bytes)
                    if fmt in ('amr', 'silk'):
                        if length is None and raw_bytes:
                            length = int(round(audio_utils.estimate_audio_duration(raw_bytes, fmt)))
                        mp3_bytes = audio_utils.transcode_audio_sync(raw_bytes, 'mp3', fmt)
                        voice_payload = f'data:audio/mpeg;base64,{base64.b64encode(mp3_bytes).decode("utf-8")}'
                except Exception:
                    pass

        try:
            if voice_payload.startswith('data:'):
                components.append(platform_message.Voice(base64=voice_payload, length=length))
            else:
                components.append(platform_message.Voice(url=voice_payload, length=length))
        except Exception:
            components.append(platform_message.Unknown(text='[voice message unsupported]'))

    @staticmethod
    def _append_video(components: list[platform_message.MessageComponent], video_info: dict | None):
        if not video_info:
            return
        video_payload = (
            video_info.get('base64')
            or video_info.get('url')
            or video_info.get('download_url')
            or video_info.get('fileurl')
        )
        if not video_payload:
            return
        try:
            components.append(
                platform_message.File(
                    url=video_payload,
                    name=video_info.get('filename') or video_info.get('name') or 'video',
                    size=video_info.get('filesize') or video_info.get('size'),
                )
            )
        except Exception:
            components.append(platform_message.Unknown(text='[video message unsupported]'))

    @staticmethod
    def _append_link(components: list[platform_message.MessageComponent], link: dict | None, prefix: str = ''):
        if not link:
            return
        summary = '\n'.join(
            filter(
                None, [link.get('title', ''), link.get('description') or link.get('digest', ''), link.get('url', '')]
            )
        )
        if summary:
            components.append(platform_message.Plain(text=f'{prefix}{summary}'))

    @staticmethod
    def _append_quote(components: list[platform_message.MessageComponent], quote_info: dict | None):
        if not quote_info:
            return
        origin: list[platform_message.MessageComponent] = []
        if quote_info.get('content'):
            origin.append(platform_message.Plain(text=quote_info.get('content')))
        WecomBotMessageConverter._append_images(
            origin, quote_info.get('images') or ([quote_info.get('picurl')] if quote_info.get('picurl') else [])
        )
        WecomBotMessageConverter._append_file(origin, quote_info.get('file'))
        WecomBotMessageConverter._append_voice(origin, quote_info.get('voice'))
        WecomBotMessageConverter._append_video(origin, quote_info.get('video'))
        WecomBotMessageConverter._append_link(origin, quote_info.get('link'))
        if origin:
            components.append(platform_message.Quote(origin=platform_message.MessageChain(origin)))
