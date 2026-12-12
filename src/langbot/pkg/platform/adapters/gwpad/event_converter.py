"""Project a GWPad account's incoming chat messages into LangBot standard events."""

from langbot_plugin.api.entities.builtin.platform import entities, events

from .client import GWPadClient
from .message_converter import incoming


def message_key(item: dict, account: str) -> tuple[str, str] | None:
    if item.get('direction') != 'incoming' or item.get('recipient_id') != account:
        return None
    if item.get('type') not in (1, 3, 34, 42, 43, 47, 48, 49, 62):
        return None
    chat, sender = item.get('conversation_id'), item.get('sender_id')
    if not chat or not sender or sender == account:
        return None
    if chat.endswith('@chatroom') != bool(item.get('is_group')) or (not item.get('is_group') and chat != sender):
        return None
    mid = str(item.get('new_msg_id') or item.get('svr_id') or item.get('id') or '')
    if not mid or mid == '0':
        return None
    return chat, mid


async def received(client: GWPadClient, item: dict, mid: str) -> events.MessageReceivedEvent:
    chat = item['conversation_id']
    group = item.get('is_group')
    sender = item['sender_id']
    return events.MessageReceivedEvent(
        adapter_name='gwpad',
        message_id=mid,
        timestamp=item['created_at'],
        message_chain=await incoming(client, item, mid),
        sender=entities.User(id=sender, nickname=sender),
        chat_id=chat,
        chat_type=entities.ChatType.GROUP if group else entities.ChatType.PRIVATE,
        group=entities.UserGroup(id=chat, name=chat) if group else None,
        source_platform_object={
            'account': item['recipient_id'],
            'message_id': mid,
            'reply_context': item.get('reply_context'),
        },
    )
