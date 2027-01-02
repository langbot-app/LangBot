from __future__ import annotations

import datetime

from langbot.libs.slack_api.slackevent import SlackEvent
from langbot.pkg.utils import image
from langbot.libs.slack_api.media import download_media
import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
from langbot_plugin.api.entities.builtin.platform import message as platform_message


class SlackMessageConverter(abstract_platform_adapter.AbstractMessageConverter):
    @staticmethod
    async def yiri2target(message_chain: platform_message.MessageChain) -> str:
        parts: list[str] = []
        for component in message_chain:
            if isinstance(component, platform_message.Source):
                continue
            if isinstance(component, platform_message.Plain):
                parts.append(component.text)
            elif isinstance(component, platform_message.At):
                parts.append(f'<@{component.target}>')
            elif isinstance(component, platform_message.AtAll):
                parts.append('<!channel>')
            elif isinstance(component, platform_message.Image):
                parts.append(component.url or '[Image]')
            elif isinstance(component, platform_message.Voice):
                parts.append(component.url or '[Voice]')
            elif isinstance(component, platform_message.File):
                parts.append(component.url or component.name or component.id or '[File]')
            elif isinstance(component, platform_message.Quote):
                if not component.id and component.origin:
                    parts.append(await SlackMessageConverter.yiri2target(component.origin))
            elif isinstance(component, platform_message.Forward):
                for node in component.node_list:
                    if node.message_chain:
                        parts.append(await SlackMessageConverter.yiri2target(node.message_chain))
            else:
                text = str(component)
                if text:
                    parts.append(text)
        return '\n'.join(part for part in parts if part)

    @staticmethod
    async def target2yiri(
        event: SlackEvent, bot_token: str = '', bot_user_id: str = ''
    ) -> platform_message.MessageChain:
        message_id = event.message_id or event.get('event', {}).get('event_ts') or ''
        components: list[platform_message.MessageComponent] = [
            platform_message.Source(
                id=message_id,
                time=_event_datetime(event),
            )
        ]

        raw = event.get('event', {})
        text = event.text
        if event.type == 'channel' and (raw.get('type') == 'app_mention' or raw.get('mentioned')):
            # Group rules and route filters compare this with bot_account_id: the bot's user ID, or the
            # fixed name in the legacy adapter, which shares this converter and passes no ID.
            components.append(platform_message.At(target=bot_user_id or 'SlackBot'))
            if bot_user_id:
                # Left in the text, the mention would hide a command that follows it.
                text = text.replace(f'<@{bot_user_id}>', '').strip()

        for file in event.get('event', {}).get('files', []):
            url = file.get('url_private_download') or file.get('url_private')
            if not url:
                raise ValueError('Slack attachment is missing its download URL')
            data, mime = await download_media(url, bot_token)
            mime = file.get('mimetype') or mime
            encoded = await image.encode_base64(data)
            if mime.startswith('image/') and mime != 'image/svg+xml':
                components.append(platform_message.Image(base64=f'data:{mime};base64,{encoded}'))
            else:
                components.append(
                    platform_message.File(
                        id=file.get('id', ''),
                        name=file.get('name') or file.get('title') or 'attachment',
                        size=len(data),
                        base64=encoded,
                    )
                )

        if event.text:
            # Empty after a bare mention, which is still a text message and not an unsupported event.
            components.append(platform_message.Plain(text=text))

        if len(components) == 1 or (len(components) == 2 and isinstance(components[1], platform_message.At)):
            components.append(platform_message.Unknown(text=f'[unsupported slack event: {event.type or "unknown"}]'))

        thread_ts = raw.get('thread_ts')
        if event.type == 'channel' and thread_ts and thread_ts != raw.get('ts'):
            components.append(
                platform_message.Quote(
                    id=thread_ts,
                    group_id=event.channel_id,
                    target_id=event.channel_id,
                    origin=platform_message.MessageChain([]),
                )
            )

        return platform_message.MessageChain(components)


def _event_datetime(event: SlackEvent) -> datetime.datetime:
    raw_ts = event.get('event', {}).get('ts') or event.get('event', {}).get('event_ts')
    try:
        return datetime.datetime.fromtimestamp(float(raw_ts))
    except (TypeError, ValueError):
        return datetime.datetime.now()
