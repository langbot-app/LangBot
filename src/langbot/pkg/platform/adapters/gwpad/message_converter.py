"""Translate GWPad v2 messages without exposing native XML or download credentials."""

import asyncio
import base64
from datetime import UTC, datetime

import aiohttp
from langbot_plugin.api.entities.builtin.platform import message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from langbot.pkg.utils import httpclient
from langbot.pkg.utils.outbound_url import assert_safe_outbound_url

from .client import GWPadClient, GWPadError


async def incoming(client: GWPadClient, item: dict, mid: str) -> msg.MessageChain:
    chat = item['conversation_id']
    parts = [msg.Source(id=mid, time=datetime.fromtimestamp(item['created_at'], UTC))]
    for uid in (item.get('message_context') or {}).get('mentioned_user_ids') or []:
        parts.append(msg.AtAll() if uid == 'notify@all' else msg.At(target=uid))

    app = item.get('app') or {}
    reference = app.get('reference') or {}
    if reference.get('svr_id'):
        parts.append(
            msg.Quote(
                id=str(reference['svr_id']),
                sender_id=reference.get('from_user_id'),
                group_id=chat if item.get('is_group') else 0,
                target_id=chat,
                origin=msg.MessageChain([msg.Plain(text=reference.get('content', ''))]),
            )
        )

    kind = item['type']
    if kind in (3, 34) or item.get('file'):
        try:
            if kind == 3:
                parts.append(msg.Image(image_id=mid, base64=await client.image(item['image'], chat)))
            else:
                media = item['voice' if kind == 34 else 'file']
                if media.get('data_len', 0) > httpclient.DEFAULT_REMOTE_BODY_LIMIT:
                    raise GWPadError('Media exceeds the LangBot download limit')
                body = {k: v for k, v in media['download_context'].items() if k != 'endpoint'}
                path = '/Tools/DownloadVoiceBinary' if kind == 34 else '/Tools/DownloadFileBinary'
                data = await client.request(path, body, binary=True)
                encoded = base64.b64encode(data).decode('ascii')
                if kind == 34:
                    seconds = (media.get('duration_ms', 0) + 999) // 1000
                    parts.append(msg.Voice(voice_id=mid, base64=encoded, length=seconds))
                else:
                    parts.append(msg.File(id=mid, name=media.get('name', ''), size=len(data), base64=encoded))
        except (GWPadError, TimeoutError, KeyError, TypeError, ValueError):
            parts.append(msg.Unknown(text=f'GWPad media unavailable (type {kind})'))
    elif kind == 47 and (emoji := item.get('emoji')) and emoji.get('md5'):
        parts.append(msg.WeChatEmoji(emoji_md5=emoji['md5'], emoji_size=emoji.get('length', 0)))
    elif app.get('category') == 'link' and app.get('url'):
        parts.append(
            msg.WeChatLink(
                link_title=app.get('title', ''),
                link_desc=app.get('description', ''),
                link_url=app['url'],
                link_thumb_url=app.get('icon_url', ''),
            )
        )
    elif kind in (1, 49) and item.get('content'):
        parts.append(msg.Plain(text=item['content']))
    else:
        parts.append(msg.Unknown(text=f'GWPad message type {kind}'))
    return msg.MessageChain(parts)


async def media_bytes(part: msg.Image | msg.File | msg.Voice) -> bytes:
    if part.base64:
        value = part.base64
        if value.startswith('data:'):
            value = value.partition(',')[2]
        data = base64.b64decode(value, validate=True)
    elif part.url:
        # Never pass gateway credentials to a media host or follow its redirects.
        await asyncio.to_thread(assert_safe_outbound_url, part.url)
        async with httpclient.get_session().get(
            part.url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=30)
        ) as response:
            if response.status != 200:
                raise GWPadError(f'Media fetch returned HTTP {response.status}')
            data = await httpclient.read_limited(response)
    else:
        raise NotSupportedError('GWPad media requires base64 or a public URL')
    if not data:
        raise ValueError('GWPad cannot send empty media')
    return data


def voice_format(data: bytes) -> int:
    if data.startswith((b'#!SILK_V3', b'\x02#!SILK_V3')):
        return 4
    if data.startswith(b'#!AMR\n'):
        return 0
    if data.startswith(b'RIFF') and data[8:12] == b'WAVE':
        return 3
    if data.startswith(b'ID3') or (len(data) >= 2 and data[0] == 255 and data[1] & 224 == 224):
        return 2
    raise NotSupportedError('GWPad voice format')


async def outgoing(chat: str, chain: msg.MessageChain, context: dict | None) -> list[tuple[str, dict]]:
    """Prepare the entire chain before sending. Only the first payload quotes the original."""
    requests = []
    text = []
    mentions = []

    def flush():
        if not text:
            return
        content = ''.join(text)
        if context and not requests:
            if mentions:
                raise NotSupportedError('GWPad quote with native mentions')
            requests.append(('/Msg/Quote', {'content': content, 'reply_context': context}))
        else:
            requests.append(('/Msg/SendTxt', {'ToWxid': chat, 'Content': content, 'Type': 1, 'At': ','.join(mentions)}))
        text.clear()
        mentions.clear()

    for part in chain.root:
        if isinstance(part, msg.Source):
            continue
        if isinstance(part, msg.Plain):
            if part.text:
                text.append(part.text)
            continue
        if isinstance(part, (msg.At, msg.AtAll)):
            if not chat.endswith('@chatroom'):
                raise NotSupportedError('GWPad mentions in private chats')
            uid = 'notify@all' if isinstance(part, msg.AtAll) else str(part.target)
            if not uid or ',' in uid:
                raise ValueError('Invalid GWPad mention')
            mentions.append(uid)
            text.append('@所有人 ' if isinstance(part, msg.AtAll) else f'@{part.display or uid} ')
            continue
        flush()
        body = {'ToWxid': chat}
        if context and not requests:
            body['reply_context'] = context
        if isinstance(part, msg.WeChatEmoji):
            path = '/Msg/SendEmoji'
            body.update(Md5=part.emoji_md5, TotalLen=part.emoji_size)
        elif isinstance(part, msg.WeChatLink):
            if 'reply_context' in body:
                raise NotSupportedError('GWPad quoted link')
            path = '/Msg/SendAppMessage'
            link = {
                'title': part.link_title,
                'description': part.link_desc,
                'url': part.link_url,
                'thumbUrl': part.link_thumb_url,
            }
            body = {'items': [{'toUserId': chat, 'kind': 'link', 'link': link}]}
        elif isinstance(part, (msg.Image, msg.File, msg.Voice)):
            data = await media_bytes(part)
            body['Base64'] = base64.b64encode(data).decode('ascii')
            if isinstance(part, msg.Image):
                path = '/Msg/UploadImg'
            elif isinstance(part, msg.File):
                path = '/Msg/SendFile'
                body['FileName'] = part.name or 'file.bin'
            else:
                if not part.length or part.length < 0:
                    raise ValueError('GWPad voice requires a positive duration in seconds')
                path = '/Msg/SendVoice'
                body.update(Type=voice_format(data), VoiceTime=part.length * 1000)
        else:
            raise NotSupportedError(f'GWPad send {part.type}')
        requests.append((path, body))
    flush()
    if not requests:
        raise ValueError('GWPad cannot send an empty message')
    return requests
