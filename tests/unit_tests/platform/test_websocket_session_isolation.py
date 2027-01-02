"""Regression tests for isolated embed-widget conversations."""

import asyncio
import base64
import contextvars
import hashlib
import io
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from PIL import Image as PILImage
from pypdf import PdfReader
import pytest

import langbot_plugin.api.entities.builtin.platform.entities as platform_entities
import langbot_plugin.api.entities.builtin.platform.events as platform_events
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.entities.builtin.provider.message as provider_message
from langbot.pkg.platform.sources import websocket_adapter as websocket_adapter_module
from langbot.pkg.platform.adapters.websocket.adapter import WebSocketAdapter
from langbot.pkg.platform.sources.websocket_adapter import WebSocketMessage, WebSocketSession
from langbot.pkg.platform.sources.websocket_manager import (
    WebSocketConnectionManager,
    WebSocketScope,
    is_valid_session_id,
)
from tests.utils.artifact_media import make_artifact_media


SCOPE_A = WebSocketScope('instance-a', 'workspace-a', 1)
SCOPE_B = WebSocketScope('instance-a', 'workspace-b', 1)


def _adapter_logger(scope: WebSocketScope = SCOPE_A):
    logger = AsyncMock()
    logger.execution_context = Mock(
        instance_uuid=scope.instance_uuid,
        workspace_uuid=scope.workspace_uuid,
        placement_generation=scope.placement_generation,
    )
    return logger


@pytest.mark.asyncio
async def test_broadcast_only_reaches_connections_in_same_browser_session():
    manager = WebSocketConnectionManager()
    first = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
        session_id='session-a',
    )
    second = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
        session_id='session-b',
    )
    dashboard = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
    )

    await manager.broadcast_to_pipeline(
        'pipeline-1',
        {'type': 'response'},
        scope=SCOPE_A,
        session_type='person',
        session_id='session-a',
    )

    assert await first.send_queue.get() == {'type': 'response'}
    assert second.send_queue.empty()
    assert dashboard.send_queue.empty()

    await manager.broadcast_to_pipeline(
        'pipeline-1',
        {'type': 'dashboard-response'},
        scope=SCOPE_A,
        session_type='person',
        session_id=None,
    )

    assert await dashboard.send_queue.get() == {'type': 'dashboard-response'}
    assert first.send_queue.empty()
    assert second.send_queue.empty()


@pytest.mark.asyncio
async def test_pipeline_indexes_and_broadcasts_are_workspace_scoped():
    manager = WebSocketConnectionManager()
    workspace_a = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='shared-pipeline',
        session_type='person',
    )
    workspace_b = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_B,
        pipeline_uuid='shared-pipeline',
        session_type='person',
    )

    await manager.broadcast_to_pipeline(
        'shared-pipeline',
        {'type': 'workspace-a'},
        scope=SCOPE_A,
    )

    assert await workspace_a.send_queue.get() == {'type': 'workspace-a'}
    assert workspace_b.send_queue.empty()
    assert await manager.get_connection(workspace_b.connection_id, scope=SCOPE_A) is None
    assert await manager.get_connection(workspace_b.connection_id, scope=SCOPE_B) is workspace_b
    assert manager.get_stats(scope=SCOPE_A)['total_connections'] == 1


@pytest.mark.asyncio
async def test_connection_admission_is_bounded_globally_and_per_workspace():
    manager = WebSocketConnectionManager()
    await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
        max_connections=2,
        max_connections_per_workspace=1,
    )

    with pytest.raises(RuntimeError, match='Workspace WebSocket'):
        await manager.add_connection(
            websocket=Mock(),
            scope=SCOPE_A,
            pipeline_uuid='pipeline-2',
            session_type='person',
            max_connections=2,
            max_connections_per_workspace=1,
        )

    await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_B,
        pipeline_uuid='pipeline-1',
        session_type='person',
        max_connections=2,
        max_connections_per_workspace=1,
    )
    with pytest.raises(RuntimeError, match='WebSocket connection capacity'):
        await manager.add_connection(
            websocket=Mock(),
            scope=WebSocketScope('instance-a', 'workspace-c', 1),
            pipeline_uuid='pipeline-1',
            session_type='person',
            max_connections=2,
            max_connections_per_workspace=1,
        )


@pytest.mark.asyncio
async def test_close_scope_closes_and_removes_only_matching_connections():
    manager = WebSocketConnectionManager()
    websocket_a = Mock(close=AsyncMock())
    connection_a = await manager.add_connection(
        websocket=websocket_a,
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
    )
    connection_b = await manager.add_connection(
        websocket=Mock(close=AsyncMock()),
        scope=SCOPE_B,
        pipeline_uuid='pipeline-1',
        session_type='person',
    )

    await manager.close_scope(SCOPE_A)

    websocket_a.close.assert_awaited_once()
    assert await manager.get_connection(connection_a.connection_id, scope=SCOPE_A) is None
    assert await manager.get_connection(connection_b.connection_id, scope=SCOPE_B) is connection_b


@pytest.mark.asyncio
async def test_embed_event_uses_stable_session_launcher(monkeypatch):
    manager = WebSocketConnectionManager()
    session_id = '31c0f2e9-b115-4ee6-8f15-3e624d6456b1'
    connection = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
        session_id=session_id,
    )
    monkeypatch.setattr(websocket_adapter_module, 'ws_connection_manager', manager)

    adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    adapter.websocket_person_session = WebSocketSession(id='person')
    adapter.websocket_group_session = WebSocketSession(id='group')
    received = []

    async def listener(event, _callback_adapter):
        received.append(event)

    adapter.listeners = {platform_events.FriendMessage: listener}
    await adapter.handle_websocket_message(
        connection,
        {'message': [{'type': 'Plain', 'text': 'hello'}], 'stream': False},
    )
    await asyncio.sleep(0)

    assert received[0].sender.id == f'websocket_pipeline-1:{session_id}'


@pytest.mark.asyncio
async def test_pipeline_override_survives_detached_listener_task(monkeypatch):
    manager = WebSocketConnectionManager()
    connection = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
    )
    monkeypatch.setattr(websocket_adapter_module, 'ws_connection_manager', manager)

    class DetachedTaskManager:
        def __init__(self):
            self.tasks = []

        def create_task(self, coro, **_kwargs):
            task = asyncio.create_task(coro, context=contextvars.Context())
            self.tasks.append(task)
            return Mock(task=task)

    task_manager = DetachedTaskManager()
    adapter = WebSocketAdapter.model_construct(
        ap=Mock(task_mgr=task_manager),
        logger=_adapter_logger(),
    )
    adapter.websocket_person_session = WebSocketSession(id='person')
    adapter.websocket_group_session = WebSocketSession(id='group')
    pipeline_overrides = []

    async def listener(_event, callback_adapter):
        pipeline_overrides.append(callback_adapter.get_pipeline_uuid_override())

    adapter.listeners = {platform_events.FriendMessage: listener}
    await adapter.handle_websocket_message(
        connection,
        {'message': [{'type': 'Plain', 'text': 'hello'}], 'stream': False},
    )
    await asyncio.gather(*task_manager.tasks)

    assert pipeline_overrides == ['pipeline-1']


@pytest.mark.asyncio
async def test_embed_group_event_uses_stable_session_launcher(monkeypatch):
    manager = WebSocketConnectionManager()
    session_id = '31c0f2e9-b115-4ee6-8f15-3e624d6456b1'
    connection = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='group',
        session_id=session_id,
    )
    monkeypatch.setattr(websocket_adapter_module, 'ws_connection_manager', manager)

    adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    adapter.websocket_person_session = WebSocketSession(id='person')
    adapter.websocket_group_session = WebSocketSession(id='group')
    received = []

    async def listener(event, _callback_adapter):
        received.append(event)

    adapter.listeners = {platform_events.GroupMessage: listener}
    await adapter.handle_websocket_message(
        connection,
        {'message': [{'type': 'Plain', 'text': 'hello'}], 'stream': False},
    )
    await asyncio.sleep(0)

    assert received[0].sender.id == f'websocket_pipeline-1:{session_id}'
    assert received[0].sender.group.id == f'websocketgroup_pipeline-1:{session_id}'

    dashboard = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='group',
    )
    await adapter.handle_websocket_message(
        dashboard,
        {'stream': False, 'message': [{'type': 'Plain', 'text': 'dashboard'}]},
        None,
    )
    await asyncio.sleep(0)

    assert received[1].sender.id == f'websocket_{dashboard.connection_id}'
    assert received[1].sender.group.id == 'websocketgroup'


@pytest.mark.asyncio
async def test_stable_session_launcher_resolves_to_active_connection(monkeypatch):
    manager = WebSocketConnectionManager()
    session_id = '31c0f2e9-b115-4ee6-8f15-3e624d6456b1'
    await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-2',
        session_type='person',
        session_id=session_id,
    )
    connection = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
        session_id=session_id,
    )
    monkeypatch.setattr(websocket_adapter_module, 'ws_connection_manager', manager)

    adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    message_source = Mock()
    message_source.sender.id = f'websocket_pipeline-1:{session_id}'

    assert await adapter._get_message_context(message_source) == ('pipeline-1', session_id)
    assert await adapter._get_connection_from_target(f'websocketgroup_pipeline-1:{session_id}') is connection
    assert (
        await manager.get_connection_by_session_id(
            session_id,
            scope=SCOPE_A,
            pipeline_uuid='pipeline-1',
        )
        is connection
    )

    await manager.remove_connection(connection.connection_id)

    assert await adapter._get_message_context(message_source) == ('pipeline-1', session_id)
    assert (
        await manager.get_connection_by_session_id(
            session_id,
            scope=SCOPE_A,
            pipeline_uuid='pipeline-1',
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize(
    'principal,session_id,outcome,expected',
    [
        (True, 'debug-tab-a', {'error': 'private Docker workspace startup timed out'}, True),
        (True, 'debug-tab-a', {'result': {'ok': False}}, False),
        (True, 'debug-tab-a', {'result': {'error': 'arbitrary output'}}, False),
        (True, 'debug-tab-a', {'result': {'value': 'success mentions error'}}, False),
        (False, 'embedded-tab', {'error': 'private error'}, False),
        (True, None, {'error': 'legacy shared session'}, False),
    ],
)
async def test_tool_outcome_on_dashboard_answer(monkeypatch, stream, principal, session_id, outcome, expected):
    from types import SimpleNamespace
    from langbot.pkg.agent.runner.query_entry_adapter import QueryEntryAdapter
    from langbot.pkg.api.context import PrincipalContext, PrincipalType

    manager = WebSocketConnectionManager()
    connection = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
        session_id=session_id,
        trigger_principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='a') if principal else None,
    )
    other = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
        session_id='debug-tab-b',
    )
    monkeypatch.setattr('langbot.pkg.platform.adapters.websocket.adapter.ws_connection_manager', manager)
    monkeypatch.setattr(websocket_adapter_module, 'ws_connection_manager', manager)
    adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    adapter.websocket_person_session = WebSocketSession(id='person')
    adapter.websocket_group_session = WebSocketSession(id='group')
    received = []

    async def listener(event, _turn):
        received.append(event)

    adapter.listeners = {platform_events.FriendMessage: listener}
    await adapter.handle_websocket_message(
        connection,
        {'message': [{'type': 'Plain', 'text': 'calculate 123+456'}], 'stream': stream},
    )
    await asyncio.sleep(0)
    [event] = received
    query = SimpleNamespace(message_event=event, variables={})
    observer = QueryEntryAdapter.build_adapter_context(query, None).get('_result_observer')
    if stream:
        # Events before and after a failed invocation must update the same history entry.
        chunk = SimpleNamespace(resp_message_id='turn-1', tool_calls=None)
        await adapter.reply_message_chunk(
            event, chunk, platform_message.MessageChain([platform_message.Plain(text='thinking')]), is_final=False
        )
    if observer:
        await observer({'type': 'tool.call.started', 'data': {'tool_name': 'exec'}})
        await observer({'type': 'tool.call.completed', 'data': {'tool_name': 'exec', **outcome}})
        # A later successful call doesn't erase a failure earlier in the turn.
        await observer({'type': 'tool.call.completed', 'data': {'result': {'ok': True}}})
    if not principal or not session_id:
        assert observer is None
    reply = platform_message.MessageChain([platform_message.Plain(text='579')])
    if stream:
        await adapter.reply_message_chunk(event, chunk, reply, is_final=False)
        await adapter.reply_message_chunk(event, chunk, reply, is_final=True)
    else:
        await adapter.reply_message(event, reply)
    outputs = []
    while not connection.send_queue.empty():
        frame = connection.send_queue.get_nowait()
        if frame['type'] == 'response':
            outputs.append(frame['data'])
    if stream:
        early = outputs.pop(0)
        assert 'tool_failed' not in early
        assert (early['id'], early['timestamp']) == (outputs[-1]['id'], outputs[-1]['timestamp'])
    assert len(outputs) == (2 if stream else 1)
    assert all(('tool_failed' in message) == expected for message in outputs)
    history = adapter.get_websocket_messages('pipeline-1', 'person', session_id)
    assert len(history) == 2 and history[-1] == outputs[-1]
    assert history[-1]['content'] == '579' and history[-1]['is_final']
    assert 'private' not in str(history) and other.send_queue.empty()


@pytest.mark.asyncio
async def test_dashboard_reply_survives_connection_replacement(monkeypatch):
    manager = WebSocketConnectionManager()
    original = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
    )
    monkeypatch.setattr(websocket_adapter_module, 'ws_connection_manager', manager)

    adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    adapter.websocket_person_session = WebSocketSession(id='person')
    adapter.websocket_group_session = WebSocketSession(id='group')
    received = []

    async def listener(event, _callback_adapter):
        received.append(event)

    adapter.listeners = {platform_events.FriendMessage: listener}
    await adapter.handle_websocket_message(
        original,
        {'message': [{'type': 'Plain', 'text': 'hello'}], 'stream': False},
    )
    await asyncio.sleep(0)
    await manager.remove_connection(original.connection_id)
    replacement = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
    )

    await adapter.reply_message(
        received[0],
        platform_message.MessageChain([platform_message.Plain(text='done')]),
    )

    response = await replacement.send_queue.get()
    assert response['type'] == 'response'
    assert response['data']['content'] == 'done'


@pytest.mark.asyncio
async def test_late_final_events_update_one_stream_message(monkeypatch):
    manager = WebSocketConnectionManager()
    connection = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
    )
    monkeypatch.setattr(websocket_adapter_module, 'ws_connection_manager', manager)

    adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    adapter.websocket_person_session = WebSocketSession(id='person')
    adapter.websocket_group_session = WebSocketSession(id='group')
    message_source = platform_events.FriendMessage(
        sender=platform_entities.Friend(
            id=f'websocket_{connection.connection_id}',
            nickname='User',
            remark='User',
        ),
        message_chain=platform_message.MessageChain([platform_message.Plain(text='hello')]),
        time=1,
    )
    first = provider_message.MessageChunk(
        role='assistant',
        content='first final',
        is_final=True,
        resp_message_id='response-1',
    )
    second = provider_message.MessageChunk(
        role='assistant',
        content='corrected final',
        is_final=True,
        resp_message_id='response-1',
    )

    await adapter.reply_message_chunk(
        message_source,
        first,
        platform_message.MessageChain([platform_message.Plain(text='first final')]),
        is_final=True,
    )
    await adapter.reply_message_chunk(
        message_source,
        second,
        platform_message.MessageChain([platform_message.Plain(text='corrected final')]),
        is_final=True,
    )

    messages = adapter.get_websocket_messages('pipeline-1', 'person')
    assert len(messages) == 1
    assert messages[0]['content'] == 'corrected final'
    assert messages[0]['is_final'] is True


def test_session_ids_must_be_canonical_random_uuids():
    assert is_valid_session_id('31c0f2e9-b115-4ee6-8f15-3e624d6456b1')
    assert not is_valid_session_id('session-a')
    assert not is_valid_session_id('00000000-0000-0000-0000-000000000000')


def test_history_read_does_not_allocate_unknown_session():
    adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    adapter.websocket_person_session = WebSocketSession(id='person')
    adapter.websocket_group_session = WebSocketSession(id='group')

    assert adapter.get_websocket_messages('pipeline-1', 'person', 'missing-session') == []
    assert adapter.websocket_person_session.message_lists == {}


@pytest.mark.asyncio
async def test_attachment_key_must_belong_to_connection_upload_scope():
    manager = WebSocketConnectionManager()
    connection = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
    )
    png, jpeg, text_pdf_media, scanned_pdf_media = make_artifact_media('ws-scope-a')
    prefix = f'v1/{SCOPE_A.instance_uuid}/{SCOPE_A.workspace_uuid}/{SCOPE_A.placement_generation}/upload_image/'
    stored_objects = {
        prefix + png.filename: png.data,
        prefix + jpeg.filename: jpeg.data,
        prefix + text_pdf_media.filename: text_pdf_media.data,
        prefix + scanned_pdf_media.filename: scanned_pdf_media.data,
    }

    async def _load_scoped(_ctx, key, *, expected_owner_type):
        assert expected_owner_type == 'upload_image'
        return stored_objects[key]

    storage_mgr = Mock()
    storage_mgr.scoped_prefix.return_value = prefix
    storage_mgr.is_scoped_object_key.side_effect = (
        lambda key, *, expected_owner_type: expected_owner_type == 'upload_image' and key.startswith(prefix)
    )
    storage_mgr.load_scoped_object_key = AsyncMock(side_effect=_load_scoped)
    storage_mgr.delete_scoped_object_key = AsyncMock()
    adapter = WebSocketAdapter.model_construct(
        ap=Mock(storage_mgr=storage_mgr),
        logger=_adapter_logger(),
    )
    message_chain = [
        {'type': 'Image', 'path': prefix + png.filename},
        {'type': 'Image', 'path': prefix + jpeg.filename},
        {'type': 'File', 'path': prefix + text_pdf_media.filename, 'name': text_pdf_media.filename},
        {'type': 'File', 'path': prefix + scanned_pdf_media.filename, 'name': scanned_pdf_media.filename},
    ]

    await adapter._process_image_components(connection, message_chain)

    expected_items = (png, jpeg, text_pdf_media, scanned_pdf_media)
    for component, media in zip(message_chain, expected_items, strict=True):
        header, encoded = component['base64'].split(',', 1)
        assert header == f'data:{media.mime_type};base64'
        decoded = base64.b64decode(encoded, validate=True)
        assert decoded == media.data
        assert hashlib.sha256(decoded).hexdigest() == media.sha256
        if media.kind in {'png', 'jpeg'}:
            with PILImage.open(io.BytesIO(decoded)) as image:
                assert image.format == media.kind.upper()
            assert component['path'] == prefix + media.filename
        else:
            reader = PdfReader(io.BytesIO(decoded), strict=True)
            assert len(reader.pages) == 1
            if media.kind == 'text_pdf':
                assert reader.pages[0].extract_text().strip() == media.marker
            else:
                assert not reader.pages[0].extract_text().strip()
                assert len(reader.pages[0].images) == 1
            assert component['path'] == ''

    history = WebSocketAdapter._history_message_chain(message_chain)
    assert history[0] == {'type': 'Image', 'path': prefix + png.filename, 'base64': ''}
    assert history[1] == {'type': 'Image', 'path': prefix + jpeg.filename, 'base64': ''}
    assert all(media.marker not in str(history) for media in expected_items)

    storage_mgr.scoped_prefix.assert_called_once_with(
        connection.execution_context,
        owner_type='upload_image',
    )
    assert storage_mgr.load_scoped_object_key.await_count == 4
    assert storage_mgr.delete_scoped_object_key.await_count == 2
    deleted_keys = [call.args[1] for call in storage_mgr.delete_scoped_object_key.await_args_list]
    assert deleted_keys == [prefix + text_pdf_media.filename, prefix + scanned_pdf_media.filename]

    with pytest.raises(ValueError, match='does not belong'):
        await adapter._process_image_components(
            connection,
            [{'type': 'File', 'path': 'v1/other/upload/key.txt'}],
        )


@pytest.mark.asyncio
async def test_attachment_scope_isolates_cross_workspace_and_same_filename_media():
    manager = WebSocketConnectionManager()
    conn_a = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
        session_id='session-a',
    )
    conn_b = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_B,
        pipeline_uuid='pipeline-1',
        session_type='person',
        session_id='session-b',
    )
    media_a = {item.kind: item for item in make_artifact_media('ws-alpha')}
    media_b = {item.kind: item for item in make_artifact_media('ws-beta')}
    assert media_a['png'].filename == media_b['png'].filename
    assert media_a['png'].sha256 != media_b['png'].sha256
    assert media_a['text_pdf'].filename == media_b['text_pdf'].filename
    assert media_a['text_pdf'].sha256 != media_b['text_pdf'].sha256

    prefix_a = f'v1/{SCOPE_A.instance_uuid}/{SCOPE_A.workspace_uuid}/{SCOPE_A.placement_generation}/upload_image/'
    prefix_b = f'v1/{SCOPE_B.instance_uuid}/{SCOPE_B.workspace_uuid}/{SCOPE_B.placement_generation}/upload_image/'
    # Include both same-filename/different-bytes and identical-bytes/different-workspace keys.
    objects = {
        prefix_a + 'image.png': media_a['png'].data,
        prefix_a + 'reference.pdf': media_a['text_pdf'].data,
        prefix_b + 'image.png': media_b['png'].data,
        prefix_b + 'reference.pdf': media_b['text_pdf'].data,
        prefix_b + 'shared-copy.png': media_a['png'].data,
    }

    def _prefix(ctx, *, owner_type):
        return f'v1/{ctx.instance_uuid}/{ctx.workspace_uuid}/{ctx.placement_generation}/{owner_type}/'

    async def _load(ctx, key, *, expected_owner_type):
        expected = _prefix(ctx, owner_type=expected_owner_type)
        if not key.startswith(expected):
            raise PermissionError('cross-workspace read denied')
        return objects[key]

    storage_mgr = Mock()
    storage_mgr.scoped_prefix.side_effect = _prefix
    storage_mgr.is_scoped_object_key.side_effect = lambda key, *, expected_owner_type: f'/{expected_owner_type}/' in key
    storage_mgr.load_scoped_object_key = AsyncMock(side_effect=_load)
    storage_mgr.delete_scoped_object_key = AsyncMock()
    adapter = WebSocketAdapter.model_construct(
        ap=Mock(storage_mgr=storage_mgr),
        logger=_adapter_logger(),
    )

    # Connection A cannot read Connection B's keys, whether same filename or identical bytes.
    for foreign_component in (
        {'type': 'Image', 'path': prefix_b + 'image.png'},
        {'type': 'File', 'path': prefix_b + 'reference.pdf'},
        {'type': 'Image', 'path': prefix_b + 'shared-copy.png'},
    ):
        with pytest.raises(ValueError, match='does not belong'):
            await adapter._process_image_components(conn_a, [foreign_component])
    storage_mgr.load_scoped_object_key.assert_not_awaited()
    storage_mgr.delete_scoped_object_key.assert_not_awaited()

    chain_a = [
        {'type': 'Image', 'path': prefix_a + 'image.png'},
        {'type': 'File', 'path': prefix_a + 'reference.pdf'},
    ]
    chain_b = [
        {'type': 'Image', 'path': prefix_b + 'image.png'},
        {'type': 'File', 'path': prefix_b + 'reference.pdf'},
    ]
    await adapter._process_image_components(conn_a, chain_a)
    await adapter._process_image_components(conn_b, chain_b)

    assert base64.b64decode(chain_a[0]['base64'].split(',', 1)[1], validate=True) == media_a['png'].data
    assert base64.b64decode(chain_b[0]['base64'].split(',', 1)[1], validate=True) == media_b['png'].data
    pdf_a = PdfReader(io.BytesIO(base64.b64decode(chain_a[1]['base64'].split(',', 1)[1], validate=True)), strict=True)
    pdf_b = PdfReader(io.BytesIO(base64.b64decode(chain_b[1]['base64'].split(',', 1)[1], validate=True)), strict=True)
    assert pdf_a.pages[0].extract_text().strip() == media_a['text_pdf'].marker
    assert pdf_b.pages[0].extract_text().strip() == media_b['text_pdf'].marker
    assert media_a['text_pdf'].marker != media_b['text_pdf'].marker


def test_history_and_reset_are_scoped_to_browser_session():
    matching_provider_session = Mock(
        instance_uuid=SCOPE_A.instance_uuid,
        workspace_uuid=SCOPE_A.workspace_uuid,
        placement_generation=SCOPE_A.placement_generation,
        launcher_type=Mock(value='person'),
        launcher_id='websocket_pipeline-1:session-a',
    )
    matching_group_provider_session = Mock(
        instance_uuid=SCOPE_A.instance_uuid,
        workspace_uuid=SCOPE_A.workspace_uuid,
        placement_generation=SCOPE_A.placement_generation,
        launcher_type=Mock(value='group'),
        launcher_id='websocketgroup_pipeline-1:session-a',
    )
    other_session = Mock(
        instance_uuid=SCOPE_A.instance_uuid,
        workspace_uuid=SCOPE_A.workspace_uuid,
        placement_generation=SCOPE_A.placement_generation,
        launcher_type=Mock(value='person'),
        launcher_id='websocket_pipeline-1:session-b',
    )
    ap = Mock()
    ap.sess_mgr.session_list = [
        matching_provider_session,
        matching_group_provider_session,
        other_session,
    ]
    adapter = WebSocketAdapter.model_construct(
        ap=ap,
        logger=_adapter_logger(),
    )
    adapter.websocket_person_session = Mock()
    adapter.websocket_group_session = Mock()

    session_a = [
        WebSocketMessage(
            id=1,
            role='user',
            content='private-a',
            message_chain=[],
            timestamp='2026-07-13T00:00:00',
        )
    ]
    session_b = [
        WebSocketMessage(
            id=1,
            role='user',
            content='private-b',
            message_chain=[],
            timestamp='2026-07-13T00:00:00',
        )
    ]
    histories = {
        'pipeline-1:session-a': session_a,
        'pipeline-1:session-b': session_b,
    }
    stream_indexes = {
        'pipeline-1:session-a': {'response-a': 0},
        'pipeline-1:session-b': {'response-b': 0},
    }
    adapter.websocket_person_session.get_message_list.side_effect = histories.__getitem__
    adapter.websocket_person_session.message_lists = histories
    adapter.websocket_person_session.stream_message_indexes = stream_indexes
    adapter.websocket_group_session.message_lists = {}
    adapter.websocket_group_session.stream_message_indexes = {}

    assert adapter.get_websocket_messages('pipeline-1', 'person', 'session-a')[0]['content'] == 'private-a'
    assert adapter.get_websocket_messages('pipeline-1', 'person', 'session-b')[0]['content'] == 'private-b'

    adapter.reset_session('pipeline-1', 'person', 'session-a')

    assert histories['pipeline-1:session-a'] == []
    assert stream_indexes['pipeline-1:session-a'] == {}
    assert histories['pipeline-1:session-b'] == session_b
    assert stream_indexes['pipeline-1:session-b'] == {'response-b': 0}
    assert ap.sess_mgr.session_list == [matching_group_provider_session, other_session]

    adapter.reset_session('pipeline-1', 'group', 'session-a')

    assert ap.sess_mgr.session_list == [other_session]


def test_widget_sends_stable_session_id_to_all_conversation_endpoints():
    widget_path = Path(__file__).parents[3] / 'src/langbot/templates/embed/widget.js'
    widget = widget_path.read_text(encoding='utf-8')

    assert 'langbot_embed_session_' in widget
    assert 'window.sessionStorage' in widget
    assert 'window.localStorage' not in widget
    assert 'session_id=' in widget
    assert widget.count('encodeURIComponent(state.sessionId)') >= 2
    assert 'endpoint.searchParams.set("session_id", state.sessionId)' in widget
    assert 'loadHistory(true)' in widget
    assert 'messageVersion !== state.messageVersion' in widget
    assert 'scheduleHistoryReload();' in widget


@pytest.mark.asyncio
async def test_registered_proxy_keeps_embed_owner_and_stream_scoped_to_each_turn(monkeypatch):
    from langbot.pkg.platform.adapters.web_page_bot.adapter import WebPageBotAdapter
    from langbot.pkg.platform.adapters.websocket import adapter as registered_adapter

    manager = WebSocketConnectionManager()
    monkeypatch.setattr(registered_adapter, 'ws_connection_manager', manager)
    connection = await manager.add_connection(
        websocket=Mock(),
        scope=SCOPE_A,
        pipeline_uuid='pipeline-1',
        session_type='person',
        session_id='31c0f2e9-b115-4ee6-8f15-3e624d6456b1',
    )
    proxy = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    proxy.websocket_person_session = WebSocketSession(id='person')
    owner = Mock()
    owner.bot_entity.uuid = 'page-bot'
    owner.adapter = WebPageBotAdapter.model_construct()
    gate = asyncio.Event()
    received = []

    async def listener(event, adapter):
        await gate.wait()
        received.append((event._embed_origin, adapter._ws_adapter.stream_enabled))

    owner.adapter.listeners = {platform_events.FriendMessage: listener}
    for stream in (False, True):
        await proxy.handle_websocket_message(
            connection,
            {'message': [{'type': 'Plain', 'text': 'hello'}], 'stream': stream},
            owner_bot=owner,
        )
    gate.set()
    await asyncio.gather(*tuple(proxy.inbound_listener_tasks))
    assert len(received) == 2 and owner.adapter._ws_adapter is proxy
    assert all(origin[0] == 'page-bot' for origin, _ in received)
    assert len({origin[1] for origin, _ in received}) == 2
    assert sorted(stream for _, stream in received) == [False, True]


@pytest.fixture
def outbound_ws(monkeypatch):
    from langbot.pkg.platform.adapters.websocket import adapter as registered

    manager = WebSocketConnectionManager()
    monkeypatch.setattr(registered, 'ws_connection_manager', manager)
    monkeypatch.setattr(websocket_adapter_module, 'ws_connection_manager', manager)
    adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=_adapter_logger())
    answer = platform_message.MessageChain([platform_message.Plain(text='done')])
    return manager, adapter, answer


@pytest.mark.asyncio
async def test_send_resolves_live_and_disconnected_browser_targets(outbound_ws):
    manager, adapter, answer = outbound_ws
    live = await manager.add_connection(Mock(), SCOPE_A, 'pipeline-1', 'person')
    for target in ('pipeline-1', f'websocket_{live.connection_id}'):
        result = await adapter.send_message('person', target, answer)
        assert live.send_queue.get_nowait()['data'] == result

    dialog = 'debug-96de1c43-5ad8-5517-bbe5-9aace838e586'
    chat = await manager.add_connection(Mock(), SCOPE_A, 'pipeline-1', 'group', session_id=dialog)
    target = f'websocketgroup_pipeline-1:{dialog}'
    result = await adapter.send_message('group', f'websocketgroup_{dialog}', answer)
    assert chat.send_queue.get_nowait()['data'] == result
    assert live.send_queue.empty()
    await manager.remove_connection(chat.connection_id)
    result = await adapter.send_message('group', target, answer)
    assert result['id'] == 2
    assert adapter.get_websocket_messages('pipeline-1', 'group', dialog)[-1] == result

    # pipeline.run uses a fresh UUID4 address without ever creating a socket.
    cli = '31c0f2e9-b115-4ee6-8f15-3e624d6456b1'
    result = await adapter.send_message('person', f'websocket_pipeline-2:{cli}', answer)
    assert adapter.get_websocket_messages('pipeline-2', 'person', cli) == [result]


@pytest.mark.asyncio
async def test_send_rejects_unknown_targets_without_history_or_broadcast(outbound_ws):
    manager, adapter, answer = outbound_ws
    dialog = 'debug-96de1c43-5ad8-5517-bbe5-9aace838e586'
    peer = await manager.add_connection(Mock(), SCOPE_A, 'pipeline-1', 'group', session_id=dialog)
    for target in (
        'unknown-pipeline',
        'pipeline-1',  # a dialog socket is not a sessionless destination
        'websocketgroup_missing-connection',
        'websocketgroup_pipeline-1:debug-invalid',
        'websocketgroup_pipeline-1:debug-31c0f2e9-b115-4ee6-8f15-3e624d6456b1',
        f'websocketgroup_unknown:{dialog}',
        f'websocketgroup_pipeline-1:extra:{dialog}',
        f'websocket_pipeline-1:{dialog}',  # person launcher passed as group
    ):
        with pytest.raises(ValueError):
            await adapter.send_message('group', target, answer)
    same_alias = await manager.add_connection(Mock(), SCOPE_A, 'pipeline-2', 'group', session_id=dialog)
    with pytest.raises(ValueError):
        await adapter.send_message('group', f'websocketgroup_{dialog}', answer)
    assert not adapter.websocket_group_session.message_lists
    assert not adapter.websocket_group_session.message_counters
    assert peer.send_queue.empty()
    assert same_alias.send_queue.empty()
