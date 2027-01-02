"""A parent can only transfer explicitly selected files to the same authorized manager."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.agent.runner import file_handoff
from langbot.pkg.agent.runner.handoff import EventHandoff
from langbot.pkg.agent.runner.run_inputs import RunInput
from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.agent.runner.run_context import RunContext

pytestmark = pytest.mark.asyncio


@pytest.fixture
def assignment(monkeypatch):
    caller = RequestContext(
        'core',
        1,
        'request',
        'user-token',
        PrincipalContext(PrincipalType.ACCOUNT, account_uuid='alice'),
        WorkspaceContext('workspace', None, None, frozenset()),
    )
    publication = dict(manager_type='account', manager_id='alice', producer_id='parent', revision=1)
    query = SimpleNamespace(_output_publication=publication)
    state = RunContext.start(query, 'parent-run', ExecutionContext.from_request(caller))
    state.inputs.entries['asset'] = RunInput('asset', None, asset='asset')
    state.inputs.read = AsyncMock(side_effect=AssertionError('an existing asset must never be copied'))
    auth = dict(
        processor_type='agent',
        processor_id='parent',
        workspace_id='workspace',
        available_apis=dict(input_attachments=True, output_reply=True, output_commit=True),
    )
    session = dict(execution_query=query, authorization=auth)
    registry = SimpleNamespace(get=AsyncMock(return_value=session))
    monkeypatch.setattr(file_handoff, 'get_session_registry', lambda: registry)
    grants = {'parent': publication.copy(), 'child': dict(publication, producer_id='child')}
    service = SimpleNamespace(snapshot_for_run=AsyncMock(side_effect=lambda scope, kind, key: grants[key]))
    files = SimpleNamespace(input_metadata=AsyncMock(), read=AsyncMock())
    app = SimpleNamespace(artifact_service=files, artifact_publication_service=service)
    store = SimpleNamespace(get_run_authorization=AsyncMock(return_value={}))
    bridge = EventHandoff(app, SimpleNamespace(journal=SimpleNamespace(_get_run_ledger_store=lambda: store)))
    bridge._authorized_caller = AsyncMock(return_value=caller)
    bridge._binding = AsyncMock(return_value=SimpleNamespace(processor_id='child', processor_type='agent'))
    bridge._accept = AsyncMock(return_value=dict(run_id='child-run', status='queued'))
    step = bridge.from_run(caller, query, 'step')
    return SimpleNamespace(
        step=step, bridge=bridge, caller=caller, query=query, files=files, grants=grants, auth=auth, registry=registry
    )


async def test_saved_asset_uses_owner_check_and_queue_hold(assignment):
    a = assignment
    await a.step.publish_and_submit('child', 'perform', ['asset'])
    a.files.input_metadata.assert_awaited_once_with(a.caller, ['asset'])
    request = a.bridge._accept.await_args.args[4]
    assert request['artifact_ids'] == ['asset'] and request['parent_run_id'] == 'parent-run'
    assert request['publication'] == a.grants['child']
    a.files.input_metadata.side_effect = PermissionError('no longer shared')
    with pytest.raises(PermissionError):
        await a.step.publish_and_submit('child', 'perform', ['asset'])
    a.bridge._accept.assert_awaited_once()


@pytest.mark.parametrize(
    'revocation',
    [
        'manager',
        'recipient',
        'revision',
        'session',
        'workspace',
        'input_attachments',
        'output_reply',
        'output_commit',
        'processor',
    ],
)
async def test_handoff_refuses_before_access_or_dispatch(assignment, revocation):
    a = assignment
    if revocation == 'manager':
        a.query._output_publication = dict(a.grants['parent'], manager_id='other')
    elif revocation == 'recipient':
        a.grants['child']['manager_id'] = 'other'
    elif revocation == 'revision':
        a.grants['parent']['revision'] += 1
    elif revocation == 'workspace':
        a.auth['workspace_id'] = 'other'
    elif revocation == 'session':
        a.registry.get.return_value = None
    elif revocation == 'processor':
        principal = replace(a.caller.principal, run_id='parent-run')
        a.step = a.bridge.from_run(replace(a.caller, principal=principal), a.query, 'step')
    else:
        a.auth['available_apis'][revocation] = False
    with pytest.raises(PermissionError):
        await a.step.publish_and_submit('child', 'perform', ['asset'])
    a.bridge._accept.assert_not_awaited()
    a.files.input_metadata.assert_not_awaited()


@pytest.mark.parametrize('refs', [[], ['asset', 'asset'], ['unknown'], ['asset', None]])
async def test_selection_must_be_explicit_and_bound(assignment, refs):
    with pytest.raises((ValueError, PermissionError)):
        await assignment.step.publish_and_submit('child', 'perform', refs)
    assignment.bridge._accept.assert_not_awaited()


@pytest.mark.parametrize('status, parent', [('running', 'parent-run'), ('completed', 'other-run')])
async def test_collection_requires_terminal_receipt_and_same_parent(assignment, status, parent):
    a = assignment
    a.bridge.receipt = AsyncMock(return_value=dict(run_id='child-run', status=status, output_artifact_ids=['result']))
    a.bridge.store.get_run_authorization.return_value = dict(handoff=dict(parent_run_id=parent))
    with pytest.raises(PermissionError):
        await a.step.collect(['result'])
    a.files.read.assert_not_awaited()


@pytest.mark.parametrize('terminal', ['completed', 'failed', 'timeout', 'cancelled'])
async def test_wait_reconciles_through_receipt_without_replay(assignment, monkeypatch, terminal):
    from langbot.pkg.agent.runner import handoff

    bridge = assignment.bridge
    ended = {'status': terminal, 'run_id': 'original'}
    bridge.receipt = AsyncMock(
        side_effect=[{'status': s} for s in ['created', 'queued', 'claimed', 'running']] + [ended]
    )
    bridge.submit = AsyncMock()
    bridge.cancel = AsyncMock()
    pause = AsyncMock()
    monkeypatch.setattr(handoff, 'asyncio', SimpleNamespace(sleep=pause))
    monkeypatch.setattr(handoff, 'time', SimpleNamespace(time=lambda: 42))
    assert await bridge.wait_for_receipt(assignment.caller, 'stable', 43) == ended
    assert bridge.receipt.await_count == 5
    assert all(call.args == (assignment.caller, 'stable') for call in bridge.receipt.await_args_list)
    assert [call.args[0] for call in pause.await_args_list] == pytest.approx([0.1, 0.15, 0.225, 0.3375])
    bridge.submit.assert_not_awaited()
    bridge.cancel.assert_not_awaited()


async def test_elapsed_wait_permits_final_read_and_never_replays(assignment):
    bridge = assignment.bridge
    bridge.receipt = AsyncMock(side_effect=[{'status': 'running'}, {'status': 'completed'}, PermissionError('revoked')])
    with pytest.raises(TimeoutError, match='confirmed terminal'):
        await bridge.wait_for_receipt(assignment.caller, 'stable', 0)
    assert await bridge.wait_for_receipt(assignment.caller, 'stable', 0) == {'status': 'completed'}
    with pytest.raises(PermissionError, match='revoked'):
        await bridge.wait_for_receipt(assignment.caller, 'stable', 0)
    for invalid in (None, True, float('inf'), float('nan')):
        with pytest.raises(ValueError):
            await bridge.wait_for_receipt(assignment.caller, 'stable', invalid)
    assert bridge.receipt.await_count == 3
