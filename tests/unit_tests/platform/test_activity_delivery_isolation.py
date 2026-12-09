"""Progress must never consume a final reply or enter an answer queue."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import quart

from langbot.libs.official_account_api.oaevent import OAEvent
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
from langbot.pkg.platform.adapters.officialaccount.event_converter import OfficialAccountEventConverter
from langbot.pkg.platform.adapters.http_bot.adapter import HttpBotAdapter
from langbot_plugin.api.entities.builtin.platform import events
from tests.unit_tests.platform.test_officialaccount_send_message import make_adapter, text_message
from tests.unit_tests.platform.test_officialaccount_eba_adapter import DummyLogger


async def oa_event(mid='1', user='user'):
    return await OfficialAccountEventConverter().target2yiri(
        OAEvent(
            {
                'MsgType': 'text',
                'MsgId': mid,
                'FromUserName': user,
                'ToUserName': 'bot',
                'Content': 'hello',
            }
        )
    )


async def progress(adapter, event, text='Searching docs'):
    query = SimpleNamespace(adapter=adapter, message_event=event, resp_messages=[])
    policy = MessagePolicyRuntime(SimpleNamespace(), {})
    await policy.send_notice(query, text_message(text), progress=True)


@pytest.mark.parametrize('mode', ['drop', 'passive'])
async def test_oa_restricted_modes_keep_only_final_answer(mode):
    adapter = make_adapter(mode)
    event = await oa_event()
    await progress(adapter, event)
    assert not adapter.bot.generated_content if mode == 'drop' else not adapter.bot.msg_queue
    await adapter.reply_message(event, text_message('Final answer'))
    if mode == 'drop':
        assert list(adapter.bot.generated_content.values()) == ['Final answer']
    else:
        assert [item['content'] for item in adapter.bot.msg_queue['user']] == ['Final answer']


@pytest.mark.parametrize('code', [0, 48001, 45015, 45047, 43004])
async def test_oa_auto_progress_never_falls_back_to_queue(code):
    adapter = make_adapter('auto')
    adapter.bot.customer_service.send = AsyncMock(return_value=code)
    event = await oa_event()
    try:
        await progress(adapter, event)
    except Exception:
        assert code != 0
    assert not adapter.bot.msg_queue
    await adapter.reply_message(event, text_message('Final answer'))
    if code == 0:
        assert not adapter.bot.msg_queue
        assert [call.args[1] for call in adapter.bot.customer_service.send.await_args_list] == [
            'Searching docs',
            'Final answer',
        ]
    else:
        assert [item['content'] for item in adapter.bot.msg_queue['user']] == ['Final answer']


async def test_oa_progress_budget_failure_and_users_are_isolated(monkeypatch):
    adapter = make_adapter()
    service = adapter.bot.customer_service
    service.send = AsyncMock(return_value=0)
    clock = [1000.0]
    monkeypatch.setattr('langbot.pkg.platform.adapters.officialaccount.adapter.monotonic', lambda: clock[0])
    event = await oa_event()
    await asyncio.gather(*(progress(adapter, event) for _ in range(4)))
    assert service.send.await_count == 1
    clock[0] += 6
    await progress(adapter, await oa_event())
    clock[0] += 6
    await progress(adapter, await oa_event())
    assert service.send.await_count == 2
    await progress(adapter, await oa_event(user='other'))
    assert service.send.await_count == 3
    service.send.return_value = 48001
    with pytest.raises(Exception):
        await progress(adapter, await oa_event(mid='2'))
    clock[0] += 6
    await progress(adapter, await oa_event(mid='2'))
    assert service.send.await_count == 4


def http_adapter():
    return HttpBotAdapter(config={'signature_required': False, 'callback_timeout': 1}, logger=DummyLogger())


def http_event(adapter, enabled=True, session='s', group=False):
    return adapter._build_event(
        {
            'session_id': session,
            'session_type': 'group' if group else 'person',
            'activity_events': enabled,
            'message': [{'type': 'Plain', 'text': 'hello'}],
        }
    )


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('group', [False, True])
async def test_http_callback_progress_opt_in_preserves_final_reply(enabled, group):
    adapter = http_adapter()
    adapter._enqueue_callback = AsyncMock()
    event, _, _, _ = http_event(adapter, enabled, group=group)
    assert isinstance(event, events.MessageReceivedEvent)
    # Core delivers using legacy message views; preserve the per-request opt-in.
    legacy = event.to_legacy_event()
    await progress(adapter, legacy)
    await adapter.reply_message(legacy, text_message('Final answer'))
    payloads = [call.args[1] for call in adapter._enqueue_callback.await_args_list]
    assert len(payloads) == (2 if enabled else 1)
    assert payloads[-1]['is_final'] is True
    assert payloads[-1]['message'] == [{'type': 'Plain', 'text': 'Final answer'}]
    assert payloads[-1]['session_id'] == 's'
    if enabled:
        assert payloads[0]['kind'] == 'activity'
        assert payloads[0]['is_final'] is False
        assert [p['sequence'] for p in payloads] == [1, 2]


@pytest.mark.parametrize('enabled', [False, True])
async def test_http_sync_does_not_finish_on_progress_or_mix_it_with_answer(enabled):
    adapter = http_adapter()
    event, session, _, mid = http_event(adapter, enabled)
    sent_progress = asyncio.Event()
    allow_final = asyncio.Event()
    tasks = []

    async def queued_answer():
        await allow_final.wait()
        await adapter.reply_message(event.to_legacy_event(), text_message('Final answer'))

    async def listener(inbound, live_adapter):
        await progress(live_adapter, inbound.to_legacy_event())
        assert not live_adapter.sync_waiters[session].done.is_set()
        sent_progress.set()
        tasks.append(asyncio.create_task(queued_answer()))
        # Queued pipelines return from admission before the real answer is ready.

    app = quart.Quart(__name__)
    async with app.app_context():
        pending = asyncio.create_task(adapter._run_sync(event, listener, session, mid))
        await asyncio.wait_for(sent_progress.wait(), 1)
        assert not pending.done()
        allow_final.set()
        response, status = await asyncio.wait_for(pending, 2)
        await asyncio.gather(*tasks)
        data = (await response.get_json())['data']
    assert status == 200
    assert data['message'] == [{'type': 'Plain', 'text': 'Final answer'}]
    if enabled:
        assert len(data['activities']) == 1
        assert data['activities'][0]['is_final'] is False
    else:
        assert 'activities' not in data
    assert not adapter._activities and not adapter.sync_waiters


async def test_http_signed_webhook_dispatches_unified_event_and_no_progress_by_default():
    from langbot.pkg.platform.sources import http_bot_signing as signing

    adapter = HttpBotAdapter(config={'signature_required': True, 'inbound_secret': 'test-secret'}, logger=DummyLogger())
    received = []

    async def listener(event, live_adapter):
        received.append(event)
        await progress(live_adapter, event.to_legacy_event())
        await live_adapter.reply_message(event.to_legacy_event(), text_message('answer'))

    adapter.register_listener(events.EBAEvent, listener)
    app = quart.Quart(__name__)
    body = json.dumps({'session_id': 'signed', 'message': [{'type': 'Plain', 'text': 'hello'}]}).encode()
    timestamp, signature = signing.sign('test-secret', body)
    headers = {signing.HEADER_TIMESTAMP: timestamp, signing.HEADER_SIGNATURE: signature}
    async with app.test_request_context('/bots/test/sync', method='POST', data=body, headers=headers):
        response, status = await adapter.handle_unified_webhook('test', 'sync', quart.request)
        assert status == 200
        assert (await response.get_json())['data']['message'] == [{'type': 'Plain', 'text': 'answer'}]
    assert len(received) == 1 and received[0].bot_uuid == 'test'


async def test_http_sync_progress_is_bounded_scoped_and_cleaned_on_cancel():
    adapter = http_adapter()
    ready = asyncio.Event()
    event, session, _, mid = http_event(adapter)

    async def listener(inbound, live_adapter):
        for _ in range(110):
            await progress(live_adapter, inbound, 'x' * 2500)
        other, _, _, _ = http_event(live_adapter, session='other')
        live_adapter._enqueue_callback = AsyncMock()
        await progress(live_adapter, other)
        assert live_adapter._enqueue_callback.await_count == 1
        ready.set()
        await asyncio.Event().wait()

    app = quart.Quart(__name__)
    async with app.app_context():
        pending = asyncio.create_task(adapter._run_sync(event, listener, session, mid))
        await asyncio.wait_for(ready.wait(), 1)
        items = adapter._activities[(session, mid)]
        assert len(items) == 100 and len(items[0]['message'][0]['text']) == 2000
        assert not adapter.sync_waiters[session].done.is_set()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not adapter._activities and not adapter.sync_waiters
        await adapter.kill()


def test_saved_http_adapter_name_loads_unified_manifest():
    from pathlib import Path
    import yaml
    from langbot.pkg.platform.adapter_names import canonical_adapter_name
    from langbot.pkg.platform.botmgr import PlatformManager
    from langbot.pkg.discover.engine import Component

    relative = 'pkg/platform/adapters/http_bot/manifest.yaml'
    manifest = yaml.safe_load((Path(__file__).parents[3] / 'src/langbot' / relative).read_text())
    component = Component('builtin', manifest, relative)
    manager = object.__new__(PlatformManager)
    manager.adapter_components = [component]
    manager.adapter_dict = {}
    assert manifest['metadata']['name'] == 'http_bot'
    assert canonical_adapter_name('http-bot-omni') == 'http_bot'
    assert manager._get_adapter_class('http-bot-omni') is HttpBotAdapter
    assert manager._get_adapter_class('http_bot') is HttpBotAdapter
    assert set(manifest['spec']['supported_events']) == set(http_adapter().get_supported_events())
    assert set(manifest['spec']['supported_apis']['required']) == set(http_adapter().get_supported_apis())


async def test_http_progress_never_evicts_a_queued_answer():
    adapter = http_adapter()
    event, session, _, _ = http_event(adapter)
    state = adapter._outbound_state(session)
    for _ in range(state.queue.maxsize):
        state.queue.put_nowait({'is_final': True, 'message': 'answer'})
    adapter._enqueue_callback = AsyncMock()
    await progress(adapter, event)
    adapter._enqueue_callback.assert_not_awaited()
    assert state.queue.qsize() == state.queue.maxsize
    assert all(state.queue.get_nowait()['is_final'] for _ in range(state.queue.maxsize))


async def test_oa_failed_progress_preserves_existing_queued_answer():
    adapter = make_adapter()
    adapter.bot.customer_service.send = AsyncMock(return_value=48001)
    await adapter.reply_message(await oa_event(), text_message('Earlier answer'))
    before = list(adapter.bot.msg_queue['user'])
    with pytest.raises(Exception):
        await progress(adapter, await oa_event(mid='2'))
    assert adapter.bot.msg_queue['user'] == before


async def test_http_listener_dispatch_prefers_specific_and_unregisters():
    adapter = http_adapter()
    base, specific = AsyncMock(), AsyncMock()
    adapter.register_listener(events.EBAEvent, base)
    adapter.register_listener(events.MessageReceivedEvent, specific)
    event, _, _, _ = http_event(adapter)
    await adapter.listeners[type(event)](event, adapter)
    specific.assert_awaited_once_with(event, adapter)
    base.assert_not_awaited()
    adapter.unregister_listener(events.MessageReceivedEvent, specific)
    await adapter.listeners[type(event)](event, adapter)
    base.assert_awaited_once_with(event, adapter)
    adapter.unregister_listener(events.EBAEvent, base)
    assert events.MessageReceivedEvent not in adapter.listeners


async def test_http_progress_and_answer_use_ordered_signed_callbacks(monkeypatch):
    import aiohttp
    from aiohttp import web
    from langbot.pkg.platform.sources import http_bot_signing as signing
    from langbot.pkg.utils import httpclient

    deliveries = []
    complete = asyncio.Event()

    async def callback(request):
        body = await request.read()
        ok, reason = signing.verify(
            secret='outbound-test',
            body=body,
            timestamp=request.headers.get(signing.HEADER_TIMESTAMP),
            signature=request.headers.get(signing.HEADER_SIGNATURE),
        )
        assert ok, reason
        deliveries.append(json.loads(body))
        if deliveries[-1]['is_final']:
            complete.set()
        return web.Response(text='ok')

    web_app = web.Application()
    web_app.router.add_post('/callback', callback)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = runner.addresses[0][1]
    adapter = HttpBotAdapter(
        config={
            'signature_required': False,
            'callback_timeout': 1,
            'callback_max_retries': 0,
            'callback_url': f'http://127.0.0.1:{port}/callback',
            'outbound_secret': 'outbound-test',
        },
        logger=DummyLogger(),
    )
    try:
        async with aiohttp.ClientSession() as session:
            monkeypatch.setattr(httpclient, 'get_session', lambda: session)
            event, _, _, mid = http_event(adapter)
            await progress(adapter, event)
            await adapter.reply_message(event, text_message('Final answer'))
            await asyncio.wait_for(complete.wait(), 2)
            assert [item['sequence'] for item in deliveries] == [1, 2]
            assert [item['is_final'] for item in deliveries] == [False, True]
            assert deliveries[0]['kind'] == 'activity'
            assert all(item['reply_to'] == mid for item in deliveries)
            assert deliveries[-1]['message'] == [{'type': 'Plain', 'text': 'Final answer'}]
            await adapter.kill()
    finally:
        await adapter.kill()
        await runner.cleanup()
