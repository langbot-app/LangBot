"""Host progress must preserve LINE tokens, QQ replies and browser answers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.libs.qq_official_api.qqofficialevent import QQOfficialEvent
from langbot.pkg.platform.adapters.line.event_converter import LineEventConverter
from langbot.pkg.platform.adapters.qqofficial.adapter import QQOfficialAdapter
from langbot.pkg.platform.adapters.qqofficial.event_converter import QQOfficialEventConverter
from langbot.pkg.platform.adapters.websocket import adapter as browser_module
from langbot.pkg.platform.adapters.websocket.adapter import WebSocketAdapter
from langbot.pkg.platform.adapters.web_page_bot.adapter import WebPageBotAdapter
from langbot.pkg.platform.sources import websocket_adapter as transport_module
from langbot.pkg.platform.sources.websocket_manager import WebSocketConnectionManager
from langbot_plugin.api.entities.builtin.platform import entities, events, message
from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
from tests.unit_tests.platform.test_activity_delivery_isolation import progress
from tests.unit_tests.platform.test_line_eba_adapter import build_adapter, message_event, webhook_body, sign
from tests.unit_tests.platform.test_qqofficial_message_sequences import captured_client as _captured_client

from tests.unit_tests.platform.test_websocket_session_isolation import _adapter_logger, SCOPE_A, SCOPE_B

captured_client = _captured_client


def chain(text):
    return message.MessageChain([message.Plain(text=text)])


async def line_event(adapter, kind, mid='input'):
    source = {'type': kind, 'userId': 'U-user'}
    if kind != 'user':
        source[f'{kind}Id'] = f'{kind}-chat'
    payload = message_event(source=source, message={'type': 'text', 'id': mid, 'text': 'hello', 'quoteToken': 'quote'})
    body = webhook_body(payload)
    native = adapter.parser.parse(body, sign(body))[0]
    return await LineEventConverter().target2yiri(native)


@pytest.mark.parametrize('kind', ['user', 'group', 'room'])
@pytest.mark.parametrize('legacy', [False, True])
async def test_line_progress_uses_push_and_answer_keeps_token(kind, legacy):
    adapter = build_adapter()
    adapter.bot = Mock()
    event = await line_event(adapter, kind)
    if legacy:
        event = event.to_legacy_event()
    await asyncio.gather(*(progress(adapter, event) for _ in range(6)))
    adapter.bot.reply_message.assert_not_called()
    assert adapter.bot.push_message.call_count == 1
    request = adapter.bot.push_message.call_args.args[0]
    assert request.to == ('U-user' if kind == 'user' else f'{kind}-chat')
    assert request.messages[0].text == 'Searching docs'
    await adapter.reply_message(event, chain('Final answer'))
    request = adapter.bot.reply_message.call_args.args[0]
    assert request.reply_token == 'reply-token-1'
    assert request.messages[0].text == 'Final answer'
    await progress(adapter, event, 'late notice')
    assert adapter.bot.push_message.call_count == 1
    await adapter.kill()


async def test_line_failed_progress_does_not_retry_or_consume_token():
    adapter = build_adapter()
    adapter.bot = Mock()
    adapter.bot.push_message.side_effect = RuntimeError('push unavailable')
    event = await line_event(adapter, 'user')
    with pytest.raises(RuntimeError):
        await progress(adapter, event)
    await progress(adapter, event)
    await adapter.reply_message(event, chain('Final answer'))
    assert adapter.bot.push_message.call_count == 1
    assert adapter.bot.reply_message.call_count == 1
    await adapter.kill()


async def qq_event(kind='C2C_MESSAGE_CREATE', mid='input', target='one'):
    return await QQOfficialEventConverter().target2yiri(
        QQOfficialEvent(
            {
                't': kind,
                'd_id': mid,
                'user_openid': target,
                'member_openid': 'user',
                'group_openid': target,
                'channel_id': target,
                'guild_id': target,
                'author': {'id': 'user', 'username': 'User'},
                'content': 'hello',
                'timestamp': '2026-12-03T10:00:00+0000',
            }
        )
    )


@pytest.mark.parametrize(
    'kind',
    [
        'C2C_MESSAGE_CREATE',
        'GROUP_AT_MESSAGE_CREATE',
        'GROUP_MESSAGE_CREATE',
        'AT_MESSAGE_CREATE',
        'DIRECT_MESSAGE_CREATE',
    ],
)
@pytest.mark.parametrize('markdown', [False, True])
async def test_qq_one_passive_progress_then_final(captured_client, kind, markdown):
    client, requests = captured_client
    adapter = QQOfficialAdapter.model_construct(
        bot=client, config={'enable-markdown-rendering': markdown}, logger=AsyncMock()
    )
    event = await qq_event(kind)
    await asyncio.gather(*(progress(adapter, event.to_legacy_event()) for _ in range(10)))
    assert len(requests) == 1
    assert requests[0][1]['msg_id'] == 'input'
    await adapter.reply_message(event, chain('Final answer'))
    await progress(adapter, event, 'late notice')
    assert len(requests) == 2
    assert all(body['msg_id'] == 'input' for _, body in requests)
    if kind not in ('AT_MESSAGE_CREATE', 'DIRECT_MESSAGE_CREATE'):
        assert [body['msg_seq'] for _, body in requests] == [1, 2]
    assert requests[-1][1].get('content', requests[-1][1].get('markdown', {}).get('content')) == 'Final answer'


async def test_qq_progress_does_not_close_or_pollute_stream(captured_client):
    client, requests = captured_client
    adapter = QQOfficialAdapter.model_construct(bot=client, config={'enable-stream-reply': True}, logger=AsyncMock())
    event = await qq_event()
    await adapter.create_message_card('response', event)
    await progress(adapter, event)
    assert adapter._stream_ctx['response']['accumulated_text'] == ''
    assert adapter._stream_ctx['response']['msg_seq'] is None
    await adapter.reply_message_chunk(event, {'resp_message_id': 'response'}, chain('Answer'), is_final=False)
    await progress(adapter, event, 'another tool')
    await adapter.reply_message_chunk(event, {'resp_message_id': 'response'}, chain('Final answer'), is_final=True)
    assert [body['msg_seq'] for _, body in requests] == [1, 2, 2]
    stream = [body for path, body in requests if path.endswith('/stream_messages')]
    assert [body['input_state'] for body in stream] == [1, 10]
    assert [body['content_raw'] for body in stream] == ['Answer', 'Final answer']
    assert not adapter._stream_ctx


async def test_qq_failed_progress_is_not_retried_and_other_targets_are_isolated(captured_client):
    client, requests = captured_client
    adapter = QQOfficialAdapter.model_construct(bot=client, config={}, logger=AsyncMock())
    client.send_private_text_msg = AsyncMock(side_effect=RuntimeError('denied'))
    event = await qq_event()
    with pytest.raises(RuntimeError):
        await progress(adapter, event)
    await progress(adapter, event)
    assert client.send_private_text_msg.await_count == 1
    client.send_private_text_msg.side_effect = None
    await progress(adapter, await qq_event(target='two'))
    assert client.send_private_text_msg.await_count == 2
    await adapter.reply_message(event, chain('Final answer'))
    assert client.send_private_text_msg.await_count == 3


@pytest.mark.parametrize('platform', ['line', 'qq'])
async def test_answer_before_progress_suppresses_late_progress(platform, captured_client):
    if platform == 'line':
        adapter = build_adapter()
        adapter.bot = Mock()
        event = await line_event(adapter, 'user')
    else:
        client, requests = captured_client
        adapter = QQOfficialAdapter.model_construct(bot=client, config={}, logger=AsyncMock())
        event = await qq_event()
    await adapter.reply_message(event, chain('Final answer'))
    await progress(adapter, event)
    if platform == 'line':
        adapter.bot.push_message.assert_not_called()
        await adapter.kill()
    else:
        assert len(requests) == 1


@pytest.mark.parametrize('kind', ['person', 'group'])
@pytest.mark.parametrize('page_bot', [False, True])
async def test_browser_progress_is_transient_scoped_and_nonfinal(monkeypatch, kind, page_bot):
    manager = WebSocketConnectionManager()
    monkeypatch.setattr(transport_module, 'ws_connection_manager', manager)
    monkeypatch.setattr(browser_module, 'ws_connection_manager', manager)
    connections = []
    for scope, session, session_type in [
        (SCOPE_A, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', kind),
        (SCOPE_A, 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', kind),
        (SCOPE_B, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', kind),
        (SCOPE_A, None, kind),
        (SCOPE_A, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'group' if kind == 'person' else 'person'),
    ]:
        connections.append(
            await manager.add_connection(
                websocket=Mock(), scope=scope, pipeline_uuid='pipeline', session_type=session_type, session_id=session
            )
        )
    browser = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    adapter = browser
    if page_bot:
        adapter = WebPageBotAdapter.model_construct(logger=_adapter_logger())
        adapter.set_ws_adapter(browser)
    if kind == 'person':
        event = events.FriendMessage(
            sender=entities.Friend(
                id='websocket_pipeline:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', nickname='User', remark=''
            ),
            message_chain=chain('hello'),
            time=1,
        )
    else:
        event = events.GroupMessage(
            sender=entities.GroupMember(
                id='websocket_pipeline:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
                member_name='User',
                group=entities.Group(id='group', name='group', permission=entities.Permission.Member),
                permission=entities.Permission.Member,
            ),
            message_chain=chain('hello'),
            time=1,
        )
    await progress(adapter, event, '<script>status</script>')
    frame = connections[0].send_queue.get_nowait()
    assert frame['type'] == 'activity' and frame['data']['is_final'] is False
    assert frame['data']['content'] == '<script>status</script>'
    assert browser.get_websocket_messages('pipeline', kind, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa') == []
    assert all(conn.send_queue.empty() for conn in connections[1:])
    # A slow tab's queued answer must not be evicted by optional progress.
    queue = connections[0].send_queue
    for _ in range(queue.maxsize):
        queue.put_nowait({'type': 'response'})
    await progress(adapter, event)
    assert all(queue.get_nowait()['type'] == 'response' for _ in range(queue.maxsize))
    chunk = MessageChunk(role='assistant', content='Final answer', resp_message_id='answer', is_final=True)
    await adapter.reply_message_chunk(event, chunk, chain('Final answer'), is_final=True)
    assert connections[0].send_queue.get_nowait()['data']['is_final'] is True
    history = browser.get_websocket_messages('pipeline', kind, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
    assert len(history) == 1 and history[0]['content'] == 'Final answer'


async def test_browser_adapters_discover_new_implementation_with_saved_ids():
    from pathlib import Path
    import yaml
    from langbot.pkg.discover.engine import Component
    from langbot.pkg.platform.botmgr import PlatformManager

    components = []
    for name in ['websocket', 'web_page_bot']:
        for rel in [f'pkg/platform/sources/{name}.yaml', f'pkg/platform/adapters/{name}/manifest.yaml']:
            manifest = yaml.safe_load((Path(__file__).parents[3] / 'src/langbot' / rel).read_text())
            components.append(Component('builtin', manifest, rel))
    ap = SimpleNamespace(
        storage_mgr=SimpleNamespace(storage_provider=SimpleNamespace(delete_dir_recursive=AsyncMock())),
        instance_config=SimpleNamespace(data={}),
        discover=SimpleNamespace(get_components_by_kind=lambda kind: components),
    )
    manager = PlatformManager(ap)
    manager.load_bots_from_db = AsyncMock()
    manager.websocket_proxy_bots = {'workspace': Mock()}
    await manager.initialize()
    assert manager._get_adapter_class('websocket') is WebSocketAdapter
    assert manager._get_adapter_class('web_page_bot') is WebPageBotAdapter
    assert [c.metadata.name for c in manager.adapter_components] == ['websocket', 'web_page_bot']


@pytest.mark.parametrize('webhook', [False, True])
@pytest.mark.parametrize('kind', ['single', 'group'])
async def test_wecom_progress_never_finalizes_either_transport(webhook, kind):
    from tests.unit_tests.platform.test_wecombot_eba_adapter import make_adapter, wecombot_event
    from langbot.pkg.platform.adapters.wecombot.event_converter import WecomBotEventConverter

    adapter = make_adapter(webhook)
    event = await WecomBotEventConverter().target2yiri(wecombot_event(type=kind))
    await progress(adapter, event)
    adapter.bot.push_stream_chunk.assert_awaited_once_with('msg-1', 'Searching docs', is_final=False)
    adapter.bot.set_message.assert_not_awaited()
    await adapter.reply_message(event, chain('Final answer'))
    if webhook:
        adapter.bot.set_message.assert_awaited_once_with('msg-1', 'Final answer')
    else:
        assert adapter.bot.push_stream_chunk.await_args.kwargs['is_final'] is True
        assert adapter.bot.push_stream_chunk.await_args.args[1] == 'Final answer'


async def test_wecom_wire_progress_is_replaced_by_final_answer():
    from tests.unit_tests.platform.test_wecombot_stream_empty_final import RecordingClient
    from tests.unit_tests.platform.test_wecombot_eba_adapter import make_adapter, wecombot_event
    from langbot.pkg.platform.adapters.wecombot.event_converter import WecomBotEventConverter

    client = RecordingClient()
    client.seed_stream()
    adapter = make_adapter()
    adapter.bot = client
    event = await WecomBotEventConverter().target2yiri(wecombot_event())
    await progress(adapter, event)
    assert client.stream_still_open()
    await adapter.reply_message(event, chain('Final answer'))
    frames = client.stream_frames()
    assert [frame['stream']['finish'] for frame in frames] == [False, True]
    assert frames[-1]['stream']['content'] == 'Final answer'
    assert not client.stream_still_open()
