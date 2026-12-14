"""GWPad send receipts and validated quote contexts."""

from langbot_plugin.api.entities.builtin.platform import entities, events, message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from . import directory
from .client import GWPadClient, GWPadError
from .message_converter import outgoing
from .group_policy import GroupPolicy
from .media_tools import video_params
from .platform_api import action_payload


class GWPadPartialSendError(GWPadError):
    """Some requests in a message chain were accepted before it stopped."""

    def __init__(self, message_ids: list[str | None], total: int, failure: GWPadError):
        self.message_ids = tuple(message_ids)
        self.total = total
        self.failed_index = len(message_ids) + 1
        detail = f' ({failure.gateway_code})' if failure.gateway_code else ''
        super().__init__(
            f'GWPad accepted {len(message_ids)} of {total} parts before part {self.failed_index} failed{detail}. '
            'Check the conversation before retrying.',
            gateway_code=failure.gateway_code,
        )


def _check_receipt(data: dict, recipient: str) -> None:
    if data.get('accepted') is False or data.get('success') is False:
        raise GWPadError('GWPad returned a receipt without accepting the message')
    base = data.get('BaseResponse', data.get('baseResponse', {}))
    if not isinstance(base, dict):
        raise GWPadError('GWPad returned an invalid base receipt')
    for envelope in (base, data):
        for field in ('ret', 'Ret'):
            if field in envelope and envelope[field] not in (0, '0'):
                raise GWPadError('GWPad rejected the message')
    for field in ('ToUsetName', 'ToUserName', 'toUserId'):
        if field not in data:
            continue
        value = data[field]
        if isinstance(value, dict):
            value = value.get('string')
        if value and value != recipient:
            raise GWPadError('GWPad receipt recipient differs from the conversation')


def receipt_id(data: dict, recipient: str) -> str | None:
    _check_receipt(data, recipient)
    for key in ('List', 'items'):
        if key not in data:
            continue
        items = data[key]
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise GWPadError('GWPad returned an invalid single-message receipt')
        data = items[0]
        _check_receipt(data, recipient)
        if 'receipt' in data:
            data = data['receipt']
            if not isinstance(data, dict):
                raise GWPadError('GWPad returned an invalid message item receipt')
            _check_receipt(data, recipient)
        break
    for key in ('new_msg_id', 'svr_id', 'NewMsgId', 'Newmsgid', 'newMsgId', 'newMessageId', 'message_id', 'id'):
        value = data.get(key)
        if type(value) in (int, str) and value not in ('', 0, '0'):
            return str(value)
    return None


async def send(client: GWPadClient, chat: str, chain: msg.MessageChain, context: dict | None = None):
    ids = []
    async with client.send_lock(chat):
        payloads = await outgoing(chat, chain, context, client=client)
        for path, body in payloads:
            try:
                data = await client.send_payload(chat, path, body)
                ids.append(receipt_id(data, chat))
            except GWPadError as exc:
                if not ids:
                    raise
                raise GWPadPartialSendError(ids, len(payloads), exc) from None
    return events.MessageResult(message_id=ids[-1], raw={'message_ids': ids})

class GWPadAPIMixin:
    _client: GWPadClient
    _policy: GroupPolicy
    bot_account_id: str

    async def send_message(self, target_type: str, target_id: str, message: msg.MessageChain) -> events.MessageResult:
        if target_type not in ('group', 'person', 'private'):
            raise NotSupportedError(f'send_message:{target_type}')
        if (
            not target_id
            or target_id != target_id.strip()
            or ',' in target_id
            or target_id.endswith('@chatroom') != (target_type == 'group')
        ):
            raise ValueError('GWPad chat ID does not match target type')
        self._policy.check(target_id)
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
        self._policy.check(chat)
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

    async def get_group_info(self, group_id: int | str) -> entities.UserGroup:
        chat = directory.identifier(group_id, group=True)
        data = await self._client.request('/Group/GetChatRoomInfoDetail', {'QID': chat})
        if not directory.field(data, 'ChatroomUserName', 'id', 'group_id'):
            raise GWPadError('Missing GWPad group identity')
        return directory.group(data, chat)

    async def get_group_list(self) -> list[entities.UserGroup]:
        data = await self._client.request('/Group/List')
        rows = data.get('items') or data.get('group_details') or []
        groups = data.get('groups', data.get('GroupList'))
        if not isinstance(rows, list) or not isinstance(groups, list):
            raise GWPadError('Missing GWPad group list')
        details = {directory.field(row, 'id', 'group_id'): row for row in rows if isinstance(row, dict)}
        result = {}
        for row in groups:
            gid = directory.field(row, 'id', 'group_id') if isinstance(row, dict) else row
            if isinstance(gid, str) and gid.endswith('@chatroom'):
                result[gid] = directory.group(details.get(gid, row if isinstance(row, dict) else {}), gid)
        return list(result.values())

    async def get_group_member_list(self, group_id: int | str) -> list[entities.UserGroupMember]:
        members = await self._client.group_members(directory.identifier(group_id, group=True))
        return [member.model_copy(deep=True) for member in members.values()]

    async def get_group_member_info(self, group_id: int | str, user_id: int | str) -> entities.UserGroupMember:
        uid = directory.identifier(user_id)
        members = await self._client.group_members(directory.identifier(group_id, group=True))
        if uid not in members:
            raise GWPadError('GWPad group member not found')
        return members[uid].model_copy(deep=True)

    async def get_user_info(self, user_id: int | str) -> entities.User:
        uid = directory.identifier(user_id)
        data = await self._client.request('/Friend/GetContractDetail', {'userName': uid})
        for row in data.get('ContactList') or []:
            if isinstance(row, dict) and (person := directory.user(row)).id == uid:
                return person
        raise GWPadError('GWPad user not found')

    async def call_platform_api(self, action: str, params: dict | None = None) -> dict:
        if action == 'send_video' and isinstance(params, dict):
            params = await video_params(params)
        path, body = action_payload(action, params or {})
        chat = body['ToWxid']
        self._policy.check(chat)
        async with self._client.send_lock(chat):
            result = await self._client.send_payload(chat, path, body)
        response = {'message_id': receipt_id(result, chat)}
        if action == 'send_gif':
            if result.get('accepted') is not True or result.get('upload_complete') is not True:
                raise GWPadError('GWPad did not confirm GIF upload and acceptance')
            response.update(accepted=True, upload_complete=True)
        return response
