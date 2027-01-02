from __future__ import annotations

import datetime

import aiohttp
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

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
        event: SlackEvent, bot_token: str = '', *, client: AsyncWebClient | None = None, edited: bool = False
    ) -> platform_message.MessageChain:
        message_id = event.message_id or event.get('event', {}).get('event_ts') or ''
        components: list[platform_message.MessageComponent] = [
            platform_message.Source(
                id=message_id,
                time=_event_datetime(event),
            )
        ]

        raw = event.get('event', {})
        if event.type == 'channel' and (raw.get('type') == 'app_mention' or raw.get('mentioned')):
            components.append(platform_message.At(target='SlackBot'))

        unavailable = False
        for file in raw.get('files', []):
            url = file.get('url_private_download') or file.get('url_private')
            is_stub = not url and file.get('file_access') == 'check_file_info'
            if is_stub:
                # Slack Connect sends a reference; resolve it with this installation's bot client.
                if client is not None and file.get('id'):
                    try:
                        info = await client.files_info(file=file['id'])
                    except (SlackApiError, aiohttp.ClientError, TimeoutError):
                        info = {}
                    if info.get('ok') and info.get('file'):
                        file = info['file']
                        url = file.get('url_private_download') or file.get('url_private')
                if not url:
                    unavailable = True
                    continue
            if not url:
                raise ValueError('Slack attachment is missing its download URL')
            try:
                data, mime = await download_media(url, bot_token)
            except (ValueError, aiohttp.ClientError, TimeoutError):
                if not is_stub:
                    raise
                # A resolved Slack Connect URL can still deny the download.
                unavailable = True
                continue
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

        if (
            unavailable
            and not edited
            and not (event.text or '').strip()
            and not any(isinstance(part, (platform_message.Image, platform_message.File)) for part in components)
        ):
            return platform_message.MessageChain([])

        if event.text:
            components.append(platform_message.Plain(text=event.text))

        if unavailable and not edited:
            components.append(platform_message.Plain(text='\n[Slack Connect attachment unavailable]'))

        if not unavailable and (
            len(components) == 1 or (len(components) == 2 and isinstance(components[1], platform_message.At))
        ):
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
