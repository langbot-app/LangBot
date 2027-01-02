"""Replay each generated trace against the model, SQLite and (when configured) asyncpg."""

from collections import Counter
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
import os
from uuid import uuid4

from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.cloud import message_quota
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.bstorage import BinaryStorage
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.monitoring import MonitoringMessage
from langbot.pkg.entity.persistence.schedule import ScheduledTask, ScheduledTaskRun
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceMessageUsageDaily as Usage
from langbot.pkg.utils import execution_lease
from tests.unit_tests.agent.test_async_state_machines_hypothesis import (
    QuotaEnvironment,
    VirtualClock,
    WORKSPACES,
    create_run,
    drain_warnings,
    patch_lease_clocks,
    rows,
)

pytestmark = [pytest.mark.integration, pytest.mark.postgres, pytest.mark.asyncio(loop_scope='module')]
bounded = scaled_settings(max_examples=5, deadline=None)
A, B = WORKSPACES
tenant = st.sampled_from(WORKSPACES)
TABLES = [
    model.__table__
    for model in (
        User,
        Workspace,
        BinaryStorage,
        Usage,
        AgentRun,
        AgentRunEvent,
        ExecutionLeaseScope,
        MonitoringMessage,
        ScheduledTask,
        ScheduledTaskRun,
    )
]


@pytest_asyncio.fixture(scope='module')
async def engines(pytestconfig):
    url = os.environ.get('TEST_POSTGRES_URL')
    if pytestconfig.getoption('--required-suite') == 'postgres' and not url:
        pytest.fail('The PostgreSQL differential contract requires TEST_POSTGRES_URL')
    async with AsyncExitStack() as stack:
        sqlite = create_async_engine('sqlite+aiosqlite://')
        stack.push_async_callback(sqlite.dispose)
        result = [sqlite]
        if url:
            schema = 'differential_' + uuid4().hex
            admin = create_async_engine(url)
            stack.push_async_callback(admin.dispose)
            async with admin.begin() as conn:
                await conn.execute(sa.schema.CreateSchema(schema))

            async def drop_schema():
                async with admin.begin() as conn:
                    await conn.execute(sa.schema.DropSchema(schema, cascade=True))

            stack.push_async_callback(drop_schema)
            pg = create_async_engine(url, connect_args={'server_settings': {'search_path': schema}})
            stack.push_async_callback(pg.dispose)
            result.append(pg)
        for engine in result:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all, tables=TABLES)
        yield result


async def replay(engines, scenario, *args):
    observations = []
    for engine in engines:
        # Fresh committed state and Host caches even when Hypothesis shrinks a failure.
        async with engine.begin() as conn:
            for model in (BinaryStorage, Usage, Workspace, AgentRunEvent, AgentRun, ExecutionLeaseScope):
                await conn.execute(sa.delete(model))
        with pytest.MonkeyPatch.context() as patch:
            clock = VirtualClock()
            patch_lease_clocks(patch, clock)
            observations.append(await scenario(engine, patch, clock, *args))
    if len(observations) == 2:
        assert observations[0] == observations[1]


async def ledger(engine, patch, clock, operations, page_size, backward, status):
    store = RunLedgerStore(engine)
    history = {ws: [] for ws in WORKSPACES}
    for ws in WORKSPACES:
        run = await create_run(store, ws, workspace=ws)
        assert (run['workspace_id'], run['status']) == (ws, 'running')
    for ws, value in operations:
        if value is None:
            requested = await store.request_cancel(run_id=ws)
            assert requested['cancel_requested_at'] == int(clock.now.timestamp())
            continue
        event = await store.append_event(run_id=ws, sequence=None, event_type='run.progress', data={'value': value})
        history[ws].append(('run.progress', {'value': value}))
        assert event['sequence'] == len(history[ws])

    observations = []
    for ws in WORKSPACES:
        peer = B if ws == A else A
        peer_before = await store.get_run(peer)
        requested = await store.request_cancel(run_id=ws)
        assert requested['cancel_requested_at'] == int(clock.now.timestamp())
        ack = await store.acknowledge_cancel(run_id=ws, reason='stop')
        assert ack['metadata']['cancel_ack'] == {
            'acknowledged_at': int(clock.now.timestamp()),
            'cleanup_confirmed': True,
            'reason': 'stop',
        }
        clock.advance(seconds=1)
        assert await store.acknowledge_cancel(run_id=ws, reason='replay') == ack
        history[ws].append(('run.cancel_ack', {'cleanup_confirmed': True, 'reason': 'stop'}))
        assert (await store.finalize_run(run_id=ws, status=status))['status'] == status
        for attempt in range(2):
            child, created = await store.create_recovery_run(
                source_run_id=ws, run_id=f'{ws}-{attempt}', event_id='retry', metadata={}
            )
            assert (created, child['run_id'], child['workspace_id'], child['status']) == (
                attempt == 0,
                f'{ws}-0',
                ws,
                'running',
            )

        assert (await store.get_run_authorization(ws))['recovery_run_id'] == f'{ws}-0'
        assert await store.get_run(peer) == peer_before

    for ws in WORKSPACES:
        expected = list(enumerate(history[ws], 1))
        if backward:
            expected.reverse()
        cursor = None
        for offset in range(0, len(expected), page_size):
            items, cursor, first, more = await store.page_run_events(
                run_id=ws,
                limit=page_size,
                direction='backward' if backward else 'forward',
                **{'before_sequence' if backward else 'after_sequence': cursor},
            )
            events = [(row['sequence'], (row['type'], row['data'])) for row in items]
            assert events == expected[offset : offset + page_size]
            assert more == (offset + page_size < len(expected))
            assert (first, cursor) == (events[0][0], events[-1][0] if more else None)
            observations.append((events, first, cursor, more))
        cursor = None
        for run_id, state in [(f'{ws}-0', 'running'), (ws, status)]:
            items, cursor, more, total = await store.list_runs(workspace_id=ws, before_id=cursor, limit=1)
            page = [(row['workspace_id'], row['run_id'], row['status']) for row in items]
            assert page == [(ws, run_id, state)]
            assert (more, total) == (run_id != ws, 2)
            assert cursor == (items[0]['id'] if more else None)
            # Row IDs are backend-local. Compare the run reached through each returned cursor.
            observations.append((page, more, total))
    return observations


@pytest.mark.contract('differential_run_ledger')
@bounded
@example(
    operations=[(A, 3), (B, 2), (A, None), (A, 7)],
    page_size=1,
    backward=True,
    status='cancelled',
)
@given(
    operations=st.lists(st.tuples(tenant, st.none() | st.integers(0, 99)), min_size=2, max_size=8),
    page_size=st.integers(1, 3),
    backward=st.booleans(),
    status=st.sampled_from(('cancelled', 'failed', 'completed')),
)
async def test_run_ledger(engines, operations, page_size, backward, status):
    await replay(engines, ledger, operations, page_size, backward, status)


async def leases(engine, patch, clock, operations):
    store = RunLedgerStore(engine)
    # Each workspace has one queued run. Model ownership by attempt number so
    # opaque tokens from one database are never submitted to the other.
    owners = dict.fromkeys(WORKSPACES)
    attempts = Counter()
    tokens = {ws: [] for ws in WORKSPACES}
    for ws in WORKSPACES:
        await create_run(store, ws, workspace=ws, queued=True)
    observations = []
    for op, ws, owner, seconds in operations:
        clock.advance(seconds=seconds)
        now = int(clock.now.timestamp())
        claim = owners[ws]
        live = claim is not None and claim[2] > now
        if op == 'claim':
            result = await store.claim_next_run(workspace_id=ws, runtime_id=owner, lease_seconds=5)
            assert (result is None) == live
            if not live:
                attempts[ws] += 1
                assert result['run_id'] == ws and result['claim_token'] not in tokens[ws]
                tokens[ws].append(result['claim_token'])
                owners[ws] = (owner, attempts[ws], now + 5)
        elif op == 'expire':
            expired = {key for key, value in owners.items() if value and value[2] <= now}
            assert {r['run_id'] for r in await store.release_expired_claims()} == expired
            for key in expired:
                owners[key] = None
        else:
            attempt = attempts[ws] - int(op == 'stale_release')
            token = tokens[ws][attempt - 1] if attempt > 0 else 'unknown'
            args = dict(run_id=ws, runtime_id=owner, claim_token=token)
            valid = live and claim[:2] == (owner, attempt)
            if op == 'renew':
                result = await store.renew_claim(**args, lease_seconds=5)
                if valid:
                    owners[ws] = (owner, attempt, now + 5)
            else:
                result = await store.release_claim(**args)
                if valid:
                    owners[ws] = None
            assert (result is not None) == valid
        for key in WORKSPACES:
            run = await store.get_run(key)
            actual = (
                run['status'],
                run['claimed_by_runtime_id'],
                run['claim_lease_expires_at'],
                run['dispatch_attempts'],
            )
            claim = owners[key]
            assert actual == (
                ('claimed', claim[0], claim[2], attempts[key]) if claim else ('queued', None, None, attempts[key])
            )
            observations.append(actual)
    return observations


@pytest.mark.contract('differential_claims')
@bounded
@example(
    operations=[
        ('claim', A, 'x', 0),
        ('claim', B, 'y', 0),
        ('renew', A, 'x', 2),
        ('release', A, 'y', 0),
        ('expire', B, 'y', 3),
        ('claim', A, 'x', 2),
        ('stale_release', A, 'x', 0),
        ('release', A, 'x', 0),
    ]
)
@given(
    operations=st.lists(
        st.tuples(
            st.sampled_from(('claim', 'renew', 'release', 'stale_release', 'expire')),
            tenant,
            st.sampled_from(('x', 'y')),
            st.integers(0, 6),
        ),
        min_size=3,
        max_size=9,
    )
)
async def test_claim_fencing(engines, operations):
    await replay(engines, leases, operations)


async def host_scopes(engine, patch, clock, first, renewal):
    store = RunLedgerStore(engine)
    other = next(ws for ws in WORKSPACES if ws != first)
    for ws in WORKSPACES:
        await create_run(store, ws, workspace=ws)
    lifetime = execution_lease.LEASE_SECONDS
    clock.advance(seconds=renewal)
    assert await execution_lease.reconcile_execution_leases(engine, first) == 0
    clock.advance(seconds=lifetime - renewal)
    assert await execution_lease.reconcile_execution_leases(engine, other) == 1
    result = sorted(await rows(engine, AgentRun.workspace_id, AgentRun.status, AgentRun.execution_lease_expires_at))
    assert result == sorted(
        [(first, 'running', clock.naive_utc() + timedelta(seconds=renewal)), (other, 'failed', clock.naive_utc())]
    )
    scopes = sorted(await rows(engine, ExecutionLeaseScope.workspace_uuid, ExecutionLeaseScope.generation))
    assert scopes == [(A, 0), (B, 0)]
    return result, scopes


@pytest.mark.contract('differential_host_scopes')
@bounded
@given(first=tenant, renewal=st.integers(1, execution_lease.LEASE_SECONDS - 1))
async def test_host_scope_isolation(engines, first, renewal):
    await replay(engines, host_scopes, first, renewal)


@pytest.mark.contract('differential_host_scopes')
async def test_binary_storage_commits_in_the_selected_workspace(engines):
    from types import SimpleNamespace

    from langbot.pkg.api.application import capabilities
    from langbot.pkg.api.context import ExecutionContext
    from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode

    for engine in engines:
        async with engine.begin() as conn:
            await conn.execute(sa.delete(BinaryStorage))
            await conn.execute(sa.delete(Workspace))
            for ws in WORKSPACES:
                await conn.execute(
                    sa.insert(Workspace).values(
                        uuid=ws, name=ws, slug=ws, instance_uuid='host', source='cloud_projection'
                    )
                )

        ap = SimpleNamespace(instance_config=SimpleNamespace(data={}))
        db = ap.persistence_mgr = PersistenceManager(ap, mode=PersistenceMode.CLOUD_RUNTIME)
        db.db = SimpleNamespace(get_engine=lambda: engine)
        key = ('plugin', 'author/plugin', 'settings')
        for workspace, encoded in [(A, 'YQ=='), (B, 'Yg=='), (A, 'Yw==')]:
            async with db.tenant_uow(workspace):
                await capabilities.storage_set(ap, ExecutionContext('host', workspace, 1), *key, encoded)

        async with engine.connect() as conn:
            rows = (await conn.execute(sa.select(BinaryStorage.workspace_uuid, BinaryStorage.value))).all()
        assert sorted(map(tuple, rows)) == sorted([(A, b'c'), (B, b'b')])


async def quota(engine, patch, clock, limit, operations):
    period_start = message_quota.period_start
    env = QuotaEnvironment(engine, patch, clock, limit)

    # Exercise the production UTC midnight calculation across 23:59:59.
    class ClockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz)

    patch.setattr(message_quota, 'datetime', ClockDatetime)
    patch.setattr(message_quota, 'period_start', period_start)
    await env.seed(engine)
    clock.advance(hours=23, minutes=59, seconds=59)
    counts = Counter()
    observations = []
    for ws, advance, reserve in operations:
        clock.advance(seconds=advance)
        day = clock.now.date()
        key = ws, day
        accepted = not reserve or counts[key] < limit
        if reserve and accepted:
            counts[key] += 1
        ok, status = await message_quota.daily_message_quota(env.ap, ws, reserve=reserve)
        await drain_warnings()
        assert (ok, status['used'], status['remaining']) == (accepted, counts[key], limit - counts[key])
        assert status['period_start'] == f'{day}T00:00:00Z'
        assert status['resets_at'] == f'{day + timedelta(days=1)}T00:00:00Z'
        observations.append((ok, status))
    usage = sorted(
        await rows(
            engine, Usage.workspace_uuid, Usage.usage_date, Usage.message_count, Usage.quota_warning_at.is_not(None)
        )
    )
    assert usage == sorted((ws, day, count, count * 5 >= limit * 4) for (ws, day), count in counts.items())
    assert env.deliveries == {key: 1 for key, count in counts.items() if count * 5 >= limit * 4}
    return observations, usage


@pytest.mark.contract('differential_daily_quota')
@bounded
@example(
    limit=2,
    operations=[(A, 0, True), (A, 0, True), (A, 0, True), (B, 0, True), (A, 1, False), (A, 0, True), (B, 0, False)],
)
@given(
    limit=st.integers(1, 5),
    operations=st.lists(st.tuples(tenant, st.sampled_from((0, 1, 86400)), st.booleans()), min_size=3, max_size=9),
)
async def test_daily_quota(engines, limit, operations):
    await replay(engines, quota, limit, operations)
