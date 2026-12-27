from __future__ import annotations

import asyncio
import time
import traceback
import typing
import uuid

import pydantic

from langbot.libs.wecom_customer_service_api.api import WecomCSClient
from langbot.libs.wecom_customer_service_api.wecomcsevent import WecomCSEvent
import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_logger
from langbot.pkg.platform.adapters.wecomcs.api_impl import WecomCSAPIMixin
from langbot.pkg.platform.adapters.wecomcs.event_converter import WecomCSEventConverter
from langbot.pkg.platform.adapters.wecomcs.message_converter import WecomCSMessageConverter
from langbot.pkg.platform.adapters.wecomcs.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.adapters.wecomcs.types import split_private_chat_id
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError


class WecomCSAdapter(WecomCSAPIMixin, abstract_platform_adapter.AbstractPlatformAdapter):
    bot: WecomCSClient = pydantic.Field(exclude=True)

    message_converter: WecomCSMessageConverter = WecomCSMessageConverter()
    event_converter: WecomCSEventConverter = WecomCSEventConverter()

    config: dict
    bot_uuid: str | None = None
    listeners: dict[
        typing.Type[platform_events.Event],
        typing.Callable[[platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None],
    ] = {}
    _message_cache: dict[str, platform_events.MessageReceivedEvent] = {}
    _user_cache: dict[str, typing.Any] = {}
    _kfid_by_user: dict[str, str] = {}

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, config: dict, logger: abstract_platform_logger.AbstractEventLogger):
        required_keys = [
            'corpid',
            'secret',
            'token',
            'EncodingAESKey',
        ]
        missing_keys = [key for key in required_keys if key not in config]
        if missing_keys:
            raise Exception(f'WeComCS missing required config fields: {missing_keys}')

        bot = WecomCSClient(
            corpid=config['corpid'],
            secret=config['secret'],
            token=config['token'],
            EncodingAESKey=config['EncodingAESKey'],
            logger=logger,
            unified_mode=True,
            api_base_url=config.get('api_base_url', 'https://qyapi.weixin.qq.com/cgi-bin'),
        )

        super().__init__(
            config=config,
            logger=logger,
            bot=bot,
            bot_account_id='',
            bot_uuid=None,
            listeners={},
            _message_cache={},
            _user_cache={},
            _kfid_by_user={},
        )
        self._register_native_handlers()

    def set_bot_uuid(self, bot_uuid: str):
        self.bot_uuid = bot_uuid

    def get_supported_events(self) -> list[str]:
        return [
            'message.received',
            'message.deleted',
            'wecomcs.enter_session',
            'wecomcs.msg_send_fail',
            'wecomcs.servicer_status_change',
            'wecomcs.session_status_change',
            'wecomcs.reject_customer_msg_switch_change',
            'platform.specific',
        ]

    def get_supported_apis(self) -> list[str]:
        return [
            'send_message',
            'reply_message',
            'get_message',
            'get_user_info',
            'get_friend_list',
            'get_file_url',
            'call_platform_api',
        ]

    async def send_message(
        self,
        target_type: str,
        target_id: str,
        message: platform_message.MessageChain,
    ) -> platform_events.MessageResult:
        if target_type not in ('person', 'private'):
            raise NotSupportedError(f'send_message:{target_type}')

        external_userid, open_kfid = split_private_chat_id(target_id)
        if not open_kfid:
            open_kfid = await self._resolve_open_kfid(external_userid)
        content_list = await WecomCSMessageConverter.yiri2target(message, self.bot)
        raw_results = []
        for content in content_list:
            raw_results.append(
                await self._send_content(open_kfid, external_userid, self._make_outbound_msgid(), content)
            )
        return platform_events.MessageResult(raw={'results': raw_results})

    async def reply_to_event(
        self, *, context: dict, target_type: str, target_id: str, message: platform_message.MessageChain
    ) -> platform_events.MessageResult:
        """Use event credentials for welcome and session-status replies."""
        event_type = context.get('event_type')
        if event_type not in ('wecomcs.enter_session', 'wecomcs.session_status_change'):
            return await self.send_message(target_type, target_id, message)
        data = context.get('data') or {}
        code_key = 'welcome_code' if event_type == 'wecomcs.enter_session' else 'msg_code'
        code = data.get(code_key) or (data.get('data') or {}).get(code_key)
        if not code:
            raise ValueError(
                f'WeCom CS did not provide {code_key} for this event; an event response is not available. '
                'Entering a session does not open the ordinary messaging window. '
                'Ask the customer to send a message before sending an ordinary reply.'
            )
        timestamp = data.get('timestamp')
        if event_type == 'wecomcs.enter_session' and timestamp and time.time() - float(timestamp) >= 20:
            raise ValueError(
                'WeCom CS welcome reply expired: welcome_code is valid for only 20 seconds after entry. '
                'Use a fast, fixed welcome response; do not wait for a long AI run or retry this event.'
            )
        if not message.root or any(not isinstance(item, platform_message.Plain) for item in message.root):
            raise ValueError('WeCom CS event replies currently support a single text message only')
        text = ''.join(item.text for item in message.root)
        if not text.strip():
            raise ValueError('WeCom CS event reply text must not be empty')
        result = await self.bot.send_event_text(str(code), self._make_outbound_msgid(), text)
        return platform_events.MessageResult(message_id=result.get('msgid'), raw=result)

    async def reply_message(
        self,
        message_source: platform_events.MessageEvent,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
    ) -> platform_events.MessageResult:
        wecom_event = await WecomCSEventConverter.yiri2target(message_source)
        if not isinstance(wecom_event, WecomCSEvent):
            raise ValueError('WeComCS reply_message requires a WecomCSEvent source object')
        content_list = await WecomCSMessageConverter.yiri2target(message, self.bot)
        raw_results = []
        for content in content_list:
            raw_results.append(
                await self._send_content(
                    wecom_event.receiver_id,
                    wecom_event.user_id,
                    self._make_outbound_msgid(),
                    content,
                )
            )
        return platform_events.MessageResult(message_id=wecom_event.message_id, raw={'results': raw_results})

    async def call_platform_api(self, action: str, params: dict = {}) -> dict:
        handler = PLATFORM_API_MAP.get(action)
        if handler is None:
            raise NotSupportedError(f'call_platform_api:{action}')
        return await handler(self.bot, params)

    def register_listener(
        self,
        event_type: typing.Type[platform_events.Event],
        callback: typing.Callable[
            [platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None
        ],
    ):
        self.listeners[event_type] = callback

    def unregister_listener(
        self,
        event_type: typing.Type[platform_events.Event],
        callback: typing.Callable[
            [platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None
        ],
    ):
        registered = self.listeners.get(event_type)
        if registered is callback:
            self.listeners.pop(event_type, None)

    async def handle_unified_webhook(self, bot_uuid: str, path: str, request):
        return await self.bot.handle_unified_webhook(request)

    async def run_async(self):
        async def keep_alive():
            while True:
                await asyncio.sleep(1)

        await self.logger.info('WeComCS Omni adapter running in unified webhook mode')
        await keep_alive()

    async def kill(self) -> bool:
        self.bot.clear()
        await self.bot.close()
        self._message_cache.clear()
        self._user_cache.clear()
        return True

    async def is_muted(self, group_id: int | None = None) -> bool:
        return False

    def _register_native_handlers(self):
        async def on_message(event: WecomCSEvent):
            await self._handle_native_event(event)

        for msg_type in ('text', 'image', 'file', 'voice', 'event'):
            self.bot.on_message(msg_type)(on_message)

    async def _handle_native_event(self, event: WecomCSEvent):
        self.bot_account_id = event.receiver_id or self.bot_account_id
        self._remember_open_kfid(event.user_id, event.receiver_id)
        try:
            if event.message_id and str(event.message_id) in self._message_cache:
                await self.logger.debug(f'Skip duplicated WeComCS message: {event.message_id}')
                return

            if platform_events.FriendMessage in self.listeners:
                legacy_event = await self.event_converter.target2legacy(event, self.bot)
                if legacy_event:
                    callback = self.listeners.get(type(legacy_event))
                    if callback:
                        await callback(legacy_event, self)

            eba_event = await self.event_converter.target2yiri(event, self.bot)
            if eba_event:
                self._cache_event(eba_event)
                await self._dispatch_eba_event(eba_event)
        except Exception:
            await self.logger.error(f'Error in wecomcs native event: {traceback.format_exc()}')

    async def _dispatch_eba_event(self, event: platform_events.EBAEvent):
        for event_type in (type(event), platform_events.EBAEvent, platform_events.Event):
            callback = self.listeners.get(event_type)
            if callback:
                await callback(event, self)
                return

    def _cache_event(self, event: platform_events.Event):
        if not isinstance(event, platform_events.MessageReceivedEvent):
            return
        self._message_cache[str(event.message_id)] = event
        self._user_cache[str(event.sender.id)] = event.sender
        for cache in (
            self._message_cache,
            self._user_cache,
        ):
            while len(cache) > 4096:
                cache.pop(next(iter(cache)), None)

    def _remember_open_kfid(self, external_userid: typing.Any, open_kfid: typing.Any) -> None:
        user = str(external_userid or '')
        kfid = str(open_kfid or '')
        if not user or not kfid:
            return
        self._kfid_by_user.pop(user, None)
        self._kfid_by_user[user] = kfid
        while len(self._kfid_by_user) > 4096:
            self._kfid_by_user.pop(next(iter(self._kfid_by_user)), None)

    async def _resolve_open_kfid(self, external_userid: str) -> str:
        """Find the open_kfid for a bare external_userid target.

        Pipeline launcher ids (and anything persisted from them, e.g. the
        HumanTakeover plugin's session target) carry only the customer's
        external_userid. Prefer the account the customer last wrote to; when
        that is unknown (e.g. after a restart) fall back to the only customer
        service account of this app.
        """
        cached = self._kfid_by_user.get(external_userid)
        if cached:
            return cached
        try:
            accounts = await self.bot.list_kf_accounts()
        except Exception as exc:
            raise ValueError(
                'WeComCS target_id must be formatted as "external_userid|open_kfid"; '
                f'could not look up customer service accounts to resolve open_kfid: {exc}'
            ) from exc
        kfids = [str(a.get('open_kfid')) for a in accounts if a.get('open_kfid')]
        if len(kfids) == 1:
            return kfids[0]
        raise ValueError(
            'WeComCS target_id must be formatted as "external_userid|open_kfid": '
            f'cannot infer open_kfid for this customer ({len(kfids)} customer service accounts found). '
            'Wait for the customer to send a new message, or pass the full target id.'
        )

    async def _send_content(self, open_kfid: str, external_userid: str, msgid: str, content: dict):
        content_type = content.get('type')
        if content_type == 'text':
            return await self.bot.send_text_msg(open_kfid, external_userid, msgid, content.get('content', ''))
        if content_type == 'image':
            return await self.bot.send_image_msg(open_kfid, external_userid, msgid, content['media_id'])
        raise NotSupportedError(f'send_content:{content_type}')

    @staticmethod
    def _make_outbound_msgid() -> str:
        return f'lb-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}'
