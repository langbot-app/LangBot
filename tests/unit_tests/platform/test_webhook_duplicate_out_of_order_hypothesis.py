"""HTTP Bot admission through the public webhook dispatcher and registered EBA listeners."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from hypothesis import given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
import pytest
import quart
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events, message

from langbot.pkg.api.http.controller.groups.webhooks import WebhookRouterGroup
from langbot.pkg.platform.adapters.http_bot.adapter import HttpBotAdapter
from langbot.pkg.platform.botmgr import PlatformManager
from langbot.pkg.platform.sources import http_bot_signing as signing
from langbot.pkg.utils.bounded_executor import current_blocking_work_scope
from tests.unit_tests.platform.test_botmgr_tenancy import BOT_A, BOT_B, WORKSPACE_A, WORKSPACE_B, _runtime

NOW = 1_800_000_000


class Ingress:
    def __init__(self, listener):
        self.app = quart.Quart(__name__)
        services = SimpleNamespace(
            workspace_service=SimpleNamespace(get_execution_binding=AsyncMock()),
            persistence_mgr=SimpleNamespace(),
            logger=Mock(),
        )
        services.platform_mgr = PlatformManager(services)
        self.router = WebhookRouterGroup(services, self.app)
        self.adapters = {}
        for bot, workspace in ((BOT_A, WORKSPACE_A), (BOT_B, WORKSPACE_B)):
            adapter = HttpBotAdapter(config={'inbound_secret': bot}, logger=AsyncMock(spec=AbstractEventLogger))
            adapter.register_listener(events.MessageReceivedEvent, listener)
            runtime = _runtime(services, workspace, bot)
            runtime.adapter = self.adapters[bot] = adapter
            services.platform_mgr._register_runtime_bot(runtime)

    async def post(self, bot, key, timestamp, *, fault=None, path=''):
        body = json.dumps({'session_id': 'shared', 'message': [{'type': 'Plain', 'text': key}]}).encode()
        secret = BOT_B if fault == 'other-bot' else bot
        ts, signature = signing.sign(secret, body, timestamp)
        headers = {
            signing.HEADER_TIMESTAMP: ts,
            signing.HEADER_SIGNATURE: signature,
            signing.HEADER_IDEMPOTENCY: key,
            'X-Workspace-Id': WORKSPACE_B if bot == BOT_A else WORKSPACE_A,
        }
        if fault == 'tamper':
            body += b' '
        if fault == 'missing':
            del headers[signing.HEADER_SIGNATURE]
        async with self.app.test_request_context(f'/bots/{bot}', method='POST', headers=headers, data=body):
            response, status = await self.router._dispatch_webhook(bot, path)
            return status, await response.get_json()


async def inline_decode(func, *args):
    return func(*args)


@pytest.mark.asyncio
@scaled_settings(max_examples=25, deadline=None)
@given(
    older=st.integers(-300, -1),
    newer=st.integers(0, 300),
    outside=st.integers(301, 10_000),
    order=st.permutations(('tamper', 'other-bot', 'missing', 'expired', 'future')),
)
async def test_signed_out_of_order_delivery_is_scoped(older, newer, outside, order):
    delivered = []

    async def receive(event, adapter):
        delivered.append(
            (current_blocking_work_scope(), event.bot_uuid, adapter.get_launcher_id(event), event.message_id)
        )

    ingress = Ingress(receive)
    expected = []
    with (
        patch.object(signing, 'time', SimpleNamespace(time=lambda: NOW)),
        patch.object(asyncio, 'to_thread', inline_decode),
    ):
        for fault in order:
            offset = {'expired': -outside, 'future': outside}.get(fault, older)
            status, _ = await ingress.post(BOT_A, 'old', NOW + offset, fault=fault)
            assert status == 401
        for key, offset in (('new', newer), ('old', older)):
            for bot, workspace in ((BOT_A, WORKSPACE_A), (BOT_B, WORKSPACE_B)):
                status, receipt = await ingress.post(bot, key, NOW + offset)
                assert status == 202
                expected.append((workspace, bot, 'shared', receipt['data']['accepted_message_id']))
                assert (await ingress.post(bot, key, NOW + offset))[0] == 409
        await asyncio.gather(*(task for adapter in ingress.adapters.values() for task in adapter.inbound_tasks))
    assert sorted(delivered) == sorted(expected)
    assert all(set(adapter.idempotency_cache) == {'old', 'new'} for adapter in ingress.adapters.values())


@pytest.mark.asyncio
@scaled_settings(max_examples=8, deadline=None)
@given(offset=st.sampled_from([-300, 0, 300]), duplicates=st.integers(1, 4))
async def test_concurrent_duplicate_and_busy_session_retry(offset, duplicates):
    started = asyncio.Event()
    release = asyncio.Event()
    deliveries = []

    async def receive(event, adapter):
        deliveries.append(event.message_id)
        started.set()
        await release.wait()
        await adapter.reply_message(event, message.MessageChain([message.Plain(text=event.message_id)]), False)

    ingress = Ingress(receive)
    adapter = ingress.adapters[BOT_A]
    timestamp = NOW + offset
    with (
        patch.object(signing, 'time', SimpleNamespace(time=lambda: NOW)),
        patch.object(asyncio, 'to_thread', inline_decode),
    ):
        async with asyncio.timeout(5):
            first = asyncio.create_task(ingress.post(BOT_A, 'first', timestamp, path='sync'))
            try:
                await started.wait()
                retries = [ingress.post(BOT_A, 'first', timestamp, path='sync') for _ in range(duplicates)]
                retries.append(ingress.post(BOT_A, 'second', timestamp, path='sync'))
                assert all(status == 409 for status, _ in await asyncio.gather(*retries))
            finally:
                release.set()
                status, first_receipt = await first
            assert status == 200
            status, second_receipt = await ingress.post(BOT_A, 'second', timestamp, path='sync')
            assert status == 200
    receipts = [receipt['data'] for receipt in (first_receipt, second_receipt)]
    assert [receipt['reply_to'] for receipt in receipts] == deliveries
    for receipt in receipts:
        assert receipt['message'][0]['text'] == receipt['reply_to']
    assert adapter.sync_waiters == {}


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['', 'sync'])
async def test_capacity_rejection_does_not_consume_key(path, monkeypatch):
    from langbot.pkg.platform.sources import http_bot

    delivered = []

    async def receive(event, adapter):
        delivered.append(event.message_id)
        if path == 'sync':
            await adapter.reply_message(event, message.MessageChain([message.Plain(text='ok')]))

    ingress = Ingress(receive)
    monkeypatch.setattr(asyncio, 'to_thread', inline_decode)
    monkeypatch.setattr(signing, 'time', SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(http_bot, '_INBOUND_TASK_MAX', 0)
    assert (await ingress.post(BOT_A, 'one', NOW, path=path))[0] == 503
    monkeypatch.setattr(http_bot, '_INBOUND_TASK_MAX', 1)
    status, receipt = await ingress.post(BOT_A, 'one', NOW, path=path)
    assert status == (200 if path else 202)
    await asyncio.gather(*ingress.adapters[BOT_A].inbound_tasks)
    assert delivered == [receipt['data']['reply_to' if path else 'accepted_message_id']]
