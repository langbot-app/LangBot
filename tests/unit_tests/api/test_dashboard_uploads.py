"""Dashboard attachment admission uses the same scoped keys as real uploads."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.platform import events

from langbot.pkg.api.authz import PermissionDeniedError, WorkspaceRequiredError, permissions_for_role
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.controller.groups.files import dashboard_document_uploads
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.skill import SkillVersion
from langbot.pkg.platform.adapters.websocket.adapter import WebSocketAdapter
from langbot.pkg.platform.sources.websocket_manager import WebSocketConnection
from langbot.pkg.platform.sources.websocket_adapter import WebSocketSession
from langbot.pkg.platform.sources.websocket_manager import ws_connection_manager
from langbot.pkg.storage.artifacts import ArtifactService
from langbot.pkg.storage.providers import localstorage
from tests.unit_tests.storage.test_content_store import WORKSPACE, storage as content_storage

storage = content_storage
pytestmark = pytest.mark.asyncio
OWNER = 'account:sender'
CONTEXT = RequestContext(
    instance_uuid='instance',
    placement_generation=1,
    request_id='chat',
    auth_type='user_token',
    principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='sender'),
    workspace=WorkspaceContext(WORKSPACE, 'member', 'owner', permissions_for_role('owner')),
)


@pytest.fixture
async def app(storage, tmp_path, monkeypatch):
    ap = storage.ap
    ap.storage_mgr = storage
    ap.artifact_service = ArtifactService(ap)
    ap.instance_config.data['storage']['use'] = 'local'
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path / 'objects'))
    storage.storage_provider = localstorage.LocalStorageProvider(ap)
    return ap


async def upload(ap, key, body):
    result = await ap.artifact_service.create_legacy_upload(
        CONTEXT, owner_type='upload_document', owner=OWNER, key=key, value=body, filename=key
    )
    return result['file_key']


async def configure_storage(app, persistent):
    if persistent:
        app.instance_config.data['storage']['use'] = 'persistent'
        async with app.persistence_mgr.get_db_engine().begin() as conn:
            for table in (SkillVersion.__table__, Artifact.__table__, ArtifactReference.__table__):
                await conn.run_sync(table.create)


@pytest.mark.parametrize('persistent', [False, True], ids=['local', 'alias'])
async def test_mixed_batch_consumes_distinct_uploads_only_after_acceptance(app, persistent, monkeypatch):
    storage = app.storage_mgr
    await configure_storage(app, persistent)

    document = await upload(app, 'brief.txt', b'hello')
    voice = await upload(app, 'recording', b'\x00\xff')
    image = storage.scoped_object_key(CONTEXT, owner_type='upload_image', owner=OWNER, key='keep.png')
    untouched = [{'type': 'Image', 'path': image}, {'type': 'File', 'path': image}, {'type': 'Plain', 'text': 'ok'}]
    chain = [
        {'type': 'File', 'path': document, 'name': 'brief.txt'},
        {'type': 'Voice', 'path': voice},
        {'type': 'File', 'path': document, 'name': 'copy.txt'},
        *[dict(part) for part in untouched],
    ]
    consume = AsyncMock(wraps=app.artifact_service.consume_document_upload)
    monkeypatch.setattr(app.artifact_service, 'consume_document_upload', consume)
    keys = [document, voice]
    if not persistent:
        keys += [
            storage.scoped_object_key(CONTEXT, owner_type='upload_document', owner=OWNER, key=k + '.name')
            for k in (document, voice)
        ]

    async def exists(key):
        return await storage.exists_scoped_object_key(CONTEXT, key, expected_owner_type='upload_document')

    adapter, connection, listener = browser(app)
    async with dashboard_document_uploads(app, CONTEXT, chain) as documents:
        if persistent:
            assert documents.uploads[0] is documents.uploads[2]
            assert not chain[0].get('base64') and not chain[2].get('base64')
            assert chain[2]['name'] == 'brief.txt'
        else:
            assert chain[0]['base64'] == chain[2]['base64'] == 'data:text/plain;base64,aGVsbG8='
            assert chain[2]['name'] == 'copy.txt'
        assert chain[1]['base64'] == 'data:audio/wav;base64,AP8='
        assert [part['path'] for part in chain[:3]] == ['', '', '']
        assert chain[3:] == untouched
        consume.assert_not_awaited()
        for key in keys:
            assert await exists(key)
        await adapter.handle_websocket_message(connection, {'message': chain[:3]}, document_uploads=documents)
    await asyncio.gather(*adapter.inbound_listener_tasks)
    listener.assert_awaited_once()
    assert consume.await_count == (1 if persistent else 2)
    await storage.content_store.shutdown()  # Drain raw storage's after-commit deletions.
    for key in keys:
        assert not await exists(key)


@pytest.mark.parametrize('fault', ['owner', 'placement', 'permission', 'missing', 'cancel'])
async def test_rejected_batch_preserves_upload_for_retry(app, fault):
    storage = app.storage_mgr
    key = await upload(app, 'notes.txt', b'keep')
    chain = [{'type': 'File', 'path': key}]
    context = CONTEXT
    if fault == 'permission':
        # An operator can open debug chat but cannot manage document uploads.
        context = replace(
            CONTEXT, workspace=replace(CONTEXT.workspace, role='operator', permissions=permissions_for_role('operator'))
        )
    elif fault != 'cancel':
        scope = replace(CONTEXT, placement_generation=2) if fault == 'placement' else CONTEXT
        owner = 'account:other' if fault == 'owner' else OWNER
        other = storage.scoped_object_key(scope, owner_type='upload_document', owner=owner, key='second.wav')
        chain.append({'type': 'Voice', 'path': other})
    error = {
        'owner': WorkspaceRequiredError,
        'placement': WorkspaceRequiredError,
        'permission': PermissionDeniedError,
        'missing': FileNotFoundError,
        'cancel': asyncio.CancelledError,
    }[fault]
    with pytest.raises(error):
        async with dashboard_document_uploads(app, context, chain):
            assert fault == 'cancel'
            raise asyncio.CancelledError
    await storage.content_store.shutdown()
    assert await storage.load_scoped_object_key(CONTEXT, key, expected_owner_type='upload_document') == b'keep'


def browser(app):
    adapter = WebSocketAdapter.model_construct(ap=app, logger=AsyncMock())
    connection = WebSocketConnection(
        instance_uuid=CONTEXT.instance_uuid,
        workspace_uuid=WORKSPACE,
        placement_generation=1,
        pipeline_uuid='documents',
        session_type='person',
        websocket=None,
    )
    listener = AsyncMock()
    adapter.listeners[events.FriendMessage] = listener
    return adapter, connection, listener


@pytest.mark.parametrize('persistent', [False, True], ids=['local', 'alias'])
@pytest.mark.parametrize('kind', ['File', 'Voice'])
@pytest.mark.parametrize('fault', ['missing', 'full', 'rollback'])
async def test_document_needs_listener_and_committed_consumption(app, persistent, kind, fault, monkeypatch):
    await configure_storage(app, persistent)
    linked = persistent and kind == 'File'
    key = await upload(app, 'brief.txt', b'hello')
    adapter, connection, listener = browser(app)
    if fault == 'missing':
        adapter.listeners.clear()
    if fault == 'full':
        adapter.inbound_listener_tasks.update(asyncio.get_running_loop().create_future() for _ in range(100))

    async def dispatch():
        chain = [{'type': kind, 'path': key}]
        async with dashboard_document_uploads(app, CONTEXT, chain) as documents:
            options = {'document_uploads': documents} if documents is not None else {}
            await adapter.handle_websocket_message(connection, {'message': chain}, **options)
            await asyncio.sleep(0)
            listener.assert_not_awaited()

    with monkeypatch.context() as patch:
        if fault == 'rollback':
            consume = 'handoff_document_uploads' if linked else 'consume_document_upload'
            patch.setattr(app.artifact_service, consume, AsyncMock(side_effect=RuntimeError('rollback')))
        with pytest.raises(RuntimeError, match='rollback' if fault == 'rollback' else 'listener'):
            await dispatch()
    if fault == 'full':
        for pending in adapter.inbound_listener_tasks:
            pending.cancel()
    await asyncio.gather(*tuple(adapter.inbound_listener_tasks), return_exceptions=True)
    listener.assert_not_awaited()
    assert not adapter.get_websocket_messages('documents', 'person')
    assert await app.storage_mgr.load_scoped_object_key(CONTEXT, key, expected_owner_type='upload_document') == b'hello'
    adapter.listeners[events.FriendMessage] = listener
    await dispatch()
    await asyncio.gather(*tuple(adapter.inbound_listener_tasks))
    listener.assert_awaited_once()
    part = listener.await_args.args[0].message_chain[1]
    if linked:
        assert not part.base64 and part._dashboard_upload.name == 'brief.txt'
    else:
        assert part.base64.endswith('aGVsbG8=')
    assert len(adapter.get_websocket_messages('documents', 'person')) == 1
    await app.storage_mgr.content_store.shutdown()
    assert not await app.storage_mgr.exists_scoped_object_key(CONTEXT, key, expected_owner_type='upload_document')


@pytest.mark.parametrize('phase', ['immediate', 'handoff', 'shutdown'])
async def test_cancelled_document_listener_preserves_key(app, monkeypatch, phase):
    await configure_storage(app, True)
    key = await upload(app, 'notes.txt', b'keep')
    app.event_loop = asyncio.get_running_loop()
    app.task_mgr = AsyncTaskManager(app)
    adapter, connection, listener = browser(app)
    handoff = app.artifact_service.handoff_document_uploads

    async def cancel_during_handoff(*args):
        await handoff(*args)
        task.cancel()

    if phase == 'handoff':
        monkeypatch.setattr(app.artifact_service, 'handoff_document_uploads', cancel_during_handoff)
    chain = [{'type': 'File', 'path': key}]
    with pytest.raises(RuntimeError, match='listener'):
        async with dashboard_document_uploads(app, CONTEXT, chain) as documents:
            await adapter.handle_websocket_message(connection, {'message': chain}, document_uploads=documents)
            (task,) = adapter.inbound_listener_tasks
            assert app.task_mgr.tasks[-1].task is task
            if phase == 'immediate':
                task.cancel()
            if phase == 'shutdown':
                adapter.logger.execution_context = CONTEXT
                await adapter.kill()
    await asyncio.gather(task, return_exceptions=True)
    listener.assert_not_awaited()
    assert not adapter.get_websocket_messages('documents', 'person')
    assert await app.storage_mgr.load_scoped_object_key(CONTEXT, key, expected_owner_type='upload_document') == b'keep'


@pytest.mark.parametrize('failure', ['append', 'broadcast'])
async def test_accepted_document_reaches_listener_despite_history_error(app, monkeypatch, failure, caplog):
    await configure_storage(app, True)
    key = await upload(app, 'notes.txt', b'hello')
    adapter, connection, listener = browser(app)

    def fail(*args):
        raise RuntimeError('history unavailable')

    if failure == 'append':
        monkeypatch.setattr(WebSocketSession, 'append_message', fail)
    else:
        monkeypatch.setattr(ws_connection_manager, 'broadcast_to_pipeline', AsyncMock(side_effect=RuntimeError()))
    chain = [{'type': 'File', 'path': key}]
    async with dashboard_document_uploads(app, CONTEXT, chain) as documents:
        await adapter.handle_websocket_message(connection, {'message': chain}, document_uploads=documents)
    await asyncio.gather(*adapter.inbound_listener_tasks)
    listener.assert_awaited_once()
    assert 'Dashboard history update failed' in caplog.text
    assert len(adapter.get_websocket_messages('documents', 'person')) == (failure == 'broadcast')
    assert not await app.storage_mgr.exists_scoped_object_key(CONTEXT, key, expected_owner_type='upload_document')


async def test_document_waits_for_outer_commit_and_can_retry_after_rollback(app):
    await configure_storage(app, True)
    key = await upload(app, 'notes.txt', b'hello')
    adapter, connection, listener = browser(app)

    async def send():
        chain = [{'type': 'File', 'path': key}]
        async with dashboard_document_uploads(app, CONTEXT, chain) as documents:
            await adapter.handle_websocket_message(connection, {'message': chain}, document_uploads=documents)
        await asyncio.sleep(0)
        listener.assert_not_awaited()
        assert not adapter.get_websocket_messages('documents', 'person')

    with pytest.raises(RuntimeError, match='rollback'):
        async with app.persistence_mgr.tenant_uow(WORKSPACE):
            await send()
            raise RuntimeError('rollback')
    await asyncio.gather(*adapter.inbound_listener_tasks)
    listener.assert_not_awaited()
    async with app.persistence_mgr.tenant_uow(WORKSPACE):
        await send()
    await asyncio.gather(*adapter.inbound_listener_tasks)
    listener.assert_awaited_once()
    assert [m['id'] for m in adapter.get_websocket_messages('documents', 'person')] == [1]
