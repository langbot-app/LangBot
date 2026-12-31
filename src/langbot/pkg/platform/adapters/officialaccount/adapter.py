from __future__ import annotations

import asyncio
import traceback
from time import monotonic
import typing

import pydantic

from langbot.libs.official_account_api.api import OAClient, OAClientForLongerResponse
from langbot.libs.official_account_api.menu_api import MenuAPI
from langbot.libs.official_account_api.oaevent import OAEvent
from langbot.libs.official_account_api.text_split import split_text
from langbot.pkg.platform.adapters.officialaccount.api_impl import OfficialAccountAPIMixin
from langbot.pkg.platform.adapters.officialaccount.event_converter import OfficialAccountEventConverter
from langbot.pkg.platform.adapters.officialaccount.errors import NotSupportedError, OfficialAccountSendError
from langbot.pkg.platform.adapters.officialaccount.message_converter import OfficialAccountMessageConverter
from langbot.pkg.platform.adapters.officialaccount import menu as custom_menu
from langbot.pkg.platform.adapters.officialaccount.platform_api import MENU_API_MAP, PLATFORM_API_MAP
import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
import langbot_plugin.api.definition.abstract.platform.event_logger as abstract_platform_logger
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message


class OfficialAccountAdapter(OfficialAccountAPIMixin, abstract_platform_adapter.AbstractPlatformAdapter):
    bot: typing.Any = pydantic.Field(exclude=True)
    _progress_attempts: dict[tuple[str, str], tuple[float, int, bool]] = pydantic.PrivateAttr(default_factory=dict)

    message_converter: OfficialAccountMessageConverter = OfficialAccountMessageConverter()
    event_converter: OfficialAccountEventConverter = OfficialAccountEventConverter()

    config: dict
    bot_uuid: str | None = None
    listeners: dict[
        typing.Type[platform_events.Event],
        typing.Callable[[platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter], None],
    ] = {}
    _message_cache: dict[str, platform_events.MessageReceivedEvent] = {}
    _user_cache: dict[str, platform_entities.User] = {}

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, config: dict, logger: abstract_platform_logger.AbstractEventLogger):
        required_keys = ['token', 'EncodingAESKey', 'AppSecret', 'AppID', 'Mode']
        missing_keys = [key for key in required_keys if not config.get(key)]
        if missing_keys:
            raise Exception(f'OfficialAccount Omni adapter missing config: {missing_keys}')

        mode = config['Mode']
        common_kwargs = {
            'token': config['token'],
            'EncodingAESKey': config['EncodingAESKey'],
            'Appsecret': config['AppSecret'],
            'AppID': config['AppID'],
            'logger': logger,
            'unified_mode': True,
            'api_base_url': config.get('api_base_url', 'https://api.weixin.qq.com'),
        }
        if mode == 'drop':
            bot = OAClient(**common_kwargs)
        elif mode in ('passive', 'auto'):
            bot = OAClientForLongerResponse(
                **common_kwargs,
                LoadingMessage=config.get('LoadingMessage', ''),
                customer_service=mode == 'auto',
            )
        else:
            raise KeyError('OfficialAccount Mode must be "drop", "passive" or "auto"')

        super().__init__(
            config=config,
            logger=logger,
            bot=bot,
            bot_account_id=config.get('AppID', ''),
            bot_uuid=None,
            listeners={},
            _message_cache={},
            _user_cache={},
        )
        self.bot.instant_reply = self._menu_instant_reply
        self._register_native_handlers()

    def set_bot_uuid(self, bot_uuid: str):
        self.bot_uuid = bot_uuid

    def get_supported_events(self) -> list[str]:
        return [
            'message.received',
            'platform.specific',
        ]

    def get_supported_apis(self) -> list[str]:
        apis = [
            'reply_message',
            'get_message',
            'get_user_info',
            'get_friend_list',
            'call_platform_api',
        ]
        if self.config['Mode'] == 'auto':
            apis.append('send_message')
        return apis

    async def send_message(
        self,
        target_type: str,
        target_id: str,
        message: platform_message.MessageChain,
    ) -> platform_events.MessageResult:
        if self.config['Mode'] != 'auto':
            raise NotSupportedError(
                'send_message: switch OfficialAccount Mode to auto to enable customer service sends'
            )
        if target_type not in ('person', 'friend', 'private'):
            raise NotSupportedError('send_message: OfficialAccount only supports person, friend or private targets')
        if any(not isinstance(component, platform_message.Plain) for component in message):
            raise ValueError('OfficialAccount send_message only supports Plain text components')
        content = ''.join(component.text for component in message)
        if not content.strip():
            raise ValueError('OfficialAccount send_message requires non-empty text')
        errcode = 0
        try:
            for part in split_text(content):
                errcode = await self.bot.customer_service.send(target_id, part)
                if errcode != 0:
                    break
        except Exception as exc:
            raise RuntimeError(f'OfficialAccount customer message failed ({type(exc).__name__})') from None
        if errcode != 0:
            raise OfficialAccountSendError(errcode)
        return platform_events.MessageResult(raw={'errcode': errcode})

    async def reply_message(
        self,
        message_source: platform_events.MessageEvent,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
    ) -> platform_events.MessageResult:
        source = await OfficialAccountEventConverter.yiri2target(message_source)
        if not isinstance(source, OAEvent):
            raise ValueError('OfficialAccount reply_message requires an OAEvent source object')
        content = await OfficialAccountMessageConverter.yiri2target(message)
        if self.config.get('Mode') in ('passive', 'auto'):
            queued = await self.bot.set_message(source.user_id, source.message_id, content)
        else:
            await self.bot.set_message(source.message_id, content)
            queued = True
        return platform_events.MessageResult(message_id=source.message_id, raw={'queued': queued})

    async def reply_progress(self, message_source, message, quote_origin: bool = False):
        """Send optional progress without consuming a callback or queuing an answer."""
        if self.config.get('Mode') != 'auto':
            return platform_events.MessageResult(raw={'sent': False, 'reason': 'progress_unavailable'})
        source = await OfficialAccountEventConverter.yiri2target(message_source)
        if not isinstance(source, OAEvent):
            raise ValueError('OfficialAccount progress requires an OAEvent source object')
        key = (str(source.user_id), str(source.message_id))
        now = monotonic()
        previous, count, stopped = self._progress_attempts.get(key, (0, 0, False))
        if now - previous > 600:
            count, stopped = 0, False
        if stopped or count >= 2 or (count and now - previous < 5):
            return platform_events.MessageResult(raw={'sent': False, 'reason': 'progress_limited'})
        # Reserve before awaiting: concurrent notices share this inbound message's budget.
        self._progress_attempts[key] = (now, count + 1, False)
        while len(self._progress_attempts) > 1024:
            self._progress_attempts.pop(next(iter(self._progress_attempts)))
        try:
            # send_message uses the customer service API directly. reply_message/set_message
            # would fall back to the answer queue and must never carry progress.
            return await self.send_message('person', source.user_id, message)
        except BaseException:
            self._progress_attempts[key] = (now, count + 1, True)
            raise

    async def call_platform_api(self, action: str, params: dict = {}) -> dict:
        menu_handler = MENU_API_MAP.get(action)
        if menu_handler is not None:
            return await menu_handler(self, dict(params or {}))
        handler = PLATFORM_API_MAP.get(action)
        if handler is None:
            raise NotSupportedError(f'call_platform_api:{action}')
        params = dict(params or {})
        params.setdefault('mode', self.config.get('Mode'))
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

        await self.logger.info('OfficialAccount Omni adapter running in unified webhook mode')
        await keep_alive()

    async def kill(self) -> bool:
        self.bot.clear()
        self._message_cache.clear()
        self._user_cache.clear()
        return True

    async def is_muted(self, group_id: int | None = None) -> bool:
        return False

    def _register_native_handlers(self):
        for msg_type in ('text', 'image', 'voice', 'event'):
            self.bot.on_message(msg_type)(self._handle_native_event)

    def menu_api(self) -> MenuAPI:
        return MenuAPI(self.bot.api_token, self.config.get('api_base_url') or 'https://api.weixin.qq.com')

    def _resolve_menu_click(self, payload: dict) -> tuple[str, str] | None:
        if payload.get('MsgType') != 'event' or str(payload.get('Event') or '').upper() != 'CLICK':
            return None
        return custom_menu.resolve_click(self.config.get(custom_menu.CONFIG_KEY), payload.get('EventKey'))

    def _menu_instant_reply(self, payload: dict) -> str | None:
        """Answer fixed-reply menu buttons directly inside the WeChat callback."""
        resolved = self._resolve_menu_click(payload)
        if resolved and resolved[0] == 'reply':
            return resolved[1]
        return None

    def _menu_click_as_message(self, event: OAEvent) -> OAEvent:
        """Turn an "ask AI" menu click into the text message the user would have typed."""
        resolved = self._resolve_menu_click(event)
        if not resolved or resolved[0] != 'ai':
            return event
        return OAEvent({**event, 'MsgType': 'text', 'Content': resolved[1]})

    async def _handle_native_event(self, event: OAEvent):
        self.bot_account_id = event.receiver_id or self.bot_account_id
        try:
            event = self._menu_click_as_message(event)
            if platform_events.FriendMessage in self.listeners:
                legacy_event = await self.event_converter.target2legacy(event)
                if legacy_event and platform_events.FriendMessage in self.listeners:
                    await self.listeners[platform_events.FriendMessage](legacy_event, self)

            eba_event = await self.event_converter.target2yiri(event)
            if eba_event:
                self._cache_event(eba_event)
                await self._dispatch_eba_event(eba_event)
        except Exception:
            await self.logger.error(f'Error in officialaccount native event: {traceback.format_exc()}')

    async def _dispatch_eba_event(self, event: platform_events.EBAEvent):
        for event_type in (type(event), platform_events.EBAEvent, platform_events.Event):
            callback = self.listeners.get(event_type)
            if callback:
                await callback(event, self)
                return

    def _cache_event(self, event: platform_events.Event):
        if isinstance(event, platform_events.MessageReceivedEvent):
            self._message_cache[str(event.message_id)] = event
            self._user_cache[str(event.sender.id)] = event.sender
        for cache in (
            self._message_cache,
            self._user_cache,
        ):
            while len(cache) > 4096:
                cache.pop(next(iter(cache)), None)
