"""Replies of simultaneous conversations must stay single and reach their own sender."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.entities.builtin.platform import entities, events, message

from langbot.pkg.platform.botmgr import RuntimeBot
from langbot.pkg.platform.ingress_dedup import InboundDeliveries, delivery_key

pytestmark = pytest.mark.asyncio


def received(message_id='10', chat_id='chat-1', sender='user-1', timestamp=1700000000.0, text='hello', **extra):
    return events.MessageReceivedEvent(
        adapter_name=extra.pop('adapter_name', 'telegram-omni'),
        message_id=message_id,
        message_chain=message.MessageChain([message.Plain(text=text)]),
        sender=entities.User(id=sender, nickname=sender),
        chat_type=entities.ChatType.PRIVATE,
        chat_id=chat_id,
        timestamp=timestamp,
        **extra,
    )


def make_bot(primary, plugin_processors=()):
    bot = object.__new__(RuntimeBot)
    bot._begin_message = AsyncMock(return_value=(None, False))
    bot._ingress_dedup_lock = asyncio.Lock()
    bot.bot_entity = SimpleNamespace(
        command_settings={'enabled': False},
        uuid='bot-1',
        adapter='x',
        name='x',
        workspace_uuid='w',
        plugin_processors=list(plugin_processors),
    )
    from tests.unit_tests.platform.test_botmgr_execution_trace import TEST_CONTEXT

    bot.workspace_uuid, bot.placement_generation, bot.execution_context = TEST_CONTEXT.workspace_uuid, 1, TEST_CONTEXT
    bot.logger = SimpleNamespace(info=AsyncMock(), warning=AsyncMock(), error=AsyncMock(), debug=AsyncMock())
    bot.ap = SimpleNamespace(workspace_service=SimpleNamespace(get_execution_binding=AsyncMock()))
    bot.assert_execution_active = AsyncMock()
    bot._dispatch_eba_event_to_processor = primary
    return bot


@pytest.mark.parametrize('adapter_name', ['telegram-omni', 'qqofficial-omni', 'lark-omni', 'wecom-omni'])
async def test_redelivered_message_is_processed_once(adapter_name):
    primary = AsyncMock(return_value={'status': 'delivered'})
    bot = make_bot(primary)

    await asyncio.gather(*(bot._handle_platform_event(received(adapter_name=adapter_name), Mock()) for _ in range(2)))
    await bot._handle_platform_event(received(adapter_name=adapter_name), Mock())
    assert primary.await_count == 1


@pytest.mark.parametrize(
    'other',
    [
        dict(message_id='11'),  # the same text sent again
        dict(chat_id='chat-2'),  # message IDs restart in every chat
        dict(sender='user-2'),
        dict(timestamp=1700000001.0),  # the platform reused an ID later
        dict(message_id=''),
        dict(timestamp=0.0),
    ],
)
async def test_lookalike_messages_are_never_dropped(other):
    primary = AsyncMock(return_value={})
    bot = make_bot(primary)

    for event in (received(), received(**other), received(**{**other, 'message_id': '99'})):
        await bot._handle_platform_event(event, Mock())

    assert primary.await_count == 3


async def test_unidentifiable_messages_have_no_delivery_key():
    for message_id in ('', '0', '-1'):
        assert delivery_key(received(message_id=message_id)) is None
    assert delivery_key(received(timestamp=0.0)) is None
    assert delivery_key(events.MessageEditedEvent(message_id='10', timestamp=1.0)) is None


async def test_retry_after_failed_delivery_is_processed():
    primary = AsyncMock(side_effect=[RuntimeError('queue full'), {}])
    bot = make_bot(primary)

    await bot._handle_platform_event(received(), Mock())
    await bot._handle_platform_event(received(), Mock())
    await bot._handle_platform_event(received(), Mock())

    assert primary.await_count == 2


@pytest.mark.parametrize('outcome', ['failed', 'cancelled'])
async def test_pending_copy_takes_over_a_lost_delivery(outcome):
    calls, started, release = [], asyncio.Event(), asyncio.Event()

    async def primary(event, adapter, execution_id=None):
        calls.append(event)
        if len(calls) == 1:
            started.set()
            await release.wait()
            raise RuntimeError('lost')
        return {}

    bot = make_bot(primary)
    first = asyncio.create_task(bot._handle_platform_event(received(), Mock()))
    await asyncio.wait_for(started.wait(), 3)
    copies = [asyncio.create_task(bot._handle_platform_event(received(), Mock())) for _ in range(3)]
    await asyncio.sleep(0)
    assert len(calls) == 1
    if outcome == 'failed':
        release.set()
    else:
        first.cancel()
    await asyncio.gather(first, *copies, return_exceptions=True)

    assert len(calls) == 2


async def test_slow_subscriber_does_not_reopen_an_answered_message():
    primary, hang = AsyncMock(return_value={}), asyncio.Event()
    bot = make_bot(primary, [{'processor_uuid': 'slow'}])

    async def subscriber(*args):
        await hang.wait()

    bot._dispatch_plugin_subscription = subscriber
    first = asyncio.create_task(bot._handle_platform_event(received(), Mock()))
    async with asyncio.timeout(3):
        while not primary.await_count:
            await asyncio.sleep(0)
    await asyncio.sleep(0)
    await bot._handle_platform_event(received(), Mock())
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    await bot._handle_platform_event(received(), Mock())

    assert primary.await_count == 1


async def test_conversations_are_processed_in_parallel():
    running, peak, gate = 0, 0, asyncio.Event()

    async def primary(event, adapter, execution_id=None):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await gate.wait()

    bot = make_bot(primary)
    tasks = [asyncio.create_task(bot._handle_platform_event(received(chat_id=f'chat-{i}'), Mock())) for i in range(20)]
    async with asyncio.timeout(3):
        while peak < 20:
            await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)


async def test_delivery_registry_is_bounded():
    registry = InboundDeliveries(limit=3)
    for index in range(10):
        async with registry.admit((str(index),)) as delivery:
            delivery.accept()
    assert len(registry._accepted) == 3


async def test_event_identity_separates_chats_and_keeps_native_reference():
    bot = make_bot(AsyncMock())
    first, second = received(chat_id='600'), received(chat_id='605')

    assert bot._platform_event_execution_id(first) != bot._platform_event_execution_id(second)
    envelope = bot._eba_event_to_agent_envelope(first, Mock(), bot._platform_event_execution_id(first))
    assert envelope.event_id == bot._platform_event_execution_id(first)
    assert envelope.raw_ref.ref_id == '10'
    # The durable WeCom customer-service journal must keep matching recorded IDs.
    kf = received(adapter_name='wecomcs-omni', source_platform_object={'msgid': 'kf-1'})
    assert bot._platform_event_execution_id(kf) == 'platform:bot-1:kf-1'


async def test_failed_route_does_not_consume_retry():
    primary = AsyncMock(side_effect=[{'status': 'failed'}, {'status': 'delivered'}])
    bot = make_bot(primary)
    for _ in range(3):
        await bot._handle_platform_event(received(), Mock())
    assert primary.await_count == 2
