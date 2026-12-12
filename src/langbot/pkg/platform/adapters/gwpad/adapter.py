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
from .client import GWPadClient, GWPadError, messages
from .event_converter import message_key, received


class GWPadAdapter(GWPadAPIMixin, AbstractPlatformAdapter):
    config: dict = Field(exclude=True, repr=False)
    _client: GWPadClient = PrivateAttr()
    _listeners: dict = PrivateAttr(default_factory=dict)
    _seen: OrderedDict = PrivateAttr(default_factory=OrderedDict)
    _runner: asyncio.Task | None = PrivateAttr(default=None)

    def __init__(self, config: dict, logger: AbstractEventLogger):
        super().__init__(config=config, logger=logger)
        self._client = GWPadClient(config)

    def register_listener(self, event_type, callback):
        self._listeners[event_type] = callback

    def unregister_listener(self, event_type, callback):
        if self._listeners.get(event_type) == callback:
            self._listeners.pop(event_type, None)

    async def _dispatch(self, event: events.MessageReceivedEvent):
        for event_type in (type(event), events.EBAEvent, events.Event):
            if callback := self._listeners.get(event_type):
                await callback(event, self)
                return
        legacy = event.to_legacy_event()
        if callback := self._listeners.get(type(legacy)):
            await callback(legacy, self)

    async def _handle_frame(self, frame: str | bytes):
        try:
            batch = messages(frame)
        except (GWPadError, ValueError):
            await self.logger.warning('GWPad ignored an invalid frame or unsupported sync schema')
            return
        for item in batch:
            try:
                key = message_key(item, self.bot_account_id)
                if key is None or key in self._seen:
                    continue
                await self._dispatch(await received(self._client, item, key[1]))
                self._seen[key] = None
                if len(self._seen) > 1024:
                    self._seen.popitem(last=False)
            except Exception as exc:
                await self.logger.warning(f'GWPad failed to handle a message ({type(exc).__name__})')

    async def _consume(self, queue: asyncio.Queue):
        while True:
            frame = await queue.get()
            try:
                await self._handle_frame(frame)
            except Exception as exc:
                await self.logger.warning(f'GWPad frame processing failed ({type(exc).__name__})')

    async def run_async(self):
        if self._runner is not None:
            return
        self._runner = asyncio.current_task()
        # Continue reading ping/pong frames during downloads and slow pipeline callbacks.
        queue = asyncio.Queue(maxsize=16)
        worker = asyncio.create_task(self._consume(queue))
        delay = 1
        try:
            while True:
                try:
                    account = await self._client.account()
                    if self.bot_account_id and account != self.bot_account_id:
                        raise GWPadError('GWPad account changed. Restart this bot to switch accounts.')
                    self.bot_account_id = account
                    async with await self._client.connect() as ws:
                        await self.logger.info('GWPad WebSocket connected')
                        async for frame in ws:
                            if frame.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                                delay = 1
                                await queue.put(frame.data)
                        await self.logger.warning('GWPad WebSocket disconnected')
                except (GWPadError, aiohttp.ClientError, OSError, TimeoutError) as exc:
                    detail = str(exc) if isinstance(exc, GWPadError) else type(exc).__name__
                    await self.logger.warning(f'GWPad reconnecting in {delay}s ({detail})')
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
            self._runner = None

    async def kill(self) -> bool:
        task = self._runner
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._seen.clear()
        return True
