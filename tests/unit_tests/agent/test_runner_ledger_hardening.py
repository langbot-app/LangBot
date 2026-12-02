"""Run lifecycle decisions must survive competing commits and late stream callbacks."""

import asyncio
import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner import persistent_state_store, run_ledger_store
from langbot.pkg.agent.runner.errors import RunnerExecutionError
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.reply_stream import ReplyStreamSession
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore, TerminalRunTransitionError
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.persistence import write_admission
from langbot.pkg.utils import execution_lease
from langbot.pkg.persistence.write_admission import PersistenceWriteTimeoutError, persistence_write_deadline
from tests.unit_tests.agent.test_orchestrator_integration import (
    FakeApplication,
    FakePluginConnector,
    FakeRegistry,
    make_descriptor,
    make_query,
)


NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


@pytest.fixture
async def store(tmp_path, monkeypatch):
    monkeypatch.setattr(run_ledger_store, '_utc_now', lambda: NOW)
    monkeypatch.setattr(persistent_state_store, '_persistent_state_store', None)
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/runs.db')
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield RunLedgerStore(engine)
    finally:
        await engine.dispose()


async def queued(store, run_id='r', workspace='w'):
    await store.create_run(
        run_id=run_id, event_id=None, binding_id=None, runner_id='runner', workspace_id=workspace, status='queued'
    )


async def behind_write(store, winning_statement, operation, *, before_commit=None):
    """Commit the first writer only when the other connection reaches its write."""
    reached_write = asyncio.Event()

    def before_write(conn, cursor, statement, parameters, context, executemany):
        if context.isupdate or context.isinsert:
            reached_write.set()

    async with store.engine.begin() as winner:
        await winner.execute(winning_statement)
        sa.event.listen(store.engine.sync_engine, 'before_cursor_execute', before_write)
        try:
            task = asyncio.create_task(operation)
            task.add_done_callback(lambda _: reached_write.set())
            await reached_write.wait()
            if before_commit is not None:
                before_commit()
        finally:
            sa.event.remove(store.engine.sync_engine, 'before_cursor_execute', before_write)
    return await task


def update_run(**fields):
    return sa.update(AgentRun).where(AgentRun.run_id == 'r').values(**fields)


@pytest.mark.parametrize('winner', ['completed', 'cancelled', 'failed', 'timeout'])
async def test_concurrent_terminal_transition_keeps_first_outcome(store, winner):
    await queued(store)
    other = 'failed' if winner == 'completed' else 'completed'
    with pytest.raises(TerminalRunTransitionError):
        await behind_write(
            store,
            update_run(status=winner, status_reason='first'),
            store.finalize_run(run_id='r', status=other, status_reason='late', usage={'tokens': 9}),
        )
    row = await store.get_run('r')
    assert (row['status'], row['status_reason'], row['usage']) == (winner, 'first', None)


async def test_interruption_recovery_is_reserved_for_the_original_host(store, monkeypatch):
    await store.create_run(run_id='r', event_id=None, binding_id=None, runner_id='runner')
    await store.finalize_run(run_id='r', status='failed', status_reason=run_ledger_store.INTERRUPTED_REASON)
    with monkeypatch.context() as other_host:
        other_host.setattr(run_ledger_store, 'EXECUTION_OWNER_ID', 'another-host')
        with pytest.raises(TerminalRunTransitionError):
            await store.finalize_run(run_id='r', status='completed')
    recovered = await store.finalize_run(run_id='r', status='completed')
    assert (recovered['status'], recovered['status_reason']) == ('completed', None)


@pytest.mark.parametrize('action', ['cancel', 'claim', 'reap'])
async def test_concurrent_terminal_run_cannot_be_cancelled_or_dispatched(store, action):
    await queued(store)
    if action == 'reap':
        await store.claim_next_run(runtime_id='old', lease_seconds=1)
        operation = store.release_expired_claims(now=NOW + datetime.timedelta(seconds=1))
    elif action == 'claim':
        operation = store.claim_next_run(runtime_id='late')
    else:
        operation = store.request_cancel(run_id='r', status_reason='late stop')

    result = await behind_write(
        store,
        update_run(status='completed', status_reason='done', claim_token=None, claimed_by_runtime_id=None),
        operation,
    )
    assert result == ([] if action == 'reap' else None)
    row = await store.get_run('r')
    assert (row['status'], row['status_reason'], row['cancel_requested_at']) == ('completed', 'done', None)


@pytest.mark.parametrize('action', ['renew', 'release'])
async def test_old_token_fenced_when_same_runtime_reclaims(store, action):
    await queued(store)
    claim = await store.claim_next_run(runtime_id='worker')
    fields = {'run_id': 'r', 'runtime_id': 'worker', 'claim_token': claim['claim_token']}
    operation = store.renew_claim(**fields, lease_seconds=5) if action == 'renew' else store.release_claim(**fields)
    assert await behind_write(store, update_run(claim_token='new-token', dispatch_attempts=2), operation) is None
    assert await store.validate_active_claim(run_id='r', runtime_id='worker', claim_token='new-token')
    assert not await store.validate_active_claim(**fields)
    assert (await store.get_run('r'))['claim_lease_expires_at'] == claim['claim_lease_expires_at']


async def test_renewal_checks_time_after_waiting_for_the_row(store, monkeypatch):
    await queued(store)
    claim = await store.claim_next_run(runtime_id='worker', lease_seconds=1)
    cutoff = NOW + datetime.timedelta(seconds=1)
    result = await behind_write(
        store,
        update_run(status_reason='still claimed'),
        store.renew_claim(run_id='r', runtime_id='worker', claim_token=claim['claim_token']),
        before_commit=lambda: monkeypatch.setattr(run_ledger_store, '_utc_now', lambda: cutoff),
    )
    assert result is None
    assert (await store.release_expired_claims())[0]['status'] == 'queued'


async def test_expiry_scan_preserves_a_renewed_claim(store):
    await queued(store)
    claim = await store.claim_next_run(runtime_id='worker', lease_seconds=1)
    cutoff = NOW + datetime.timedelta(seconds=1)
    result = await behind_write(
        store,
        update_run(claim_lease_expires_at=(cutoff + datetime.timedelta(minutes=1)).replace(tzinfo=None)),
        store.release_expired_claims(now=cutoff),
    )
    assert result == []
    assert await store.validate_active_claim(run_id='r', runtime_id='worker', claim_token=claim['claim_token'])


async def test_claim_expires_during_ownership_lookup(store, monkeypatch):
    await queued(store)
    claim = await store.claim_next_run(runtime_id='worker', lease_seconds=1)
    read_row = store._get_run_row

    async def read_at_expiry(session, run_id):
        row = await read_row(session, run_id)
        monkeypatch.setattr(run_ledger_store, '_utc_now', lambda: NOW + datetime.timedelta(seconds=1))
        return row

    monkeypatch.setattr(store, '_get_run_row', read_at_expiry)
    assert not await store.validate_active_claim(run_id='r', runtime_id='worker', claim_token=claim['claim_token'])


async def test_concurrent_duplicate_append_returns_the_committed_event(store):
    await queued(store)
    event = await behind_write(
        store,
        sa.insert(AgentRunEvent).values(run_id='r', sequence=1, type='first', data_json='{}'),
        store.append_event(run_id='r', sequence=1, event_type='retry', usage={'tokens': 8}),
    )
    assert event['type'] == 'first'
    items, *_ = await store.page_run_events(run_id='r')
    assert items == [event]
    assert (await store.get_run('r'))['usage'] is None


async def test_scoped_claim_and_replay_with_overlapping_sequences(store):
    await queued(store, 'other', 'workspace-b')
    await queued(store, 'mine', 'workspace-a')
    claim = await store.claim_next_run(runtime_id='worker', workspace_id='workspace-a')
    assert claim['run_id'] == 'mine'
    assert (await store.get_run('other'))['status'] == 'queued'
    for run_id in ('other', 'mine'):
        for seq in (2, 4, 7):
            await store.append_event(run_id=run_id, sequence=seq, event_type=run_id)
    page, cursor, _, more = await store.page_run_events(run_id='mine', after_sequence=2, limit=1)
    assert [(e['type'], e['sequence']) for e in page] == [('mine', 4)]
    assert more and cursor == 4
    page, cursor, _, more = await store.page_run_events(run_id='mine', after_sequence=cursor, limit=1)
    assert [(e['type'], e['sequence']) for e in page] == [('mine', 7)]
    assert not more and cursor is None


def orchestrate(store, connector):
    return AgentRunOrchestrator(FakeApplication(connector, store.engine), FakeRegistry(make_descriptor()))


@pytest.mark.parametrize('invalid', ['bad', float('inf')])
async def test_sequence_repair_gap_fill_and_replay_agree_with_delivery(store, invalid):
    frames = [(invalid, 'a'), (1, 'duplicate'), (3, 'c'), (3, 'duplicate'), (2, 'b'), (2, 'duplicate'), (None, 'd')]
    connector = FakePluginConnector(
        results=[
            {'type': 'message.delta', 'sequence': seq, 'data': {'chunk': {'role': 'assistant', 'content': text}}}
            for seq, text in frames
        ]
    )
    orchestrator = orchestrate(store, connector)
    assert [msg.content async for msg in orchestrator.run_from_query(make_query())] == ['a', 'c', 'b', 'd']
    events, *_ = await store.page_run_events(run_id=connector.contexts[0]['run_id'])
    assert [(e['sequence'], e['data']['chunk']['content']) for e in events] == [(1, 'a'), (2, 'b'), (3, 'c'), (4, 'd')]


async def test_state_update_observes_cancel_before_the_next_result(store):
    class Connector(FakePluginConnector):
        async def run_runner(self, **kwargs):
            run_id = kwargs['context']['run_id']
            self.contexts.append(kwargs['context'])
            await store.request_cancel(run_id=run_id, status_reason='stop')
            yield {'type': 'state.updated', 'data': {'scope': 'conversation', 'key': 'x', 'value': 'first'}}
            yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}

    connector = Connector()
    orchestrator = orchestrate(store, connector)
    with pytest.raises(RunnerExecutionError) as error:
        _ = [msg async for msg in orchestrator.run_from_query(make_query())]
    assert error.value.error_code == 'cancelled'
    run_id = connector.contexts[0]['run_id']
    row = await store.get_run(run_id)
    assert (row['status'], row['status_reason']) == ('cancelled', 'stop')
    events, *_ = await store.page_run_events(run_id=run_id)
    assert [(e['source'], e['type']) for e in events] == [('runner', 'state.updated'), ('host', 'run.failed')]
    assert await orchestrator._session_registry.get(run_id) is None


async def test_consumer_cancellation_during_session_removal_finishes_cleanup(store, monkeypatch):
    connector = FakePluginConnector(results=[{'type': 'run.completed', 'data': {}}])
    orchestrator = orchestrate(store, connector)
    entered = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    unregister = orchestrator._session_registry.unregister
    close = ReplyStreamSession.close

    async def unregister_after_release(run_id):
        entered.set()
        await release.wait()
        return await unregister(run_id)

    async def record_close(session):
        await close(session)
        closed.set()

    monkeypatch.setattr(orchestrator._session_registry, 'unregister', unregister_after_release)
    monkeypatch.setattr(ReplyStreamSession, 'close', record_close)

    async def consume():
        return [item async for item in orchestrator.run_from_query(make_query())]

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        run_id = connector.contexts[0]['run_id']
        assert await orchestrator._session_registry.get(run_id) is None
        assert closed.is_set()
        assert (await store.get_run(run_id))['status'] == 'completed'
    finally:
        release.set()
        if connector.contexts:
            await unregister(connector.contexts[0]['run_id'])


async def test_second_cancellation_finishes_the_ledger_write(store, monkeypatch):
    running = asyncio.Event()
    finalizing = asyncio.Event()
    release = asyncio.Event()

    class Connector(FakePluginConnector):
        async def run_runner(self, **kwargs):
            self.contexts.append(kwargs['context'])
            running.set()
            await asyncio.Future()
            yield {}

    connector = Connector()
    orchestrator = orchestrate(store, connector)
    finalize = orchestrator.journal.finalize_run

    async def delayed_finalize(**kwargs):
        finalizing.set()
        await release.wait()
        return await finalize(**kwargs)

    monkeypatch.setattr(orchestrator.journal, 'finalize_run', delayed_finalize)

    async def consume():
        return [item async for item in orchestrator.run_from_query(make_query())]

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(running.wait(), timeout=5)
        task.cancel('consumer stopped')
        await asyncio.wait_for(finalizing.wait(), timeout=5)
        task.cancel('again')
        release.set()
        with pytest.raises(asyncio.CancelledError, match='consumer stopped'):
            await task
        run_id = connector.contexts[0]['run_id']
        row = await store.get_run(run_id)
        assert (row['status'], row['status_reason']) == ('cancelled', 'consumer_cancelled')
        assert await orchestrator._session_registry.get(run_id) is None
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_terminal_write_can_finish_after_runtime_budget(store):
    await queued(store)
    orchestrator = orchestrate(store, FakePluginConnector())
    with persistence_write_deadline(0):
        finished = await behind_write(
            store,
            update_run(status='running'),
            orchestrator._finalize_run(run_id='r', status='completed'),
        )
    assert finished['status'] == 'completed'
    assert (await store.get_run('r'))['finished_at'] is not None


@pytest.mark.parametrize('concurrent_status', [None, 'cancelled'])
async def test_exhausted_terminal_write_does_not_submit_a_contradictory_status(store, monkeypatch, concurrent_status):
    monkeypatch.setattr(execution_lease, '_scope_written_at', {})
    connector = FakePluginConnector(results=[{'type': 'run.completed', 'data': {}}])
    orchestrator = orchestrate(store, connector)
    statuses = []

    async def exhausted(**fields):
        statuses.append(fields['status'])
        raise PersistenceWriteTimeoutError('finalize_run')

    monkeypatch.setattr(orchestrator.journal, 'finalize_run', exhausted)
    with pytest.raises(PersistenceWriteTimeoutError):
        _ = [message async for message in orchestrator.run_from_query(make_query())]
    assert statuses == ['completed']
    run_id = connector.contexts[0]['run_id']
    row = await store.get_run(run_id)
    assert row['status'] == 'running'
    history, *_ = await store.page_run_events(run_id=run_id)
    assert [item['type'] for item in history] == ['run.completed']
    if concurrent_status:
        await store.finalize_run(run_id=run_id, status=concurrent_status)
    await execution_lease.run_execution_lease_tick(store.engine)
    settled = await store.get_run(run_id)
    assert settled['status'] == (concurrent_status or 'completed')
    assert settled['finished_at'] is not None


async def test_interaction_extension_reaches_next_nonterminal_journal_write(store, monkeypatch):
    connector = FakePluginConnector(
        results=[
            {'type': 'message.delta', 'data': {'chunk': {'role': 'assistant', 'content': value}}}
            for value in ('a', 'b')
        ]
    )
    orchestrator = orchestrate(store, connector)
    deadlines = []
    append = orchestrator.journal.append_run_result

    async def append_and_extend(**kwargs):
        deadlines.append(write_admission._current_deadline())
        result = await append(**kwargs)
        if len(deadlines) == 1:
            connector.contexts[0]['runtime']['deadline_at'] += 120
        return result

    monkeypatch.setattr(orchestrator.journal, 'append_run_result', append_and_extend)
    assert [msg.content async for msg in orchestrator.run_from_query(make_query())] == ['a', 'b']
    assert deadlines[1] - deadlines[0] == pytest.approx(120, abs=0.1)


@pytest.mark.parametrize(
    ('event_type', 'data', 'status', 'reason'),
    [
        ('run.completed', {}, 'completed', None),
        ('run.cancelled', {'reason': 'stop'}, 'cancelled', 'stop'),
        ('run.failed', {'error': 'error'}, 'failed', 'error'),
        ('run.failed', {'code': 'cancelled'}, 'cancelled', 'cancelled'),
    ],
)
async def test_expired_host_recovers_durable_terminal_event(store, event_type, data, status, reason):
    await store.create_run(run_id='r', event_id=None, binding_id=None, runner_id='runner', workspace_id='w')
    await store.append_event(run_id='r', sequence=1, event_type=event_type, data=data, usage={'tokens': 9})
    async with store.engine.begin() as conn:
        await conn.execute(
            update_run(execution_owner_id='previous-host', execution_lease_expires_at=NOW.replace(tzinfo=None))
        )
    assert await execution_lease.reconcile_execution_leases(store.engine, 'w', now=NOW.replace(tzinfo=None)) == 0
    run = await store.get_run('r')
    assert (run['status'], run['status_reason'], run['usage']) == (status, reason, {'tokens': 9})


@pytest.mark.parametrize('data', [{}, {'finish_reason': 'stop'}])
async def test_completion_appended_after_lease_reaper_replaces_interruption(store, data):
    await store.create_run(run_id='r', event_id=None, binding_id=None, runner_id='runner', workspace_id='w')
    now = NOW.replace(tzinfo=None)
    async with store.engine.begin() as conn:
        await conn.execute(update_run(execution_owner_id='previous-host', execution_lease_expires_at=now))
    assert await execution_lease.reconcile_execution_leases(store.engine, 'w', now=now) == 1
    interrupted = await store.get_run('r')
    assert (interrupted['status'], interrupted['status_reason']) == ('failed', execution_lease.INTERRUPTED_REASON)

    await store.append_event(run_id='r', sequence=1, event_type='run.completed', data=data)
    run = await store.get_run('r')
    assert (run['status'], run['status_reason']) == ('completed', data.get('finish_reason'))


async def test_deferred_completion_clears_interruption_reason(store):
    await store.create_run(run_id='r', event_id=None, binding_id=None, runner_id='runner', workspace_id='w')
    async with store.engine.begin() as conn:
        await conn.execute(update_run(status='failed', status_reason=execution_lease.INTERRUPTED_REASON))
    execution_lease.defer_run_outcome(store.engine, 'w', 'r', 'completed', None, None)
    await execution_lease.reconcile_execution_leases(store.engine, 'w')
    run = await store.get_run('r')
    assert (run['status'], run['status_reason']) == ('completed', None)
