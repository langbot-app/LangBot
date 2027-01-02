"""Host-owned explicit replies using the existing adapter streaming lifecycle."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid4

import pydantic
from langbot_plugin.api.entities.builtin.platform import events, message
from langbot_plugin.api.entities.builtin.provider import message as provider_message
from langbot_plugin.api.entities import events as plugin_events
from langbot_plugin.api.entities.builtin.provider import session as provider_session


logger = logging.getLogger(__name__)


DeliveryObserver = Callable[[message.MessageChain, bool], Awaitable[None]]


@asynccontextmanager
async def _delivery(observer: DeliveryObserver | None, chain: message.MessageChain):
    """Report only attempted sends. Monitoring must never trigger a second send."""
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        if observer is not None:
            try:
                await observer(chain, succeeded)
            except Exception as exc:
                logger.warning('Failed to record automatic reply delivery (%s)', type(exc).__name__)


class ReplyStreamRequest(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra='forbid')

    stream_id: UUID
    operation: Literal['update', 'finish', 'abort']
    text: str = pydantic.Field(max_length=200_000, strict=True)


@dataclass
class _Reply:
    delivery_id: str = field(default_factory=lambda: str(uuid4()))
    text: str = ''
    started: bool = False
    native: bool = False
    final_attempted: bool = False
    sequence: int = 0
    policy_delay: float | None = None
    status: str = 'open'
    result: dict | None = None


async def emit_normal_message_responded(query, chain):
    session = query.session or provider_session.Session(
        launcher_type=query.launcher_type,
        launcher_id=query.launcher_id,
        sender_id=query.sender_id,
        bot_uuid=query.bot_uuid,
    )
    event = plugin_events.NormalMessageResponded(
        query=query,
        launcher_type=query.launcher_type.value,
        launcher_id=query.launcher_id,
        sender_id=query.sender_id,
        session=session,
        prefix='',
        response_text=str(chain),
        finish_reason='stop',
        funcs_called=[],
    )
    return event, await query._message_policy.ap.plugin_connector.emit_event(event, query._listener_plugins)


async def apply_normal_message_responded(query, chain):
    """Fire NormalMessageResponded before delivery and return the chain plugins settled on.

    None means a plugin prevented the default reply.
    """
    event, ctx = await emit_normal_message_responded(query, chain)
    if ctx.event.reply_message_chain is not None:
        return ctx.event.reply_message_chain
    if ctx.is_prevented_default():
        return None
    if ctx.event.response_text != event.response_text:
        return message.MessageChain([message.Plain(text=ctx.event.response_text)])
    return chain


class ReplyStreamSession:
    """Ephemeral delivery state owned by one authorized run, never by plugin input."""

    def __init__(
        self, event, adapter=None, source=None, *, delivery_adapter=None, policy_query=None, agent_hooks=False
    ):
        self.adapter = adapter
        self.policy_query = policy_query
        self.agent_hooks = agent_hooks
        self._delivery_adapter_override = delivery_adapter
        self.source = source.to_legacy_event() if isinstance(source, events.MessageReceivedEvent) else source
        if not isinstance(self.source, events.MessageEvent):
            self.source = None
        self.target = dict(event.delivery.reply_target or {})
        self.mock = (
            event.delivery.surface == 'webui' and (event.delivery.platform_capabilities or {}).get('debug_mock') is True
        )
        self.mock_error = (
            ((event.delivery.platform_capabilities or {}).get('mock_options') or {})
            .get('errors', {})
            .get('event_reply')
        )
        self._replies: dict[str, _Reply] = {}
        self._lock = asyncio.Lock()
        self._closed = False
        self._active: set[asyncio.Task] = set()

    @property
    def _delivery_adapter(self):
        return self._delivery_adapter_override if self._delivery_adapter_override is not None else self.adapter

    async def apply(self, request: ReplyStreamRequest, *, on_delivery: DeliveryObserver | None = None) -> dict:
        task = asyncio.create_task(self._apply(request, on_delivery if request.operation == 'finish' else None))
        self._active.add(task)
        try:
            return await task
        finally:
            self._active.discard(task)

    async def _responded(self, chain, *, streamed=False):
        query = self.policy_query
        if not self.agent_hooks or query is None:
            return chain
        if streamed:
            await emit_normal_message_responded(query, chain)
            return chain
        return await apply_normal_message_responded(query, chain)

    async def prepare_reply(self, chain):
        chain = await self._responded(chain)
        if chain is not None and self.policy_query is not None:
            chain = await self.policy_query._message_policy.prepare_reply_chain(self.policy_query, chain)
        return chain

    async def _apply(self, request: ReplyStreamRequest, on_delivery: DeliveryObserver | None) -> dict:
        async with self._lock:
            if self._closed:
                raise ValueError('Reply stream run has ended')
            key = str(request.stream_id)
            reply = self._replies.get(key)
            if reply is None:
                if len(self._replies) >= 16:
                    raise ValueError('A run may create at most 16 reply streams')
                reply = self._replies[key] = _Reply()
            if reply.status != 'open':
                if request.operation == 'update' or reply.status == 'failed':
                    raise ValueError('Reply stream is closed')
                return reply.result
            try:
                prepared = False
                chain = None
                if request.operation != 'abort':
                    reply.text = request.text
                if self.mock_error:
                    raise ValueError(str(self.mock_error))
                if not self.mock and reply.text and not reply.started and request.operation != 'abort':
                    if self._delivery_adapter is None:
                        raise ValueError('This run has no platform delivery adapter')
                    # Set before I/O: an uncertain create must never be retried as another send.
                    reply.started = True
                    target_streaming = (
                        self.source is None
                        and callable(getattr(self._delivery_adapter, 'create_message_card_for_target', None))
                        and callable(getattr(self._delivery_adapter, 'reply_message_chunk_for_target', None))
                    )
                    reply.native = (
                        self.source is not None or target_streaming
                    ) and await self._delivery_adapter.is_stream_output_supported()
                    if self.policy_query is not None and request.operation == 'finish':
                        prepared = True
                        chain = await self.prepare_reply(self._message(reply.text))
                        reply.native = (
                            reply.native
                            and chain is not None
                            and len(chain) == 1
                            and isinstance(chain[0], message.Plain)
                            and not self._quote_origin
                        )
                        if reply.native:
                            reply.text = chain[0].text
                    if reply.native:
                        if self.policy_query is not None and not prepared:
                            reply.policy_delay = await self.policy_query._message_policy.wait_force_delay()
                        if self.source is not None:
                            await self._delivery_adapter.create_message_card(reply.delivery_id, self.source)
                        else:
                            target_type, target_id = self.target.get('target_type'), self.target.get('target_id')
                            if not target_type or not target_id:
                                raise ValueError('This event has no reply target')
                            await self._delivery_adapter.create_message_card_for_target(
                                reply.delivery_id, str(target_type), str(target_id)
                            )
                if reply.started and reply.native:
                    await self._update_native(key, reply, final=request.operation != 'update', on_delivery=on_delivery)
                    if request.operation == 'finish' and not prepared:
                        await self._responded(self._message(reply.text), streamed=True)
                if (
                    reply.started
                    and not reply.native
                    and request.operation == 'finish'
                    and reply.text
                    and not self.mock
                ):
                    if self.source is not None:
                        if not prepared:
                            chain = await self.prepare_reply(self._message(reply.text))
                        if chain is not None:
                            async with _delivery(on_delivery, chain):
                                await self._delivery_adapter.reply_message(
                                    message_source=self.source, message=chain, quote_origin=self._quote_origin
                                )
                    else:
                        target_type, target_id = self.target.get('target_type'), self.target.get('target_id')
                        if not target_type or not target_id:
                            raise ValueError('This event has no reply target')
                        chain = self._message(reply.text)
                        async with _delivery(on_delivery, chain):
                            await self._delivery_adapter.send_message(str(target_type), str(target_id), chain)
                if request.operation != 'update':
                    reply.status = 'completed' if request.operation == 'finish' else 'cancelled'
                reply.result = {
                    'stream_id': key,
                    'status': reply.status,
                    'delivery': 'simulated' if self.mock else 'streaming' if reply.native else 'buffered',
                    'mock': self.mock,
                    **({'text': reply.text} if request.operation == 'finish' else {}),
                }
                return reply.result
            except BaseException:
                reply.status = 'failed'
                raise

    @staticmethod
    def _message(text):
        return message.MessageChain([message.Plain(text=text)])

    @property
    def _quote_origin(self):
        return self.policy_query is not None and self.policy_query._message_policy.quote_origin

    async def _update_native(self, key, reply, *, final, on_delivery=None):
        if final:
            reply.final_attempted = True
        reply.sequence += 1
        chunk = provider_message.MessageChunk(
            role='assistant',
            content=reply.text,
            all_content=reply.text,
            resp_message_id=reply.delivery_id,
            msg_sequence=reply.sequence,
            is_final=final,
        )
        if self.source is not None:
            chain = self._message(reply.text)
            if self.policy_query is not None:
                length = len(chain)
                self.policy_query._message_policy.mention_sender(self.source, chain)
                if reply.sequence == 1 and reply.policy_delay is not None:
                    await self.policy_query._message_policy.finish_output(
                        self.policy_query, reply.policy_delay, len(chain) != length
                    )
            async with _delivery(on_delivery, chain):
                await self._delivery_adapter.reply_message_chunk(
                    message_source=self.source,
                    bot_message=chunk,
                    message=chain,
                    quote_origin=self._quote_origin,
                    is_final=final,
                )
        else:
            async with _delivery(on_delivery, self._message(reply.text)):
                await self._delivery_adapter.reply_message_chunk_for_target(
                    message_id=reply.delivery_id, content=reply.text, is_final=final
                )

    async def close(self):
        """Close visible streams on cancellation; never send a buffered partial reply."""
        self._closed = True
        pending_requests = list(self._active)
        for task in pending_requests:
            task.cancel()
        if pending_requests:
            await asyncio.gather(*pending_requests, return_exceptions=True)
        async with self._lock:
            pending = [
                self._update_native(key, reply, final=True)
                for key, reply in self._replies.items()
                if reply.started and reply.native and not reply.final_attempted
            ]
            try:
                if pending:
                    await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=5)
            except TimeoutError:
                pass
            finally:
                self._replies.clear()
