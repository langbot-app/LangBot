"""Behavioral boundaries for the RunLedgerStore write-admission paths."""

from __future__ import annotations

import asyncio
import datetime
from unittest.mock import Mock

import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from langbot.pkg.agent.runner import run_ledger_store as ledger_module
from langbot.pkg.agent.runner.event_log_store import EventLogStore
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRuntime
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.resource_url import ResourceURL
from langbot.pkg.persistence.write_admission import enable_sqlite_write_queue, write_slot


UTC = datetime.timezone.utc
FIXED_NOW = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.fixture
async def engine(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/ledger-boundaries.db')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
def store(engine):
    return RunLedgerStore(engine)


def _epoch(value: datetime.datetime) -> int:
    return int(value.timestamp())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'event_type,status', [('run.completed', 'completed'), ('run.cancelled', 'cancelled'), ('run.failed', 'failed')]
)
async def test_split_drains_terminal_writes_while_ordinary_events_wait(store, event_type, status):
    enable_sqlite_write_queue(store.engine, separate_status=True)
    await store.create_run(run_id='done', event_id=None, binding_id=None, runner_id='runner')

    async def finish():
        await store.append_event(run_id='done', sequence=2, event_type=event_type)
        # The recovery event must be durable before changing the run status.
        assert (await store.get_run('done'))['status'] == 'running'
        assert (await store.page_run_events(run_id='done'))[0][0]['type'] == event_type
        return await store.finalize_run(run_id='done', status=status, usage={'tokens': 9})

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        async with write_slot(store.engine):
            ordinary = tasks.create_task(
                store.append_event(
                    run_id='done',
                    sequence=1,
                    event_type='message.delta',
                    usage={'tokens': 1},
                    deadline_at=1_900_000_000,
                )
            )
            result = await tasks.create_task(finish())
            assert result['status'] == status
            assert not ordinary.done()
    assert ordinary.result()['type'] == 'message.delta'
    assert await store.get_run('done') == result


@pytest.mark.asyncio
async def test_steering_acknowledgement_does_not_wait_for_ordinary_writes(store):
    enable_sqlite_write_queue(store.engine, separate_status=True)
    events = EventLogStore(store.engine)
    steering = {'status': 'claimed', 'delivery_id': 'delivery', 'delivery_run_id': 'run'}
    await events.append_event(
        event_id='follow-up', event_type='message.received', source='platform', metadata={'steering': steering}
    )

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        async with write_slot(store.engine):
            acknowledged = await tasks.create_task(events.acknowledge_steering_deliveries(['delivery'], run_id='run'))

    assert acknowledged == ['delivery']
    assert (await events.get_event('follow-up'))['metadata']['steering']['status'] == 'acknowledged'


@pytest.mark.asyncio
async def test_result_writes_use_the_locked_parent_snapshot(store):
    await store.create_run(run_id='done', event_id=None, binding_id=None, runner_id='runner', deadline_at=1_900_000_000)
    sql = []

    @sqlalchemy.event.listens_for(store.engine.sync_engine, 'before_cursor_execute')
    def track(conn, cursor, statement, parameters, context, many):
        sql.append(statement.strip().upper())

    await store.append_event(run_id='done', sequence=1, event_type='message.delta', deadline_at=1_900_000_000)
    [lock] = [q for q in sql if q.startswith('UPDATE AGENT_RUN SET')]
    assert 'AUTHORIZATION_JSON' not in lock and 'METADATA_JSON' not in lock
    await store.append_event(run_id='done', sequence=2, event_type='run.completed', usage={'tokens': 9})
    await store.finalize_run(run_id='done', status='completed')
    assert not any(q.startswith('SELECT') and 'FROM AGENT_RUN' in q for q in sql)
    assert (await store.get_run('done'))['usage'] == {'tokens': 9}


@pytest.mark.asyncio
async def test_append_event_replays_same_sequence_without_duplication(store):
    await store.create_run(run_id='run-event', event_id=None, binding_id=None, runner_id='runner')

    first = await store.append_event(run_id='run-event', sequence=1, event_type='message.delta', data={'n': 1})
    replay = await store.append_event(run_id='run-event', sequence=1, event_type='message.delta', data={'n': 2})

    assert replay['id'] == first['id']
    assert replay['data'] == {'n': 1}
    assert replay['source'] == 'runner'
    events, *_ = await store.page_run_events(run_id='run-event')
    assert [event['sequence'] for event in events] == [1]


@pytest.mark.asyncio
async def test_delta_renews_deadline_without_pre_reads_and_replay_has_no_effect(store, monkeypatch):
    await store.create_run(run_id='delta', event_id=None, binding_id=None, runner_id='runner')
    notify = Mock()
    monkeypatch.setattr(ledger_module.inflight_hub, 'notify_run', notify)
    reads = []

    def track_reads(conn, cursor, statement, parameters, context, many):
        if statement.lstrip().upper().startswith('SELECT'):
            reads.append(statement)

    engine = store.engine.sync_engine
    sqlalchemy.event.listen(engine, 'before_cursor_execute', track_reads)
    try:
        first = await store.append_event(
            run_id='delta', sequence=1, event_type='message.delta', data={'text': 'one'}, deadline_at=1_900_000_000_000
        )
    finally:
        sqlalchemy.event.remove(engine, 'before_cursor_execute', track_reads)
    assert reads == []
    replay = await store.append_event(
        run_id='delta', sequence=1, event_type='message.delta', data={'text': 'two'}, deadline_at=1_900_000_009
    )
    assert replay == first
    assert (await store.get_run('delta'))['deadline_at'] == 1_900_000_000
    notify.assert_called_once_with('delta', 'message.delta')


@pytest.mark.asyncio
async def test_delta_with_unchanged_deadline_preserves_run_timestamp(store, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(ledger_module, '_utc_now', lambda: FIXED_NOW)
        await store.create_run(
            run_id='fixed', event_id=None, binding_id=None, runner_id='runner', deadline_at=1_900_000_000
        )

    await store.append_event(run_id='fixed', sequence=1, event_type='message.delta', deadline_at=1_900_000_000)
    assert (await store.get_run('fixed'))['updated_at'] == _epoch(FIXED_NOW)


@pytest.mark.asyncio
async def test_deadline_update_failure_rolls_back_event_and_suppresses_notification(store, monkeypatch):
    await store.create_run(run_id='rollback', event_id=None, binding_id=None, runner_id='runner')
    notify = Mock()
    monkeypatch.setattr(ledger_module.inflight_hub, 'notify_run', notify)

    def fail_renewal(conn, cursor, statement, parameters, context, many):
        if statement.upper().startswith('UPDATE AGENT_RUN SET ') and 'deadline_at=' in statement:
            raise RuntimeError('renewal failed')

    sqlalchemy.event.listen(store.engine.sync_engine, 'before_cursor_execute', fail_renewal)
    try:
        with pytest.raises(RuntimeError, match='renewal failed'):
            await store.append_event(run_id='rollback', sequence=1, event_type='message.delta', deadline_at=1234)
    finally:
        sqlalchemy.event.remove(store.engine.sync_engine, 'before_cursor_execute', fail_renewal)
    assert (await store.page_run_events(run_id='rollback'))[0] == []
    notify.assert_not_called()
    await store.append_event(run_id='rollback', sequence=1, event_type='message.delta', deadline_at=1234)
    notify.assert_called_once_with('rollback', 'message.delta')


@pytest.mark.asyncio
async def test_replayed_event_cannot_publish_new_resource_urls(store):
    await store.create_run(run_id='media', event_id=None, binding_id=None, runner_id='runner')
    event = await store.append_event(
        run_id='media', sequence=1, event_type='message.completed', data={'url': 'https://example.com/first'}
    )
    assert (
        await store.append_event(
            run_id='media', sequence=1, event_type='message.completed', metadata={'url': 'https://example.com/retry'}
        )
        == event
    )
    async with store.engine.connect() as conn:
        assert (await conn.scalars(sqlalchemy.select(ResourceURL.url))).all() == ['https://example.com/first']


@pytest.mark.asyncio
async def test_append_event_promotes_latest_usage_snapshot(store):
    await store.create_run(run_id='run-usage', event_id=None, binding_id=None, runner_id='runner')

    await store.append_event(run_id='run-usage', sequence=1, event_type='llm.usage', usage={'prompt_tokens': 1})
    latest = await store.append_event(
        run_id='run-usage', sequence=2, event_type='llm.usage', usage={'prompt_tokens': 5}
    )

    run = await store.get_run('run-usage')
    assert run['usage'] == {'prompt_tokens': 5}
    assert latest['usage'] == {'prompt_tokens': 5}


@pytest.mark.asyncio
async def test_append_event_without_sequence_reports_missing_run(store):
    with pytest.raises(ValueError, match='Run missing-event not found'):
        await store.append_event(run_id='missing-event', sequence=None, event_type='run.failed')


@pytest.mark.asyncio
async def test_append_event_notifies_inflight_with_run_and_type(store, monkeypatch):
    notify = Mock()
    monkeypatch.setattr(ledger_module.inflight_hub, 'notify_run', notify)
    await store.create_run(run_id='run-notify', event_id=None, binding_id=None, runner_id='runner')

    await store.append_event(run_id='run-notify', sequence=1, event_type='message.completed')

    notify.assert_called_once_with('run-notify', 'message.completed')


@pytest.mark.asyncio
async def test_append_event_allocates_host_sequence_and_keeps_runs_isolated(store):
    await store.create_run(run_id='run-a', event_id=None, binding_id=None, runner_id='runner')
    await store.create_run(run_id='run-b', event_id=None, binding_id=None, runner_id='runner')

    first = await store.append_event(
        run_id='run-a', sequence=None, event_type='run.started', metadata={'origin': 'host'}
    )
    second = await store.append_event(run_id='run-a', sequence=None, event_type='run.completed')
    other = await store.append_event(run_id='run-b', sequence=1, event_type='run.started')

    assert (first['sequence'], second['sequence'], other['sequence']) == (1, 2, 1)
    assert first['created_at'] is not None
    assert first['metadata'] == {'origin': 'host'}
    events, *_ = await store.page_run_events(run_id='run-a')
    assert [event['type'] for event in events] == ['run.started', 'run.completed']


@pytest.mark.asyncio
async def test_request_cancel_pins_timestamp_and_keeps_explicit_reason(store, monkeypatch):
    monkeypatch.setattr(ledger_module, '_utc_now', lambda: FIXED_NOW)
    notify = Mock()
    monkeypatch.setattr(ledger_module.inflight_hub, 'notify', notify)
    await store.create_run(
        run_id='run-cancel',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        workspace_id='workspace-cancel',
        status='queued',
    )
    notify.reset_mock()

    cancelled = await store.request_cancel(run_id='run-cancel', status_reason='user asked')

    assert cancelled['cancel_requested_at'] == _epoch(FIXED_NOW)
    assert cancelled['status_reason'] == 'user asked'
    assert cancelled['status'] == 'queued'
    notify.assert_called_once_with('workspace-cancel')

    repeated = await store.request_cancel(run_id='run-cancel')
    assert repeated['status_reason'] == 'user asked'


@pytest.mark.asyncio
async def test_register_runtime_records_default_and_minimum_deadline(store, monkeypatch):
    monkeypatch.setattr(ledger_module, '_utc_now', lambda: FIXED_NOW)

    registered = await store.register_runtime(
        runtime_id='runtime-default',
        endpoint='http://runtime-default',
        version='1.2.3',
        capabilities={'stream': True},
        labels={'region': 'test'},
        metadata={'slot_count': 2},
    )

    assert registered['endpoint'] == 'http://runtime-default'
    assert registered['version'] == '1.2.3'
    assert registered['created_at'] == _epoch(FIXED_NOW)
    assert registered['updated_at'] == _epoch(FIXED_NOW)
    assert registered['last_heartbeat_at'] == _epoch(FIXED_NOW)
    assert registered['heartbeat_deadline_at'] == _epoch(FIXED_NOW + datetime.timedelta(seconds=60))

    minimal = await store.register_runtime(runtime_id='runtime-minimal', heartbeat_deadline_seconds=1)
    assert minimal['heartbeat_deadline_at'] == _epoch(FIXED_NOW + datetime.timedelta(seconds=1))


@pytest.mark.asyncio
async def test_register_runtime_updates_existing_endpoint_and_version(store):
    await store.register_runtime(runtime_id='runtime-update', endpoint='http://old', version='1.0.0')
    updated = await store.register_runtime(runtime_id='runtime-update', endpoint='http://new', version='2.0.0')

    assert updated['endpoint'] == 'http://new'
    assert updated['version'] == '2.0.0'


@pytest.mark.asyncio
async def test_register_runtime_preserves_display_name_and_defaults_capabilities(store):
    await store.register_runtime(runtime_id='runtime-display', display_name='Runtime Display')
    defaulted = await store.get_runtime('runtime-display')
    assert defaulted['status'] == 'online'
    assert defaulted['display_name'] == 'Runtime Display'
    assert defaulted['capabilities'] == {}

    updated = await store.register_runtime(
        runtime_id='runtime-display', display_name='Runtime Display', capabilities={'stream': True}
    )
    assert updated['display_name'] == 'Runtime Display'
    assert updated['capabilities'] == {'stream': True}


@pytest.mark.asyncio
async def test_heartbeat_merges_metadata_but_replaces_capabilities(store, monkeypatch):
    monkeypatch.setattr(ledger_module, '_utc_now', lambda: FIXED_NOW)
    await store.register_runtime(
        runtime_id='runtime-heartbeat',
        capabilities={'stream': True, 'images': True},
        labels={'region': 'test'},
        metadata={'slot_count': 2},
    )

    heartbeat = await store.heartbeat_runtime(
        runtime_id='runtime-heartbeat',
        capabilities={'stream': False},
        metadata={'active_runs': 1},
        heartbeat_deadline_seconds=1,
    )

    assert heartbeat['capabilities'] == {'stream': False}
    assert heartbeat['labels'] == {'region': 'test'}
    assert heartbeat['metadata'] == {'slot_count': 2, 'active_runs': 1}
    assert heartbeat['last_heartbeat_at'] == _epoch(FIXED_NOW)
    assert heartbeat['heartbeat_deadline_at'] == _epoch(FIXED_NOW + datetime.timedelta(seconds=1))


@pytest.mark.asyncio
async def test_heartbeat_uses_default_window_and_replaces_labels(store, monkeypatch):
    monkeypatch.setattr(ledger_module, '_utc_now', lambda: FIXED_NOW)
    await store.register_runtime(runtime_id='runtime-default-heartbeat', labels={'region': 'old'})

    heartbeat = await store.heartbeat_runtime(runtime_id='runtime-default-heartbeat', labels={'region': 'new'})

    assert heartbeat['status'] == 'online'
    assert heartbeat['labels'] == {'region': 'new'}
    assert heartbeat['heartbeat_deadline_at'] == _epoch(FIXED_NOW + datetime.timedelta(seconds=60))


@pytest.mark.asyncio
async def test_heartbeat_replaces_non_dict_metadata_instead_of_merging(store, engine):
    await store.register_runtime(runtime_id='runtime-list-metadata')
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        await session.execute(
            sqlalchemy.update(AgentRuntime)
            .where(AgentRuntime.runtime_id == 'runtime-list-metadata')
            .values(metadata_json='[]')
        )
        await session.commit()

    heartbeat = await store.heartbeat_runtime(runtime_id='runtime-list-metadata', metadata={'active': 1})

    assert heartbeat['metadata'] == {'active': 1}


@pytest.mark.asyncio
async def test_renew_claim_uses_requested_lease_window(store, monkeypatch):
    await store.create_run(
        run_id='run-renew', event_id=None, binding_id=None, runner_id='runner', status='queued', queue_name='default'
    )
    claimed = await store.claim_next_run(runtime_id='runtime-renew', queue_name='default')
    token = claimed['claim_token']

    monkeypatch.setattr(ledger_module, '_utc_now', lambda: FIXED_NOW)
    renewed = await store.renew_claim(run_id='run-renew', claim_token=token, lease_seconds=1)
    assert renewed['claim_lease_expires_at'] == _epoch(FIXED_NOW + datetime.timedelta(seconds=1))

    default = await store.renew_claim(run_id='run-renew', claim_token=token)
    assert default['claim_lease_expires_at'] == _epoch(FIXED_NOW + datetime.timedelta(seconds=60))


@pytest.mark.asyncio
async def test_release_expired_claims_honours_exact_expiry_order_and_limit(store, engine):
    await store.create_run(
        run_id='run-expired-late',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        status='queued',
        queue_name='default',
    )
    await store.create_run(
        run_id='run-expired-early',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        status='queued',
        queue_name='default',
    )
    await store.claim_next_run(runtime_id='runtime-a', queue_name='default')
    await store.claim_next_run(runtime_id='runtime-b', queue_name='default')

    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    exact = FIXED_NOW
    async with session_factory() as session:
        await session.execute(
            sqlalchemy.update(AgentRun)
            .where(AgentRun.run_id == 'run-expired-late')
            .values(claim_lease_expires_at=exact.replace(tzinfo=None), status='claimed')
        )
        await session.execute(
            sqlalchemy.update(AgentRun)
            .where(AgentRun.run_id == 'run-expired-early')
            .values(
                claim_lease_expires_at=(exact - datetime.timedelta(seconds=5)).replace(tzinfo=None),
                status='claimed',
            )
        )
        await session.commit()

    first = await store.release_expired_claims(now=exact, limit=0)
    assert [run['run_id'] for run in first] == ['run-expired-early']

    second = await store.release_expired_claims(now=exact)
    assert [run['run_id'] for run in second] == ['run-expired-late']
    assert second[0]['status_reason'] == 'claim lease expired'
    assert second[0]['finished_at'] is None

    async with session_factory() as session:
        row = (
            (await session.execute(sqlalchemy.select(AgentRun).where(AgentRun.run_id == 'run-expired-late')))
            .scalars()
            .first()
        )
        assert row.claim_token is None
        assert row.claim_lease_expires_at is None
        assert row.claimed_by_runtime_id is None


@pytest.mark.asyncio
async def test_release_expired_claims_skips_unclaimed_and_active_leases(store, engine):
    await store.create_run(
        run_id='run-active-lease',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        status='queued',
        queue_name='default',
    )
    await store.claim_next_run(runtime_id='runtime-a', queue_name='default')
    await store.create_run(
        run_id='run-queued-expired',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        status='queued',
        queue_name='default',
    )

    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        await session.execute(
            sqlalchemy.update(AgentRun)
            .where(AgentRun.run_id == 'run-queued-expired')
            .values(claim_lease_expires_at=(FIXED_NOW - datetime.timedelta(seconds=5)).replace(tzinfo=None))
        )
        await session.execute(
            sqlalchemy.update(AgentRun)
            .where(AgentRun.run_id == 'run-active-lease')
            .values(claim_lease_expires_at=(FIXED_NOW + datetime.timedelta(seconds=5)).replace(tzinfo=None))
        )
        await session.commit()

    released = await store.release_expired_claims(now=FIXED_NOW)

    assert released == []


@pytest.mark.asyncio
async def test_release_expired_claims_marks_terminal_finished_at(store, engine):
    await store.create_run(
        run_id='run-terminal-release',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        status='queued',
        queue_name='default',
    )
    await store.claim_next_run(runtime_id='runtime-a', queue_name='default')

    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        await session.execute(
            sqlalchemy.update(AgentRun)
            .where(AgentRun.run_id == 'run-terminal-release')
            .values(claim_lease_expires_at=(FIXED_NOW - datetime.timedelta(seconds=5)).replace(tzinfo=None))
        )
        await session.commit()

    released = await store.release_expired_claims(now=FIXED_NOW, status='failed', status_reason='lease lost')

    assert [run['run_id'] for run in released] == ['run-terminal-release']
    assert released[0]['status_reason'] == 'lease lost'
    assert released[0]['finished_at'] == _epoch(FIXED_NOW)


@pytest.mark.asyncio
async def test_pin_skill_revision_rejects_terminal_runs_and_preserves_existing_binding(store):
    await store.create_run(
        run_id='run-pin',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        workspace_id='ws-pin',
        status='queued',
    )

    assert await store.pin_skill_revision('run-pin', 'ws-pin', 'demo', 'v2') == 'v2'
    assert await store.pin_skill_revision('run-pin', 'ws-pin', 'demo', 'v3') == 'v2'
    pinned = await store.get_run('run-pin')
    assert pinned['metadata']['activated_skills'] == {'demo': 'v2'}

    with pytest.raises(ValueError, match='Skill activation requires an active run in the current Workspace'):
        await store.pin_skill_revision('run-pin', 'other-workspace', 'demo', 'v4')
    await store.finalize_run(run_id='run-pin', status='completed')
    with pytest.raises(ValueError, match='Skill activation requires an active run in the current Workspace'):
        await store.pin_skill_revision('run-pin', 'ws-pin', 'other', 'v1')


@pytest.mark.asyncio
async def test_pin_skill_revision_only_updates_the_target_run(store):
    await store.create_run(
        run_id='run-pin-target',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        workspace_id='ws-pin',
        status='queued',
    )
    await store.create_run(
        run_id='run-pin-other',
        event_id=None,
        binding_id=None,
        runner_id='runner',
        workspace_id='ws-pin',
        status='queued',
    )

    await store.pin_skill_revision('run-pin-target', 'ws-pin', 'demo', 'v1')

    assert (await store.get_run('run-pin-target'))['metadata'] == {'activated_skills': {'demo': 'v1'}}
    assert (await store.get_run('run-pin-other'))['metadata'] == {}
