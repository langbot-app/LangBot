from langbot_plugin.api.entities.builtin.platform import entities, events, message as msg

from .client import ZaloClient
from .message_converter import ZaloMessageConverter


class ZaloAPIMixin:
    client: ZaloClient
    message_converter: ZaloMessageConverter

    async def send_message(self, target_type: str, target_id: str, message: msg.MessageChain) -> events.MessageResult:
        return await self._send_to_target(target_id, message)

    async def reply_to_event(
        self, *, context: dict, target_type: str, target_id: str, message: msg.MessageChain
    ) -> events.MessageResult:
        if 'quote_origin' not in context:
            return await self.send_message(target_type, target_id, message)
        if not isinstance(context['quote_origin'], bool):
            raise ValueError('quote_origin must be a boolean')
        # Recovered replies use the frozen chat ID. Zalo has no native quote parameter.
        target = (context.get('delivery') or {}).get('reply_target') or {}
        return await self._send_to_target(str(target.get('target_id') or target_id), message)

    async def _send_to_target(self, target_id: str, message: msg.MessageChain) -> events.MessageResult:
        message_ids = []
        for method, payload in await self.message_converter.yiri2target(message):
            result = await self.client.call(method, chat_id=str(target_id), **payload)
            if result.get('message_id') is not None:
                message_ids.append(result['message_id'])
        return events.MessageResult(
            message_id=message_ids[-1] if message_ids else None,
            raw={'message_ids': message_ids},
        )

    def get_launcher_id(self, event) -> str | None:
        # A private chat ID can differ from the sender ID. Keep it for scheduled sends too.
        if isinstance(event, events.MessageReceivedEvent):
            return str(event.chat_id)
        raw = event.source_platform_object or {}
        chat_id = raw.get('message', {}).get('chat', {}).get('id')
        return str(chat_id) if chat_id else None

    async def reply_message(self, message_source, message: msg.MessageChain, quote_origin: bool = False):
        # Zalo replies are ordinary sends without a quote parameter.
        group = isinstance(message_source, events.GroupMessage) or (
            isinstance(message_source, events.MessageReceivedEvent)
            and message_source.chat_type == entities.ChatType.GROUP
        )
        target = self.get_launcher_id(message_source)
        if not target:
            target = message_source.group.id if group else message_source.sender.id
        return await self.send_message('group' if group else 'person', str(target), message)
