"""LangBot adapter for a signed-in QWPad WeCom employee."""

import asyncio
import time
from collections import OrderedDict
from contextlib import suppress

from langbot_plugin.api.definition.abstract.platform.adapter import AbstractPlatformAdapter
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import entities, events, message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError
from pydantic import Field, PrivateAttr

from .client import QWPadAuthError, QWPadClient, QWPadError, decimal_id
from .event_converter import message_id, received
from .media import IMAGE_TYPES, MEDIA_TYPES, message_parts, receive_media
from .message_converter import outgoing


class QWPadAdapter(AbstractPlatformAdapter):
    config: dict = Field(exclude=True, repr=False)
    _client: QWPadClient = PrivateAttr()
    _listeners: dict = PrivateAttr(default_factory=dict)
    _seen: OrderedDict = PrivateAttr(default_factory=OrderedDict)
    _cursor: int = PrivateAttr(default=0)
    _runner: asyncio.Task | None = PrivateAttr(default=None)
    _send_lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _contact_names: OrderedDict[str, tuple[float, str]] = PrivateAttr(default_factory=OrderedDict)
    _contact_lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)

    def __init__(self, config: dict, logger: AbstractEventLogger):
        super().__init__(config=config, logger=logger)
        self._client = QWPadClient(str(config.get('access_token') or '').strip(), str(config.get('api_url') or ''))

    def register_listener(self, event_type, callback):
        self._listeners[event_type] = callback

    def unregister_listener(self, event_type, callback):
        if self._listeners.get(event_type) == callback:
            self._listeners.pop(event_type)

    async def _dispatch(self, event: events.MessageReceivedEvent):
        for event_type in (type(event), events.EBAEvent, events.Event):
            if callback := self._listeners.get(event_type):
                await callback(event, self)
                return
        legacy = event.to_legacy_event()
        if callback := self._listeners.get(type(legacy)):
            await callback(legacy, self)

    async def contact_names(self, user_ids: list[str]) -> dict[str, str]:
        ids = list(dict.fromkeys(user_id for user_id in user_ids if decimal_id(user_id)))[:100]
        if not ids:
            return {}
        async with self._contact_lock:
            now = time.monotonic()
            result = {}
            missing = []
            for user_id in ids:
                cached = self._contact_names.get(user_id)
                if cached is None or now >= cached[0]:
                    missing.append(user_id)
                    continue
                self._contact_names.move_to_end(user_id)
                if cached[1]:
                    result[user_id] = cached[1]
            if missing:
                try:
                    names = await self._client.contact_names(missing)
                except QWPadError:
                    names = {}
                now = time.monotonic()
                for user_id in missing:
                    name = names.get(user_id, '')
                    self._contact_names[user_id] = (now + (1800 if name else 60), name)
                    self._contact_names.move_to_end(user_id)
                result.update(names)
                while len(self._contact_names) > 1024:
                    self._contact_names.popitem(last=False)
            return result

    async def _handle_page(self, items: list[dict], next_id: int, started_at: float):
        pending = []
        for item in items:
            if item['id'] <= self._cursor:
                continue
            converted = received(item, self.bot_account_id)
            if not converted:
                continue
            event, anchor = converted
            key = (event.chat_id, event.message_id, event.sender.id)
            if event.timestamp < started_at or key in self._seen:
                continue
            pending.append((item, event, anchor, key))
        names = await self.contact_names(
            [event.sender.id for _, event, _, _ in pending if event.sender.id == event.sender.nickname]
        )
        for item, event, anchor, key in pending:
            item_id = item['id']
            if item_id <= self._cursor:
                continue
            self._cursor = item_id
            if key in self._seen:
                continue
            if event.sender.id == event.sender.nickname and (name := names.get(event.sender.id)):
                event.sender.nickname = name
                if anchor is not None:
                    anchor['showName'] = name
            _, _, kind = message_parts(item)
            if kind in MEDIA_TYPES:
                component = await receive_media(self._client, item)
                if component:
                    event.message_chain.root.append(component)
                else:
                    label = '[图片暂无法读取]' if kind in IMAGE_TYPES else '[语音暂无法转写或读取]'
                    event.message_chain.root.append(msg.Plain(text=label))
            self._seen[key] = anchor
            if len(self._seen) > 1024:
                self._seen.popitem(last=False)
            try:
                await self._dispatch(event)
            except Exception as exc:
                await self.logger.warning(f'QWPad event handling failed ({type(exc).__name__})')
        self._cursor = next_id

    async def run_async(self):
        if self._runner is not None:
            return
        self._runner = asyncio.current_task()
        started_at = int(time.time())
        cursor_check = 0.0
        delay = 1
        waiting_for_sign_in = False
        try:
            while True:
                try:
                    if time.monotonic() >= cursor_check:
                        account = await self._client.account()
                        if not account:
                            if not waiting_for_sign_in:
                                await self.logger.info('QWPad employee is offline. Sign in at QWPad.')
                            waiting_for_sign_in = True
                            await asyncio.sleep(10)
                            continue
                        if self.bot_account_id and account != self.bot_account_id:
                            raise QWPadAuthError('QWPad employee changed. Restart the bot to use the new account.')
                        if waiting_for_sign_in or not self.bot_account_id:
                            await self.logger.info('QWPad employee signed in. Starting event polling.')
                        self.bot_account_id = account
                        waiting_for_sign_in = False
                        cursor_check = time.monotonic() + 60
                    old_cursor = self._cursor
                    items, next_id = await self._client.events(old_cursor)
                    await self._handle_page(items, next_id, started_at)
                    delay = 1
                    if next_id == old_cursor:
                        await asyncio.sleep(0.5)
                except QWPadAuthError as exc:
                    await self.logger.error(str(exc))
                    raise
                except QWPadError as exc:
                    cursor_check = 0
                    await self.logger.warning(f'{exc} Retrying polling in {delay}s.')
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 60)
        finally:
            self._runner = None

    async def kill(self) -> bool:
        task = self._runner
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._seen.clear()
        self._contact_names.clear()
        return True

    async def _send(self, chat: str, group: bool, message: msg.MessageChain, anchor: dict | None = None):
        chat = decimal_id(chat)
        if not chat:
            raise ValueError('QWPad requires a decimal conversation ID')
        requests = outgoing(chat, group, message, anchor)
        ids = []
        async with self._send_lock:
            for path, body in requests:
                result = await self._client.request(path, body=body)
                if result.get('isSendSuccess') not in (1, '1'):
                    raise QWPadError('QWPad did not acknowledge the send')
                ids.append(
                    message_id(result.get('msgUniqueIdentifier')) or message_id(result.get('msgServerId')) or None
                )
        return events.MessageResult(message_id=ids[-1], raw={'message_ids': ids})

    async def send_message(self, target_type: str, target_id: str, message: msg.MessageChain) -> events.MessageResult:
        if target_type not in ('person', 'private', 'group'):
            raise NotSupportedError(f'send_message:{target_type}')
        return await self._send(target_id, target_type == 'group', message)

    async def reply_message(
        self,
        message_source: events.MessageEvent | events.MessageReceivedEvent,
        message: msg.MessageChain,
        quote_origin: bool = False,
    ) -> events.MessageResult:
        if isinstance(message_source, events.MessageReceivedEvent):
            chat, group = str(message_source.chat_id), message_source.chat_type == entities.ChatType.GROUP
        elif isinstance(message_source, events.GroupMessage):
            chat, group = str(message_source.group.id), True
        elif isinstance(message_source, events.FriendMessage):
            chat, group = str(message_source.sender.id), False
        else:
            raise NotSupportedError('QWPad reply source')
        context = message_source.source_platform_object
        sender = str(message_source.sender.id)
        if (
            not self.bot_account_id
            or not isinstance(context, dict)
            or context.get('adapter') != 'qwpad'
            or context.get('account') != self.bot_account_id
            or context.get('chat') != chat
            or context.get('sender') != sender
            or (
                isinstance(message_source, events.MessageReceivedEvent)
                and context.get('id') != message_source.message_id
            )
        ):
            raise ValueError('QWPad reply does not match this account and conversation')
        anchor = self._seen.get((chat, context.get('id'), sender)) if quote_origin else None
        return await self._send(chat, group, message, anchor)
