"""Independent lease, authorization, loop and terminal-state checks for durable Workflow steps."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot_plugin.api.entities.builtin.platform.events import MessageReceivedEvent
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.workflow import Workflow, WorkflowExecution, WorkflowExecutionStep
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.workflow import checkpoint, delegation
from langbot.pkg.workflow.agents import occurrence_request_id
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.unit_tests.workflow.test_delegation_config import flow

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def app(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "ledger.db"}')
    db = PersistenceManager(SimpleNamespace())
    db.db = SimpleNamespace(get_engine=lambda: engine)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: Base.metadata.create_all(
                    c, tables=[Workflow.__table__, WorkflowExecution.__table__, WorkflowExecutionStep.__table__]
                )
            )
        yield SimpleNamespace(persistence_mgr=db)
    finally:
        await engine.dispose()


def live(app, *, resume=None):
    event = MessageReceivedEvent(
        adapter_name='lark-omni',
        chat_id='team',
        chat_type='group',
        sender={'id': 'sender1'},
        message_id='order',
        timestamp=103,
    )
    context = ExecutionContext('instance', 'workspace', 1, bot_uuid='inbox')
    runtime = WorkflowRuntime(
        context,
        delivery={'_platform_event': event, '_delivery_adapter': None},
        session_id='group_team',
        workflow_uuid='flow',
        resume=resume,
        source_bot=SimpleNamespace(bot_entity=SimpleNamespace(config_revision='b1')),
    )
    runtime.run_id = checkpoint.identity(runtime, 'flow')
    runtime.checkpoint = checkpoint.Checkpoint(app, runtime, dict(graph=flow(), config_revision='r1'), [])
    return runtime


async def create(runtime):
    values = dict(
        uuid=runtime.run_id,
        workspace_uuid='workspace',
        workflow_uuid='flow',
        status='running',
        trigger='message',
        input_text='order',
        session_id='group_team',
        bot_uuid='inbox',
        started_at=checkpoint.now(),
    )
    return await runtime.checkpoint.start(values)


async def abandon(app, runtime):
    await app.persistence_mgr.execute_async(
        sa.update(WorkflowExecution)
        .where(WorkflowExecution.uuid == runtime.run_id)
        .values(lease_until=checkpoint.now() - timedelta(seconds=1))
    )


async def test_one_recovery_owner_and_no_late_writes(app):
    runtime = live(app)
    assert await create(runtime)
    assert not await create(live(app))
    record = runtime.checkpoint
    previous = dict(
        seq=1,
        node_id='start',
        node_name='start',
        node_type='start',
        inputs={},
        outputs={'value': 2},
        status='completed',
        error=None,
        started_at=checkpoint.now(),
        finished_at=checkpoint.now(),
    )
    frame = {'id': 'loop', 'step_ids': {'start'}, 'index': 1, 'items': ['A', 'B'], 'results': []}
    await record.before(
        'job',
        'dispatch_agent',
        [previous],
        [frame],
        {'settings': {'secret': 'private'}, 'start': {'value': 2}},
        {'run': {'sum': 4}},
    )
    await record.save('ready')
    assert await checkpoint.claim(app, 'workspace', ['inbox']) is None
    await abandon(app, runtime)
    assert await checkpoint.claim(app, 'other', ['inbox']) is None
    assert await checkpoint.claim(app, 'workspace', ['other']) is None
    rows = await asyncio.gather(*(checkpoint.claim(app, 'workspace', ['inbox']) for _ in range(2)))
    [row] = [r for r in rows if r]
    assert 'private' not in str(row['continuation'])
    with pytest.raises(PermissionError):
        await record.finish({'status': 'completed'}, [])
    with pytest.raises(PermissionError):
        await record.save('sending')
    takeover = live(app, resume=(row['lease_token'], row['continuation']))
    assert await create(takeover)
    restored = takeover.checkpoint
    memory, results, steps, loops = {}, {}, [], []
    assert restored.restore(results, memory, steps, loops) == 'job'
    assert memory['run'] == {'sum': 4} and steps[0]['outputs'] == {'value': 2} and loops == [frame]
    assert occurrence_request_id(runtime, '2') == occurrence_request_id(takeover, '2')
    assert occurrence_request_id(runtime, '2') != occurrence_request_id(takeover, '3')
    await restored.finish({'status': 'completed'}, [{}])
    assert not await create(live(app))
    row = (await app.persistence_mgr.execute_async(sa.select(WorkflowExecution.__table__))).mappings().one()
    assert row['status'] == 'completed' and row['continuation'] is None and row['lease_token'] is None
    assert (await app.persistence_mgr.execute_async(sa.select(WorkflowExecutionStep.seq))).scalars().all() == [1]


async def test_never_replay_ambiguous_non_agent_side_effect(app):
    runtime = live(app)
    assert await create(runtime)
    runtime.checkpoint.data['seq'] = 1
    await runtime.checkpoint.before('charge', 'http', [], [], {}, {'run': {}})
    await abandon(app, runtime)
    row = await checkpoint.claim(app, 'workspace', ['inbox'])
    bot = SimpleNamespace(workspace_uuid='workspace', ap=app, resume_workflow=AsyncMock())
    await checkpoint.recover_one(bot, row)
    bot.resume_workflow.assert_not_called()
    assert (await app.persistence_mgr.execute_async(sa.select(WorkflowExecution.status))).scalar_one() == 'failed'


async def test_checkpoint_rejects_credential_and_oversized_state():
    for data in ({'text': 'a sensitive-value'}, {'v': '大' * 400000}):
        with pytest.raises(ValueError):
            checkpoint._private_copy(data, ['sensitive-value'])


@pytest.mark.parametrize('test,simulate', [(True, False), (False, True)])
async def test_preview_has_no_real_side_effect(test, simulate):
    runtime = SimpleNamespace(test=test, simulate=simulate)
    for kind in ('dispatch_agent', 'agent_receipt'):
        result = await delegation.run(kind, {}, {}, None, runtime, 'job')
        assert result['status'] == 'simulated' and not result['run_id']


@pytest.mark.parametrize(
    'action,status', [('check', 'queued'), ('cancel', 'cancelled'), ('wait', 'failed'), ('wait', 'timeout')]
)
async def test_receipt_only_uses_saved_dispatch_and_distinguishes_outcomes(action, status, monkeypatch):
    value = dict(run_id='run', status=status, output_artifact_ids=[])
    handoffs = SimpleNamespace(
        receipt=AsyncMock(return_value=value), cancel=AsyncMock(), wait_for_receipt=AsyncMock(return_value=value)
    )
    ap = SimpleNamespace(agent_run_orchestrator=SimpleNamespace(handoffs=handoffs))
    runtime = live(SimpleNamespace(persistence_mgr=None))
    runtime.checkpoint.data.update(
        cursor='receipt', phase='ready', assignments={'job': dict(request_id='saved', policy={}, deadline=123)}
    )
    runtime.checkpoint.receipts['receipt'] = {'dispatch_id': 'job', 'action': action}
    monkeypatch.setattr(delegation, 'authorize', AsyncMock(return_value=('manager', {})))
    result = await delegation.run('agent_receipt', {'request_id': 'forged'}, {}, ap, runtime, 'receipt')
    assert result['status'] == status and result['request_id'] == 'saved' and result['delivery'] == 'none'
    if action == 'cancel':
        handoffs.cancel.assert_awaited_once_with('manager', 'saved')
    else:
        handoffs.cancel.assert_not_called()
    if action == 'wait':
        handoffs.wait_for_receipt.assert_awaited_once()
    else:
        handoffs.receipt.assert_awaited_once_with('manager', 'saved')


@pytest.mark.parametrize(
    'change',
    [
        'none',
        'sender',
        'bot',
        'chat',
        'target',
        'revision',
        'approved_graph',
        'target_config',
        'publication',
        'membership',
    ],
)
async def test_reconciled_assignment_checks_saved_authority_before_reading(app, change):
    from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext

    caller = RequestContext(
        'instance',
        1,
        'request',
        'account',
        PrincipalContext(PrincipalType.ACCOUNT, account_uuid='manager'),
        WorkspaceContext(
            'workspace', None, 'owner', frozenset({'resource.view', 'resource.manage', 'runtime.operate'})
        ),
    )
    grant = dict(manager_type='account', manager_id='manager', revision=1)
    config = {'allowed_tools': ['report']}
    app.agent_service = SimpleNamespace(get_agent=AsyncMock(return_value={'config': config}))
    app.artifact_service = SimpleNamespace(resolve_owner=AsyncMock(return_value=caller))
    app.artifact_publication_service = SimpleNamespace(snapshot_for_run=AsyncMock(return_value=grant))
    bridge = SimpleNamespace(
        _binding=AsyncMock(return_value=SimpleNamespace(model_dump=lambda **kw: {'agent_id': 'worker'})),
        _authorized_caller=AsyncMock(return_value=caller),
    )
    app.agent_run_orchestrator = SimpleNamespace(handoffs=bridge)
    graph = flow()
    approval = await delegation.approve(app, caller, graph)
    if change == 'approved_graph':
        graph['nodes'][1]['config']['text'] = 'substituted task'
    await app.persistence_mgr.execute_async(
        sa.insert(Workflow).values(
            uuid='flow',
            workspace_uuid='workspace',
            config_revision='r1',
            name='Report',
            graph=graph,
            delegation_approval=approval,
        )
    )
    policy = dict(
        workflow='flow', revision='r1', node='job', target='worker', bot='inbox', sender='sender1', chat='group:team'
    )
    if change in policy:
        policy[change] = 'other'
    elif change == 'target_config':
        config['allowed_tools'].append('other')
    elif change == 'publication':
        grant['revision'] += 1
    elif change == 'membership':
        app.artifact_service.resolve_owner.side_effect = PermissionError('membership revoked')
    scope = live(app).execution_context
    if change == 'none':
        manager, snapshot = await delegation.authorize(app, scope, policy)
        assert manager is caller and snapshot['publication'] == grant
    else:
        with pytest.raises(PermissionError):
            await delegation.authorize(app, scope, policy)


async def test_incomplete_import_never_keeps_approval():
    graph = flow()
    graph['nodes'][1]['config']['allowed_senders'] = ''
    assert await delegation.approve(None, None, graph) is None
