"""Convert unified employee events into LangBot chat messages."""

from datetime import UTC, datetime

from langbot_plugin.api.entities.builtin.platform import entities, events, message as msg

from .client import decimal_id
from .media import MEDIA_TYPES, message_parts


def as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def string(value: object) -> str:
    return value if isinstance(value, str) else ''


def timestamp(value: object) -> int:
    return value if type(value) is int and 0 < value < 253402300799 else 0


def message_id(value: object) -> str:
    if isinstance(value, str) and value.strip() and len(value) <= 128 and value != '0':
        return value
    return decimal_id(value)


def received(item: dict, account: str) -> tuple[events.MessageReceivedEvent, dict | None] | None:
    display = as_dict(item.get('display'))
    if item.get('type') != 15000 or display.get('category') != 'chat':
        return None
    native, structured, kind = message_parts(item)
    if structured.get('isRevoked') is True or native.get('isRevoked') is True:
        return None
    if type(kind) is not int or (kind not in (0, 2) and kind not in MEDIA_TYPES):
        return None
    sender_id = decimal_id(structured.get('senderId')) or decimal_id(display.get('senderId'))
    room_value = structured.get('fromRoomId', display.get('roomId'))
    room = decimal_id(room_value)
    if not room and room_value not in ('', '0', 0, None):
        return None
    receiver = decimal_id(structured.get('receiverId')) or decimal_id(display.get('receiverId'))
    if not sender_id or sender_id == account or (receiver and receiver not in (account, room)):
        return None
    chat = room or sender_id
    data = as_dict(structured.get('msgData')) or as_dict(native.get('msgData'))
    unique_id = message_id(structured.get('msgUniqueIdentifier'))
    mid = unique_id or message_id(display.get('messageId')) or f'event-{item["id"]}'
    when = timestamp(structured.get('timestamp')) or timestamp(display.get('timestamp'))
    name = next(
        (
            text
            for value in (structured.get('senderName'), display.get('senderName'))
            if (text := string(value).strip()) and text != sender_id
        ),
        sender_id,
    )
    body = (
        string(as_dict(display.get('content')).get('text'))
        or string(data.get('content'))
        or string(display.get('text'))
    )
    if not body.strip() and kind not in MEDIA_TYPES:
        return None
    chain = [msg.Source(id=mid, time=datetime.fromtimestamp(when, UTC))]
    mentions = data.get('atList') or data.get('atlist')
    if room and isinstance(mentions, list):
        seen = set()
        for entry in mentions:
            entry = as_dict(entry)
            uid = '0' if entry.get('userId') in (0, '0') else decimal_id(entry.get('userId'))
            if not uid or uid in seen:
                continue
            seen.add(uid)
            chain.append(msg.AtAll() if uid == '0' else msg.At(target=uid, display=string(entry.get('nickname'))))
    reply = as_dict(data.get('reply'))
    original = string(as_dict(reply.get('msgData')).get('content'))
    if original:
        chain.append(
            msg.Quote(
                id=message_id(reply.get('msgUniqueIdentifier')) or None,
                sender_id=decimal_id(reply.get('userId')) or None,
                group_id=room or None,
                target_id=chat,
                origin=msg.MessageChain([msg.Plain(text=original)]),
            )
        )
    if body.strip():
        chain.append(msg.Plain(text=body))
    event = events.MessageReceivedEvent(
        adapter_name='qwpad',
        message_id=mid,
        timestamp=when,
        message_chain=msg.MessageChain(chain),
        sender=entities.User(id=sender_id, nickname=name),
        chat_id=chat,
        chat_type=entities.ChatType.GROUP if room else entities.ChatType.PRIVATE,
        group=entities.UserGroup(id=room, name=string(display.get('roomName')) or room) if room else None,
        source_platform_object={'adapter': 'qwpad', 'account': account, 'chat': chat, 'id': mid, 'sender': sender_id},
    )
    anchor = None
    if kind in (0, 2) and unique_id and when and data:
        anchor = {
            'msgUniqueIdentifier': unique_id,
            'showName': name,
            'timeStamp': when,
            'type': kind,
            'userId': sender_id,
            'msgData': data,
        }
    return event, anchor
