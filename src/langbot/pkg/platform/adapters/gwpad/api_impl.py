"""GWPad send receipts and validated quote contexts."""

from langbot_plugin.api.entities.builtin.platform import events, message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from .client import GWPadClient, GWPadError
from .message_converter import outgoing


def receipt_id(data: dict) -> str | None:
    if data.get('List'):
        data = data['List'][0]
    elif data.get('items'):
        item = data['items'][0]
        if item.get('success') is False:
            raise GWPadError('GWPad rejected the message item')
        data = item.get('receipt') or item
    for key in ('new_msg_id', 'svr_id', 'NewMsgId', 'newMsgId', 'newMessageId', 'message_id', 'id'):
        if data.get(key):
            return str(data[key])
    return None


async def send(client: GWPadClient, chat: str, chain: msg.MessageChain, context: dict | None = None):
    ids = []
    for path, body in await outgoing(chat, chain, context):
        data = await client.request(path, body)
        ids.append(receipt_id(data))
    return events.MessageResult(message_id=ids[-1], raw={'message_ids': ids})


class GWPadAPIMixin:
    _client: GWPadClient
    bot_account_id: str

    async def send_message(self, target_type: str, target_id: str, message: msg.MessageChain) -> events.MessageResult:
        if target_type not in ('group', 'person', 'private'):
            raise NotSupportedError(f'send_message:{target_type}')
        if not target_id or target_id.endswith('@chatroom') != (target_type == 'group'):
            raise ValueError('GWPad chat ID does not match target type')
        return await send(self._client, target_id, message)

    async def reply_message(
        self,
        message_source: events.MessageEvent | events.MessageReceivedEvent,
        message: msg.MessageChain,
        quote_origin: bool = False,
    ) -> events.MessageResult:
        if isinstance(message_source, events.MessageReceivedEvent):
            chat = str(message_source.chat_id)
        elif isinstance(message_source, events.GroupMessage):
            chat = str(message_source.group.id)
        elif isinstance(message_source, events.FriendMessage):
            chat = str(message_source.sender.id)
        else:
            raise NotSupportedError('GWPad reply source')
        source = message_source.source_platform_object or {}
        if not chat or (source.get('account') and source['account'] != self.bot_account_id):
            raise ValueError('GWPad reply account mismatch')
        if not quote_origin:
            return await send(self._client, chat, message)
        context = dict(source.get('reply_context') or {})
        if not context.get('svr_id') or not source.get('message_id') or source.get('account') != self.bot_account_id:
            raise ValueError('Missing GWPad reply context')
        if context.get('to_wxid') != chat or any(
            context.get(key) and context[key] != chat for key in ('conversation_id', 'chat_user_id')
        ):
            raise ValueError('GWPad quote conversation mismatch')
        if context.get('from_user_id') != str(message_source.sender.id):
            raise ValueError('GWPad quote sender mismatch')
        for key in ('svr_id', 'new_msg_id'):
            if key in context:
                context[key] = str(context[key])
                if context[key] != source['message_id']:
                    raise ValueError('GWPad quote message ID mismatch')
        return await send(self._client, chat, message, context)
