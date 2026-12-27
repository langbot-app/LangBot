"""Publishing a file is durable even when the scheduling attempt never returns."""
# ruff: noqa: F811

import asyncio
from dataclasses import replace
import datetime as dt
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.persistent_state_store import reset_persistent_state_store
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.schedule_executor import AgentScheduledExecutor
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.entity.persistence.schedule import ScheduledTaskRun
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.schedule.spi import ScheduledExecutionContext
from tests.integration.skill.test_persistent_skill_replicas import _close_replica
from tests.integration.storage.test_artifact_management import _key_manager
from tests.integration.storage.test_artifact_run_inputs import _run_context
from tests.integration.storage.test_artifact_run_outputs import _BODY, _create
from tests.integration.storage.test_artifacts import (
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_task_inputs import _task
from tests.unit_tests.agent import test_orchestrator_integration as fixtures

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _scheduler(replica, repo, plugin):
    host = fixtures.FakeApplication(plugin, replica.engine)
    host.artifact_service = replica.app.artifact_service
    orchestrator = AgentRunOrchestrator(host, SimpleNamespace(get=AsyncMock(return_value=fixtures.make_descriptor())))
    scheduler = SchedulerEngine(repo)
    scheduler.registry.register(
        'agent',
        AgentScheduledExecutor(
            replica.app,
            orchestrator=orchestrator,
            bind_agent_run=repo.bind_agent_run,
            agent_service=SimpleNamespace(get_agent=AsyncMock(return_value={'runner_id': fixtures.RUNNER_ID})),
            delivery_service=SimpleNamespace(_execution_context=AsyncMock(return_value=replica.context)),
        ),
    )
    return scheduler


@pytest.mark.parametrize(
    ('stop', 'reason'),
    [
        ('cancel', 'user_cancelled'),
        ('timeout', 'timeout'),
        ('failure', 'agent_execution_failed'),
        ('shutdown', 'host_shutdown'),
    ],
)
async def test_published_output_remains_discoverable_after_interruption(artifact_replicas, stop, reason):
    case = artifact_replicas
    app, owner = case.a.app, case.context
    files = app.artifact_service
    source = await files.create(owner, 'input.txt', b'source', 'text/plain')
    service = ScheduleService(app)
    task_id = (await service.create_schedule(owner, _task(source['id'])))['uuid']
    repo = service.repository
    task = await repo.get_task(owner.workspace_uuid, task_id)
    attempt = await repo.trigger_task(owner.workspace_uuid, task_id)
    task.timeout_seconds = 5 if stop == 'timeout' else 30
    task.retry_policy_json = {'max_attempts': 2, 'backoff_seconds': 60}
    published = asyncio.Event()
    committed = []

    class PublishingRunner(fixtures.FakePluginConnector):
        async def run_runner(self, *, context, **kwargs):
            run = _run_context(case, context['run_id'])
            assert '_link_run' not in context['adapter']
            output = (await _create(case, run, 'report.csv'))['id']
            await _create(case, run, 'draft.csv')
            await files.commit_run_outputs(run, [output], manager_context=owner)
            committed.append((context['run_id'], output))
            published.set()
            if stop == 'failure':
                raise FileNotFoundError('private Runner diagnostic')
            await asyncio.Event().wait()
            yield

    scheduler = _scheduler(case.a, repo, PublishingRunner())
    # The state reader is process-wide. Each parameter owns a separate database.
    reset_persistent_state_store()
    job = asyncio.create_task(scheduler.execute_run(attempt, task))
    try:
        if stop in ('cancel', 'shutdown'):
            await asyncio.wait_for(published.wait(), timeout=10)
        if stop == 'cancel':
            await repo.cancel_run(owner.workspace_uuid, task_id, attempt.uuid)
            assert scheduler.cancel_run(attempt.uuid)
        if stop == 'shutdown':
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        else:
            await job
        [(run_id, output)] = committed
        reader = await case.create('after-shutdown') if stop == 'shutdown' else case.b
        other = ScheduleService(reader.app)
        [row] = await other.list_runs(owner, task_id)
        assert row['uuid'] == attempt.uuid
        assert row['status_reason'] == reason
        assert 'private Runner diagnostic' not in str(row)
        if stop != 'cancel':
            assert row['error_bucket'] == 'delivery_unknown'
        assert row['agent_run_id'] == run_id
        assert row['output_artifact_ids'] == [output]
        foreign, _, _ = await _key_manager(case)
        [hidden] = await other.list_runs(foreign, task_id)
        assert 'output_artifact_ids' not in hidden
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await scheduler.shutdown()
        reset_persistent_state_store()


async def test_attempt_and_ledger_are_claimed_atomically_once(artifact_replicas):
    case = artifact_replicas
    owner = case.context
    workspace = owner.workspace_uuid
    service = ScheduleService(case.a.app)
    repo = service.repository
    task = (await service.create_schedule(owner, _task()))['uuid']
    row = await repo.trigger_task(workspace, task)
    context = ScheduledExecutionContext(workspace, task, row.uuid, row.occurrence_key, 'manual', row.scheduled_for)
    ledger = RunLedgerStore(case.a.engine)

    async def start(attempt, run_id):
        await ledger.create_run(
            run_id=run_id,
            runner_id='test',
            binding_id=None,
            event_id=None,
            workspace_id=workspace,
            link_run=partial(repo.bind_agent_run, attempt),
        )

    for stale in (
        replace(context, attempt=2),
        replace(context, workspace_uuid='foreign'),
        replace(context, task_uuid='other'),
    ):
        with pytest.raises(RuntimeError, match='attempt'):
            await start(stale, 'stale')
        assert await ledger.get_run('stale') is None

    async with case.a.app.persistence_mgr.tenant_uow(workspace) as uow:
        await uow.execute(
            sa.update(ScheduledTaskRun)
            .where(ScheduledTaskRun.uuid == row.uuid)
            .values(execution_lease_expires_at=dt.datetime(2000, 1, 1))
        )
    with pytest.raises(RuntimeError, match='attempt'):
        await start(context, 'expired')
    assert await ledger.get_run('expired') is None

    row = await repo.trigger_task(workspace, task)
    context = replace(context, run_uuid=row.uuid, occurrence_key=row.occurrence_key)
    await start(context, 'first')
    with pytest.raises(RuntimeError, match='attempt'):
        await start(context, 'second')
    assert await ledger.get_run('second') is None
    for other in ('second', None):
        ignored = await repo.complete_run(
            workspace, row.uuid, 'failed', agent_run_id=other, error_bucket='temporary_unavailable'
        )
        assert not ignored._completion_applied and ignored.status == 'running'
    outcome = await repo.complete_run(workspace, row.uuid, 'completed', agent_run_id='first')
    assert outcome._completion_applied and outcome.agent_run_id == 'first'

    row = await repo.trigger_task(workspace, task)
    context = replace(context, run_uuid=row.uuid, occurrence_key=row.occurrence_key)
    with pytest.raises(sa.exc.IntegrityError):
        await start(context, 'first')
    assert (await repo.get_run(workspace, task, row.uuid)).agent_run_id is None
    await repo.cancel_run(workspace, task, row.uuid)
    with pytest.raises(RuntimeError, match='attempt'):
        await start(context, 'cancelled')
    assert await ledger.get_run('cancelled') is None


async def test_simultaneous_dispatch_publishes_once_and_survives_core_restart(artifact_replicas, monkeypatch):
    case = artifact_replicas
    owner = case.context
    service = ScheduleService(case.a.app)
    source = await case.a.app.artifact_service.create(owner, 'input.txt', b'source', 'text/plain')
    task_id = (await service.create_schedule(owner, _task(source['id'])))['uuid']
    task = await service.repository.get_task(owner.workspace_uuid, task_id)
    task.retry_policy_json = {'max_attempts': 2, 'backoff_seconds': 60}
    attempt = await service.repository.trigger_task(owner.workspace_uuid, task_id)

    # Force two independent Host starts to reach the real ledger transaction together.
    rendezvous = asyncio.Barrier(2)
    candidates = set()
    create = RunLedgerStore.create_run

    async def racing_create(store, **kwargs):
        candidates.add(kwargs['run_id'])
        await rendezvous.wait()
        return await create(store, **kwargs)

    monkeypatch.setattr(RunLedgerStore, 'create_run', racing_create)
    invocations = []
    published = asyncio.Event()
    finish = asyncio.Event()

    class ReportRunner(fixtures.FakePluginConnector):
        async def run_runner(self, *, context, **kwargs):
            run_id = context['run_id']
            invocations.append(run_id)
            run = _run_context(case, run_id)
            output = (await _create(case, run, 'once.csv'))['id']
            await case.a.app.artifact_service.commit_run_outputs(run, [output], manager_context=owner)
            published.set()
            await finish.wait()
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    reset_persistent_state_store()
    schedulers = [_scheduler(core, ScheduleService(core.app).repository, ReportRunner()) for core in (case.a, case.b)]
    jobs = [scheduler.start_run(attempt, task) for scheduler in schedulers]
    try:
        async with asyncio.timeout(20):
            await published.wait()
            done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            [rejected] = done
            assert rejected.result().status == 'failed'
            [active] = await service.list_runs(owner, task_id)
            assert active['uuid'] == attempt.uuid and active['status'] == 'running'
            [winner] = invocations
            assert len(candidates) == 2 and winner in candidates
            assert active['agent_run_id'] == winner
            [output] = active['output_artifact_ids']
            finish.set()
            results = await asyncio.gather(*jobs)
            assert sorted(result.status for result in results) == ['completed', 'failed']
            assert invocations == [winner]
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        for scheduler in schedulers:
            await scheduler.shutdown()
        reset_persistent_state_store()

    # Rebuild the Core services, connection pool and local storage root over the same durable store.
    await _close_replica(case.a)
    await _close_replica(case.b)
    fresh = await case.create('attempt-restarted-core')
    restarted = ScheduleService(fresh.app)
    restored = await restarted.repository.get_run(owner.workspace_uuid, task_id, attempt.uuid)
    assert restored.agent_run_id == winner and restored.attempt == attempt.attempt
    [record] = await restarted.list_runs(owner, task_id)
    assert record['uuid'] == attempt.uuid and record['status'] == 'completed'
    assert record['agent_run_id'] == winner and record['output_artifact_ids'] == [output]
    ledger = RunLedgerStore(fresh.engine)
    [loser] = candidates - {winner}
    assert await ledger.get_run(loser) is None
    assert (await ledger.get_run(winner))['status'] == 'completed'
    # Recovery must follow the task's own authority even when a generic retry has a run ID.
    assert await ledger.get_public_run(winner) is None
    assert (await ledger.page_run_events(run_id=winner))[0] == []
    with pytest.raises(ValueError):
        await ledger.create_recovery_run(source_run_id=winner, run_id='generic', event_id='retry', metadata={})
    assert await ledger.get_run('generic') is None
    assert (await fresh.app.artifact_service.read(owner, output))['content'] == _BODY
