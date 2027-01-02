"""Dashboard WebSocket admission, delayed execution and owner-scoped reclamation."""
# ruff: noqa: F811

import asyncio
import base64
from dataclasses import replace
import datetime as dt
import json
from functools import partial

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.platform import events, message

from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.agent.runner import input_media, input_spool
from langbot.pkg.agent.runner.dashboard_inputs import dashboard_upload
from langbot.pkg.api.authz import PermissionDeniedError, WorkspaceRequiredError
from langbot.pkg.api.http.controller.groups.files import dashboard_document_uploads
from langbot.pkg.entity.persistence.artifact import ArtifactReference
from langbot.pkg.entity.persistence.content import ContentAlias
from langbot.pkg.platform.adapters.websocket.adapter import WebSocketAdapter
from langbot.pkg.platform.sources.websocket_adapter import WebSocketSession
from langbot.pkg.platform.sources.websocket_manager import WebSocketConnection
from langbot.pkg.storage.artifacts import ArtifactError
from tests.integration.storage.test_artifact_management import _pins, _system
from tests.integration.storage.test_artifact_run_outputs import _start_run, _end_run
from tests.integration.storage.artifact_helpers import (
    _expire,
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_input_artifact_actions import _count, input_actions  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
BODY = b'hello dashboard'


async def _upload(case, key='file.txt'):
    return await case.a.app.artifact_service.create_legacy_upload(
        case.context,
        owner_type='upload_document',
        owner=f'account:{case.context.account_uuid}',
        key=key,
        filename='original.txt',
        value=BODY,
        mime_type='text/plain',
    )


def _socket(case):
    ap = case.a.app
    adapter = WebSocketAdapter.model_construct(ap=ap, logger=ap.logger)
    adapter.websocket_person_session = WebSocketSession(id='person')
    adapter.websocket_group_session = WebSocketSession(id='group')
    conn = WebSocketConnection(
        instance_uuid=case.context.instance_uuid,
        workspace_uuid=case.context.workspace_uuid,
        placement_generation=case.context.placement_generation,
        pipeline_uuid='test',
        websocket=None,
        session_type='person',
    )
    received = asyncio.Queue()

    async def listener(event, _):
        await received.put(event.message_chain)

    adapter.listeners = {events.FriendMessage: listener}
    return adapter, conn, received


def _part(upload):
    return {
        'type': 'File',
        'path': upload['file_key'],
        'id': 'untrusted',
        'artifact_id': 'not-authority',
        'base64': 'YQ==',
        'name': 'spoofed',
        'url': 'ignored',
    }


async def _admit(case, socket, parts):
    adapter, conn, received = socket
    async with dashboard_document_uploads(case.a.app, case.context, parts) as documents:
        await adapter.handle_websocket_message(conn, {'message': parts}, document_uploads=documents)
        await asyncio.sleep(0)
        assert received.empty()
    return await asyncio.wait_for(received.get(), 5)


async def test_reuse_across_refs_chunks_render_and_live_grant(input_actions, monkeypatch):
    x = input_actions
    case = x.case
    service = case.a.app.artifact_service
    document = await _upload(case)
    asset = document['artifact']['id']
    socket = _socket(case)
    x.query.message_chain = await _admit(case, socket, [_part(document), _part(document)])
    file = x.query.message_chain[1]
    assert not any((file.id, file.base64, file.url, file.path))
    assert file.name == 'original.txt' and file.size == len(BODY)
    assert dashboard_upload(file).artifact_id == asset
    history = socket[0].get_websocket_messages('test', 'person')
    for payload in (json.dumps(history), json.dumps(x.query.message_chain.model_dump(), default=str)):
        assert all(marker not in payload for marker in (asset, document['file_key'], '_dashboard_upload', 'spoofed'))
    assert [p['holder_type'] for p in await _pins(case, asset)] == ['read_lease']
    with pytest.raises(ArtifactError, match='still in use'):
        await service.delete(case.context, asset)
    with pytest.raises(FileNotFoundError):
        await _admit(case, socket, [_part(document)])
    run = await _start_run(case, x.run_id)
    with pytest.raises(PermissionError):
        await run_context(x.query).inputs.bind(
            case.a.app, x.query, replace(run, placement_generation=run.placement_generation + 1)
        )
    assert await run_context(x.query).inputs.bind(case.a.app, x.query, run)
    assert [p['holder_type'] for p in await _pins(case, asset)] == ['run_input']
    public = {'ref': 'att-1', 'name': 'original.txt', 'mime_type': 'text/plain', 'size': len(BODY)}
    monkeypatch.setattr(input_spool, 'MAX_RUN_CHUNK_BYTES', 5)
    with monkeypatch.context() as limits:
        limits.setattr(input_media, 'MAX_RUN_READ_BYTES', len(BODY))
        raw = await x.raw(x.arguments)
        assert raw.data == {**public, 'content': base64.b64encode(BODY).decode()}
        assert 'budget' in (await x.raw(x.arguments)).message
        first = await x.raw(dict(x.arguments, offset=0, length=2))
        assert first.data == {**public, 'offset': 0, 'content': base64.b64encode(BODY[:2]).decode()}
    chunk = await x.raw(dict(x.arguments, ref='att-2', offset=2, length=3))
    assert base64.b64decode(chunk.data['content']) == BODY[2:5]
    assert 'budget' in (await x.raw(dict(x.arguments, offset=5, length=1))).message
    assert run_context(x.query).inputs.read_bytes == len(BODY)
    parsed = json.loads((await x.render(x.arguments)).data['contents'][0]['text'])
    assert parsed['artifact']['id'] == asset and parsed['text'] == BODY.decode() and await _count(case) == 1
    spool = run_context(x.query).inputs.get_spool()
    assert spool._memory == len(BODY) and spool._uploads == {asset: BODY}
    assert (await x.raw({**x.arguments, 'ref': asset})).code != 0
    with pytest.raises(ArtifactError, match='size limit'):
        await service.read_bound_run_inputs(run, [asset], max_bytes=1, cached={asset: BODY})
    with pytest.raises(ArtifactError, match='integrity'):
        await service.read_bound_run_inputs(run, [asset], cached={asset: b'invalid'})
    await _expire(case.a, case.context, asset)
    assert await service.collect_expired(_system(case)) == 0
    assert (await x.raw(x.arguments)).code == 0
    await _end_run(case, run)
    with pytest.raises(FileNotFoundError):
        await x.raw(x.arguments)
    await service.release_run_inputs(run)
    run_context(x.query).inputs.close()
    assert spool._memory == 0 and not spool._uploads
    assert await service.collect_expired(_system(case)) == 1


async def test_dispatch_failure_and_competing_acceptance(artifact_replicas):
    case = artifact_replicas
    document = await _upload(case)
    asset = document['artifact']['id']
    socket = _socket(case)
    socket[0].listeners = {}
    with pytest.raises(RuntimeError, match='listener'):
        await _admit(case, socket, [_part(document)])
    assert [p['holder_type'] for p in await _pins(case, asset)] == ['legacy_alias']
    socket = _socket(case)
    with pytest.raises(asyncio.CancelledError):
        async with dashboard_document_uploads(case.a.app, case.context, [_part(document)]):
            raise asyncio.CancelledError
    adapter, conn, received = socket
    for change in (
        {'instance_uuid': 'other'},
        {'workspace_uuid': 'other'},
        {'placement_generation': conn.placement_generation + 1},
    ):
        with pytest.raises(PermissionError, match='execution scope'):
            await _admit(case, (adapter, conn.model_copy(update=change), received), [_part(document)])
    assert received.empty() and not adapter.get_websocket_messages('test', 'person')
    # Both messages can pass preflight. Only the one committing the alias can reach a listener.
    parts = [_part(document)]
    with pytest.raises(FileNotFoundError):
        async with dashboard_document_uploads(case.a.app, case.context, parts) as loser:
            await adapter.handle_websocket_message(conn, {'message': parts}, document_uploads=loser)
            await _admit(case, socket, [_part(document)])
    await asyncio.gather(*tuple(adapter.inbound_listener_tasks))
    assert received.empty()
    assert len(adapter.get_websocket_messages('test', 'person')) == 1
    async with case.a.app.persistence_mgr.tenant_uow(case.context.workspace_uuid) as uow:
        await uow.execute(
            sa.update(ArtifactReference)
            .where(ArtifactReference.artifact_id == asset, ArtifactReference.holder_type == 'read_lease')
            .values(expires_at=dt.datetime(2000, 1, 1))
        )
    await _expire(case.a, case.context, asset)
    assert await case.b.app.artifact_service.collect_expired(_system(case)) == 1
    assert not await _pins(case, asset)


async def test_invalid_owner_permission_alias_and_untrusted_marker(artifact_replicas):
    case = artifact_replicas
    document = await _upload(case)
    key = document['file_key']
    foreign = replace(case.context, principal=replace(case.context.principal, account_uuid='other'))
    denied = replace(case.context, workspace=replace(case.context.workspace, permissions=frozenset()))
    for ctx, error in ((foreign, WorkspaceRequiredError), (denied, PermissionDeniedError)):
        with pytest.raises(error):
            async with dashboard_document_uploads(case.a.app, ctx, [_part(document)]):
                pytest.fail('unauthorized document accepted')
    fake = message.File.model_validate(
        {'type': 'File', '_dashboard_upload': document, 'id': document['artifact']['id']}
    )
    assert dashboard_upload(fake) is None
    other = await _upload(case, 'second.txt')
    async with case.a.app.persistence_mgr.tenant_uow(case.context.workspace_uuid) as uow:
        replacement = (
            await uow.execute(sa.select(ContentAlias.content_ref).where(ContentAlias.key == other['file_key']))
        ).scalar_one()
        await uow.execute(sa.update(ContentAlias).where(ContentAlias.key == key).values(content_ref=replacement))
    with pytest.raises(FileNotFoundError):
        await _admit(case, _socket(case), [_part(document)])
    assert [p['holder_type'] for p in await _pins(case, document['artifact']['id'])] == ['legacy_alias']


async def test_cache_is_optional_bounded_and_released_once(input_actions, monkeypatch):
    case = input_actions.case
    service = case.a.app.artifact_service
    document = await _upload(case)
    input_actions.query.message_chain = await _admit(case, _socket(case), [_part(document)])
    upload = dashboard_upload(input_actions.query.message_chain[1])
    run = await _start_run(case, input_actions.run_id)
    assert await run_context(input_actions.query).inputs.bind(case.a.app, input_actions.query, run)
    baseline = input_spool._memory_bytes
    monkeypatch.setattr(input_spool, 'MAX_INSTANCE_MEMORY_BYTES', baseline + len(BODY))
    read = partial(service.read_bound_run_inputs, run, max_bytes=len(BODY))
    first, second = input_spool.RunSpool(), input_spool.RunSpool()
    try:
        for spool in (first, second):
            result = (await spool.read_uploads([upload.artifact_id], read))[upload.artifact_id]
            assert result['content'] == BODY
        assert first._memory == len(BODY) and second._memory == 0
        first.close()
        first.close()
        assert input_spool._memory_bytes == baseline
        await second.read_uploads([upload.artifact_id], read)
        assert second._memory == len(BODY)
    finally:
        first.close()
        second.close()
        await service.release_run_inputs(run)
    assert input_spool._memory_bytes == baseline
