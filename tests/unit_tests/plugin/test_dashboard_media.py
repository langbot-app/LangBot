"""Only a verified dashboard file may be inlined for plugin or webhook delivery."""

import base64
from dataclasses import replace
import hashlib
import json
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain

from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.platform.webhook_pusher import WebhookPusher
from langbot.pkg.agent.runner.dashboard_inputs import DashboardUpload
from tests.factories.message import group_message_event
from tests.unit_tests.plugin.test_connector_event_inline_media import _event, _file_query
from tests.unit_tests.plugin.test_connector_methods import (
    TEST_EXECUTION_CONTEXT as SCOPE,
    TEST_INSTALLATION_BINDING,
    configure_handler,
    create_mock_connector,
)


pytestmark = pytest.mark.asyncio
_BODY = b'example'
_URI = 'data:application/pdf;base64,' + base64.b64encode(_BODY).decode()
_OWNER = RequestContext(
    SCOPE.instance_uuid,
    SCOPE.placement_generation,
    'request',
    'user_token',
    PrincipalContext(PrincipalType.ACCOUNT, account_uuid='dashboard-account'),
    WorkspaceContext(SCOPE.workspace_uuid, 'member', 'owner', frozenset()),
)
_UPLOAD = DashboardUpload(
    _OWNER, 'private-id', 'sample.pdf', 'application/pdf', len(_BODY), hashlib.sha256(_BODY).hexdigest()
)


@pytest.fixture
def sample():
    query = _file_query(0)
    object.__setattr__(query, '_execution_context', SCOPE)
    document = File(name=_UPLOAD.name, size=_UPLOAD.size)
    object.__setattr__(document, '_dashboard_upload', replace(_UPLOAD))
    query.message_chain[1] = document
    connector = create_mock_connector()
    connector.ap.artifact_service.read_dashboard_uploads = AsyncMock(
        return_value={_UPLOAD.artifact_id: {'metadata': {'digest': _UPLOAD.digest}, 'content': _BODY}}
    )
    handler = configure_handler(connector, Mock())
    handler.supports_event_batch = False
    yield connector, query, document
    for item in query.message_chain:
        if hasattr(item, '_dashboard_upload') and isinstance(item._dashboard_upload, DashboardUpload):
            item._dashboard_upload.pending.clear()


@pytest.mark.parametrize('edit', ['unchanged', 'replace', 'move', 'rename', 'drop'])
async def test_plugin_copy_binds_only_unchanged_original_position(sample, edit):
    connector, query, original = sample
    sent = []

    async def reply(payload, **kwargs):
        sent.append(json.loads(json.dumps(payload)))
        chain = payload['event']['message_chain']
        if edit == 'replace':
            chain[1]['base64'] = 'YWJj'
        elif edit == 'move':
            chain.reverse()
            chain[0], chain[1] = chain[1], chain[0]
        elif edit == 'rename':
            chain[1]['name'] = 'edited'
        elif edit == 'drop':
            chain.pop(1)
        return {'event_context': json.loads(json.dumps(payload))}

    connector.handler.emit_event = AsyncMock(side_effect=reply)
    result = await connector.emit_event(_event(query))
    connector.ap.artifact_service.read_dashboard_uploads.assert_awaited_once_with(
        _OWNER, [_UPLOAD.artifact_id], cached={}
    )
    assert original.base64 == ''
    assert _UPLOAD.artifact_id not in json.dumps(sent) and _OWNER.account_uuid not in json.dumps(sent)
    for wire in (sent[0]['event'], sent[0]['event']['message_event']):
        assert wire['message_chain'][1]['base64'] == _URI
    returned = result.event.message_chain
    if edit == 'unchanged':
        assert returned[1] is original and not returned[1].base64
    else:
        assert not any(hasattr(part, '_dashboard_upload') for part in returned)
        if edit == 'replace':
            assert returned[1].base64 == 'YWJj'
    assert result.event.message_event.message_chain[1] is original


async def test_multiple_plugin_dispatches_restore_without_reading_shed_uploads(sample, monkeypatch):
    from langbot.pkg.plugin import connector as module

    connector, query, original = sample
    connector._operation_bindings.return_value = [TEST_INSTALLATION_BINDING] * 2
    monkeypatch.setattr(module, '_EVENT_INLINE_MEDIA_BUDGET_BYTES', 1)

    async def reply(payload, **kwargs):
        assert payload['event']['message_chain'][1]['base64'] == ''
        return {'event_context': json.loads(json.dumps(payload))}

    connector.handler.emit_event = AsyncMock(side_effect=reply)
    result = await connector.emit_event(_event(query))
    assert connector.handler.emit_event.await_count == 2
    assert result.event.message_chain[1] is original
    connector.ap.artifact_service.read_dashboard_uploads.assert_not_awaited()


async def test_no_plugin_or_untrusted_file_never_loads_bytes(sample):
    connector, query, original = sample
    connector._operation_bindings.return_value = []
    result = await connector.emit_event(_event(query))
    assert result.event.message_chain[1] is original
    connector._operation_bindings.return_value = [TEST_INSTALLATION_BINDING]
    query.message_chain[1] = File(id=_UPLOAD.artifact_id, name='ordinary', base64='YWJj')
    object.__setattr__(query.message_chain[1], '_dashboard_upload', {'artifact_id': _UPLOAD.artifact_id})
    connector.handler.emit_event = AsyncMock(side_effect=lambda payload, **kw: {'event_context': payload})
    result = await connector.emit_event(_event(query))
    assert result.event.message_chain[1].base64 == 'YWJj'
    connector.ap.artifact_service.read_dashboard_uploads.assert_not_awaited()


async def test_wrong_execution_scope_rejected_before_read_or_dispatch(sample):
    connector, query, original = sample
    wrong = replace(_OWNER, placement_generation=2)
    object.__setattr__(original, '_dashboard_upload', replace(_UPLOAD, context=wrong))
    with pytest.raises(PermissionError):
        await connector.emit_event(_event(query))
    connector.ap.artifact_service.read_dashboard_uploads.assert_not_awaited()
    connector.handler.emit_event.assert_not_called()


@pytest.mark.parametrize('group', [False, True])
async def test_webhook_reads_only_after_admission_and_never_mutates_history(sample, group):
    connector, query, original = sample
    ap = connector.ap
    ap.webhook_service.get_enabled_webhooks = AsyncMock(return_value=[])
    pusher = WebhookPusher(ap)
    pusher._push_to_webhook = AsyncMock(return_value={'skip_pipeline': True})
    push = pusher.push_group_message if group else pusher.push_person_message
    event = group_message_event(query.message_chain) if group else query.message_event
    args = SCOPE, event, 'bot', 'WebSocketAdapter'
    assert not await push(*args)
    ap.webhook_service.get_enabled_webhooks.return_value = [{'url': 'https://example.invalid'}] * 2
    pusher._inflight_requests = pusher._max_inflight_requests()
    assert not await push(*args)
    ap.artifact_service.read_dashboard_uploads.assert_not_awaited()
    pusher._inflight_requests = 0
    assert await push(*args)
    ap.artifact_service.read_dashboard_uploads.assert_awaited_once_with(_OWNER, [_UPLOAD.artifact_id], cached={})
    assert pusher._push_to_webhook.await_count == 2
    for call in pusher._push_to_webhook.await_args_list:
        assert call.args[1]['data']['message'][1]['base64'] == _URI
        assert _UPLOAD.artifact_id not in json.dumps(call.args[1])
    assert original.base64 == '' and pusher._inflight_requests == 0


async def test_missing_upload_never_falls_back_or_leaks_admission(sample):
    connector, query, _ = sample
    ap = connector.ap
    ap.artifact_service.read_dashboard_uploads.side_effect = FileNotFoundError
    ap.webhook_service.get_enabled_webhooks = AsyncMock(return_value=[{'url': 'https://example.invalid'}])
    pusher = WebhookPusher(ap)
    pusher._push_to_webhook = AsyncMock()
    assert not await pusher.push_person_message(SCOPE, query.message_event, 'bot', 'WebSocketAdapter')
    pusher._push_to_webhook.assert_not_awaited()
    assert pusher._inflight_requests == 0
    with pytest.raises(FileNotFoundError):
        await connector.emit_event(_event(query))
    connector.handler.emit_event.assert_not_called()


@pytest.mark.parametrize('edit', [False, True])
async def test_double_view_oversize_skips_download_and_preserves_only_unchanged_components(sample, edit):
    connector, query, original = sample
    original.size = 7 * 1024 * 1024
    object.__setattr__(original, '_dashboard_upload', replace(_UPLOAD, size=original.size))

    async def echo(payload, **kwargs):
        wire = payload['event']
        for view in (wire, wire['message_event']):
            assert view['message_chain'][1]['base64'] == ''
            assert view['message_chain'][2]['base64']
        if edit:
            wire['message_chain'][1]['name'] = 'renamed'
        return {'event_context': json.loads(json.dumps(payload))}

    connector.handler.emit_event = AsyncMock(side_effect=echo)
    result = await connector.emit_event(_event(query))
    connector.ap.artifact_service.read_dashboard_uploads.assert_not_awaited()
    assert result.event.message_event.message_chain[1] is original
    if edit:
        assert not hasattr(result.event.message_chain[1], '_dashboard_upload')
    else:
        assert result.event.message_chain[1] is original


async def test_aggregated_file_with_one_view_still_fits(sample):
    connector, query, original = sample
    # A later message in an aggregate isn't present in the first nested event.
    query.message_event.message_chain = MessageChain([])
    data = b'x' * (7 * 1024 * 1024)
    original.size = len(data)
    upload = replace(_UPLOAD, size=len(data), digest=hashlib.sha256(data).hexdigest())
    object.__setattr__(original, '_dashboard_upload', upload)
    read = connector.ap.artifact_service.read_dashboard_uploads
    read.return_value = {upload.artifact_id: {'metadata': {'digest': upload.digest}, 'content': data}}

    async def echo(payload, **kwargs):
        uri = payload['event']['message_chain'][1]['base64']
        assert base64.b64decode(uri.split(',', 1)[1]) == data
        return {'event_context': payload}

    connector.handler.emit_event = AsyncMock(side_effect=echo)
    result = await connector.emit_event(_event(query))
    assert result.event.message_chain[1] is original
    read.assert_awaited_once_with(upload.context, [upload.artifact_id], cached={})


async def test_same_shape_distinct_uploads_keep_bytes_and_identity(sample, monkeypatch):
    from langbot.pkg.plugin import connector as module

    connector, query, original = sample
    other = File(name=original.name, size=original.size)
    body = b'another'
    upload = replace(_UPLOAD, artifact_id='other-id', digest=hashlib.sha256(body).hexdigest())
    object.__setattr__(other, '_dashboard_upload', upload)
    query.message_chain.append(other)
    # Exercise the same-shape restore queue without allocating two huge files.
    monkeypatch.setattr(module, '_EVENT_INLINE_MEDIA_BUDGET_BYTES', 1)

    async def echo(payload, **kwargs):
        assert not any(item.get('base64') for item in payload['event']['message_chain'])
        return {'event_context': json.loads(json.dumps(payload))}

    connector.handler.emit_event = AsyncMock(side_effect=echo)
    result = await connector.emit_event(_event(query))
    assert result.event.message_chain[1] is original
    assert result.event.message_chain[-1] is other
    connector.ap.artifact_service.read_dashboard_uploads.assert_not_awaited()


async def test_separate_events_share_bytes_but_recheck_grants(sample):
    connector, query, original = sample
    connector.handler.emit_event = AsyncMock(side_effect=lambda payload, **kwargs: {'event_context': payload})
    read = connector.ap.artifact_service.read_dashboard_uploads
    await connector.emit_event(_event(query))
    read.assert_awaited_once_with(_OWNER, [_UPLOAD.artifact_id], cached={})
    read.side_effect = FileNotFoundError
    with pytest.raises(FileNotFoundError):
        await connector.emit_event(_event(query))
    read.assert_awaited_with(_OWNER, [_UPLOAD.artifact_id], cached={_UPLOAD.artifact_id: _BODY})
    connector.handler.emit_event.assert_awaited_once()


async def test_frame_uses_actual_views_and_reads_only_admitted_uploads(sample, monkeypatch):
    from langbot.pkg.plugin import connector as module

    connector, query, original = sample
    other = File(name=original.name, size=original.size)
    body = b'another'
    upload = replace(_UPLOAD, artifact_id='second', digest=hashlib.sha256(body).hexdigest())
    object.__setattr__(other, '_dashboard_upload', upload)
    # The first message appears twice. Only the second fits the remaining budget.
    query.message_event.message_chain = MessageChain([original])
    query.message_chain = MessageChain([original, other])
    monkeypatch.setattr(module, '_EVENT_INLINE_MEDIA_BUDGET_BYTES', len(_URI))
    read = connector.ap.artifact_service.read_dashboard_uploads
    read.return_value = {upload.artifact_id: {'metadata': {'digest': upload.digest}, 'content': body}}

    async def echo(payload, **kwargs):
        event = payload['event']
        assert event['message_event']['message_chain'][0]['base64'] == ''
        assert event['message_chain'][0]['base64'] == ''
        assert base64.b64decode(event['message_chain'][1]['base64'].split(',', 1)[1]) == body
        return {'event_context': json.loads(json.dumps(payload))}

    connector.handler.emit_event = AsyncMock(side_effect=echo)
    result = await connector.emit_event(_event(query))
    read.assert_awaited_once_with(upload.context, [upload.artifact_id], cached={})
    assert result.event.message_chain[0] is original and result.event.message_chain[1] is other


async def test_compat_batch_separates_senders_and_bounds_each_window(sample, monkeypatch):
    from langbot.pkg.agent.runner import dashboard_inputs

    connector, _, _ = sample
    targets = [replace(_UPLOAD, artifact_id=f'key-{i}') for i in range(4)]
    targets[1] = replace(targets[1], context=replace(_OWNER, request_id='another-request'))
    targets[3] = replace(targets[3], context=replace(_OWNER, entitlement_revision=1))
    read = connector.ap.artifact_service.read_dashboard_uploads
    read.side_effect = lambda _, keys, *, cached: {
        key: {'metadata': {'digest': _UPLOAD.digest}, 'content': _BODY} for key in keys
    }
    monkeypatch.setattr(dashboard_inputs, 'MAX_ARTIFACT_BYTES', 2 * len(_BODY))
    try:
        ordered = [targets[i] for i in (0, 1, 0, 2, 3)]
        batches = [
            chunk async for chunk, _ in dashboard_inputs.read_dashboard_uploads(connector.ap.artifact_service, ordered)
        ]
        assert batches == [targets[:2], targets[2:3], targets[3:]]
        assert [(call.args[0].entitlement_revision, call.args[1]) for call in read.await_args_list] == [
            (0, ['key-0', 'key-1']),
            (0, ['key-2']),
            (1, ['key-3']),
        ]
    finally:
        for target in targets:
            target.pending.clear()
