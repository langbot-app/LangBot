"""Personal WeChat through the GWPad Local and Cloud gateways."""

import asyncio
from collections import OrderedDict
from contextlib import suppress

import aiohttp
from pydantic import Field, PrivateAttr
from langbot_plugin.api.definition.abstract.platform.adapter import AbstractPlatformAdapter
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events

from .api_impl import GWPadAPIMixin
from .client import GWPadClient, GWPadError, GWPadLoginBlocked, GWPadPending, messages
from .event_converter import message_key, recalled, received
from .group_policy import GroupPolicy

ACCOUNT_CHECK_INTERVAL = 30


class GWPadAdapter(GWPadAPIMixin, AbstractPlatformAdapter):
    config: dict = Field(exclude=True, repr=False)
    _client: GWPadClient = PrivateAttr()
    _policy: GroupPolicy = PrivateAttr()
    _listeners: dict = PrivateAttr(default_factory=dict)
    _seen: OrderedDict = PrivateAttr(default_factory=OrderedDict)
    _cards: asyncio.Queue | None = PrivateAttr(default=None)
    _runner: asyncio.Task | None = PrivateAttr(default=None)

    def __init__(self, config: dict, logger: AbstractEventLogger):
        super().__init__(config=config, logger=logger)
        self._client = GWPadClient(config)
        self._policy = GroupPolicy(config)

    def get_supported_events(self) -> list[str]:
        return ['message.received', 'message.deleted', 'group.member_joined', 'group.member_left']

    def get_supported_apis(self) -> list[str]:
        return [
            *super().get_supported_apis(),
            'get_group_info',
            'get_group_list',
            'get_group_member_list',
            'get_group_member_info',
            'get_user_info',
            'call_platform_api',
        ]

    def register_listener(self, event_type, callback):
        self._listeners[event_type] = callback

    def unregister_listener(self, event_type, callback):
        if self._listeners.get(event_type) == callback:
            self._listeners.pop(event_type, None)

    async def _dispatch(self, event: events.EBAEvent):
        for event_type in (type(event), events.EBAEvent, events.Event):
            if callback := self._listeners.get(event_type):
                await callback(event, self)
                return
        if not isinstance(event, events.MessageReceivedEvent):
            return
        legacy = event.to_legacy_event()
        if callback := self._listeners.get(type(legacy)):
            await callback(legacy, self)

    def _remember(self, key):
        self._seen[key] = None
        if len(self._seen) > 1024:
            self._seen.popitem(last=False)

    async def _handle_frame(self, frame: str | bytes):
        try:
            batch = messages(frame)
        except (GWPadError, ValueError):
            await self.logger.warning('GWPad ignored an invalid frame or unsupported sync schema')
            return
        for item in batch:
            try:
                if await self._policy.intercept(self, item):
                    continue
                key = message_key(item, self.bot_account_id, ignore_notices=self.config.get('ignore_notices', True))
                if key is None or key in self._seen:
                    continue
                if item.get('type') in (10000, 10002):
                    notice = recalled(item, key[1])
                    if not notice:
                        continue
                    key = (key[0], f'recall:{notice.message_id}')
                    if key in self._seen:
                        continue
                    await self._dispatch(notice)
                elif self._policy.accept_message(item, self.bot_account_id):
                    if (
                        self._cards is not None
                        and self._client.download_channels
                        and (item.get('app') or {}).get('finder_feed')
                    ):
                        try:
                            self._cards.put_nowait((item, key))
                        except asyncio.QueueFull:
                            await self._dispatch(
                                await received(self._client, item, key[1], download_channel_media=False)
                            )
                    else:
                        await self._dispatch(await received(self._client, item, key[1]))
                self._remember(key)
            except Exception as exc:
                await self.logger.warning(f'GWPad failed to handle a message ({type(exc).__name__})')

    async def _consume_cards(self, queue):
        # One transfer per bot. A long video must not stall mentions or admin commands.
        while True:
            item, key = await queue.get()
            try:
                if not self._policy.allowed(key[0]):
                    continue
                event = await received(self._client, item, key[1])
                if self._policy.allowed(key[0]) and not (item.get('is_group') and self._policy.mode == 'mute'):
                    await self._dispatch(event)
            except Exception as exc:
                await self.logger.warning(f'GWPad card processing failed ({type(exc).__name__})')
            finally:
                queue.task_done()

    async def _consume(self, queue: asyncio.Queue):
        while True:
            frame = await queue.get()
            try:
                await self._handle_frame(frame)
            except Exception as exc:
                await self.logger.warning(f'GWPad frame processing failed ({type(exc).__name__})')

    async def _check_account(self, *, bind: bool = False) -> None:
        account = await self._client.account()
        if self.bot_account_id and account != self.bot_account_id:
            raise GWPadLoginBlocked('GWPad account changed. Restart this bot to switch accounts.')
        if bind:
            self.bot_account_id = account

    async def _watch_account(self) -> None:
        while True:
            await asyncio.sleep(ACCOUNT_CHECK_INTERVAL)
            # WebSocket heartbeats prove the transport is alive, even if WeChat signed out.
            await self._check_account()

    @staticmethod
    async def _read_frames(ws, queue: asyncio.Queue, traffic: asyncio.Event) -> None:
        async for frame in ws:
            if frame.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                traffic.set()
                await queue.put(frame.data)

    async def _run_socket(self, ws, queue: asyncio.Queue, traffic: asyncio.Event) -> None:
        reader = asyncio.create_task(self._read_frames(ws, queue, traffic))
        account_watch = asyncio.create_task(self._watch_account())
        policy_watch = asyncio.create_task(self._policy.monitor(self))
        try:
            done, _ = await asyncio.wait((reader, account_watch, policy_watch), return_when=asyncio.FIRST_COMPLETED)
            # Propagate account status first if the socket closed at the same time.
            for task in (account_watch, reader, policy_watch):
                if task in done:
                    task.result()
        finally:
            tasks = (reader, account_watch, policy_watch)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run_async(self):
        if self._runner is not None:
            return
        self._runner = asyncio.current_task()
        # Continue reading ping/pong frames during downloads and slow pipeline callbacks.
        queue = asyncio.Queue(maxsize=16)
        self._cards = asyncio.Queue(maxsize=16)
        card_worker = asyncio.create_task(self._consume_cards(self._cards))
        worker = asyncio.create_task(self._consume(queue))
        delay = 1
        waiting = ''
        try:
            while True:
                traffic = asyncio.Event()
                try:
                    await self._check_account(bind=True)
                    waiting = ''
                    async with await self._client.connect() as ws:
                        await self.logger.info('GWPad WebSocket connected')
                        self._policy.reset()
                        await self._run_socket(ws, queue, traffic)
                        await self.logger.warning('GWPad WebSocket disconnected')
                except GWPadLoginBlocked:
                    # The bot manager records the error. Do not re-use this
                    # credential or silently switch the identity of a running bot.
                    raise
                except GWPadPending as pending:
                    state = str(pending)
                    if waiting != state:
                        await self.logger.info(
                            {
                                'unbound': 'GWPad waiting for WeChat QR sign-in',
                                'initializing': 'GWPad authenticated, waiting for message sync',
                                'offline': 'GWPad account offline, waiting for sign-in',
                                'uncertain': 'GWPad waiting for a successful heartbeat',
                            }[state]
                        )
                    waiting = state
                    delay = 1
                    await asyncio.sleep(5)
                    continue
                except (GWPadError, aiohttp.ClientError, OSError, TimeoutError) as exc:
                    if traffic.is_set():
                        delay = 1
                    detail = str(exc) if isinstance(exc, GWPadError) else type(exc).__name__
                    await self.logger.warning(f'GWPad reconnecting in {delay}s ({detail})')
                if traffic.is_set():
                    delay = 1
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
        finally:
            worker.cancel()
            card_worker.cancel()
            await asyncio.gather(worker, card_worker, return_exceptions=True)
            self._cards = None
            self._runner = None

    async def kill(self) -> bool:
        task = self._runner
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._seen.clear()
        return True
