"""End-to-end Host dispatch using real ledgers, input holds and two independent Core instances."""
# ruff: noqa: F811

import asyncio
from dataclasses import replace
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from langbot.pkg.agent.runner.handoff import EventHandoff
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.persistent_state_store import reset_persistent_state_store
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.api.authz import PermissionDeniedError
from langbot.pkg.api.http.service.agent import AgentService
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.apikey import ApiKey
from tests.integration.skill.test_persistent_skill_replicas import _close_replica
from tests.integration.storage.test_artifact_management import _key_manager, _pins
from tests.integration.storage.test_artifact_run_inputs import _run_context
from tests.integration.storage.test_artifact_run_outputs import _BODY, _create, _end_run, _start_run
from tests.integration.storage.test_plugin_artifacts import OPERATIONS, plugin_context
from tests.integration.storage.test_artifacts import (
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.unit_tests.agent import test_orchestrator_integration as fixtures


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
_SCOPES = ('resource.view', 'resource.manage', 'runtime.operate')
_DELEGATE = OPERATIONS | {
    'agent.list',
    'agent.delegation.submit',
    'agent.delegation.receipt',
    'agent.delegation.cancel',
}


@pytest.fixture(autouse=True)
def isolated_state():
    reset_persistent_state_store()
    yield
    reset_persistent_state_store()


def _bridge(replica, runner):
    host = fixtures.FakeApplication(runner, replica.engine)
    host.artifact_service = replica.app.artifact_service
    config = {'runner': {'id': fixtures.RUNNER_ID}, 'runner_config': {fixtures.RUNNER_ID: {}}}
    replica.app.agent_service = SimpleNamespace(get_agent=AsyncMock(return_value={'kind': 'agent', 'config': config}))
    registry = SimpleNamespace(get=AsyncMock(return_value=fixtures.make_descriptor()))
    return EventHandoff(replica.app, AgentRunOrchestrator(host, registry))


async def test_plugin_assignment_replays_once_and_delivers_only_published_files(artifact_replicas):
    case = artifact_replicas
    sender = await plugin_context(case, operations=_DELEGATE)
    other = await plugin_context(case, 'other', _DELEGATE)
    files = case.a.app.artifact_service
    published = []
    consumed = []

    class Producer(fixtures.FakePluginConnector):
        async def run_runner(self, *, context, **kwargs):
            run = _run_context(case, context['run_id'])
            session = await fixtures.get_session_registry().get(context['run_id'])
            output = (await _create(case, run, 'source.csv'))['id']
            await files.commit_run_outputs(run, [output], publication=session['execution_query']._output_publication)
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    producer = _bridge(case.a, Producer())
    await producer.delegate(sender, 'parent', dict(agent_uuid='report', prompt_template='Write', private_files=True))
    assert await producer.process_next(case.a.context)
    parent = await producer.delegation_receipt(sender, 'parent')
    assert parent['status'] == 'completed'
    (source,) = parent['output_artifact_ids']

    class Reporter(fixtures.FakePluginConnector):
        async def run_runner(self, *, context, **kwargs):
            run = _run_context(case, context['run_id'])
            consumed.append((await files.read_bound_run_inputs(run, [source]))[source]['content'])
            session = await fixtures.get_session_registry().get(context['run_id'])
            publication = session['execution_query']._output_publication
            selected = (await _create(case, run))['id']
            await _create(case, run, 'draft.csv')
            foreign = (await _create(case, run, 'foreign.csv'))['id']
            await files.commit_run_outputs(run, [foreign], manager_context=case.context)
            await files.commit_run_outputs(run, [selected], publication=publication)
            published.append(selected)
            content = [
                {'type': 'text', 'text': 'rea'},
                {'type': 'file', 'text': 'not a reply'},
                {'type': 'text', 'text': 'dy'},
            ]
            yield {'type': 'message.completed', 'data': {'message': {'role': 'assistant', 'content': content}}}
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    first, second = (_bridge(replica, Reporter()) for replica in (case.a, case.b))
    action = dict(type='agent', agent_uuid='report', prompt_template='Read', artifact_ids=[source])
    with pytest.raises(FileNotFoundError):
        await first.delegate(other, 'key', action)
    with pytest.raises(PermissionDeniedError):
        await first.delegate(replace(sender, principal=replace(sender.principal, run_id='foreign')), 'key', action)
    with pytest.raises(PermissionError):
        await first.submit(sender, 'key', 'report', 'Run', source='api')
    foreign_workspace = replace(sender, workspace=replace(sender.workspace, workspace_uuid='another'))
    with pytest.raises(PermissionError):
        await first.delegate(foreign_workspace, 'key', action)
    with pytest.raises(ValueError):
        await first.delegate(sender, 'key', {**action, 'sandbox_scope': 'shared'})
    a, b = await asyncio.gather(first.delegate(sender, 'key', action), second.delegate(sender, 'key', action))
    assert a == b and a['status'] == 'queued'
    await files.release(sender, source)
    assert [p['holder_id'] for p in await _pins(case, source)] == [a['run_id']]
    with pytest.raises(ValueError):
        await second.delegate(sender, 'key', {**action, 'prompt_template': 'different'})
    with pytest.raises(ValueError):
        await second.delegate(sender, 'key', action, timeout_seconds=900)
    await _close_replica(case.b)
    case.b = await case.create('restarted-plugin')
    worker = _bridge(case.b, Reporter())
    assert await worker.process_next(case.b.context)
    receipt = await first.delegation_receipt(sender, 'key')
    assert receipt['status'] == 'completed' and receipt['result_summary'] == 'ready', receipt
    assert receipt['output_artifact_ids'] == published and len(published) == 1
    assert (await files.read(sender, published[0]))['content'] == _BODY
    restricted = replace(sender, allowed_operation_ids=_DELEGATE - {'artifact.read'})
    hidden = await first.delegation_receipt(restricted, 'key')
    assert hidden['status'] == 'completed' and hidden['result_withheld']
    assert not hidden['result_summary'] and not hidden['output_artifact_ids']
    assert (await worker.delegate(sender, 'key', action))['run_id'] == a['run_id']
    assert not await worker.process_next(case.b.context)
    assert consumed == [_BODY] and not await _pins(case, source)
    assert await worker.store.get_public_run(a['run_id']) is None
    for key in ('key', a['run_id']):
        with pytest.raises(FileNotFoundError):
            await worker.delegation_receipt(other, key, cancel=True)
    with pytest.raises(FileNotFoundError):
        await files.read(other, published[0])
    await files.release(sender, published[0])
    assert not await _pins(case, published[0])


async def test_delegation_custom_lifetime_and_reply_budget(artifact_replicas):
    case = artifact_replicas
    sender = await plugin_context(case, operations=_DELEGATE - OPERATIONS)
    runner = fixtures.FakePluginConnector()
    bridge = _bridge(case.a, runner)
    action = dict(agent_uuid='writer', prompt_template='Write')
    for invalid in (0, True, 86401):
        with pytest.raises(ValueError):
            await bridge.delegate(sender, 'key', action, timeout_seconds=invalid)
    for size in (5000, 20001):
        message = {'role': 'assistant', 'content': 'a' * size}
        runner.results = [{'type': 'run.completed', 'data': {'message': message, 'finish_reason': 'stop'}}]
        key = str(size)
        receipt = await bridge.delegate(sender, key, action, timeout_seconds=600)
        row = await bridge.store.get_run(receipt['run_id'])
        assert 599 <= row['deadline_at'] - row['created_at'] <= 601
        assert await bridge.process_next(case.a.context)
        result = await bridge.delegation_receipt(sender, key)
        assert result['status'] == 'completed' and result['result_summary'] == message['content'][:20_000]
        assert result['truncated'] is (size > 20_000)
    assert len(runner.calls) == 2


@pytest.mark.parametrize('stop', ['cancel', 'expire', 'revoke'])
async def test_plugin_dispatch_rechecks_grants_and_releases_inputs(artifact_replicas, stop):
    case = artifact_replicas
    sender = await plugin_context(case, operations=_DELEGATE)
    runner = fixtures.FakePluginConnector()
    bridge = _bridge(case.a, runner)
    app = case.a.app
    app.agent_run_orchestrator = SimpleNamespace(handoffs=bridge)
    app.agent_service = AgentService(app)
    app.agent_service.get_agent = AsyncMock(
        return_value={
            'kind': 'agent',
            'config': {'runner': {'id': fixtures.RUNNER_ID}, 'runner_config': {fixtures.RUNNER_ID: {}}},
        }
    )
    key = (await app.artifact_service.create(sender, 'note.txt', b'input'))['id']
    payload = {'request_id': 'attempt'}
    action = dict(type='agent', agent_uuid='report', prompt_template='Read', artifact_ids=[key])
    receipt = await app.application_api.execute('agent.delegation.submit', sender, {**payload, 'action_spec': action})
    assert receipt['status'] == 'queued' and len(await _pins(case, key)) == 1
    if stop == 'cancel':
        restricted = replace(sender, allowed_operation_ids=_DELEGATE - {'artifact.read'})
        cancelled = await app.application_api.execute('agent.delegation.cancel', restricted, payload)
        assert cancelled['status'] == 'cancelled' and cancelled['result_withheld']
    else:
        async with app.persistence_mgr.tenant_uow(sender.workspace_uuid) as uow:
            if stop == 'expire':
                await uow.execute(
                    sa.update(AgentRun)
                    .where(AgentRun.run_id == receipt['run_id'])
                    .values(deadline_at=dt.datetime(2000, 1, 1))
                )
            else:
                await uow.execute(
                    sa.update(PluginSetting)
                    .where(PluginSetting.installation_uuid == sender.principal.installation_uuid)
                    .values(permission_grants={'workspace_operations': [], 'capabilities': []})
                )
        assert await bridge.process_next(case.a.context)
    assert not runner.calls and not await _pins(case, key)
    if stop == 'revoke':
        with pytest.raises(PermissionDeniedError):
            await bridge.delegation_receipt(sender, 'attempt')
        assert (await bridge.store.get_run(receipt['run_id']))['status'] == 'failed'
    else:
        result = await app.application_api.execute('agent.delegation.receipt', sender, payload)
        assert result['status'] == ('timeout' if stop == 'expire' else 'cancelled')
        assert not result['result_summary'] and not result['output_artifact_ids']


async def test_parent_can_end_before_restart_and_published_receipt_survives_lost_reply(artifact_replicas):
    case = artifact_replicas
    owner = case.context
    foreign, _, _ = await _key_manager(case, scopes=_SCOPES)
    parent = await _start_run(case)
    source = (await _create(case, parent, 'sales.csv'))['id']
    files = case.a.app.artifact_service
    await files.commit_run_outputs(parent, [source], manager_context=owner)
    args = (owner, 'request-1', 'report', 'Summarize')
    options = dict(source='api', artifact_ids=[source], ttl_seconds=300)
    runner = fixtures.FakePluginConnector()
    first, second = (_bridge(replica, runner) for replica in (case.a, case.b))
    a, b = await asyncio.gather(first.submit(*args, **options), second.submit(*args, **options))
    assert a['status'] == b['status'] == 'queued'
    assert a['run_id'] == b['run_id'] and not runner.calls
    with pytest.raises(ValueError):
        await first.submit(*args[:-1], 'Different request', **options)
    with pytest.raises(FileNotFoundError):
        await second.receipt(foreign, 'request-1')
    with pytest.raises(FileNotFoundError):
        await second.cancel(foreign, 'request-1')
    await files.release(owner, source)
    await _end_run(case, parent)
    assert [pin['holder_id'] for pin in await _pins(case, source)] == [a['run_id']]
    await _close_replica(case.a)
    await _close_replica(case.b)
    case.a = await case.create('restarted-handoff')
    files = case.a.app.artifact_service
    published = []
    consumed = []

    class ReportingRunner(fixtures.FakePluginConnector):
        async def run_runner(self, *, context, **kwargs):
            run = _run_context(case, context['run_id'])
            consumed.append((context['run_id'], (await files.read_bound_run_inputs(run, [source]))[source]['content']))
            output = (await _create(case, run, 'result.csv'))['id']
            await _create(case, run, 'draft.csv')
            other = (await _create(case, run, 'other.csv'))['id']
            await files.commit_run_outputs(run, [other], manager_context=foreign)
            await files.commit_run_outputs(run, [output], manager_context=owner)
            published.append(output)
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    bridge = _bridge(case.a, ReportingRunner())
    assert (await bridge.submit(*args, **options))['run_id'] == a['run_id']
    assert await bridge.process_next(case.a.context)
    assert not await bridge.process_next(case.a.context)
    assert consumed == [(a['run_id'], _BODY)]
    assert not await _pins(case, source)
    assert len(published) == 1
    # The caller never receives a callback and reconstructs the result from a new pool.
    case.b = await case.create('receipt-reader')
    reader = _bridge(case.b, runner)
    receipt = await reader.receipt(owner, 'request-1')
    assert receipt['status'] == 'completed' and receipt['run_id'] == a['run_id']
    assert receipt['output_artifact_ids'] == published
    assert (await case.b.app.artifact_service.read(owner, published[0]))['content'] == _BODY
    assert await reader.receipt(owner, 'request-1') == receipt
    assert (await reader.submit(*args, **options))['run_id'] == a['run_id']
    assert not await reader.process_next(case.b.context)
    with pytest.raises(FileNotFoundError):
        await reader.receipt(foreign, 'request-1')


async def test_workflow_can_dispatch_without_files_and_reuse_request_across_principals(artifact_replicas):
    case = artifact_replicas
    key, _, _ = await _key_manager(case, scopes=_SCOPES)
    runner = fixtures.FakePluginConnector(results=[{'type': 'run.completed', 'data': {'finish_reason': 'stop'}}])
    bridge = _bridge(case.a, runner)
    owners = [key, case.context]
    for owner in owners:
        await bridge.submit(owner, 'shared-key', 'report', 'Run', source='workflow', artifact_ids=[], ttl_seconds=300)
        assert await bridge.process_next(case.a.context)
    receipts = [await bridge.receipt(owner, 'shared-key') for owner in owners]
    assert all(row['status'] == 'completed' and not row['output_artifact_ids'] for row in receipts)
    assert len({row['run_id'] for row in receipts}) == len(runner.calls) == 2


@pytest.mark.parametrize('stop', ['cancel', 'expire', 'revoke', 'target'])
async def test_pending_input_released_without_calling_runner(artifact_replicas, stop):
    case = artifact_replicas
    key, _, key_id = await _key_manager(case, scopes=_SCOPES)
    files = case.a.app.artifact_service
    source = (await files.create(key, 'private.csv', b'private'))['id']
    await files.retain(key, source)
    before = await _pins(case, source)
    runner = fixtures.FakePluginConnector()
    bridge = _bridge(case.a, runner)
    request = (key, 'request')
    row = await bridge.submit(*request, 'report', 'Run', source='api', artifact_ids=[source], ttl_seconds=300)
    assert len(await _pins(case, source)) == len(before) + 1
    if stop == 'cancel':
        assert (await bridge.cancel(*request))['status'] == 'cancelled'
    else:
        async with case.a.app.persistence_mgr.tenant_uow(key.workspace_uuid) as uow:
            if stop == 'expire':
                await uow.execute(
                    sa.update(AgentRun)
                    .where(AgentRun.run_id == row['run_id'])
                    .values(deadline_at=dt.datetime(2000, 1, 1))
                )
            elif stop == 'target':
                config = case.a.app.agent_service.get_agent.return_value['config']
                config['runner_config'][fixtures.RUNNER_ID] = {'model': 'different'}
            else:
                await uow.execute(sa.update(ApiKey).where(ApiKey.uuid == key_id).values(status='revoked'))
        assert await bridge.process_next(case.a.context)
    assert not await bridge.process_next(case.a.context)
    assert not runner.calls
    assert await _pins(case, source) == before
    outcome = await RunLedgerStore(case.a.engine).get_run(row['run_id'])
    assert outcome['status'] == {'cancel': 'cancelled', 'expire': 'timeout'}.get(stop, 'failed')


async def test_handoff_rechecks_runtime_access_before_transferring_held_inputs(artifact_replicas):
    from langbot.pkg.api.authz import PermissionDeniedError
    from langbot.pkg.entity.persistence.execution_runtime import ExecutionRuntime

    case = artifact_replicas
    app = case.a.app
    caller, _, _ = await _key_manager(case, scopes=_SCOPES)
    source = (await app.artifact_service.create(caller, 'report.txt', b'input'))['id']
    await app.artifact_service.retain(caller, source)
    pins = await _pins(case, source)
    runner = fixtures.FakePluginConnector()
    bridge = _bridge(case.a, runner)
    target = 'runtime:desk/codex'
    app.agent_service.get_agent.return_value['config'] = {'runner': {'id': target}, 'runner_config': {target: {}}}
    async with app.persistence_mgr.tenant_uow(caller.workspace_uuid) as uow:
        await uow.execute(
            sa.insert(ExecutionRuntime).values(
                workspace_uuid=caller.workspace_uuid,
                runtime_id='desk',
                name='desk',
                paired=True,
                owner_uuid=case.context.account_uuid,
                shared=True,
            )
        )
    request = (caller, 'dispatch', 'report', 'Summarize')
    row = await bridge.submit(*request, source='api', artifact_ids=[source])
    assert len(await _pins(case, source)) == len(pins) + 1
    async with app.persistence_mgr.tenant_uow(caller.workspace_uuid) as uow:
        await uow.execute(
            sa.update(ExecutionRuntime)
            .where(
                ExecutionRuntime.workspace_uuid == caller.workspace_uuid,
                ExecutionRuntime.runtime_id == 'desk',
            )
            .values(shared=False)
        )
    with pytest.raises(PermissionDeniedError):
        await bridge.submit(caller, 'other', 'report', 'Summarize', source='api', artifact_ids=[source])
    assert await bridge.process_next(case.a.context)
    assert (await bridge.receipt(caller, 'dispatch')) == {
        'run_id': row['run_id'],
        'status': 'failed',
        'output_artifact_ids': [],
    }
    assert not runner.calls and await _pins(case, source) == pins


@pytest.mark.parametrize('stop', ['cancel', 'timeout'])
async def test_interruption_after_publication_keeps_output_without_replaying(artifact_replicas, stop):
    case = artifact_replicas
    owner = case.context
    files = case.a.app.artifact_service
    source = (await files.create(owner, 'input.txt', b'private'))['id']
    published = asyncio.Event()
    resume = asyncio.Event()
    attempts = []
    results = []

    class PausingRunner(fixtures.FakePluginConnector):
        async def run_runner(self, *, context, **kwargs):
            attempts.append(context['run_id'])
            run = _run_context(case, context['run_id'])
            output = (await _create(case, run, 'summary.csv'))['id']
            await _create(case, run, 'draft.csv')
            await files.commit_run_outputs(run, [output], manager_context=owner)
            results.append(output)
            published.set()
            await resume.wait()
            # Let the normal stream consumer observe the durable cancellation marker.
            yield {'type': 'message.completed', 'data': {'message': {'role': 'assistant', 'content': 'partial'}}}

    runner = PausingRunner()
    worker, reader = (_bridge(replica, runner) for replica in (case.a, case.b))
    request = (owner, 'interrupted')
    options = dict(source='workflow', artifact_ids=[source], ttl_seconds=5 if stop == 'timeout' else 60)
    row = await worker.submit(*request, 'report', 'Run', **options)
    job = asyncio.create_task(worker.process_next(case.a.context))
    try:
        await asyncio.wait_for(published.wait(), 15)
        assert (await reader.receipt(*request))['output_artifact_ids'] == results
        if stop == 'cancel':
            await reader.cancel(*request)
            resume.set()
        assert await asyncio.wait_for(job, 15)
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
    receipt = await reader.receipt(*request)
    assert receipt['output_artifact_ids'] == results and len(results) == 1
    assert (await case.b.app.artifact_service.read(owner, results[0]))['content'] == _BODY
    assert not await _pins(case, source)
    assert (await reader.submit(*request, 'report', 'Run', **options))['run_id'] == row['run_id']
    assert not await reader.process_next(case.b.context)
    assert attempts == [row['run_id']]
    assert receipt['status'] == ('cancelled' if stop == 'cancel' else 'timeout')


async def test_host_loop_recovers_without_notifications_then_wakes_for_new_work(artifact_replicas):
    case = artifact_replicas
    runner = fixtures.FakePluginConnector(results=[{'type': 'run.completed', 'data': {'finish_reason': 'stop'}}])
    producer = _bridge(case.a, runner)
    worker = _bridge(case.b, runner)
    caller = case.context
    binding = SimpleNamespace(
        instance_uuid=caller.instance_uuid,
        workspace_uuid=caller.workspace_uuid,
        placement_generation=caller.placement_generation,
        write_fenced=False,
    )
    directory = worker.ap.workspace_service
    directory.list_active_execution_workspace_uuids = AsyncMock(return_value=[binding.workspace_uuid])
    directory.get_execution_binding = AsyncMock(return_value=binding)
    await producer.submit(caller, 'before-startup', 'report', 'first', source='api')
    task = asyncio.create_task(worker.serve())
    try:
        for request in ('before-startup', 'local'):
            if request == 'local':
                await worker.submit(caller, request, 'report', 'second', source='api')
            async with asyncio.timeout(15):
                while (await producer.receipt(caller, request))['status'] != 'completed':
                    assert not task.done()
                    await asyncio.sleep(0.1)
        assert len(runner.calls) == 2
        directory.list_active_execution_workspace_uuids.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_handoff_workers_obey_agent_limit_and_shutdown_drains_both_slots(artifact_replicas):
    case = artifact_replicas
    caller = case.context
    entered = asyncio.Event()
    closed = asyncio.Event()
    invocations = []

    class HeldRunner(fixtures.FakePluginConnector):
        async def run_runner(self, *, context, **kwargs):
            invocations.append(context['run_id'])
            entered.set()
            try:
                await asyncio.Event().wait()
                yield
            finally:
                closed.set()

    worker = _bridge(case.a, HeldRunner())
    worker.ap.agent_service.get_agent.return_value['config']['max_concurrent_runs'] = 1
    directory = worker.ap.workspace_service
    directory.list_active_execution_workspace_uuids = AsyncMock(return_value=[caller.workspace_uuid])
    directory.get_execution_binding = AsyncMock(return_value=case.a.context)
    source = (await case.a.app.artifact_service.create(caller, 'source.txt', b'file'))['id']

    async def send(key):
        return (await worker.submit(caller, key, 'report', 'Read', source='api', artifact_ids=[source]))['run_id']

    first = await send('first')
    task = asyncio.create_task(worker.serve())
    try:
        await asyncio.wait_for(entered.wait(), 15)
        second = await send('second')
        gate = worker.orchestrator.concurrency
        async with asyncio.timeout(15):
            while True:
                row = await worker.store.get_run(second)
                if gate.visible_run(row).get('status_reason') == 'agent_concurrency_limit':
                    assert row['status'] == 'running' and row['claim_lease_expires_at'] is None
                    break
                await asyncio.sleep(0.03)
        third = await send('third')
        assert (await worker.store.get_run(third))['dispatch_attempts'] == 0
        assert (await worker.cancel(caller, 'third'))['status'] == 'cancelled'
        assert invocations == [first]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert closed.is_set() and invocations == [first]
    assert not gate._pending and not gate._pools
    for key in ('first', 'second'):
        assert (await worker.receipt(caller, key))['status'] == 'cancelled'
    assert not await _pins(case, source)
