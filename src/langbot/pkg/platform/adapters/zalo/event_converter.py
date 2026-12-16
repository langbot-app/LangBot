from datetime import datetime, timezone

from langbot_plugin.api.definition.abstract.platform.adapter import AbstractEventConverter
from langbot_plugin.api.entities.builtin.platform import entities, events

from .message_converter import ZaloMessageConverter
from .types import ADAPTER_NAME


class ZaloEventConverter(AbstractEventConverter):
    @staticmethod
    async def yiri2target(event: events.Event) -> dict | None:
        return getattr(event, 'source_platform_object', None)

    @staticmethod
    async def target2yiri(update: dict, bot_id: str, bot_name: str) -> events.MessageReceivedEvent | None:
        if update.get('event_name') not in {
            'message.text.received',
            'message.image.received',
            'message.sticker.received',
            'message.unsupported.received',
        }:
            return None
        message = update['message']
        sender, chat = message['from'], message['chat']
        if not all((sender.get('id'), chat.get('id'), message.get('message_id'))):
            return None
        if sender.get('is_bot') or str(sender['id']) == bot_id or chat.get('chat_type') not in ('GROUP', 'PRIVATE'):
            return None
        group = chat['chat_type'] == 'GROUP'
        timestamp = float(message['date'])
        if timestamp >= 1_000_000_000_000:
            timestamp /= 1000
        sent = datetime.fromtimestamp(timestamp, timezone.utc)
        return events.MessageReceivedEvent(
            adapter_name=ADAPTER_NAME,
            timestamp=timestamp,
            message_id=str(message['message_id']),
            message_chain=await ZaloMessageConverter.target2yiri(message, sent, bot_id, bot_name),
            sender=entities.User(id=str(sender['id']), nickname=sender.get('display_name') or sender.get('name') or ''),
            chat_id=str(chat['id']),
            chat_type=entities.ChatType.GROUP if group else entities.ChatType.PRIVATE,
            group=entities.UserGroup(id=str(chat['id']), name=chat.get('name') or '') if group else None,
            source_platform_object=update,
        )
