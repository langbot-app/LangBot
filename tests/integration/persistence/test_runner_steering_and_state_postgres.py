"""PostgreSQL characterization tests for Runner persistent state and steering event log.

Covers:
- PersistentStateStore._upsert_state_row() on real PostgreSQL (first insert,
  on_conflict_do_update overwrite preserving created_at/id, concurrent first
  writes, multi-tenant/multi-scope isolation, list/delete, and non-sqlite/pg
  fallback dialect behavior).
- EventLogStore on real PostgreSQL (_steering_field JSON extraction in
  list_pending_steering / acknowledge_steering_deliveries / dropped-audit
  exclusion / live-run ownership fencing, append_event transaction semantics
  and conflict-fill rules, and unsupported-dialect fail-closed paths).

Run on a disposable PostgreSQL via TEST_POSTGRES_URL. Each case owns an
isolated schema and an unprivileged role.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import time
import uuid
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.agent.runner.event_log_store import EventLogStore
from langbot.pkg.agent.runner.host_models import AgentBinding, AgentEventEnvelope, BindingScope, StatePolicy
from langbot.pkg.agent.runner.persistent_state_store import PersistentStateStore
from langbot.pkg.agent.runner.state_scope import build_state_scope_key
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.event_log import EventLog
from langbot.pkg.entity.persistence.runner_state import RunnerState

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.asyncio,
]

TABLES = [
    RunnerState.__table__,
    EventLog.__table__,
    AgentRun.__table__,
]


@pytest.fixture
async def pg_engine():
    url = os.environ.get('TEST_POSTGRES_URL')
    if not url:
        pytest.skip('TEST_POSTGRES_URL is required (disposable PostgreSQL)')
    namespace = f'runner_state_{uuid.uuid4().hex}'
    admin = create_async_engine(url)
    engine = None
    try:
        async with admin.begin() as conn:
            await conn.execute(sa.text(f'CREATE ROLE {namespace} NOLOGIN NOSUPERUSER NOBYPASSRLS'))
            await conn.execute(sa.text(f'CREATE SCHEMA {namespace} AUTHORIZATION {namespace}'))
        engine = create_async_engine(
            url,
            connect_args={'server_settings': {'search_path': namespace, 'role': namespace}},
        )
        async with engine.begin() as conn:
            role = (
                await conn.execute(sa.text('SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user'))
            ).one()
            assert role == (False, False)
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=TABLES))
        yield engine
    finally:
        if engine is not None:
            await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS {namespace} CASCADE'))
            await conn.execute(sa.text(f'DROP ROLE IF EXISTS {namespace}'))
        await admin.dispose()


def _make_descriptor(runner_id: str = 'plugin:test/runner/default') -> RunnerDescriptor:
    return RunnerDescriptor(
        usages=['agent'],
        id=runner_id,
        source='plugin',
        label={'en_US': 'Test Runner'},
        plugin_author='test',
        plugin_name='runner',
        runner_name='default',
        capabilities={'streaming': True, 'steering': True},
    )


def _make_event(
    *,
    event_id: str = 'evt-1',
    workspace_id: str = 'ws-a',
    bot_id: str = 'bot-a',
    conversation_id: str = 'conv-1',
    thread_id: str | None = None,
    actor_id: str = 'user-1',
    subject_id: str = 'msg-1',
) -> AgentEventEnvelope:
    return AgentEventEnvelope(
        event_id=event_id,
        event_type='message.received',
        source='platform',
        workspace_id=workspace_id,
        bot_id=bot_id,
        conversation_id=conversation_id,
        thread_id=thread_id,
        actor={'actor_type': 'user', 'actor_id': actor_id, 'actor_name': 'Tester'},
        subject={'subject_type': 'message', 'subject_id': subject_id},
        input={'text': 'hello'},
        delivery={'surface': 'platform'},
    )


def _make_binding(
    *,
    binding_id: str = 'binding-a',
    runner_id: str = 'plugin:test/runner/default',
    scopes: list[str] | None = None,
) -> AgentBinding:
    return AgentBinding(
        binding_id=binding_id,
        scope=BindingScope(scope_type='bot', scope_id='bot-a'),
        runner_id=runner_id,
        state_policy=StatePolicy(
            enable_state=True,
            state_scopes=scopes or ['conversation', 'actor', 'subject', 'runner'],
        ),
    )


# ---------------------------------------------------------------------------
# PersistentStateStore PostgreSQL & fallback dialect characterization
# ---------------------------------------------------------------------------


async def test_persistent_state_postgres_insert_and_conflict_update(pg_engine):
    """First insert creates a row; duplicate (scope_key, state_key) updates in place via PG upsert."""
    assert pg_engine.dialect.name == 'postgresql'
    store = PersistentStateStore(pg_engine)
    scope_key = 'conversation:v2:ws-a:bot-a:conv-1'

    ok, err = await store.state_set(
        scope_key=scope_key,
        state_key='conversation_id',
        value={'turn': 1, 'label': 'initial'},
        runner_id='plugin:test/runner/default',
        binding_identity='binding-a',
        scope='conversation',
        context={
            'workspace_id': 'ws-a',
            'bot_id': 'bot-a',
            'conversation_id': 'conv-1',
            'actor_type': 'user',
            'actor_id': 'user-1',
        },
    )
    assert (ok, err) == (True, None)

    async with pg_engine.connect() as conn:
        first_row = (await conn.execute(sa.select(RunnerState))).one()
    assert first_row.state_key == 'external.conversation_id'
    assert first_row.workspace_id == 'ws-a'
    assert first_row.bot_id == 'bot-a'
    assert await store.state_get(scope_key, 'external.conversation_id') == {'turn': 1, 'label': 'initial'}

    # Force an earlier timestamp on the stored row so updated_at progression is deterministic.
    initial_time = dt.datetime(2026, 1, 1, 0, 0, 0)
    async with pg_engine.begin() as conn:
        await conn.execute(
            sa.update(RunnerState)
            .where(RunnerState.id == first_row.id)
            .values(created_at=initial_time, updated_at=initial_time)
        )

    ok2, err2 = await store.state_set(
        scope_key=scope_key,
        state_key='external.conversation_id',
        value={'turn': 2, 'label': 'overwritten'},
        runner_id='plugin:test/runner/default',
        binding_identity='binding-a',
        scope='conversation',
        context={'workspace_id': 'ws-a', 'bot_id': 'bot-a', 'conversation_id': 'conv-1'},
    )
    assert (ok2, err2) == (True, None)

    async with pg_engine.connect() as conn:
        rows = (await conn.execute(sa.select(RunnerState))).all()
    assert len(rows) == 1
    updated_row = rows[0]
    assert updated_row.id == first_row.id
    assert updated_row.created_at == initial_time
    assert updated_row.updated_at > initial_time
    assert await store.state_get(scope_key, 'conversation_id') == {'turn': 2, 'label': 'overwritten'}


async def test_persistent_state_postgres_concurrent_upserts_converge_to_single_row(pg_engine):
    """Concurrent first-time upserts on PostgreSQL succeed without IntegrityError and leave one row."""
    store = PersistentStateStore(pg_engine)
    scope_key = 'conversation:v2:concurrent'

    async def write(idx: int):
        return await store.state_set(
            scope_key=scope_key,
            state_key='external.race',
            value={'writer': idx},
            runner_id='plugin:test/runner/default',
            binding_identity='binding-a',
            scope='conversation',
        )

    results = await asyncio.gather(*(write(i) for i in range(8)))
    assert all(result == (True, None) for result in results)

    async with pg_engine.connect() as conn:
        count = (await conn.execute(sa.select(sa.func.count()).select_from(RunnerState))).scalar_one()
    assert count == 1
    stored = await store.state_get(scope_key, 'external.race')
    assert stored in [{'writer': i} for i in range(8)]


async def test_persistent_state_postgres_multi_tenant_and_multi_scope_isolation(pg_engine):
    """Writes for the same state_key across tenants, threads, bindings, and scopes never overwrite each other."""
    store = PersistentStateStore(pg_engine)
    descriptor = _make_descriptor()
    binding_a = _make_binding(binding_id='binding-a')
    binding_b = _make_binding(binding_id='binding-b')

    ev_ws_a = _make_event(workspace_id='ws-a', bot_id='bot-a', conversation_id='conv-1', thread_id=None)
    ev_ws_b = _make_event(workspace_id='ws-b', bot_id='bot-a', conversation_id='conv-1', thread_id=None)
    ev_thread = _make_event(workspace_id='ws-a', bot_id='bot-a', conversation_id='conv-1', thread_id='th-1')

    writes = [
        (ev_ws_a, binding_a, 'conversation', 'shared.key', {'owner': 'ws-a/conv/binding-a'}),
        (ev_ws_b, binding_a, 'conversation', 'shared.key', {'owner': 'ws-b/conv/binding-a'}),
        (ev_thread, binding_a, 'conversation', 'shared.key', {'owner': 'ws-a/thread/binding-a'}),
        (ev_ws_a, binding_b, 'conversation', 'shared.key', {'owner': 'ws-a/conv/binding-b'}),
        (ev_ws_a, binding_a, 'actor', 'shared.key', {'owner': 'ws-a/actor/binding-a'}),
        (ev_ws_a, binding_a, 'subject', 'shared.key', {'owner': 'ws-a/subject/binding-a'}),
        (ev_ws_a, binding_a, 'runner', 'shared.key', {'owner': 'ws-a/runner/binding-a'}),
    ]
    for ev, binding, scope, key, val in writes:
        ok, err = await store.apply_update_from_event(ev, binding, descriptor, scope, key, val)
        assert (ok, err) == (True, None)

    snap_ws_a = await store.build_snapshot_from_event(ev_ws_a, binding_a, descriptor)
    snap_ws_b = await store.build_snapshot_from_event(ev_ws_b, binding_a, descriptor)
    snap_thread = await store.build_snapshot_from_event(ev_thread, binding_a, descriptor)
    snap_binding_b = await store.build_snapshot_from_event(ev_ws_a, binding_b, descriptor)

    assert snap_ws_a['conversation']['shared.key'] == {'owner': 'ws-a/conv/binding-a'}
    assert snap_ws_a['actor']['shared.key'] == {'owner': 'ws-a/actor/binding-a'}
    assert snap_ws_a['subject']['shared.key'] == {'owner': 'ws-a/subject/binding-a'}
    assert snap_ws_a['runner']['shared.key'] == {'owner': 'ws-a/runner/binding-a'}
    assert snap_ws_b['conversation']['shared.key'] == {'owner': 'ws-b/conv/binding-a'}
    assert snap_thread['conversation']['shared.key'] == {'owner': 'ws-a/thread/binding-a'}
    assert snap_binding_b['conversation']['shared.key'] == {'owner': 'ws-a/conv/binding-b'}

    # Verify list pagination/prefix and delete only affect the target scope_key.
    scope_key_a = build_state_scope_key('conversation', ev_ws_a, binding_a, descriptor)
    scope_key_b = build_state_scope_key('conversation', ev_ws_b, binding_a, descriptor)
    assert scope_key_a is not None and scope_key_b is not None and scope_key_a != scope_key_b

    for extra in ('alpha.1', 'alpha.2', 'alpha.3'):
        assert await store.apply_update_from_event(ev_ws_a, binding_a, descriptor, 'conversation', extra, extra) == (
            True,
            None,
        )
    keys, has_more = await store.state_list(scope_key_a, prefix='alpha.', limit=2)
    assert keys == ['alpha.1', 'alpha.2']
    assert has_more is True

    assert await store.state_delete(scope_key_a, 'shared.key') is True
    assert await store.state_delete(scope_key_a, 'shared.key') is False
    assert await store.state_get(scope_key_a, 'shared.key') is None
    assert await store.state_get(scope_key_b, 'shared.key') == {'owner': 'ws-b/conv/binding-a'}


async def test_persistent_state_fallback_dialect_insert_and_integrity_error_update(tmp_path):
    """Non-sqlite/non-postgresql dialect uses plain INSERT and falls back to UPDATE on IntegrityError."""
    sqlite_engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "fallback_state.db"}')
    try:
        async with sqlite_engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[RunnerState.__table__]))

        class _GenericDialectEngineProxy:
            """Expose a non-sqlite/non-postgresql dialect name while delegating SQL execution."""

            dialect = SimpleNamespace(name='generic_sql')

            def begin(self):
                return sqlite_engine.begin()

            def connect(self):
                return sqlite_engine.connect()

        store = PersistentStateStore(_GenericDialectEngineProxy())
        scope_key = 'conversation:v2:fallback'
        t1 = dt.datetime(2026, 2, 1, 10, 0, 0)
        t2 = dt.datetime(2026, 2, 1, 10, 5, 0)

        base_values = {
            'runner_id': 'plugin:test/runner/default',
            'binding_identity': 'binding-fallback',
            'scope': 'conversation',
            'scope_key': scope_key,
            'state_key': 'external.cursor',
            'value_json': '{"step": 1}',
            'bot_id': 'bot-a',
            'workspace_id': 'ws-a',
            'conversation_id': 'conv-1',
            'thread_id': None,
            'actor_type': None,
            'actor_id': None,
            'subject_type': None,
            'subject_id': None,
            'created_at': t1,
            'updated_at': t1,
        }

        # First call takes plain INSERT.
        async with sqlite_engine.begin() as conn:
            await store._upsert_state_row(conn, base_values)

        # Second call with same (scope_key, state_key) hits IntegrityError and updates in place.
        updated_values = {
            **base_values,
            'value_json': '{"step": 2}',
            'created_at': t2,
            'updated_at': t2,
        }
        async with sqlite_engine.begin() as conn:
            await store._upsert_state_row(conn, updated_values)

        async with sqlite_engine.connect() as conn:
            rows = (await conn.execute(sa.select(RunnerState))).all()
        assert len(rows) == 1
        assert rows[0].value_json == '{"step": 2}'
        assert rows[0].created_at == t1
        assert rows[0].updated_at == t2

        # Non-IntegrityError failures are not swallowed by the fallback branch.
        class _FailingConn:
            async def execute(self, stmt):
                raise RuntimeError('connection broken')

        with pytest.raises(RuntimeError, match='connection broken'):
            await store._upsert_state_row(_FailingConn(), base_values)

        # Verify IntegrityError on fallback triggers an UPDATE targeted to (scope_key, state_key).
        recorded_sql = []

        class _ConflictConn:
            async def execute(self, stmt):
                recorded_sql.append(str(stmt.compile(dialect=sqlite_dialect.dialect())))
                if len(recorded_sql) == 1:
                    raise IntegrityError('INSERT', {}, Exception('unique violation'))

        await store._upsert_state_row(_ConflictConn(), updated_values)
        assert len(recorded_sql) == 2
        assert recorded_sql[0].startswith('INSERT INTO runner_state')
        assert 'ON CONFLICT' not in recorded_sql[0].upper()
        assert recorded_sql[1].startswith('UPDATE runner_state SET value_json=')
        assert 'runner_state.scope_key =' in recorded_sql[1]
        assert 'runner_state.state_key =' in recorded_sql[1]
    finally:
        await sqlite_engine.dispose()


# ---------------------------------------------------------------------------
# EventLogStore PostgreSQL & unsupported dialect characterization
# ---------------------------------------------------------------------------


async def test_group_steering_filters_original_session_before_paging(pg_engine):
    store = EventLogStore(pg_engine)
    shared, member = 'group_sales', 'groupmember_5_sales_alice'
    scope = dict(runner_id='runner', bot_id='bot', workspace_id='studio', conversation_id=shared)
    # The same person used both modes in this group. The first ledger row belongs
    # to the other session, so limiting before checking the source would lose the second.
    for i, session in enumerate((shared, member)):
        run_id = f'run-{i}'
        async with pg_engine.begin() as conn:
            await conn.execute(
                sa.insert(AgentRun).values(
                    **scope,
                    run_id=run_id,
                    binding_id='orders',
                    status='failed',
                    authorization_json=json.dumps({'conversation_id': session}),
                )
            )
        await store.append_event(
            **scope,
            event_id=f'event-{i}',
            run_id=run_id,
            event_type='message.received',
            source='platform',
            actor_id='alice',
            metadata={'steering': {'status': 'queued', 'scope': 'conversation'}},
        )

    for i, session in enumerate((shared, member)):
        pending = await store.list_pending_steering(
            **scope,
            actor_id='alice',
            binding_id='orders',
            source_conversation_id=session,
            limit=1,
        )
        assert [row['event_id'] for row in pending] == [f'event-{i}']


async def test_event_log_postgres_steering_field_pending_dropped_and_ack(pg_engine):
    """PostgreSQL _steering_field filters queued/claimed rows, excludes live owners and dropped audits, and acks."""
    assert pg_engine.dialect.name == 'postgresql'
    store = EventLogStore(pg_engine)
    now_naive = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

    # Seed one live running AgentRun (unexpired lease) and one dead failed AgentRun.
    async with pg_engine.begin() as conn:
        await conn.execute(
            sa.insert(AgentRun),
            [
                {
                    'run_id': 'run-live',
                    'runner_id': 'plugin:test/runner/default',
                    'binding_id': 'binding-1',
                    'workspace_id': 'ws-a',
                    'status': 'running',
                    'execution_lease_expires_at': now_naive + dt.timedelta(minutes=5),
                    'created_at': now_naive,
                    'updated_at': now_naive,
                },
                {
                    'run_id': 'run-dead',
                    'runner_id': 'plugin:test/runner/default',
                    'binding_id': 'binding-1',
                    'workspace_id': 'ws-a',
                    'status': 'failed',
                    'execution_lease_expires_at': now_naive - dt.timedelta(minutes=5),
                    'created_at': now_naive,
                    'updated_at': now_naive,
                },
                {
                    'run_id': 'run-other-binding',
                    'runner_id': 'plugin:test/runner/default',
                    'binding_id': 'binding-2',
                    'workspace_id': 'ws-a',
                    'status': 'failed',
                    'execution_lease_expires_at': now_naive - dt.timedelta(minutes=5),
                    'created_at': now_naive,
                    'updated_at': now_naive,
                },
            ],
        )

    common = dict(
        event_type='message.received',
        source='platform',
        bot_id='bot-a',
        workspace_id='ws-a',
        conversation_id='conv-1',
        runner_id='plugin:test/runner/default',
    )

    # 1. Queued event belonging to dead run -> SHOULD be returned first.
    await store.append_event(
        event_id='evt-queued-dead',
        run_id='run-dead',
        input_json={'text': 'first queued'},
        metadata={'steering': {'status': 'queued'}},
        **common,
    )
    # 2. Claimed event belonging to dead run -> SHOULD be returned second.
    await store.append_event(
        event_id='evt-claimed-dead',
        run_id='run-dead',
        input_json={'text': 'second claimed'},
        metadata={
            'steering': {
                'status': 'claimed',
                'delivery_id': 'del-1',
                'delivery_run_id': 'run-dead',
                'lease_expires_at': int(time.time()) - 10,
            }
        },
        **common,
    )
    # 3. Queued event owned by a LIVE run -> MUST be excluded.
    await store.append_event(
        event_id='evt-queued-live',
        run_id='run-live',
        metadata={'steering': {'status': 'queued'}},
        **common,
    )
    # 4. Queued event with a matching steering.dropped audit row -> MUST be excluded via dropped alias _steering_field.
    await store.append_event(
        event_id='evt-dropped-by-audit',
        run_id='run-dead',
        metadata={'steering': {'status': 'queued'}},
        **common,
    )
    await store.append_event(
        event_id='audit-dropped-1',
        event_type='steering.dropped',
        source='system',
        bot_id='bot-a',
        workspace_id='ws-a',
        conversation_id='conv-1',
        runner_id='plugin:test/runner/default',
        metadata={'steering': {'original_event_id': 'evt-dropped-by-audit'}},
    )
    # 5. Acknowledged event, null-metadata event, and thread-scoped event -> MUST be excluded from root query.
    await store.append_event(
        event_id='evt-acked',
        run_id='run-dead',
        metadata={'steering': {'status': 'acknowledged', 'delivery_id': 'del-acked', 'delivery_run_id': 'run-dead'}},
        **common,
    )
    await store.append_event(event_id='evt-no-meta', run_id='run-dead', metadata=None, **common)
    await store.append_event(
        event_id='evt-threaded',
        run_id='run-dead',
        thread_id='thread-9',
        metadata={'steering': {'status': 'queued'}},
        **common,
    )
    # 6. Event on a different binding -> excluded when binding_id='binding-1' is specified.
    await store.append_event(
        event_id='evt-other-binding',
        run_id='run-other-binding',
        metadata={'steering': {'status': 'queued'}},
        **common,
    )

    pending = await store.list_pending_steering(
        conversation_id='conv-1',
        runner_id='plugin:test/runner/default',
        bot_id='bot-a',
        workspace_id='ws-a',
        binding_id='binding-1',
    )
    assert [row['event_id'] for row in pending] == ['evt-queued-dead', 'evt-claimed-dead']

    # Thread filter isolates thread-scoped pending steering.
    thread_pending = await store.list_pending_steering(
        conversation_id='conv-1',
        runner_id='plugin:test/runner/default',
        bot_id='bot-a',
        workspace_id='ws-a',
        thread_id='thread-9',
    )
    assert [row['event_id'] for row in thread_pending] == ['evt-threaded']

    # Reserve recovery & claim delivery on PG.
    assert await store.reserve_steering_recovery('evt-queued-dead', run_id='run-recovery-1') is True
    # Another run cannot claim while recovery lease is active.
    assert (
        await store.claim_steering_delivery(
            'evt-queued-dead',
            run_id='run-other',
            delivery_id='del-other',
            lease_expires_at=int(time.time()) + 60,
        )
        is False
    )
    assert (
        await store.claim_steering_delivery(
            'evt-queued-dead',
            run_id='run-recovery-1',
            delivery_id='del-2',
            lease_expires_at=int(time.time()) + 60,
        )
        is True
    )

    # Acknowledge by delivery_id + run_id via PG _steering_field.
    wrong_run_ack = await store.acknowledge_steering_deliveries(
        ['del-2'],
        run_id='run-wrong',
        conversation_id='conv-1',
        workspace_id='ws-a',
    )
    assert wrong_run_ack == []

    acked = await store.acknowledge_steering_deliveries(
        ['del-2', 'del-1'],
        run_id='run-recovery-1',
        conversation_id='conv-1',
        workspace_id='ws-a',
    )
    assert acked == ['del-2']

    acked_all = await store.acknowledge_steering_deliveries(
        ['del-1', 'del-acked', 'del-nonexistent'],
        conversation_id='conv-1',
        workspace_id='ws-a',
    )
    assert acked_all == ['del-1', 'del-acked']

    remaining = await store.list_pending_steering(
        conversation_id='conv-1',
        runner_id='plugin:test/runner/default',
        bot_id='bot-a',
        workspace_id='ws-a',
        binding_id='binding-1',
    )
    assert remaining == []


async def test_event_log_postgres_append_transaction_order_conflict_and_paging(pg_engine):
    """append_event honors caller transaction rollback/commit, conflict-fill rules, cross-tenant rejection, and paging."""
    store = EventLogStore(pg_engine)

    # Caller-owned session: rollback leaves no row; commit persists row.
    async with AsyncSession(pg_engine, expire_on_commit=False) as rolled_back_session:
        await store.append_event(
            event_id='evt-rollback',
            event_type='message.received',
            source='platform',
            workspace_id='ws-a',
            bot_id='bot-a',
            conversation_id='conv-tx',
            session=rolled_back_session,
        )
        await rolled_back_session.rollback()
    assert await store.get_event('evt-rollback') is None

    async with AsyncSession(pg_engine, expire_on_commit=False) as committed_session:
        await store.append_event(
            event_id='evt-1',
            event_type='message.received',
            source='platform',
            workspace_id='ws-a',
            bot_id='bot-a',
            conversation_id='conv-tx',
            input_summary='x' * 1200,
            input_json={'text': 'initial'},
            metadata={'origin': 'first'},
            session=committed_session,
        )
        await committed_session.commit()

    first = await store.get_event('evt-1')
    assert first is not None
    assert len(first['input_summary']) == 1000
    assert first['input_summary'].endswith('...')
    assert first['run_id'] is None
    assert first['input_json'] == {'text': 'initial'}
    assert first['metadata'] == {'origin': 'first'}

    # Re-appending the same event_id in the same workspace+bot fills missing identities
    # without overwriting already-set ones, and updates input_json when contents/attachments present.
    await store.append_event(
        event_id='evt-1',
        event_type='message.received',
        source='platform',
        workspace_id='ws-a',
        bot_id='bot-a',
        conversation_id='conv-tx',
        run_id='run-claimed',
        runner_id='plugin:test/runner/default',
        actor_id='actor-1',
        input_summary='enriched summary',
        input_json={'contents': [{'type': 'text', 'text': 'enriched'}]},
    )
    after_fill = await store.get_event('evt-1')
    assert after_fill['run_id'] == 'run-claimed'
    assert after_fill['runner_id'] == 'plugin:test/runner/default'
    assert after_fill['actor_id'] == 'actor-1'
    assert after_fill['input_summary'] == 'enriched summary'
    assert after_fill['input_json'] == {'contents': [{'type': 'text', 'text': 'enriched'}]}

    # A second conflict with a different run_id must NOT replace the already-claimed run_id.
    await store.append_event(
        event_id='evt-1',
        event_type='message.received',
        source='platform',
        workspace_id='ws-a',
        bot_id='bot-a',
        conversation_id='conv-tx',
        run_id='run-attacker',
        actor_name='Alice',
    )
    after_second_conflict = await store.get_event('evt-1')
    assert after_second_conflict['run_id'] == 'run-claimed'
    assert after_second_conflict['actor_name'] == 'Alice'

    # Reusing the same event_id in a different workspace or bot raises ValueError.
    with pytest.raises(ValueError, match='cannot be reused across Workspaces or bots'):
        await store.append_event(
            event_id='evt-1',
            event_type='message.received',
            source='platform',
            workspace_id='ws-other',
            bot_id='bot-a',
        )
    with pytest.raises(ValueError, match='cannot be reused across Workspaces or bots'):
        await store.append_event(
            event_id='evt-1',
            event_type='message.received',
            source='platform',
            workspace_id='ws-a',
            bot_id='bot-other',
        )

    # Sequence ordering, cursor, and pagination filters.
    await store.append_event(
        event_id='evt-2',
        event_type='message.received',
        source='platform',
        workspace_id='ws-a',
        bot_id='bot-a',
        conversation_id='conv-tx',
        thread_id='th-1',
    )
    await store.append_event(
        event_id='evt-3',
        event_type='tool.call.completed',
        source='runner',
        workspace_id='ws-a',
        bot_id='bot-a',
        conversation_id='conv-tx',
    )

    page1, next_seq, has_more = await store.page_events(
        conversation_id='conv-tx', workspace_id='ws-a', bot_id='bot-a', limit=2
    )
    assert [item['event_id'] for item in page1] == ['evt-3', 'evt-2']
    assert has_more is True
    assert next_seq == page1[-1]['id']

    page2, next_seq2, has_more2 = await store.page_events(
        conversation_id='conv-tx', workspace_id='ws-a', bot_id='bot-a', before_seq=next_seq, limit=2
    )
    assert [item['event_id'] for item in page2] == ['evt-1']
    assert has_more2 is False
    assert next_seq2 is None

    strict_root, _, _ = await store.page_events(
        conversation_id='conv-tx',
        workspace_id='ws-a',
        bot_id='bot-a',
        thread_id=None,
        strict_thread=True,
    )
    assert [item['event_id'] for item in strict_root] == ['evt-3', 'evt-1']

    assert await store.get_latest_cursor('conv-tx') == str(page1[0]['id'])
    assert await store.has_events_before('conv-tx', page1[0]['id'], workspace_id='ws-a', bot_id='bot-a') is True
    assert await store.has_events_before('conv-tx', page2[0]['id'], workspace_id='ws-a', bot_id='bot-a') is False


async def test_steering_numeric_key_does_not_index_postgres_array(pg_engine):
    store = EventLogStore(pg_engine)
    expr = store._steering_field('0', sa.literal('{"steering": ["queued"]}'))
    async with pg_engine.connect() as conn:
        assert (await conn.execute(sa.select(expr))).scalar_one() is None


async def test_event_log_dialect_expression_and_unsupported_dialect_error():
    """_steering_field extracts nested JSON; unsupported dialects fail closed."""
    pg_store = EventLogStore(SimpleNamespace(dialect=SimpleNamespace(name='postgresql')))
    pg_sql = str(
        sa.select(pg_store._steering_field('status')).compile(
            dialect=pg_dialect.dialect(), compile_kwargs={'literal_binds': True}
        )
    )
    assert "(CAST(event_log.metadata_json AS JSON) -> 'steering') ->> 'status'" in pg_sql

    sqlite_store = EventLogStore(SimpleNamespace(dialect=SimpleNamespace(name='sqlite')))
    sqlite_sql = str(
        sa.select(sqlite_store._steering_field('status')).compile(
            dialect=sqlite_dialect.dialect(), compile_kwargs={'literal_binds': True}
        )
    )
    assert 'JSON_EXTRACT(event_log.metadata_json, \'$."steering"."status"\')' in sqlite_sql

    # Unsupported dialect names are rejected by the shared persistence helpers.
    for dialect_name in ('mysql', 'generic_sql'):
        other_store = EventLogStore(SimpleNamespace(dialect=SimpleNamespace(name=dialect_name)))
        with pytest.raises(ValueError, match='Unsupported database dialect'):
            other_store._steering_field('status')

    # Unsupported dialect in _append_in_transaction raises before touching the session.
    class _UnexecutedSession:
        async def execute(self, statement):
            raise AssertionError('unsupported dialect must fail before execution')

    unsupported_store = EventLogStore(SimpleNamespace(dialect=SimpleNamespace(name='mysql')))
    with pytest.raises(ValueError, match='Unsupported database dialect for upsert'):
        await unsupported_store._append_in_transaction(
            session=_UnexecutedSession(),
            values={'event_id': 'evt-unsupported'},
            input_json=None,
        )
