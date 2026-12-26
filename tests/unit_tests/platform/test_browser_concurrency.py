"""Exercise concurrent browser ingress, delivery and history with real adapters."""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from langbot_plugin.api.entities.builtin.platform import events, message

from langbot.pkg.platform.adapters.web_page_bot.adapter import WebPageBotAdapter
from langbot.pkg.platform.adapters.websocket.adapter import WebSocketAdapter
from langbot.pkg.platform.sources import websocket_adapter
from langbot.pkg.platform.sources.websocket_manager import WebSocketConnectionManager
from tests.unit_tests.platform.test_websocket_session_isolation import SCOPE_A, _adapter_logger


@pytest.mark.parametrize('embed', [True, False])
async def test_browser_delivery(monkeypatch, embed):
    manager = WebSocketConnectionManager()
    # The registered ingress and inherited reply transport share a connection manager.
    monkeypatch.setattr('langbot.pkg.platform.adapters.websocket.adapter.ws_connection_manager', manager)
    monkeypatch.setattr(websocket_adapter, 'ws_connection_manager', manager)
    ws = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    page = WebPageBotAdapter.model_construct(logger=_adapter_logger())
    owner = SimpleNamespace(adapter=page, bot_entity=SimpleNamespace(uuid='bot')) if embed else None
    target = page if embed else ws
    sessions = [str(uuid.uuid4()) for _ in range(2)]
    connections = [
        await manager.add_connection(
            websocket=Mock(), scope=SCOPE_A, pipeline_uuid='p', session_type='person', session_id=sid
        )
        for sid in sessions
    ]
    inbound = {}

    async def capture(event, adapter):
        inbound[str(event.message_chain)] = (event, adapter)

    target.register_listener(events.FriendMessage, capture)
    await asyncio.gather(
        *(
            ws.handle_websocket_message(
                connection, {'message': [{'type': 'Plain', 'text': str(i)}], 'stream': bool(i)}, owner
            )
            for i, connection in enumerate(connections)
        )
    )
    await asyncio.gather(*ws.inbound_listener_tasks)
    choices = []
    ids = []
    for i, connection in enumerate(connections):
        event, adapter = inbound[str(i)]
        choices.append(await adapter.is_stream_output_supported())
        ids.append(event.message_chain.message_id)
        if embed:
            await adapter.on_monitoring_message_created(SimpleNamespace(message_event=event), f'monitor-{i}')
        chain = message.MessageChain([message.Plain(text=f'answer-{i}')])
        if i:
            chunk = SimpleNamespace(resp_message_id='stream', tool_calls=None)
            await adapter.reply_message_chunk(event, chunk, chain, is_final=True)
        else:
            await (page if embed else adapter).reply_message(event.model_copy(), chain)
        if embed:
            item = ws.feedback_target('p', 'person', sessions[i], 2)
            assert item._feedback_link == ('bot', f'monitor-{i}', ids[i])
            assert '_feedback_link' not in item.model_dump()
    for i, connection in enumerate(connections):
        assert connection.send_queue.qsize() == 2
        assert connection.send_queue.get_nowait()['type'] == 'user_message'
        assert connection.send_queue.get_nowait()['data']['content'] == f'answer-{i}'
    ws.ap.sess_mgr.session_list = []
    ws.reset_session('p', 'person', sessions[0])
    assert not ws.get_websocket_messages('p', 'person', sessions[0])
    assert len(ws.get_websocket_messages('p', 'person', sessions[1])) == 2
    assert (choices, len(set(ids))) == ([False, True], 2)
