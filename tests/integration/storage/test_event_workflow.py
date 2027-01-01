"""Live saved workflows through HTTP, the execution API and the durable Host ledger."""
# ruff: noqa: F811

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.controller.groups.workflows.workflows import WorkflowsRouterGroup
from langbot.pkg.api.application.workflow_operations import bind
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.apikey import ApiKey
from langbot.pkg.entity.persistence.workflow import Workflow, WorkflowExecution, WorkflowExecutionStep
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.integration.skill.test_persistent_skill_replicas import _close_replica, _data
from tests.integration.storage.test_artifact_management import _key_manager, _pins
from tests.integration.storage.test_artifact_run_inputs import _run_context
from tests.integration.storage.test_artifact_run_outputs import _create
from tests.integration.storage.test_artifacts import (
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_event_handoff import _SCOPES, _bridge, isolated_state  # noqa: F401
from tests.unit_tests.agent import test_orchestrator_integration as fixtures


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures('isolated_state')]
URL = '/api/v1/workflows/reports'


async def _attach(replica, runner):
    bridge = _bridge(replica, runner)
    replica.app.agent_run_orchestrator = SimpleNamespace(handoffs=bridge)
    replica.app.workflow_service = WorkflowService(replica.app)
    await WorkflowsRouterGroup(replica.app, replica.client.app).initialize()
    return bridge


async def _setup(case, action='query', *, loop=False, runner=None):
    owner, headers, _ = await _key_manager(case, scopes=_SCOPES)
    runner = runner or fixtures.FakePluginConnector(
        results=[{'type': 'run.completed', 'data': {'finish_reason': 'stop'}}]
    )
    bridge = await _attach(case.a, runner)
    nodes = [
        {'id': 'start', 'type': 'start', 'config': {'type': 'message'}},
        {
            'id': 'analyze',
            'type': 'call',
            'config': {
                'target_type': 'agent',
                'target_uuid': 'report',
                'deliver': 'dispatch',
                'artifact_ids': '{{ trigger.payload.artifact_ids }}',
            },
        },
        {'id': 'independent', 'type': 'transform', 'config': {'mode': 'number', 'input': '42'}},
        {
            'id': 'check',
            'type': 'agent_receipt',
            'config': {'action': action, 'request_id': '{{ analyze.request_id }}'},
        },
    ]
    edges = [
        {'from': 'start', 'to': 'analyze'},
        {'from': 'analyze', 'to': 'independent'},
        {'from': 'independent', 'to': 'check'},
    ]
    if loop:
        nodes.append({'id': 'each', 'type': 'loop', 'config': {'items': ['a', 'b']}})
        edges[0] = {'from': 'start', 'to': 'each'}
        edges.append({'from': 'each', 'branch': 'each', 'to': 'analyze'})
    async with case.a.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
        await uow.execute(
            sa.insert(Agent).values(
                uuid='report',
                name='Report',
                workspace_uuid=owner.workspace_uuid,
                config={},
            )
        )
        await uow.execute(
            sa.insert(Workflow).values(
                uuid='reports',
                name='Reports',
                workspace_uuid=owner.workspace_uuid,
                graph=dict(nodes=nodes, edges=edges),
            )
        )
    return owner, headers, runner, bridge


async def _details(replica, headers, execution):
    result = await _data(await replica.client.get(f'{URL}/executions/{execution}', headers=headers))
    return result['execution']['steps']


def _receipt_url(execution, seq):
    return f'{URL}/executions/{execution}/steps/{seq}/receipt'


async def _receipt(replica, headers, execution, seq):
    return await _data(await replica.client.get(_receipt_url(execution, seq), headers=headers))


async def test_running_agent_does_not_block_independent_step_after_timeout(artifact_replicas, monkeypatch):
    case = artifact_replicas
    started, finish = asyncio.Event(), asyncio.Event()

    class SlowRunner(fixtures.FakePluginConnector):
        async def run_runner(self, **kwargs):
            started.set()
            await finish.wait()
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    _, headers, _, bridge = await _setup(case, runner=SlowRunner())
    submit = bridge.submit
    workers = []

    async def timeout(*args, **kwargs):
        await submit(*args, **kwargs)
        workers.append(asyncio.create_task(bridge.process_next(case.a.context)))
        await asyncio.wait_for(started.wait(), 10)
        raise TimeoutError

    monkeypatch.setattr(bridge, 'submit', timeout)
    try:
        result = await _data(
            await asyncio.wait_for(
                case.a.client.post(URL + '/run', headers=headers, json={'text': 'Analyze'}),
                timeout=15,
            )
        )
        assert result['status'] == 'completed', result
        steps = await _details(case.a, headers, result['execution_uuid'])
        receipt = await _receipt(case.a, headers, result['execution_uuid'], steps[1]['seq'])
        assert receipt['status'] == 'running'
        assert steps[2]['node_id'] == 'independent' and steps[2]['status'] == 'completed'
        assert len(workers) == 1 and not workers[0].done()
    finally:
        finish.set()
        await asyncio.gather(*workers)


async def test_crash_after_acceptance_before_receipt(artifact_replicas, monkeypatch):
    case = artifact_replicas
    owner, headers, runner, bridge = await _setup(case)
    accepted = []
    submit = bridge.submit

    class SimulatedCrash(BaseException):
        pass

    async def lose_response(*args, **kwargs):
        # An independent Core must see the checkpoint before acceptance, not just after graph completion.
        async with case.b.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
            checkpoint = (await uow.execute(sa.select(WorkflowExecutionStep.agent_dispatch))).scalar_one()
            assert checkpoint['request_id'] == args[1]
        accepted.append(await submit(*args, **kwargs))
        raise SimulatedCrash

    monkeypatch.setattr(bridge, 'submit', lose_response)
    with pytest.raises(SimulatedCrash):
        await case.a.app.application_api.execute('workflow.run', owner, {'workflow_uuid': 'reports', 'text': 'Analyze'})
    await _close_replica(case.a)
    case.a = await case.create('lost-acceptance')
    restarted = await _attach(case.a, runner)
    history = await _data(await case.a.client.get(URL + '/executions', headers=headers))
    assert history['total'] == 1 and history['executions'][0]['status'] == 'running'
    execution = history['executions'][0]['uuid']
    assert len(accepted) == 1
    steps = await _details(case.a, headers, execution)
    assert len(steps) == 1 and steps[0]['node_id'] == 'analyze' and not steps[0]['outputs']
    seq = steps[0]['seq']
    for _ in range(2):
        receipt = await _receipt(case.a, headers, execution, seq)
        assert receipt['run_id'] == accepted[0]['run_id']
    assert await restarted.process_next(case.a.context)
    assert not await restarted.process_next(case.a.context)
    final = await _receipt(case.a, headers, execution, seq)
    assert final['status'] == 'completed' and final['run_id'] == accepted[0]['run_id']
    # A crashed graph is never resumed. Stale-run cleanup only changes the parent.
    async with case.a.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
        await uow.execute(
            sa.update(WorkflowExecution)
            .where(WorkflowExecution.uuid == execution)
            .values(started_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=26))
        )
    assert await case.a.app.workflow_service.fail_stale_runs(owner) == 1
    history = await _data(await case.a.client.get(URL + '/executions', headers=headers))
    assert history['executions'][0]['status'] == 'failed'
    assert await _details(case.a, headers, execution) == steps
    assert await _receipt(case.a, headers, execution, seq) == final
    assert len(runner.calls) == 1


async def test_test_modes_never_dispatch_and_live_route_rejects_drafts(artifact_replicas):
    case = artifact_replicas
    _, headers, runner, bridge = await _setup(case)
    for simulate in (True, False):
        result = await _data(
            await case.a.client.post(
                URL + '/test',
                headers=headers,
                json={'text': 'Analyze', 'simulate': simulate},
            )
        )
        assert result['status'] == 'completed', result
        assert result['steps'][1]['outputs']['status'] == 'simulated'
    for extra in ({'graph': {}}, {'sender_id': 'admin'}, {'simulate': False}):
        response = await case.a.client.post(URL + '/run', headers=headers, json={'text': 'Analyze', **extra})
        assert response.status_code == 400
    assert not await bridge.process_next(case.a.context) and not runner.calls


async def test_step_continues_before_runner_and_rechecks_owner_after_restart(artifact_replicas):
    case = artifact_replicas
    owner, headers, runner, bridge = await _setup(case)
    _, other_headers, _ = await _key_manager(case, scopes=_SCOPES)
    source = (await case.a.app.artifact_service.create(owner, 'sales.csv', b'sales'))['id']
    result = await _data(
        await case.a.client.post(
            URL + '/run',
            headers=headers,
            json={'text': 'Analyze', 'artifact_ids': [source]},
        )
    )
    assert result['status'] == 'completed', result
    execution = result['execution_uuid']
    steps = await _details(case.a, headers, execution)
    assert [s['node_id'] for s in steps] == ['start', 'analyze', 'independent', 'check']
    assert all(s['status'] == 'completed' for s in steps)
    seq = steps[1]['seq']
    queued = await _receipt(case.a, headers, execution, seq)
    assert queued['status'] == 'queued' and not runner.calls
    assert any(pin['holder_id'] == queued['run_id'] for pin in await _pins(case, source))
    await _close_replica(case.a)
    case.a = await case.create('restarted-workflow')
    published = []

    class Report(fixtures.FakePluginConnector):
        async def run_runner(self, *, context, **kwargs):
            assert context['run_id'] == queued['run_id']
            run = _run_context(case, context['run_id'])
            output = await _create(case, run, 'report.csv')
            await _create(case, run, 'draft.csv')
            await case.a.app.artifact_service.commit_run_outputs(run, [output['id']], manager_context=owner)
            published.append(output['id'])
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    restarted = await _attach(case.a, Report())
    assert await restarted.process_next(case.a.context)
    assert not await restarted.process_next(case.a.context)
    assert len(published) == 1
    for _ in range(2):
        done = await _receipt(case.a, headers, execution, seq)
        assert done == {**queued, 'status': 'completed', 'output_artifact_ids': published}
    for viewer in (headers, other_headers, case.headers):
        public = await _details(case.a, viewer, execution)
        assert all(not step['outputs'] and 'agent_dispatch' not in step for step in public)
        assert published[0] not in str(public) and source not in str(public)
    url = _receipt_url(execution, seq)
    assert (await case.a.client.get(url, headers=other_headers)).status_code == 404
    assert (await case.a.client.get(url, headers=case.headers)).status_code in (401, 403)
    for missing in (url.replace('/reports/', '/other/'), _receipt_url(execution, steps[2]['seq'])):
        assert (await case.a.client.get(missing, headers=headers)).status_code == 404


async def test_loop_rerun_and_cancel(artifact_replicas):
    case = artifact_replicas
    _, headers, runner, bridge = await _setup(case, 'cancel', loop=True)
    ids = set()
    for _ in range(2):
        result = await _data(await case.a.client.post(URL + '/run', headers=headers, json={'text': 'Analyze'}))
        assert result['status'] == 'completed', result
        steps = await _details(case.a, headers, result['execution_uuid'])
        receipts = [
            await _receipt(case.a, headers, result['execution_uuid'], s['seq'])
            for s in steps
            if s['node_id'] == 'analyze'
        ]
        assert len(receipts) == 2 and all(r['status'] == 'cancelled' for r in receipts)
        ids.update(r['run_id'] for r in receipts)
    assert len(ids) == 4 and not await bridge.process_next(case.a.context) and not runner.calls


async def test_same_occurrence_reconciles_but_changed_input_and_foreign_receipts_fail(artifact_replicas):
    case = artifact_replicas
    owner, headers, runner, bridge = await _setup(case)
    result = await _data(await case.a.client.post(URL + '/run', headers=headers, json={'text': 'Analyze'}))
    execution = result['execution_uuid']
    original = await _receipt(case.a, headers, execution, 2)
    runtime = WorkflowRuntime(ExecutionContext.from_request(owner), workflow_uuid='reports', run_id=execution)
    bind(case.a.app, runtime)
    call = dict(seq=2, step_id='analyze', loop_path=[], text='Analyze', target_uuid='report', artifact_ids=[])
    with pytest.raises(PermissionError):
        await runtime.api('dispatch_agent', call, {})
    runtime.agent_caller = owner
    retry = await runtime.api('dispatch_agent', call, {})
    assert retry['run_id'] == original['run_id']
    with pytest.raises(ValueError, match='original call'):
        await runtime.api('dispatch_agent', {**call, 'text': 'Changed'}, {})
    with pytest.raises(ValueError, match='Unknown Agent request'):
        await runtime.api('agent_receipt', {'request_id': 'other', 'action': 'cancel'}, {})
    assert await bridge.process_next(case.a.context)
    assert not await bridge.process_next(case.a.context) and len(runner.calls) == 1
    receipt = await runtime.api('agent_receipt', {'request_id': original['request_id'], 'action': 'query'}, {})
    assert receipt['status'] == 'completed'


async def test_uncertain_dispatch_is_not_replayed(artifact_replicas, monkeypatch):
    case = artifact_replicas
    _, headers, runner, bridge = await _setup(case)
    attempts = []

    async def disconnected(caller, request_id, *args, **kwargs):
        attempts.append(request_id)
        raise ConnectionError

    monkeypatch.setattr(bridge, 'submit', disconnected)
    result = await _data(await case.a.client.post(URL + '/run', headers=headers, json={'text': 'Analyze'}))
    assert result['status'] == 'failed'
    for _ in range(2):
        receipt = await _receipt(case.a, headers, result['execution_uuid'], 2)
        assert receipt == {'status': 'unknown', 'request_id': attempts[0]}
    assert len(attempts) == 1 and not runner.calls


async def test_view_only_key_keeps_history_after_downgrade(artifact_replicas, monkeypatch):
    case = artifact_replicas
    owner, headers, _, bridge = await _setup(case)
    result = await _data(await case.a.client.post(URL + '/run', headers=headers, json={'text': 'Private input'}))
    execution = result['execution_uuid']

    async def unreachable(*args, **kwargs):
        pytest.fail('Reading workflow history must not contact the Host')

    monkeypatch.setattr(bridge, 'receipt', unreachable)
    original = await _details(case.a, headers, execution)
    async with case.a.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
        await uow.execute(
            sa.update(ApiKey).where(ApiKey.uuid == owner.principal.api_key_uuid).values(scopes=['resource.view'])
        )
    steps = await _details(case.a, headers, execution)
    assert steps == original
    assert [step['node_id'] for step in steps] == ['start', 'analyze', 'independent', 'check']
    assert all(not step['inputs'] and not step['outputs'] and 'agent_dispatch' not in step for step in steps)
    assert (await case.a.client.get(_receipt_url(execution, steps[1]['seq']), headers=headers)).status_code == 403


async def test_revoke_before_claim_and_deny_other_principals(artifact_replicas):
    case = artifact_replicas
    caller, headers, runner, bridge = await _setup(case)
    _, limited, _ = await _key_manager(case)
    for denied in (limited, case.headers):
        response = await case.a.client.post(URL + '/run', headers=denied, json={'text': 'Analyze'})
        assert response.status_code in (401, 403)
    source = (await case.a.app.artifact_service.create(caller, 'a.csv', b'a'))['id']
    pins = await _pins(case, source)
    result = await _data(
        await case.a.client.post(
            URL + '/run',
            headers=headers,
            json={'text': 'Analyze', 'artifact_ids': [source]},
        )
    )
    assert result['status'] == 'completed', result
    assert len(await _pins(case, source)) == len(pins) + 1
    async with case.a.app.persistence_mgr.tenant_uow(caller.workspace_uuid) as uow:
        await uow.execute(
            sa.update(ApiKey).where(ApiKey.uuid == caller.principal.api_key_uuid).values(status='revoked')
        )
    assert await bridge.process_next(case.a.context)
    assert not runner.calls and await _pins(case, source) == pins
    assert (await case.a.client.get(_receipt_url(result['execution_uuid'], 2), headers=headers)).status_code in (
        401,
        403,
    )
    assert (await case.a.client.get(URL + '/executions/' + result['execution_uuid'], headers=headers)).status_code in (
        401,
        403,
    )
