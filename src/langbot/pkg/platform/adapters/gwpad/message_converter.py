"""Translate GWPad v2 messages without exposing native XML or download credentials."""

import asyncio
import base64
from datetime import UTC, datetime

import aiohttp
from langbot_plugin.api.entities.builtin.platform import message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from langbot.pkg.utils import httpclient
from langbot.pkg.utils.outbound_url import assert_safe_outbound_url

from . import channels
from .client import GWPadClient, GWPadError
from .media_tools import GWPadMediaDependencyError, voice_segments


async def incoming(
    client: GWPadClient, item: dict, mid: str, *, download_channel_media: bool = True
) -> msg.MessageChain:
    chat = item['conversation_id']
    parts = [msg.Source(id=mid, time=datetime.fromtimestamp(item['created_at'], UTC))]
    context = item.get('message_context')
    ids = context.get('mentioned_user_ids') if isinstance(context, dict) else None
    if item.get('is_group') and isinstance(ids, list):
        targets = dict.fromkeys(uid.strip() for uid in ids if isinstance(uid, str) and uid.strip())
        for uid in targets:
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
    voice = item.get('voice') or {}
    transcript = voice.get('transcript') if kind == 34 else None
    if isinstance(transcript, str) and transcript.strip() and voice.get('transcription_complete') is True:
        parts.append(msg.Plain(text=transcript))
    elif kind in (3, 34, 43, 62) or item.get('file'):
        try:
            if kind == 3:
                parts.append(msg.Image(image_id=mid, base64=await client.image(item['image'], chat)))
            elif kind in (43, 62):
                data = await client.download_chunks(item['video'], chat, video=True)
                parts.append(
                    msg.File(id=mid, name='video.mp4', size=len(data), base64=base64.b64encode(data).decode('ascii'))
                )
            else:
                media = item['voice' if kind == 34 else 'file']
                body = {k: v for k, v in media['download_context'].items() if k != 'endpoint'}
                if kind == 34:
                    owner = body.get('chat_room_name') or body.get('from_user_name')
                    size = media.get('data_length') or body.get('length')
                    if body.get('new_msg_id') and str(body['new_msg_id']) != mid:
                        raise GWPadError('GWPad voice message mismatch')
                else:
                    owner = body.get('user_name')
                    size = media.get('data_len') or body.get('data_len')
                if owner and owner != chat:
                    raise GWPadError('GWPad media conversation mismatch')
                if size and (type(size) is not int or not 0 < size <= httpclient.DEFAULT_REMOTE_BODY_LIMIT):
                    raise GWPadError('Invalid GWPad media size')
                path = '/Tools/DownloadVoiceBinary' if kind == 34 else '/Tools/DownloadFileBinary'
                data = await client.request(path, body, binary=True)
                if kind != 34 and size and len(data) != size:
                    raise GWPadError('GWPad file size mismatch')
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
    elif kind == 42 and (card := item.get('contact_card')):
        parts.append(msg.Plain(text='[名片] ' + (card.get('nick_name') or card.get('alias') or '微信联系人')))
    elif kind == 48 and (location := item.get('location')):
        lines = list(
            dict.fromkeys(x for x in (location.get('poi_name'), location.get('label')) if isinstance(x, str) and x)
        )
        lat = location.get('latitude', location.get('x'))
        lon = location.get('longitude', location.get('y'))
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and -90 <= lat <= 90 and -180 <= lon <= 180:
            lines.append(f'{lat}, {lon}')
        parts.append(msg.Plain(text='[位置] ' + ' · '.join(lines)))
    elif feed := app.get('finder_feed'):
        title = feed.get('description') or app.get('title') or ''
        parts.append(msg.Plain(text='[视频号] ' + ' · '.join(filter(None, [feed.get('nickname'), title]))))
        if (
            download_channel_media
            and client.download_channels
            and (isinstance(feed.get('download_context'), dict) or feed.get('object_id'))
            and feed.get('feed_type', 4) == 4
        ):
            try:
                parts.append(await channels.download(client, feed, mid))
            except (
                GWPadError,
                TimeoutError,
                aiohttp.ClientError,
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ):
                parts.append(msg.Plain(text=' [完整视频暂不可用]'))
    elif mini := app.get('mini_program'):
        title = app.get('title') or mini.get('source_display_name') or '小程序'
        if mini.get('app_id') and mini.get('username') and mini.get('page_path'):
            parts.append(
                msg.WeChatMiniPrograms(
                    mini_app_id=mini['app_id'],
                    user_name=mini['username'],
                    page_path=mini['page_path'],
                    title=title,
                    display_name=mini.get('source_display_name', ''),
                    image_url=app.get('icon_url', ''),
                )
            )
        else:
            parts.append(msg.Plain(text='[小程序] ' + title))
    elif app.get('category') in ('chat_history', 'note'):
        label = '聊天记录' if app['category'] == 'chat_history' else '笔记'
        parts.append(
            msg.Plain(text=f'[{label}] ' + '\n'.join(filter(None, [app.get('title'), app.get('description')])))
        )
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


def text_chunks(content: str, mentions: dict[str, tuple[int, int]], quote: bool):
    """Keep the original text and attach each native mention to its own fragment."""
    offset = 0
    while offset < len(content):
        limit = 500 if quote and not offset else 6000
        end = min(offset + limit, len(content))
        if end < len(content):
            for sep in ('\n\n', '\n', '。', '！', '？', '. ', ' '):
                pos = content.rfind(sep, offset + limit // 2, end)
                if pos >= 0:
                    end = pos + len(sep)
                    break
            for start, stop in mentions.values():
                if start < end < stop:
                    end = start
                    break
        if end <= offset:
            raise ValueError('Oversized GWPad mention')
        targets = ','.join(uid for uid, (start, _) in mentions.items() if offset <= start < end)
        yield content[offset:end], targets
        offset = end


async def outgoing(
    chat: str, chain: msg.MessageChain, context: dict | None, *, client: GWPadClient | None = None
) -> list[tuple[str, dict]]:
    """Prepare the entire chain before sending. Only the first payload quotes the original."""
    requests = []
    text = []
    mentions: dict[str, tuple[int, int]] = {}
    names = None

    def flush():
        if not text:
            return
        content = ''.join(text)
        # Quote has no native At field. Keep the notification and send
        # exactly once when LangBot enables both output policies.
        quote = bool(context and not requests and not mentions)
        for chunk, targets in text_chunks(content, mentions, quote):
            if quote and not requests:
                requests.append(('/Msg/Quote', {'content': chunk, 'reply_context': context}))
            else:
                requests.append(('/Msg/SendTxt', {'ToWxid': chat, 'Content': chunk, 'Type': 1, 'At': targets}))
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
            if not uid or ',' in uid or any(c.isspace() for c in uid) or uid.endswith('@chatroom'):
                raise ValueError('Invalid GWPad mention')
            if uid in mentions:
                continue
            if isinstance(part, msg.AtAll):
                label = '所有人'
            else:
                if uid == 'notify@all':
                    raise ValueError('Use AtAll for a GWPad broadcast')
                label = (part.display or '').strip()
                if not label or label == uid:
                    if names is None:
                        names = await client.group_member_names(chat) if client else {}
                    label = names.get(uid, uid)
            start = sum(map(len, text))
            marker = f'@{label} '
            mentions[uid] = (start, start + len(marker))
            text.append(marker)
            continue
        flush()
        body = {'ToWxid': chat}
        if context and not requests:
            body['reply_context'] = context
        if isinstance(part, msg.WeChatEmoji):
            path = '/Msg/SendEmoji'
            body.update(Md5=part.emoji_md5, TotalLen=part.emoji_size)
        elif isinstance(part, msg.WeChatMiniPrograms):
            if 'reply_context' in body:
                raise NotSupportedError('GWPad quoted mini program')
            mini = {
                'appId': part.mini_app_id,
                'username': part.user_name,
                'pagePath': part.page_path,
                'title': part.title,
            }
            if not all(isinstance(v, str) and v.strip() for v in mini.values()):
                raise ValueError('Incomplete GWPad mini program')
            if part.image_url:
                mini['thumbUrl'] = part.image_url
            path = '/Msg/SendAppMessage'
            body = {'items': [{'toUserId': chat, 'kind': 'mini_program', 'miniProgram': mini}]}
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
                if client and client.auto_silk and not data.startswith((b'#!SILK_V3', b'\x02#!SILK_V3')):
                    try:
                        segments = await voice_segments(data)
                    except GWPadMediaDependencyError as exc:
                        if not part.length or part.length < 0:
                            raise
                        try:
                            voice_format(data)
                        except NotSupportedError:
                            raise exc from None
                    else:
                        for encoded, milliseconds in segments:
                            segment = {
                                'ToWxid': chat,
                                'Type': 4,
                                'VoiceTime': milliseconds,
                                'Base64': base64.b64encode(encoded).decode('ascii'),
                            }
                            if context and not requests:
                                segment['reply_context'] = context
                            requests.append(('/Msg/SendVoice', segment))
                        continue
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
