from __future__ import annotations

import datetime
import typing

from langbot.libs.dingtalk_api.dingtalkevent import DingTalkEvent
import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
from langbot_plugin.api.entities.builtin.platform import message as platform_message


class DingTalkMessageConverter(abstract_platform_adapter.AbstractMessageConverter):
    @staticmethod
    def _format_image_as_markdown(msg: platform_message.Image) -> str:
        if msg.url:
            return f'\n![image]({msg.url})\n'
        if msg.base64:
            if msg.base64.startswith('data:'):
                return f'\n![image]({msg.base64})\n'
            return f'\n![image](data:image/png;base64,{msg.base64})\n'
        return ''

    @staticmethod
    def _component_text_fallback(component: platform_message.MessageComponent) -> str:
        if isinstance(component, platform_message.At):
            return f'@{component.display or component.target}'
        if isinstance(component, platform_message.AtAll):
            return '@所有人'
        if isinstance(component, platform_message.File):
            if component.url:
                return f'\n[{component.name or "file"}]({component.url})\n'
            return f'\n[File]{component.name or component.id or "file"}\n'
        if isinstance(component, platform_message.Voice):
            return component.url or '[Voice]'
        if isinstance(component, platform_message.Face):
            return str(component)
        if isinstance(component, platform_message.Unknown):
            return component.text
        return str(component)

    @staticmethod
    async def yiri2target(
        message_chain: platform_message.MessageChain,
        markdown_enabled: bool = True,
    ) -> tuple[str, bool]:
        content_parts: list[str] = []
        at = False
        for msg in message_chain:
            if isinstance(msg, platform_message.Source):
                continue
            if isinstance(msg, platform_message.Plain):
                content_parts.append(msg.text)
            elif isinstance(msg, platform_message.At):
                at = True
                content_parts.append(DingTalkMessageConverter._component_text_fallback(msg))
            elif isinstance(msg, platform_message.AtAll):
                content_parts.append(DingTalkMessageConverter._component_text_fallback(msg))
            elif isinstance(msg, platform_message.Image):
                if markdown_enabled:
                    content_parts.append(DingTalkMessageConverter._format_image_as_markdown(msg))
                else:
                    content_parts.append('[Image]')
            elif isinstance(msg, platform_message.File):
                content_parts.append(DingTalkMessageConverter._component_text_fallback(msg))
            elif isinstance(msg, platform_message.Voice):
                content_parts.append(DingTalkMessageConverter._component_text_fallback(msg))
            elif isinstance(msg, platform_message.Quote):
                if msg.id is not None:
                    content_parts.append(f'[引用消息 {msg.id}] ')
                if msg.origin:
                    quote_content, quote_at = await DingTalkMessageConverter.yiri2target(msg.origin, markdown_enabled)
                    content_parts.append(quote_content)
                    at = at or quote_at
            elif isinstance(msg, platform_message.Forward):
                for node in msg.node_list:
                    sender = node.sender_name or node.sender_id or ''
                    if sender:
                        content_parts.append(f'\n[{sender}] ')
                    if node.message_chain:
                        forwarded_content, forwarded_at = await DingTalkMessageConverter.yiri2target(
                            node.message_chain, markdown_enabled
                        )
                        content_parts.append(forwarded_content)
                        at = at or forwarded_at
            else:
                content_parts.append(DingTalkMessageConverter._component_text_fallback(msg))
        return ''.join(content_parts), at

    @staticmethod
    async def target2yiri(event: DingTalkEvent, bot_id: str) -> platform_message.MessageChain:
        incoming_message = event.incoming_message
        components: list[platform_message.MessageComponent] = [
            platform_message.Source(
                id=getattr(incoming_message, 'message_id', ''),
                time=DingTalkMessageConverter._message_time(incoming_message),
            )
        ]

        chatbot_id = getattr(incoming_message, 'chatbot_user_id', None)
        mentioned = getattr(incoming_message, 'is_in_at_list', False) or any(
            chatbot_id and getattr(at_user, 'dingtalk_id', None) == chatbot_id
            for at_user in getattr(incoming_message, 'at_users', []) or []
        )
        if mentioned:
            components.append(platform_message.At(target=bot_id))

        rich_content = event.rich_content
        if rich_content:
            for element in rich_content.get('Elements') or []:
                if element.get('Type') == 'text':
                    text = element.get('Content', '')
                    if text.strip():
                        components.append(platform_message.Plain(text=text))
                elif element.get('Type') == 'image' and element.get('Picture'):
                    components.append(platform_message.Image(base64=element['Picture']))
        else:
            if event.content and event.type != 'audio':
                components.append(
                    platform_message.Plain(
                        text=event.content,
                    )
                )
            if event.picture:
                components.append(platform_message.Image(base64=event.picture))

        if event.file:
            components.append(platform_message.File(url=event.file, name=event.name or 'file'))
        if event.audio:
            # Keep the audio so the pipeline's speech recognition setting decides how it is transcribed.
            components.append(platform_message.Voice(base64=event.audio, length=event.audio_duration or None))
        elif event.type == 'audio' and event.content:
            # The audio could not be downloaded; fall back to DingTalk's own transcription.
            components.append(platform_message.Plain(text=event.content))

        quote = DingTalkMessageConverter._quote_component(event)
        if quote:
            components.append(quote)

        return platform_message.MessageChain(components)

    @staticmethod
    def _quote_component(event: DingTalkEvent) -> platform_message.Quote | None:
        quote_info = event.quoted_message
        if not quote_info:
            return None
        origin_components: list[platform_message.MessageComponent] = []
        msg_type = quote_info.get('msg_type', '')
        if msg_type == 'file' and quote_info.get('file_url'):
            origin_components.append(
                platform_message.File(url=quote_info['file_url'], name=quote_info.get('file_name', 'file'))
            )
        elif msg_type == 'picture' and quote_info.get('picture'):
            origin_components.append(platform_message.Image(base64=quote_info['picture']))
        elif msg_type == 'audio' and quote_info.get('audio'):
            origin_components.append(platform_message.Voice(base64=quote_info['audio']))
        elif quote_info.get('content'):
            origin_components.append(platform_message.Plain(text=str(quote_info['content'])))

        incoming_message = event.incoming_message
        return platform_message.Quote(
            id=quote_info.get('message_id') or None,
            group_id=getattr(incoming_message, 'conversation_id', None),
            sender_id=quote_info.get('sender_id') or None,
            target_id=getattr(incoming_message, 'conversation_id', None)
            or getattr(incoming_message, 'sender_staff_id', None),
            origin=platform_message.MessageChain(origin_components),
        )

    @staticmethod
    def _message_time(incoming_message: typing.Any) -> datetime.datetime:
        value = getattr(incoming_message, 'create_at', None)
        if isinstance(value, datetime.datetime):
            return value
        if isinstance(value, (int, float)):
            timestamp = float(value)
            if timestamp > 10_000_000_000:
                timestamp = timestamp / 1000
            return datetime.datetime.fromtimestamp(timestamp)
        return datetime.datetime.now()
