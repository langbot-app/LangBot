"""Reconcile scheduled task receipts with dispatches, linked runs and published bytes."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
import logging
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.schedule import (
    ScheduledTask,
    ScheduledTaskDispatchIndex,
    ScheduledTaskRun,
    ScheduledTaskRunTarget,
    ScheduledWorkspaceCounter,
)
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.schedule.spi import ScheduledExecutionContext
from langbot.pkg.storage.artifacts import ArtifactService
from langbot.pkg.storage.content import ContentStore
from langbot.pkg.workspace.service import WorkspaceService
from tests.daily.semantic import semantic_examples
from tests.unit_tests.storage.test_artifact_pins import WORKSPACE, _context

pytestmark = pytest.mark.daily_semantic

OWNER = _context()
MODELS = (
    Workspace,
    WorkspaceExecutionState,
    ExecutionLeaseScope,
    ScheduledTask,
    ScheduledTaskDispatchIndex,
    ScheduledTaskRun,
    ScheduledTaskRunTarget,
    ScheduledWorkspaceCounter,
    AgentRun,
    Artifact,
    ArtifactReference,
    ContentObject,
)


@asynccontextmanager
async def _replica(root, launches, *, initialize=False):
    """Independent connection pools and service instances share only the SQLite file."""
    engine = create_async_engine(f'sqlite+aiosqlite:///{root}/receipts.db')
    try:
        if initialize:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all, tables=[model.__table__ for model in MODELS])
                await conn.execute(
                    sa.insert(Workspace).values(
                        uuid=WORKSPACE,
                        instance_uuid=OWNER.instance_uuid,
                        name='Reports',
                        slug='reports',
                        source='cloud_projection',
                    )
                )
                await conn.execute(
                    sa.insert(WorkspaceExecutionState).values(
                        workspace_uuid=WORKSPACE,
                        instance_uuid=OWNER.instance_uuid,
                        active_generation=1,
                        source='cloud',
                    )
                )

        # Collect starts at the execution boundary. All claims, records and publication use real stores.
        app = SimpleNamespace(
            instance_config=SimpleNamespace(data={}),
            logger=logging.getLogger(__name__),
            scheduler_mgr=SimpleNamespace(start_run=lambda run, task: launches.append(run.uuid)),
            user_service=SimpleNamespace(get_user_by_uuid=AsyncMock(return_value=SimpleNamespace(status='active'))),
            workspace_collaboration_service=SimpleNamespace(
                resolve_account_workspace=AsyncMock(
                    return_value=SimpleNamespace(
                        membership=SimpleNamespace(uuid='member', role='owner', projection_revision=1)
                    )
                )
            ),
        )
        app.persistence_mgr = PersistenceManager(app)
        app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
        app.workspace_service = WorkspaceService(app, instance_uuid=OWNER.instance_uuid)
        app.storage_mgr = SimpleNamespace(content_store=ContentStore(app))
        app.artifact_service = ArtifactService(app)
        yield ScheduleService(app)
    finally:
        await engine.dispose()


async def _task(service):
    task = await service.repository.create_task(
        WORKSPACE,
        name='Report',
        schedule_type='interval',
        interval_seconds=86400,
        action_type='agent',
        action_spec_json={'agent_uuid': 'report', 'prompt_template': 'Report'},
        concurrency_policy='allow',
    )
    return task.uuid


async def _link(service, attempt, run_id):
    ledger = RunLedgerStore(service.repository.engine)
    return await ledger.create_run(
        run_id=run_id,
        runner_id='test',
        binding_id=None,
        event_id=None,
        workspace_id=WORKSPACE,
        link_run=partial(service.repository.bind_agent_run, attempt),
    )


@pytest.mark.contract('semantic_task_dispatch')
@semantic_examples
@given(
    actions=st.lists(
        st.tuples(
            st.booleans(),
            st.booleans(),
            st.sampled_from(('daily', '月末', 'daily 2')),
            st.sampled_from(('completed', 'failed', 'cancelled')),
        ),
        min_size=1,
        max_size=6,
    )
)
@example(
    actions=[
        (False, False, 'daily', 'cancelled'),
        (False, True, 'daily', 'completed'),
        (True, False, 'daily', 'failed'),
        (False, False, 'daily', 'completed'),
    ]
)
async def test_keyed_redelivery_starts_once_per_schedule_and_caller_across_restart(actions):
    members = (OWNER, replace(OWNER, principal=replace(OWNER.principal, account_uuid='other-member')))
    launches, expected = [], {}
    with TemporaryDirectory() as root:
        async with _replica(root, launches, initialize=True) as first, _replica(root, launches) as second:
            tasks = [await _task(first), await _task(second)]
            for task_index, caller, token, outcome in actions:
                task, member = tasks[task_index], members[caller]
                key = (task, caller, token)
                left, right = await asyncio.gather(
                    *(core.trigger_schedule(member, task, idempotency_key=token) for core in (first, second))
                )
                assert left['uuid'] == right['uuid']
                if key not in expected:
                    assert left['status'] == right['status'] == 'running'
                    run = left['uuid']
                    expected[key] = (run, outcome)
                    if outcome == 'cancelled':
                        await second.repository.cancel_run(WORKSPACE, task, run)
                    else:
                        await first.repository.complete_run(WORKSPACE, run, outcome)
                else:
                    assert (left['uuid'], left['status']) == (right['uuid'], right['status']) == expected[key]
        async with _replica(root, launches) as restarted:
            for (task, caller, token), receipt in expected.items():
                replay = await restarted.trigger_schedule(members[caller], task, idempotency_key=token)
                assert (replay['uuid'], replay['status']) == receipt
            assert launches == [run for run, _ in expected.values()]
            assert len(set(launches)) == len(launches)
            async with restarted.repository.engine.connect() as conn:
                assert await conn.scalar(sa.select(ScheduledWorkspaceCounter.running_count)) == 0
                assert await conn.scalar(sa.select(sa.func.count()).select_from(ScheduledTaskRun)) == len(expected)


@pytest.mark.contract('semantic_task_link')
@semantic_examples
@given(
    contenders=st.integers(2, 5),
    stale=st.integers(2, 20),
    outcome=st.sampled_from(('completed', 'failed', 'interrupted')),
)
@example(contenders=3, stale=4, outcome='completed')
async def test_only_the_winning_ledger_can_complete_an_attempt(contenders, stale, outcome):
    launches = []
    with TemporaryDirectory() as root:
        async with _replica(root, launches, initialize=True) as first, _replica(root, launches) as second:
            task = await _task(first)
            row = await first.repository.trigger_task(WORKSPACE, task)
            attempt = ScheduledExecutionContext(
                WORKSPACE, task, row.uuid, row.occurrence_key, 'manual', row.scheduled_for
            )
            with pytest.raises(RuntimeError, match='attempt'):
                await _link(second, replace(attempt, attempt=stale), 'stale')
            candidates = [f'candidate-{i}' for i in range(contenders)]
            results = await asyncio.gather(
                *(_link((first, second)[i % 2], attempt, key) for i, key in enumerate(candidates)),
                return_exceptions=True,
            )
            winners = []
            for candidate, result in zip(candidates, results, strict=True):
                if isinstance(result, BaseException):
                    assert isinstance(result, RuntimeError) and 'attempt' in str(result), result
                else:
                    assert result['run_id'] == candidate
                    winners.append(candidate)
            [winner] = winners
            loser = next(key for key in candidates if key != winner)
            denied = await second.repository.complete_run(WORKSPACE, row.uuid, 'failed', agent_run_id=loser)
            assert not denied._completion_applied and denied.status == 'running'
            accepted = await first.repository.complete_run(WORKSPACE, row.uuid, outcome, agent_run_id=winner)
            assert accepted._completion_applied
        async with _replica(root, launches) as restarted:
            late = await restarted.repository.complete_run(WORKSPACE, row.uuid, 'failed', agent_run_id=winner)
            assert not late._completion_applied
            assert (late.status, late.agent_run_id) == (outcome, winner)
            async with restarted.repository.engine.connect() as conn:
                assert (await conn.scalars(sa.select(AgentRun.run_id))).all() == [winner]


@pytest.mark.contract('semantic_task_publication')
@semantic_examples
@given(
    reports=st.lists(st.tuples(st.binary(max_size=48), st.booleans()), min_size=1, max_size=4),
    outcome=st.sampled_from(('completed', 'cancelled', 'interrupted', 'failed')),
)
@example(reports=[(b'same', True), (b'same', False), (b'', True)], outcome='cancelled')
@example(reports=[(b'draft', False)], outcome='interrupted')
async def test_only_committed_files_survive_replay_and_service_restart(reports, outcome):
    launches, published, drafts = [], {}, []
    with TemporaryDirectory() as root:
        async with _replica(root, launches, initialize=True) as first, _replica(root, launches) as second:
            task = await _task(first)
            row = await first.repository.trigger_task(WORKSPACE, task)
            attempt = ScheduledExecutionContext(
                WORKSPACE, task, row.uuid, row.occurrence_key, 'manual', row.scheduled_for
            )
            run_id = 'report-run'
            await _link(first, attempt, run_id)
            run = ExecutionContext.from_request(OWNER).for_run(run_id)
            writer, publisher = first.ap.artifact_service, second.ap.artifact_service
            for payload, keep in reports:
                output = await writer.create_run_output(run, 'report.bin', payload, 'application/octet-stream')
                if keep:
                    published[output['id']] = payload
                else:
                    drafts.append(output['id'])
            # A failed batch cannot expose even its valid prefix.
            with pytest.raises(FileNotFoundError):
                await publisher.commit_run_outputs(run, [output['id'], 'art_' + '0' * 32], manager_context=OWNER)
            [active] = await first.list_runs(OWNER, task)
            assert 'output_artifact_ids' not in active
            if published:
                for service, keys in ((publisher, list(published)), (writer, list(reversed(published)))):
                    committed = await service.commit_run_outputs(run, keys, manager_context=OWNER)
                    assert [item['id'] for item in committed] == keys
            if outcome == 'cancelled':
                await second.repository.cancel_run(WORKSPACE, task, row.uuid)
            else:
                await second.repository.complete_run(WORKSPACE, row.uuid, outcome, agent_run_id=run_id)
            await RunLedgerStore(first.repository.engine).finalize_run(
                run_id=run_id, status='failed' if outcome == 'interrupted' else outcome
            )
            assert await writer.expire_run_outputs(run) == len(drafts)
        async with _replica(root, launches) as restarted:
            [receipt] = await restarted.list_runs(OWNER, task)
            assert (receipt['uuid'], receipt['status'], receipt['agent_run_id']) == (row.uuid, outcome, run_id)
            assert sorted(receipt.get('output_artifact_ids', [])) == sorted(published)
            for key, payload in published.items():
                loaded = await restarted.ap.artifact_service.read(OWNER, key)
                assert loaded['content'] == payload and loaded['metadata']['lifecycle'] == 'persistent'
            async with restarted.repository.engine.connect() as conn:
                pins = (await conn.scalars(sa.select(ArtifactReference.artifact_id))).all()
                assert sorted(pins) == sorted(published)
