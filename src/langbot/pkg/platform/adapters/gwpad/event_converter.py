"""Project a GWPad account's incoming chat messages into LangBot standard events."""

from langbot_plugin.api.entities.builtin.platform import entities, events

from .client import GWPadClient
from .message_converter import incoming


def message_key(item: dict, account: str, *, ignore_notices: bool = True) -> tuple[str, str] | None:
    if item.get('direction') != 'incoming' or item.get('recipient_id') != account:
        return None
    chat, sender = item.get('conversation_id'), item.get('sender_id')
    if not isinstance(chat, str) or not isinstance(sender, str):
        return None
    kind = item.get('type')
    if kind in (10000, 10002):
        system = item.get('system')
        if not isinstance(system, dict) or system.get('category') != 'message_recalled':
            return None
    elif kind not in (1, 3, 34, 42, 43, 47, 48, 49, 62) or item.get('kind') in ('status', 'system'):
        return None
    elif ignore_notices:
        app = item.get('app') or {}
        if not item.get('is_group') and (
            sender.startswith('gh_')
            or sender
            in ('weixin', 'wxpay', 'fmessage', 'newsapp', 'tmessage', 'notifymessage', 'weixinreminder', 'filehelper')
        ):
            return None
        if (
            app.get('category') in ('payment_notice', 'red_packet_notice', 'payment_status')
            or 'transfer' in app
            or 'red_packet' in app
        ):
            return None
    if not chat or not sender or sender == account:
        return None
    if chat.endswith('@chatroom') != bool(item.get('is_group')) or (not item.get('is_group') and chat != sender):
        return None
    mid = str(item.get('new_msg_id') or item.get('svr_id') or item.get('id') or '')
    if not mid or mid == '0':
        return None
    return chat, mid


def recalled(item: dict, notification_id: str) -> events.MessageDeletedEvent | None:
    chat = item['conversation_id']
    ref = item['system'].get('revoke')
    if not isinstance(ref, dict) or ref.get('id_status') != 'present' or ref.get('conversation_id', chat) != chat:
        return None
    original = str(ref.get('original_new_msg_id', ''))
    if (
        not original.isascii()
        or not original.isdecimal()
        or len(original) > 20
        or not 0 < int(original) < 2**64
        or original == notification_id
    ):
        return None
    group = item.get('is_group')
    return events.MessageDeletedEvent(
        adapter_name='gwpad',
        message_id=original,
        timestamp=item['created_at'],
        chat_id=chat,
        chat_type=entities.ChatType.GROUP if group else entities.ChatType.PRIVATE,
        group=entities.UserGroup(id=chat, name=chat) if group else None,
    )


async def received(
    client: GWPadClient, item: dict, mid: str, *, download_channel_media: bool = True
) -> events.MessageReceivedEvent:
    chat = item['conversation_id']
    group = item.get('is_group')
    sender = item['sender_id']
    member = (client.cached_members(chat) or {}).get(sender) if group else None
    return events.MessageReceivedEvent(
        adapter_name='gwpad',
        message_id=mid,
        timestamp=item['created_at'],
        message_chain=await incoming(client, item, mid, download_channel_media=download_channel_media),
        sender=member.user.model_copy(deep=True) if member else entities.User(id=sender, nickname=sender),
        sender_member=member.model_copy(deep=True) if member else None,
        chat_id=chat,
        chat_type=entities.ChatType.GROUP if group else entities.ChatType.PRIVATE,
        group=entities.UserGroup(id=chat, name=chat) if group else None,
        source_platform_object={
            'account': item['recipient_id'],
            'message_id': mid,
            'reply_context': item.get('reply_context'),
        },
    )
