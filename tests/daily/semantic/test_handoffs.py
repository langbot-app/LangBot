"""Compare Agent handoff receipts with inputs, host ownership and durable outcomes."""

from contextlib import asynccontextmanager
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.agent.runner import handoff, run_ledger_store
from langbot.pkg.agent.runner.run_ledger_store import HandoffConflict, RunLedgerStore
from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.monitoring import MonitoringMessage
from langbot.pkg.entity.persistence.schedule import ScheduledTaskRun
from langbot.pkg.utils import execution_lease
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.unit_tests.agent.test_handoff_ledger import HOLDS, TARGET, accept, release

pytestmark = pytest.mark.daily_semantic
RUN = TARGET['run_id']
SPACE = TARGET['workspace_id']
OWNER = RequestContext(
    instance_uuid='local',
    placement_generation=1,
    request_id='submission',
    auth_type='user-token',
    principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='alice'),
    workspace=WorkspaceContext(SPACE, None, 'owner', permissions_for_role('owner')),
)


@asynccontextmanager
async def _ledger():
    async with storage(AgentRun, AgentRunEvent, ExecutionLeaseScope, MonitoringMessage, ScheduledTaskRun) as database:
        engine = database.get_db_engine()
        async with engine.begin() as conn:
            await conn.run_sync(HOLDS.create)
        with pytest.MonkeyPatch.context() as patch:
            # Scope registration is normally cached for the process lifetime.
            patch.setattr(execution_lease, '_scope_written_at', {})
            patch.setattr(execution_lease, '_scope_used_at', {})
            clock = SimpleNamespace(now=dt.datetime(2030, 1, 1, tzinfo=dt.UTC))
            patch.setattr(run_ledger_store, '_utc_now', lambda: clock.now)
            patch.setattr(execution_lease, '_utc_now', lambda: clock.now.replace(tzinfo=None))
            patch.setattr(handoff, 'time', SimpleNamespace(time=lambda: clock.now.timestamp()))
            yield RunLedgerStore(engine), clock


@pytest.mark.contract('semantic_agent_handoff_receipts')
@semantic_examples
@given(
    files=st.lists(st.sampled_from(['orders', 'customers', 'returns', 'notes']), min_size=2, unique=True),
    ttl=st.integers(1, 86400),
    changes=st.lists(st.sampled_from(['same', 'files', 'text', 'ttl', 'target', 'source']), min_size=1, max_size=6),
    stop=st.sampled_from(['cancel', 'expire', 'change']),
)
@example(files=['orders', 'notes'], ttl=1, changes=['files', 'same', 'text'], stop='expire')
@example(files=['returns', 'orders'], ttl=3600, changes=['target', 'ttl', 'source'], stop='cancel')
async def test_retried_submissions_keep_one_receipt_and_release_only_the_original_inputs(files, ttl, changes, stop):
    runner = 'plugin:langbot-team/LocalAgent/default'
    config = {'runner': {'id': runner}, 'runner_config': {runner: {}}}
    artifacts = SimpleNamespace(
        resolve_manager_context=AsyncMock(return_value=OWNER),
        resolve_owner=AsyncMock(return_value=OWNER),
        replace_input_holds=AsyncMock(),
        input_metadata=AsyncMock(return_value=[]),
        published_outputs=AsyncMock(return_value={}),
    )
    app = SimpleNamespace(
        artifact_service=artifacts,
        logger=Mock(),
        agent_service=SimpleNamespace(get_agent=AsyncMock(return_value={'kind': 'agent', 'config': config})),
    )
    options = dict(text='Process orders', source='workflow', agent_id='report', ttl_seconds=ttl, artifact_ids=files)
    alternatives = dict(
        files=('artifact_ids', files[::-1]),
        text=('text', 'Recalculate'),
        target=('agent_id', 'other'),
        source=('source', 'api'),
        ttl=('ttl_seconds', 2 if ttl == 1 else 1),
    )
    async with _ledger() as (store, clock):
        host = SimpleNamespace(journal=SimpleNamespace(_get_run_ledger_store=lambda: store), run=Mock())
        service = handoff.EventHandoff(app, host)
        queued = await service.submit(OWNER, 'step', **options)
        assert queued['status'] == 'queued'
        for change in changes:
            if change == 'same':
                assert await service.submit(OWNER, 'step', **options) == queued
            else:
                key, value = alternatives[change]
                with pytest.raises(HandoffConflict):
                    await service.submit(OWNER, 'step', **{**options, key: value})

        # Reopen the queue after losing the first response. A changed Agent cannot
        # silently receive the original dispatch, even if the submitter retries.
        service = handoff.EventHandoff(app, host)
        execution = ExecutionContext.from_request(OWNER)
        if stop == 'cancel':
            await service.cancel(OWNER, 'step')
        else:
            if stop == 'expire':
                clock.now += dt.timedelta(seconds=ttl)
            else:
                config['runner_config'][runner]['model'] = 'replacement'
            assert await service.process_next(execution)
        expected = {'cancel': 'cancelled', 'expire': 'timeout', 'change': 'failed'}[stop]
        final = dict(run_id=queued['run_id'], status=expected)
        assert await service.submit(OWNER, 'step', **options) == final
        assert await service.cancel(OWNER, 'step') == dict(final, output_artifact_ids=[])
        assert not await service.process_next(execution)
        artifacts.input_metadata.assert_not_awaited()
        host.run.assert_not_called()
        holds = artifacts.replace_input_holds.await_args_list
        assert [(call.args[2].holder_id, call.args[3]) for call in holds] == [
            (queued['run_id'], files),
            (queued['run_id'], []),
        ]


@pytest.mark.contract('semantic_agent_handoff_claims')
@semantic_examples
@given(leases=st.lists(st.integers(1, 30), min_size=1, max_size=4), margin=st.integers(-8, 8))
@example(leases=[1, 2], margin=0)
@example(leases=[2], margin=1)
async def test_reclaimed_dispatch_has_one_start_and_observes_the_original_deadline(leases, margin):
    async with _ledger() as (store, clock):
        deadline = clock.now.timestamp() + sum(leases) + 2 + margin / 8
        await accept(store, deadline_at=deadline)
        prior = []
        for seconds in leases:
            claim = await store.claim_handoff(workspace_id=SPACE, lease_seconds=seconds)
            prior.append(claim['claim_token'])
            clock.now += dt.timedelta(seconds=seconds, microseconds=-1)
            assert await store.claim_handoff(workspace_id=SPACE) is None
            clock.now += dt.timedelta(microseconds=1)
            store = RunLedgerStore(store.engine)

        winner = await store.claim_handoff(workspace_id=SPACE)
        assert winner['dispatch_attempts'] == len(leases) + 1
        assert winner['deadline_at'] == deadline
        for stale in prior:
            with pytest.raises(HandoffConflict):
                await store.create_run(**TARGET, handoff_token=stale)
            assert not await store.finish_handoff(
                workspace_id=SPACE,
                run_id=RUN,
                status='failed',
                status_reason='stale',
                release=release,
                claim_token=stale,
            )
        clock.now += dt.timedelta(seconds=2)
        if margin > 0:
            await store.create_run(**TARGET, handoff_token=winner['claim_token'])
            assert not await store.finish_handoff(
                workspace_id=SPACE, run_id=RUN, status='cancelled', status_reason='late', release=release
            )
            await store.finalize_run(run_id=RUN, status='completed')
        else:
            with pytest.raises(HandoffConflict):
                await store.create_run(**TARGET, handoff_token=winner['claim_token'])
            await store.finish_handoff(
                workspace_id=SPACE, run_id=RUN, status='timeout', status_reason='expired', release=release
            )
        assert not await store.has_pending_handoffs(SPACE)
        row, created = await accept(store, deadline_at=deadline)
        assert not created and row['status'] == ('completed' if margin > 0 else 'timeout')


async def _start(store, clock):
    await accept(store, deadline_at=clock.now.timestamp() + 600)
    claim = await store.claim_handoff(workspace_id=SPACE)
    await store.create_run(**TARGET, handoff_token=claim['claim_token'])


@pytest.mark.contract('semantic_agent_handoff_outcomes')
@semantic_examples
@given(
    order=st.permutations(['request', 'direct', 'defer', 'flush', 'expire']),
    status=st.sampled_from(['cancelled', 'timeout']),
    tokens=st.integers(0, 2500),
)
@example(order=['request', 'defer', 'flush', 'direct', 'expire'], status='cancelled', tokens=17)
@example(order=['defer', 'expire', 'direct', 'flush', 'request'], status='timeout', tokens=8)
async def test_cancellation_and_deferred_results_respect_the_first_committed_outcome(order, status, tokens):
    async with _ledger() as (store, clock):
        await _start(store, clock)
        expected = None
        pending = expired = False
        for action in [*order, 'flush']:
            if action == 'request':
                await store.request_cancel(run_id=RUN)
            elif action == 'defer':
                execution_lease.defer_run_outcome(
                    store.engine, SPACE, RUN, 'completed', 'delivered', {'tokens': tokens}
                )
                pending = True
            elif action == 'expire':
                clock.now += dt.timedelta(seconds=execution_lease.LEASE_SECONDS)
                expired = True
            elif action == 'direct':
                await store.finalize_run(run_id=RUN, status=status, status_reason='stopped', usage={'tokens': 7})
                if expected is None and not expired:
                    expected = (status, 'stopped', {'tokens': 7})
            else:
                await execution_lease.reconcile_execution_leases(store.engine, SPACE)
                if expected is None:
                    if expired:
                        expected = ('failed', execution_lease.INTERRUPTED_REASON, None)
                    elif pending:
                        expected = ('completed', 'delivered', {'tokens': tokens})
            row = await store.get_run(RUN)
            if expected is None:
                assert row['status'] == 'running'
            else:
                assert (row['status'], row['status_reason'], row['usage']) == expected


TERMINALS = {
    'done': ('run.completed', {'finish_reason': 'done'}, 'completed'),
    'stop': ('run.cancelled', {'reason': 'stop'}, 'cancelled'),
    'runner.timeout': ('run.failed', {'code': 'runner.timeout'}, 'timeout'),
    'cancelled': ('run.failed', {'code': 'cancelled'}, 'cancelled'),
    'offline': ('run.failed', {'error': 'offline'}, 'failed'),
}


@pytest.mark.contract('semantic_agent_handoff_recovery')
@semantic_examples
@given(
    outcomes=st.lists(st.sampled_from(list(TERMINALS)), min_size=1, max_size=4),
    tokens=st.integers(0, 2500),
    duplicates=st.integers(1, 3),
)
@example(outcomes=['runner.timeout', 'done'], tokens=0, duplicates=2)
@example(outcomes=['done', 'stop', 'offline'], tokens=21, duplicates=3)
async def test_restart_recovers_the_first_durable_result_and_its_usage(outcomes, tokens, duplicates):
    async with _ledger() as (store, clock):
        await _start(store, clock)
        for sequence, outcome in enumerate(outcomes, 1):
            kind, data, _ = TERMINALS[outcome]
            for _ in range(duplicates):
                await store.append_event(
                    run_id=RUN, sequence=sequence, event_type=kind, data=data, usage={'tokens': tokens + sequence}
                )
        clock.now += dt.timedelta(seconds=execution_lease.LEASE_SECONDS)
        store = RunLedgerStore(store.engine)
        execution_lease.defer_run_outcome(store.engine, SPACE, RUN, 'failed', 'late', {'tokens': 9999})
        await execution_lease.reconcile_execution_leases(store.engine, SPACE)
        first = outcomes[0]
        row = await store.get_run(RUN)
        assert (row['status'], row['status_reason'], row['usage']) == (
            TERMINALS[first][2],
            first,
            {'tokens': tokens + 1},
        )
        assert await store.finalize_run(run_id=RUN, status='cancelled', status_reason='late') == row
        with pytest.raises(HandoffConflict):
            await store.append_event(run_id=RUN, sequence=99, event_type='run.completed')
        async with store.engine.connect() as conn:
            assert await conn.scalar(sa.select(sa.func.count()).select_from(AgentRunEvent)) == len(outcomes)
