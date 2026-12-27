"""Host handoffs share the ledger but never the external runtime queue."""

import asyncio
import datetime as dt
import time

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.run_ledger_store import HANDOFF_QUEUE, HandoffConflict, RunLedgerStore
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.monitoring import MonitoringMessage
from langbot.pkg.entity.persistence.schedule import ScheduledTaskRun
from langbot.pkg.utils import execution_lease

pytestmark = pytest.mark.asyncio
TARGET = dict(
    run_id='eba_child', workspace_id='space', runner_id='local', agent_id='one', binding_id='binding', event_id='event'
)
PAYLOAD = dict(owner=['account', 'alice'], fingerprint='request-1', event={'text': 'private'})
HOLDS = sa.Table('hold_probe', sa.MetaData(), sa.Column('run_id', sa.String, primary_key=True))


@pytest.fixture
async def ledger(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "ledger.db"}')
    try:
        async with engine.begin() as conn:
            for table in (AgentRun.__table__, AgentRunEvent.__table__, ExecutionLeaseScope.__table__, HOLDS):
                await conn.run_sync(table.create)
        yield RunLedgerStore(engine)
    finally:
        await engine.dispose()


async def hold(session):
    await session.execute(HOLDS.insert().values(run_id=TARGET['run_id']))


async def release(session):
    assert (await session.execute(HOLDS.delete())).rowcount == 1


async def accept(store, **overrides):
    options = dict(TARGET, payload=PAYLOAD, hold=hold, deadline_at=time.time() + 600)
    return await store.accept_handoff(**{**options, **overrides})


async def test_idempotent_accept_and_atomic_release(ledger):
    async def abort(session):
        await hold(session)
        raise RuntimeError('abort')

    with pytest.raises(RuntimeError, match='abort'):
        await accept(ledger, hold=abort)
    assert await ledger.get_run(TARGET['run_id']) is None
    results = await asyncio.gather(*(accept(ledger) for _ in range(5)))
    assert sum(created for _, created in results) == 1
    assert len({run['id'] for run, _ in results}) == 1
    for change in ({'fingerprint': 'changed'}, {'owner': ['account', 'bob']}):
        with pytest.raises(HandoffConflict):
            await accept(ledger, payload={**PAYLOAD, **change})
    with pytest.raises(HandoffConflict):
        await accept(ledger, workspace_id='other')
    assert await ledger.has_pending_handoffs('space')
    assert not await ledger.has_pending_handoffs('other')
    assert not await ledger.claim_handoff(workspace_id='other')
    assert not await ledger.request_cancel(run_id='eba_child')
    assert not await ledger.finalize_run(run_id='eba_child', status='failed')
    args = dict(workspace_id='space', run_id='eba_child', status='cancelled', status_reason='user')

    async def fail_release(session):
        await release(session)
        raise RuntimeError('rollback')

    with pytest.raises(RuntimeError, match='rollback'):
        await ledger.finish_handoff(**args, release=fail_release)
    assert (await ledger.get_run('eba_child'))['status'] == 'queued'
    await ledger.finish_handoff(**args, release=release)
    assert not await ledger.finish_handoff(**args, release=release)
    run, created = await accept(ledger)
    assert not created and run['status'] == 'cancelled'
    assert not await ledger.has_pending_handoffs('space')
    async with ledger.engine.connect() as conn:
        assert not await conn.scalar(sa.select(HOLDS.c.run_id))


async def test_only_current_host_claim_can_start_and_never_replay(ledger):
    await accept(ledger)
    assert await ledger.claim_next_run(runtime_id='remote') is None
    assert await ledger.claim_next_run(runtime_id='remote', queue_name=HANDOFF_QUEUE) is None
    await ledger.engine.dispose()
    store = RunLedgerStore(ledger.engine)
    claims = await asyncio.gather(*(store.claim_handoff(workspace_id='space') for _ in range(2)))
    [old] = [item for item in claims if item]
    assert old['handoff'] == PAYLOAD
    assert not await store.has_pending_handoffs('space')
    assert not await store.release_claim(run_id='eba_child', claim_token=old['claim_token'], status='failed')
    async with ledger.engine.begin() as conn:
        await conn.execute(sa.update(AgentRun).values(claim_lease_expires_at=dt.datetime(2001, 1, 1)))
    assert not await store.release_expired_claims(status='failed')
    assert await store.has_pending_handoffs('space')
    claim = await store.claim_handoff(workspace_id='space', run_id='eba_child')
    assert claim['dispatch_attempts'] == 2
    assert not await store.finish_handoff(
        run_id='eba_child',
        workspace_id='space',
        status='failed',
        status_reason='late',
        release=release,
        claim_token=old['claim_token'],
    )
    with pytest.raises(HandoffConflict):
        await store.create_run(**TARGET, handoff_token=old['claim_token'])
    with pytest.raises(HandoffConflict):
        await store.create_run(**dict(TARGET, agent_id='other'), handoff_token=claim['claim_token'])
    run = await store.create_run(
        **TARGET,
        handoff_token=claim['claim_token'],
        metadata={'input': 'private'},
        authorization={'granted': True, 'recovery_event': PAYLOAD['event']},
    )
    assert run['status'] == 'running' and run['queue_name'] is None and run['claimed_by_runtime_id'] is None
    assert 'private' not in str(run) and 'claim_token' not in run
    auth = await store.get_run_authorization('eba_child')
    assert auth == {'handoff': {'owner': PAYLOAD['owner'], 'fingerprint': 'request-1'}, 'granted': True}
    with pytest.raises(HandoffConflict):
        await store.create_run(**TARGET, handoff_token=claim['claim_token'])
    await store.append_event(run_id='eba_child', sequence=1, event_type='run.completed', data={'text': 'private'})
    await store.finalize_run(run_id='eba_child', status='completed')
    assert not await store.claim_handoff(workspace_id='space')
    with pytest.raises(HandoffConflict):
        await store.retry_run(run_id='eba_child')
    assert await store.page_run_events(run_id='eba_child') == ([], None, None, False)
    await store.create_run(**dict(TARGET, run_id='ebaxordinary'), status='queued')
    items, _, _, total = await store.list_runs(agent_id='one')
    assert total == 1 and items[0]['run_id'] == 'ebaxordinary'
    assert not await store.claim_handoff(workspace_id='space')
    assert (await store.claim_next_run(runtime_id='remote'))['run_id'] == 'ebaxordinary'


async def test_expired_request_cannot_enter_runner(ledger):
    await accept(ledger, deadline_at=time.time() - 20)
    claim = await ledger.claim_handoff(workspace_id='space')
    with pytest.raises(HandoffConflict):
        await ledger.create_run(**TARGET, handoff_token=claim['claim_token'])
    result = await ledger.finish_handoff(
        run_id='eba_child',
        workspace_id='space',
        status='timeout',
        status_reason='deadline',
        release=release,
        claim_token=claim['claim_token'],
    )
    assert result['status'] == 'timeout'
    assert not await ledger.claim_handoff(workspace_id='space')


async def test_second_start_cannot_take_over_or_release_live_handoff(ledger):
    deadline = int(time.time()) + 300.375
    await accept(ledger, deadline_at=deadline)
    claim = await ledger.claim_handoff(workspace_id='space')
    assert claim['deadline_at'] == deadline
    token = claim['claim_token']
    starts = await asyncio.gather(
        *(ledger.create_run(**TARGET, handoff_token=token) for _ in range(2)), return_exceptions=True
    )
    assert sum(isinstance(item, HandoffConflict) for item in starts) == 1
    [started] = [item for item in starts if isinstance(item, dict)]
    assert started['status'] == 'running' and started['run_id'] == claim['run_id']
    assert not await ledger.has_pending_handoffs('space')
    assert not await ledger.finish_handoff(
        workspace_id='space',
        run_id='eba_child',
        status='failed',
        status_reason='late',
        release=release,
        claim_token=token,
    )
    async with ledger.engine.connect() as conn:
        assert (await conn.scalar(sa.select(HOLDS.c.run_id))) == 'eba_child'
    assert await ledger.request_cancel(run_id='eba_child')
    await ledger.finalize_run(run_id='eba_child', status='cancelled')
    same, created = await accept(ledger)
    assert not created and same['status'] == 'cancelled'


async def test_late_finalizer_cannot_replace_reaped_or_foreign_handoff(ledger):
    await accept(ledger)
    claim = await ledger.claim_handoff(workspace_id='space')
    await ledger.create_run(**TARGET, handoff_token=claim['claim_token'])
    async with ledger.engine.begin() as conn:
        await conn.execute(sa.update(AgentRun).values(execution_owner_id='successor'))
    row = await ledger.finalize_run(run_id='eba_child', status='failed', status_reason='late')
    assert row['status'] == 'running'
    async with ledger.engine.begin() as conn:
        await conn.execute(sa.update(AgentRun).values(status='completed', status_reason='won'))
    row = await ledger.finalize_run(run_id='eba_child', status='failed', status_reason='late')
    assert (row['status'], row['status_reason']) == ('completed', 'won')


@pytest.fixture
async def running_handoff(ledger):
    # Lease maintenance scans these other execution types in the same Workspace.
    async with ledger.engine.begin() as conn:
        for table in (MonitoringMessage.__table__, ScheduledTaskRun.__table__):
            await conn.run_sync(table.create)
    await accept(ledger)
    claim = await ledger.claim_handoff(workspace_id='space')
    await ledger.create_run(**TARGET, handoff_token=claim['claim_token'])
    return ledger


async def _expire_writer(store):
    async with store.engine.begin() as conn:
        await conn.execute(
            sa.update(AgentRun).values(execution_lease_expires_at=dt.datetime.now(dt.UTC).replace(tzinfo=None))
        )


@pytest.mark.parametrize('lost', ['expired', 'reaped', 'foreign', 'cancelled'])
async def test_handoff_rejects_late_events_and_deferred_outcome(running_handoff, lost):
    store = running_handoff
    if lost == 'foreign':
        async with store.engine.begin() as conn:
            await conn.execute(sa.update(AgentRun).values(execution_owner_id='other'))
    elif lost == 'cancelled':
        await store.request_cancel(run_id='eba_child')
        await store.finalize_run(run_id='eba_child', status='cancelled', status_reason='winner')
    else:
        await _expire_writer(store)
        if lost == 'reaped':
            assert await execution_lease.reconcile_execution_leases(store.engine, 'space') == 1

    prior = await store.get_run('eba_child')
    try:
        await store.append_event(
            run_id='eba_child',
            sequence=1,
            event_type='run.completed',
            data={'finish_reason': 'late'},
            usage={'tokens': 99},
            deadline_at=500,
        )
    except HandoffConflict:
        pass
    assert await store.get_run('eba_child') == prior
    async with store.engine.connect() as conn:
        assert (await conn.scalar(sa.select(sa.func.count(AgentRunEvent.id)))) == 0
    assert await store.finalize_run(run_id='eba_child', status='completed') == prior
    execution_lease.defer_run_outcome(store.engine, 'space', 'eba_child', 'completed', 'late', {'tokens': 99})
    await execution_lease.reconcile_execution_leases(store.engine, 'space')
    actual = await store.get_run('eba_child')
    if lost == 'expired':
        assert (actual['status'], actual['status_reason']) == ('failed', execution_lease.INTERRUPTED_REASON)
    else:
        assert actual == prior


@pytest.mark.parametrize('terminal,expected', [('run.completed', 'completed'), ('run.cancelled', 'cancelled')])
async def test_handoff_reaps_durable_event_before_deferred_write(running_handoff, terminal, expected):
    store = running_handoff
    await store.append_event(run_id='eba_child', sequence=1, event_type=terminal, usage={'tokens': 3})
    await _expire_writer(store)
    execution_lease.defer_run_outcome(store.engine, 'space', 'eba_child', 'failed', 'late', {'tokens': 99})
    await execution_lease.reconcile_execution_leases(store.engine, 'space')
    row = await store.get_run('eba_child')
    assert (row['status'], row['usage']) == (expected, {'tokens': 3})


@pytest.mark.parametrize('cancel_first', [True, False])
async def test_handoff_deferred_completion_racing_cancellation(running_handoff, cancel_first):
    store = running_handoff
    execution_lease.defer_run_outcome(store.engine, 'space', 'eba_child', 'completed', 'done', None)
    if cancel_first:
        await store.finalize_run(run_id='eba_child', status='cancelled', status_reason='winner')
    await execution_lease.reconcile_execution_leases(store.engine, 'space')
    final = await store.finalize_run(run_id='eba_child', status='cancelled', status_reason='late')
    assert (final['status'], final['status_reason']) == (
        ('cancelled', 'winner') if cancel_first else ('completed', 'done')
    )


async def test_expiry_while_waiting_for_event_lock_rejects_the_append(running_handoff, monkeypatch):
    from langbot.pkg.agent.runner import run_ledger_store
    from tests.unit_tests.agent.test_runner_ledger_hardening import behind_write

    now = dt.datetime.now(dt.UTC)
    expires = now + dt.timedelta(seconds=1)
    monkeypatch.setattr(run_ledger_store, '_utc_now', lambda: now)
    with pytest.raises(HandoffConflict):
        await behind_write(
            running_handoff,
            sa.update(AgentRun).values(execution_lease_expires_at=expires.replace(tzinfo=None)),
            running_handoff.append_event(run_id='eba_child', sequence=1, event_type='run.completed'),
            before_commit=lambda: monkeypatch.setattr(run_ledger_store, '_utc_now', lambda: expires),
        )
    assert (
        await execution_lease.reconcile_execution_leases(
            running_handoff.engine,
            'space',
            now=expires.replace(tzinfo=None),
        )
        == 1
    )


async def test_deferred_outcome_must_still_own_lease_after_lock_wait(running_handoff, monkeypatch):
    from tests.unit_tests.agent.test_runner_ledger_hardening import behind_write

    store = running_handoff
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    expires = now + dt.timedelta(seconds=1)
    monkeypatch.setattr(execution_lease, '_utc_now', lambda: now)
    execution_lease.defer_run_outcome(store.engine, 'space', 'eba_child', 'completed', 'late', None)
    await behind_write(
        store,
        sa.update(AgentRun).values(execution_lease_expires_at=expires),
        execution_lease._finish_deferred_runs(store.engine, 'space', execution_lease.OWNER_ID, None, now),
        before_commit=lambda: monkeypatch.setattr(execution_lease, '_utc_now', lambda: expires),
    )
    assert await execution_lease.reconcile_execution_leases(store.engine, 'space', now=expires) == 1
