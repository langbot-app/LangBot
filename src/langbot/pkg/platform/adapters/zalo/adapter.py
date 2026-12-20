import asyncio
from collections import OrderedDict

import pydantic
import quart
from langbot_plugin.api.definition.abstract.platform.adapter import AbstractPlatformAdapter
from langbot_plugin.api.entities.builtin.platform import events, message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from langbot.pkg.utils.outbound_url import assert_safe_outbound_url
from .api_impl import ZaloAPIMixin
from .client import ZaloClient, ZaloError
from .event_converter import ZaloEventConverter
from .message_converter import ZaloMessageConverter
from .platform_api import PLATFORM_API_MAP
from .types import POLL_SECONDS
from .webhook import ZaloWebhook


class ZaloAdapter(ZaloAPIMixin, AbstractPlatformAdapter):
    client: ZaloClient = pydantic.Field(exclude=True)
    message_converter: ZaloMessageConverter = pydantic.Field(default_factory=ZaloMessageConverter, exclude=True)
    event_converter: ZaloEventConverter = pydantic.Field(default_factory=ZaloEventConverter, exclude=True)
    listeners: dict = pydantic.Field(default_factory=dict, exclude=True)
    _bot_name: str = ''
    _webhook: ZaloWebhook | None = None
    _stopped: asyncio.Event = pydantic.PrivateAttr(default_factory=asyncio.Event)
    _seen: OrderedDict = pydantic.PrivateAttr(default_factory=OrderedDict)

    def __init__(self, config: dict, logger):
        if config.get('connection_mode', 'auto') not in ('auto', 'polling', 'webhook'):
            raise ValueError('Invalid Zalo connection_mode')
        super().__init__(config=config, logger=logger, client=ZaloClient(config['token'].strip()))

    def bind_runtime(self, runtime):
        self._webhook = ZaloWebhook(runtime, self.config.get('connection_mode', 'auto'))

    async def handle_unified_webhook(self, bot_uuid: str, path: str, request):
        if self._webhook is None:
            return quart.Response(status=404)
        return await self._webhook.receive(bot_uuid, path, request)

    def get_supported_events(self) -> list[str]:
        return ['message.received']

    def get_supported_apis(self) -> list[str]:
        return [*super().get_supported_apis(), 'call_platform_api']

    async def call_platform_api(self, action: str, params: dict | None = None):
        if action not in PLATFORM_API_MAP:
            raise NotSupportedError(f'call_platform_api:{action}')
        return await PLATFORM_API_MAP[action](self.client, params or {})

    def register_listener(self, event_type, callback):
        self.listeners[event_type] = callback

    def unregister_listener(self, event_type, callback):
        self.listeners.pop(event_type, None)

    async def _dispatch(self, update: dict):
        event = await self.event_converter.target2yiri(update, self.bot_account_id, self._bot_name)
        if event is None:
            return
        key = (event.chat_id, event.message_id)
        if key in self._seen:
            return
        # Validate network references before downstream media consumers see them.
        for part in event.message_chain:
            if isinstance(part, msg.Image):
                await asyncio.to_thread(assert_safe_outbound_url, part.url)
        self._seen[key] = None
        if len(self._seen) > 2048:
            self._seen.popitem(last=False)
        await self._dispatch_eba_event(event)

    async def _dispatch_eba_event(self, event: events.EBAEvent):
        for kind in (type(event), events.EBAEvent, events.Event):
            if callback := self.listeners.get(kind):
                await callback(event, self)
                return
        if not isinstance(event, events.MessageReceivedEvent):
            return
        legacy = event.to_legacy_event()
        if callback := self.listeners.get(type(legacy)):
            await callback(legacy, self)

    async def run_async(self):
        delay = 1
        configured = False
        webhook = self._webhook
        if webhook is None and self.config.get('connection_mode') == 'webhook':
            raise ValueError('Zalo Webhook requires a bound bot')
        try:
            while not self._stopped.is_set():
                try:
                    if not self.bot_account_id:
                        me = await self.client.call('getMe')
                        if not me.get('id'):
                            raise ZaloError('getMe', 400)
                        self.bot_account_id = str(me['id'])
                        self._bot_name = (me.get('account_name') or '').lstrip('@')
                    if webhook and not configured:
                        await webhook.configure(self.client)
                        configured = True
                        await self.logger.info('Zalo Webhook' if webhook.enabled else 'Zalo getUpdates')
                    if webhook and webhook.enabled:
                        update = await webhook.updates.get()
                    else:
                        update = await self.client.call('getUpdates', timeout=str(POLL_SECONDS))
                    delay = 1
                except ZaloError as exc:
                    if self._stopped.is_set():
                        break
                    if exc.code in (400, 401, 403, 404, 409):
                        raise
                    await self.logger.warning(str(exc))
                    try:
                        await asyncio.wait_for(self._stopped.wait(), timeout=delay)
                    except TimeoutError:
                        delay = min(60, delay * 2)
                    continue
                if update and not self._stopped.is_set():
                    try:
                        await self._dispatch(update)
                    except Exception as exc:
                        await self.logger.error(f'Zalo message.received: {type(exc).__name__}')
        finally:
            if webhook:
                webhook.stop()
            await self.client.close()

    async def kill(self) -> bool:
        self._stopped.set()
        if self._webhook:
            self._webhook.stop()
        await self.client.close()
        return True
