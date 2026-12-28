"""Model durable async state and force interleavings at production await points."""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from hypothesis import strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule
from sqlalchemy.ext.asyncio import create_async_engine

from langbot_plugin.api.entities.builtin.pipeline.query import Query
from langbot_plugin.api.entities.builtin.platform.events import MessageEvent
from langbot_plugin.api.entities.builtin.platform.message import MessageChain
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes
from langbot.pkg.agent.runner import run_ledger_store
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore, TerminalRunTransitionError
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.cloud import message_quota, quota_warning
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.monitoring import MonitoringMessage
from langbot.pkg.entity.persistence.schedule import ScheduledTask, ScheduledTaskRun, ScheduledWorkspaceCounter
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceMessageUsageDaily
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.persistence.write_admission import enable_sqlite_write_queue
from langbot.pkg.pipeline.entities import ResultType
from langbot.pkg.pipeline.ratelimit.daily_quota import DailyMessageQuota
from langbot.pkg.utils import execution_lease

START = datetime(2026, 11, 20, tzinfo=UTC)
WORKSPACES = ('workspace-a', 'workspace-b')
HOSTS = ('host-a', 'host-b')
TERMINAL = ('cancelled', 'completed', 'failed', 'timeout')
LEASE_SECONDS = 5
RACE_TIMEOUT = 5
QUOTA_MODELS = (Workspace, WorkspaceMessageUsageDaily)


@dataclass
class VirtualClock:
    now: datetime = START

    def advance(self, **delta):
        self.now += timedelta(**delta)

    def naive_utc(self):
        return self.now.replace(tzinfo=None)

    def monotonic(self):
        return (self.now - START).total_seconds()


def patch_lease_clocks(patch, clock):
    patch.setattr(run_ledger_store, '_utc_now', lambda: clock.now)
    patch.setattr(execution_lease, '_utc_now', clock.naive_utc)
    patch.setattr(execution_lease, 'time', SimpleNamespace(monotonic=clock.monotonic))
    patch.setattr(execution_lease, '_scope_written_at', {})
    patch.setattr(execution_lease, '_scope_used_at', {})


@asynccontextmanager
async def database(path, *models):
    engine = create_async_engine(sa.URL.create('sqlite+aiosqlite', database=str(path)))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all, tables=[model.__table__ for model in models] if models else None
            )
        yield engine
    finally:
        await engine.dispose()


async def create_run(store, run_id, *, workspace=WORKSPACES[0], queued=False):
    return await store.create_run(
        run_id=run_id,
        event_id=f'event-{run_id}',
        binding_id='binding',
        runner_id='runner',
        workspace_id=workspace,
        status='queued' if queued else 'running',
        queue_name='external' if queued else None,
        authorization={'plugin_identity': 'test/runner'},
    )


async def rows(engine, *columns):
    async with engine.connect() as connection:
        return (await connection.execute(sa.select(*columns))).all()


async def events(store, run_id):
    page, _, _, has_more = await store.page_run_events(run_id=run_id, limit=100)
    assert not has_more
    return page


class SQLiteStateMachine(RuleBasedStateMachine):
    """Give each Hypothesis example its own file, event loop, and module caches."""

    models = ()
    settings = scaled_settings(max_examples=10, stateful_step_count=16, deadline=None)

    def __init__(self):
        super().__init__()
        self.directory = TemporaryDirectory()
        self.loop = asyncio.Runner()
        self.patch = pytest.MonkeyPatch()
        self.clock = VirtualClock()
        patch_lease_clocks(self.patch, self.clock)
        self.db = database(Path(self.directory.name) / 'state.sqlite', *self.models)
        try:
            self.engine = self.run_async(self.db.__aenter__())
        except BaseException:
            self.loop.close()
            self.patch.undo()
            self.directory.cleanup()
            raise
        self.store = RunLedgerStore(self.engine)

    def run_async(self, coroutine):
        return self.loop.run(coroutine)

    def teardown(self):
        try:
            self.run_async(self.db.__aexit__(None, None, None))
        finally:
            self.loop.close()
            self.patch.undo()
            self.directory.cleanup()


@dataclass
class Claim:
    owner: str
    token: str
    expires_at: datetime


@dataclass
class HostScope:
    written_at: float
    used_at: float
    expires_at: datetime
    generation: int


class ExecutionLeaseMachine(SQLiteStateMachine):
    # Runner claims are the exclusive, token-fenced leases. Host liveness scopes
    # allow multiple Hosts in a Workspace and are exercised by the scope rules.
    models = (
        AgentRun,
        ExecutionLeaseScope,
        AgentRunEvent,
        MonitoringMessage,
        ScheduledTask,
        ScheduledTaskRun,
        ScheduledWorkspaceCounter,
    )

    @initialize()
    def seed(self):
        for workspace in WORKSPACES:
            self.run_async(create_run(self.store, workspace, workspace=workspace, queued=True))
        self.claims = dict.fromkeys(WORKSPACES)
        self.attempts = dict.fromkeys(WORKSPACES, 0)
        self.tokens = {}
        self.scopes = {}

    @rule(workspace=st.sampled_from(WORKSPACES), owner=st.sampled_from(HOSTS))
    def acquire(self, workspace, owner):
        old = self.claims[workspace]
        result = self.run_async(
            self.store.claim_next_run(
                runtime_id=owner, workspace_id=workspace, queue_name='external', lease_seconds=LEASE_SECONDS
            )
        )
        if old and old.expires_at > self.clock.now:
            assert result is None
            return
        self.attempts[workspace] += 1
        assert result['run_id'] == workspace
        assert result['dispatch_attempts'] == self.attempts[workspace]
        token = result['claim_token']
        history = self.tokens.setdefault(workspace, [])
        assert token and all(token != previous for previous in history)
        history.append(token)
        self.claims[workspace] = Claim(owner, token, self.clock.now + timedelta(seconds=LEASE_SECONDS))

    @rule(
        workspace=st.sampled_from(WORKSPACES),
        owner=st.sampled_from(HOSTS),
        token_age=st.integers(0, 2),
        release=st.booleans(),
    )
    def renew_or_release(self, workspace, owner, token_age, release):
        claim = self.claims[workspace]
        history = self.tokens.get(workspace, [])
        token = history[-1 - token_age] if token_age < len(history) else 'unknown-token'
        args = dict(run_id=workspace, runtime_id=owner, claim_token=token)
        action = (
            self.store.release_claim(**args) if release else self.store.renew_claim(**args, lease_seconds=LEASE_SECONDS)
        )
        result = self.run_async(action)
        valid = claim and (claim.owner, claim.token) == (owner, token) and claim.expires_at > self.clock.now
        if not valid:
            assert result is None
        elif release:
            assert result['status'] == 'queued'
            self.claims[workspace] = None
        else:
            assert result['status'] == 'claimed'
            claim.expires_at = self.clock.now + timedelta(seconds=LEASE_SECONDS)

    @rule(seconds=st.sampled_from((1, LEASE_SECONDS - 1, LEASE_SECONDS, execution_lease.LEASE_SECONDS)))
    def advance(self, seconds):
        self.clock.advance(seconds=seconds)

    @rule()
    def reap_expired_claims(self):
        expired = {
            workspace for workspace, claim in self.claims.items() if claim and claim.expires_at <= self.clock.now
        }
        requeued = self.run_async(self.store.release_expired_claims())
        assert {run['run_id'] for run in requeued} == expired
        for workspace in expired:
            self.claims[workspace] = None

    @rule(workspace=st.sampled_from(WORKSPACES), owner=st.sampled_from(HOSTS))
    def register_host_scope(self, workspace, owner):
        key = owner, workspace
        self.run_async(execution_lease.register_execution_scope(self.engine, workspace, owner_id=owner))
        # Registration is coalesced within one tick in this Host process.
        now = self.clock.monotonic()
        scope = self.scopes.get(key)
        if scope is not None and now - scope.written_at < execution_lease.TICK_SECONDS:
            scope.used_at = now
        else:
            expiry = self.clock.naive_utc() + timedelta(seconds=execution_lease.LEASE_SECONDS)
            self.scopes[key] = HostScope(now, now, expiry, scope.generation + 1 if scope is not None else 0)

    @rule(owner=st.sampled_from(HOSTS))
    def tick_host_scopes(self, owner):
        assert self.run_async(execution_lease.run_execution_lease_tick(self.engine, owner_id=owner)) == 0
        now = self.clock.naive_utc()
        for key, scope in list(self.scopes.items()):
            if scope.expires_at <= now:
                del self.scopes[key]
            elif key[0] == owner:
                # These scopes contain no Host-owned executions. Once the
                # registration grace period elapses they can be retired.
                if self.clock.monotonic() - scope.used_at >= execution_lease.LEASE_SECONDS:
                    del self.scopes[key]
                else:
                    scope.expires_at = now + timedelta(seconds=execution_lease.LEASE_SECONDS)

    @invariant()
    def persisted_ownership_matches_model(self):
        actual = self.run_async(
            rows(
                self.engine,
                AgentRun.run_id,
                AgentRun.status,
                AgentRun.claimed_by_runtime_id,
                AgentRun.claim_token,
                AgentRun.claim_lease_expires_at,
                AgentRun.dispatch_attempts,
            )
        )
        expected = []
        for workspace, claim in self.claims.items():
            owner, token, expiry = (
                (claim.owner, claim.token, claim.expires_at.replace(tzinfo=None)) if claim else (None, None, None)
            )
            expected.append(
                (workspace, 'claimed' if claim else 'queued', owner, token, expiry, self.attempts[workspace])
            )
        assert sorted(actual) == sorted(expected)
        now = self.clock.naive_utc()
        live = [run_id for run_id, _, _, _, expires_at, _ in actual if expires_at is not None and expires_at > now]
        assert (
            len(live)
            == len(set(live))
            == sum(claim is not None and claim.expires_at > self.clock.now for claim in self.claims.values())
        )
        scope = ExecutionLeaseScope
        actual_scopes = self.run_async(
            rows(self.engine, scope.owner_id, scope.workspace_uuid, scope.expires_at, scope.generation)
        )
        assert sorted(actual_scopes) == sorted(
            (owner, workspace, state.expires_at, state.generation) for (owner, workspace), state in self.scopes.items()
        )


TestExecutionLease = ExecutionLeaseMachine.TestCase
TestExecutionLease.settings = SQLiteStateMachine.settings


@dataclass
class RunModel:
    status: str
    queued: bool = False
    attempt: int = 0
    cancel_requested: bool = False
    ack: dict | None = None
    history: list = field(default_factory=list)
    recovery: str | None = None


class RunLedgerMachine(SQLiteStateMachine):
    models = (AgentRun, AgentRunEvent, ExecutionLeaseScope)

    @initialize()
    def seed(self):
        self.runs = {'local': RunModel('running'), 'external': RunModel('queued', queued=True)}
        for run_id, model in self.runs.items():
            self.run_async(create_run(self.store, run_id, queued=model.queued))

    def pick(self, data):
        run_id = data.draw(st.sampled_from(tuple(self.runs)), label='run')
        return run_id, self.runs[run_id]

    @rule(data=st.data(), payload=st.integers(0, 10), replay=st.booleans())
    def append(self, data, payload, replay):
        run_id, model = self.pick(data)
        runner_events = [index for index, (kind, _) in enumerate(model.history, 1) if kind == 'run.progress']
        sequence = (
            data.draw(st.sampled_from(runner_events), label='replayed sequence') if replay and runner_events else None
        )
        result = self.run_async(
            self.store.append_event(
                run_id=run_id, sequence=sequence, event_type='run.progress', data={'value': payload}
            )
        )
        if sequence is None:
            model.history.append(('run.progress', {'value': payload}))
            sequence = len(model.history)
        assert (result['type'], result['data']) == model.history[sequence - 1]
        assert result['sequence'] == sequence

    @rule(data=st.data())
    def cancel(self, data):
        run_id, model = self.pick(data)
        result = self.run_async(self.store.request_cancel(run_id=run_id, status_reason='stop'))
        if model.status in TERMINAL:
            assert result is None
        else:
            assert result['status'] == model.status
            model.cancel_requested = True

    @rule(data=st.data(), confirmed=st.booleans())
    def acknowledge_and_replay(self, data, confirmed):
        run_id, model = self.pick(data)
        if not model.cancel_requested and model.status != 'cancelled':
            return
        args = dict(run_id=run_id, cleanup_confirmed=confirmed, expected_retry_count=model.attempt)
        self.clock.advance(seconds=1)
        first = self.run_async(self.store.acknowledge_cancel(**args, reason='initial ACK'))
        if model.ack is None or (confirmed and not model.ack['cleanup_confirmed']):
            payload = {'reason': 'initial ACK', 'cleanup_confirmed': confirmed}
            if model.attempt:
                payload['retry_count'] = model.attempt
            model.history.append(('run.cancel_ack', payload))
            model.ack = dict(payload, acknowledged_at=int(self.clock.now.timestamp()))
        before = self.run_async(events(self.store, run_id))
        self.clock.advance(seconds=1)
        assert self.run_async(self.store.acknowledge_cancel(**args, reason='replayed ACK')) == first
        assert self.run_async(self.store.get_run(run_id)) == first
        assert self.run_async(events(self.store, run_id)) == before

    @rule(data=st.data(), status=st.sampled_from((*TERMINAL, 'running', 'queued')))
    def finalize(self, data, status):
        run_id, model = self.pick(data)
        operation = self.store.finalize_run(run_id=run_id, status=status, metadata={'cancel_ack': {'stale': True}})
        if model.status in TERMINAL and status != model.status:
            with pytest.raises(TerminalRunTransitionError):
                self.run_async(operation)
        else:
            assert self.run_async(operation)['status'] == status
            model.status = status

    @rule(data=st.data())
    def retry_or_recover(self, data):
        run_id, model = self.pick(data)
        if model.status not in TERMINAL:
            return
        if model.queued:
            # An explicit external-queue retry opens a new attempt on this run.
            result = self.run_async(self.store.retry_run(run_id=run_id))
            model.status, model.cancel_requested, model.ack = 'queued', False, None
            model.attempt += 1
            assert result['metadata']['retry_count'] == model.attempt
            with pytest.raises(ValueError, match='expected_retry_count does not match'):
                self.run_async(self.store.acknowledge_cancel(run_id=run_id, expected_retry_count=model.attempt - 1))
        else:
            candidate = f'recovery-{len(self.runs)}'
            before = self.run_async(self.store.get_run(run_id))
            authorization = self.run_async(self.store.get_run_authorization(run_id))
            history = self.run_async(events(self.store, run_id))
            write_started_at = int(datetime.now(UTC).timestamp())
            result, created = self.run_async(
                self.store.create_recovery_run(
                    source_run_id=run_id,
                    run_id=candidate,
                    event_id=f'event-{candidate}',
                    metadata={'recovery': {'source_run_id': run_id}},
                )
            )
            write_finished_at = int(datetime.now(UTC).timestamp())
            after = self.run_async(self.store.get_run(run_id))
            previous_active = model.recovery is not None and self.runs[model.recovery].status not in TERMINAL
            assert created is not previous_active
            if created:
                assert result['run_id'] == candidate
                assert result['metadata']['recovery']['source_run_id'] == run_id
                self.runs[candidate] = RunModel('running')
                model.recovery = candidate
                # The recovery-link UPDATE uses the ORM column's wall-clock timestamp.
                assert write_started_at <= after['updated_at'] <= write_finished_at
                before['updated_at'] = after['updated_at']
                authorization['recovery_run_id'] = candidate
            assert result['run_id'] == model.recovery
            assert after == before
            assert self.run_async(self.store.get_run_authorization(run_id)) == authorization
            assert self.run_async(events(self.store, run_id)) == history

    @invariant()
    def persisted_lifecycle_matches_model(self):
        for run_id, model in self.runs.items():
            run = self.run_async(self.store.get_run(run_id))
            assert run['status'] == model.status
            assert (run['finished_at'] is not None) == (model.status in TERMINAL)
            assert (run['cancel_requested_at'] is not None) == model.cancel_requested
            assert run['metadata'].get('cancel_ack') == model.ack
            assert run['metadata'].get('retry_count', 0) == model.attempt
            history = self.run_async(events(self.store, run_id))
            assert [event['sequence'] for event in history] == list(range(1, len(model.history) + 1))
            assert [(event['type'], event['data']) for event in history] == model.history


TestRunLedger = RunLedgerMachine.TestCase
TestRunLedger.settings = SQLiteStateMachine.settings


class QuotaEnvironment:
    def __init__(self, engine, patch, clock, limit):
        self.limit = limit
        self.deliveries = Counter()
        self.ap = SimpleNamespace(
            deployment=SimpleNamespace(mode='cloud'),
            entitlement_resolver=SimpleNamespace(
                resolve=AsyncMock(return_value=SimpleNamespace(limits={'messages.daily': limit}))
            ),
        )
        self.manager = PersistenceManager(self.ap)
        self.manager.db = SimpleNamespace(get_engine=lambda: engine)
        self.ap.persistence_mgr = self.manager
        patch.setattr(message_quota, 'period_start', lambda: clock.now)
        patch.setattr(quota_warning, '_tasks', set())
        patch.setattr(quota_warning, '_settled', set())
        patch.setattr(quota_warning, 'send_warning', self.deliver)

    async def deliver(self, ap, workspace_uuid, *, used, limit, usage_date):
        self.deliveries[workspace_uuid, usage_date] += 1
        return 'sent'

    async def reserve(self, workspace):
        return await message_quota.daily_message_quota(self.ap, workspace, reserve=True)

    async def seed(self, engine):
        async with engine.begin() as connection:
            await connection.execute(
                sa.insert(Workspace),
                [
                    dict(uuid=workspace, name=workspace, slug=workspace, instance_uuid=f'instance-{workspace}')
                    for workspace in WORKSPACES
                ],
            )


async def drain_warnings():
    while quota_warning._tasks:
        await asyncio.gather(*quota_warning._tasks)


class WorkspaceQuotaMachine(SQLiteStateMachine):
    models = QUOTA_MODELS

    @initialize(limit=st.integers(1, 8))
    def seed(self, limit):
        self.env = QuotaEnvironment(self.engine, self.patch, self.clock, limit)
        self.run_async(self.env.seed(self.engine))
        self.usage = Counter()

    @rule(workspace=st.sampled_from(WORKSPACES), count=st.integers(1, 3))
    def admit(self, workspace, count):
        key = workspace, self.clock.now.date()
        for _ in range(count):
            accepted, status = self.run_async(self.env.reserve(workspace))
            expected = self.usage[key] < self.env.limit
            assert accepted == expected
            if expected:
                self.usage[key] += 1
            assert status['used'] == self.usage[key]
            assert status['remaining'] == self.env.limit - self.usage[key]
        self.run_async(drain_warnings())

    @rule()
    def next_day(self):
        self.clock.advance(days=1)

    @invariant()
    def usage_and_warnings_match_model(self):
        usage = WorkspaceMessageUsageDaily
        actual = self.run_async(
            rows(self.engine, usage.workspace_uuid, usage.usage_date, usage.message_count, usage.quota_warning_at)
        )
        assert {(ws, day): count for ws, day, count, _ in actual} == self.usage
        assert all(0 <= count <= self.env.limit for _, _, count, _ in actual)
        # Compare fractions with integers, independently of the product threshold helper.
        expected = {key: 1 for key, count in self.usage.items() if 5 * count >= 4 * self.env.limit}
        assert {(ws, day): 1 for ws, day, _, claimed_at in actual if claimed_at is not None} == expected
        assert self.env.deliveries == expected
        for workspace in WORKSPACES:
            status = self.run_async(message_quota.message_quota_status(self.env.ap, workspace))
            assert status['used'] == self.usage[workspace, self.clock.now.date()]
            assert status['period_start'] == self.clock.now.strftime('%Y-%m-%dT00:00:00Z')


TestWorkspaceQuota = WorkspaceQuotaMachine.TestCase
TestWorkspaceQuota.settings = SQLiteStateMachine.settings


class Pause:
    """A bounded rendezvous at an actual production await boundary."""

    def __init__(self):
        self.reached = asyncio.Event()
        self.resume = asyncio.Event()

    async def wait(self):
        self.reached.set()
        await self.resume.wait()


@pytest.mark.asyncio
async def test_concurrent_acquire_has_one_winner(tmp_path, monkeypatch):
    clock = VirtualClock()
    patch_lease_clocks(monkeypatch, clock)
    path = tmp_path / 'claims.sqlite'
    async with database(path, AgentRun) as engine, database(path, AgentRun) as competing_engine:
        first, second = RunLedgerStore(engine), RunLedgerStore(competing_engine)
        await create_run(first, 'run', queued=True)
        locked = Pause()
        competing = asyncio.Event()
        reserve_lock = run_ledger_store.reserve_write_lock

        async def after_first_lock(executor, target, *args, **kwargs):
            if target is competing_engine:
                competing.set()
            await reserve_lock(executor, target, *args, **kwargs)
            if target is engine:
                await locked.wait()

        monkeypatch.setattr(run_ledger_store, 'reserve_write_lock', after_first_lock)
        async with asyncio.timeout(RACE_TIMEOUT), asyncio.TaskGroup() as tasks:
            winner = tasks.create_task(first.claim_next_run(runtime_id=HOSTS[0], queue_name='external'))
            await locked.reached.wait()
            loser = tasks.create_task(second.claim_next_run(runtime_id=HOSTS[1], queue_name='external'))
            await competing.wait()
            locked.resume.set()

        assert winner.result()['claimed_by_runtime_id'] == HOSTS[0]
        assert loser.result() is None
        assert (await first.get_run('run'))['dispatch_attempts'] == 1


@pytest.mark.asyncio
async def test_renewal_resuming_after_expired_claim_takeover_is_fenced(tmp_path, monkeypatch):
    clock = VirtualClock()
    patch_lease_clocks(monkeypatch, clock)
    path = tmp_path / 'takeover.sqlite'
    async with database(path, AgentRun) as engine, database(path, AgentRun) as competing_engine:
        first, second = RunLedgerStore(engine), RunLedgerStore(competing_engine)
        await create_run(first, 'run', queued=True)
        old = await first.claim_next_run(runtime_id=HOSTS[0], lease_seconds=LEASE_SECONDS)
        pause = Pause()
        get_locked_run = first._get_locked_run

        async def before_parent_lock(*args):
            await pause.wait()
            return await get_locked_run(*args)

        monkeypatch.setattr(first, '_get_locked_run', before_parent_lock)
        async with asyncio.timeout(RACE_TIMEOUT), asyncio.TaskGroup() as tasks:
            renewal = tasks.create_task(
                first.renew_claim(run_id='run', runtime_id=HOSTS[0], claim_token=old['claim_token'])
            )
            await pause.reached.wait()
            clock.advance(seconds=LEASE_SECONDS)
            new = await second.claim_next_run(runtime_id=HOSTS[1], lease_seconds=LEASE_SECONDS)
            pause.resume.set()

        assert new['dispatch_attempts'] == old['dispatch_attempts'] + 1
        assert new['claim_token'] != old['claim_token']
        assert renewal.result() is None
        assert await second.release_claim(run_id='run', runtime_id=HOSTS[0], claim_token=old['claim_token']) is None
        assert await second.validate_active_claim(run_id='run', runtime_id=HOSTS[1], claim_token=new['claim_token'])


@pytest.mark.asyncio
async def test_expired_host_scope_cleanup_keeps_reregistered_generation(tmp_path, monkeypatch):
    clock = VirtualClock()
    patch_lease_clocks(monkeypatch, clock)
    workspace, owner = WORKSPACES[0], HOSTS[0]
    async with database(tmp_path / 'host-scopes.sqlite', *ExecutionLeaseMachine.models) as engine:
        await execution_lease.register_execution_scope(engine, workspace, owner_id=owner)
        clock.advance(seconds=execution_lease.LEASE_SECONDS)
        pause = Pause()

        async def before_reap(workspace_uuid):
            assert workspace_uuid == workspace
            await pause.wait()
            return 'ok'

        async with asyncio.timeout(RACE_TIMEOUT), asyncio.TaskGroup() as tasks:
            cleanup = tasks.create_task(
                execution_lease.run_execution_lease_tick(engine, owner_id=HOSTS[1], check_workspace=before_reap)
            )
            await pause.reached.wait()
            await execution_lease.register_execution_scope(engine, workspace, owner_id=owner)
            pause.resume.set()

        assert cleanup.result() == 0
        scope = ExecutionLeaseScope
        [(actual_owner, actual_workspace, expires, generation)] = await rows(
            engine, scope.owner_id, scope.workspace_uuid, scope.expires_at, scope.generation
        )
        assert (actual_owner, actual_workspace, generation) == (owner, workspace, 1)
        assert expires == clock.naive_utc() + timedelta(seconds=execution_lease.LEASE_SECONDS)


@pytest.mark.asyncio
async def test_finalize_and_cancel_ack_replays_serialize(tmp_path, monkeypatch):
    clock = VirtualClock()
    patch_lease_clocks(monkeypatch, clock)
    async with database(tmp_path / 'cancel.sqlite', AgentRun, AgentRunEvent, ExecutionLeaseScope) as engine:
        enable_sqlite_write_queue(engine)
        store = RunLedgerStore(engine)
        await create_run(store, 'run')
        await store.request_cancel(run_id='run', status_reason='stop')
        pause = Pause()
        lock_run = store._get_locked_run

        async def after_first_ack_lock(*args, **kwargs):
            locked = await lock_run(*args, **kwargs)
            if asyncio.current_task() is first:
                await pause.wait()
            return locked

        monkeypatch.setattr(store, '_get_locked_run', after_first_ack_lock)
        replay_entered, finalize_entered = asyncio.Event(), asyncio.Event()

        async def replay():
            replay_entered.set()
            return await store.acknowledge_cancel(run_id='run', reason='replay')

        async def finalize():
            finalize_entered.set()
            return await store.finalize_run(run_id='run', status='cancelled', metadata={'cancel_ack': {'stale': True}})

        async with asyncio.timeout(RACE_TIMEOUT), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(store.acknowledge_cancel(run_id='run', reason='first'))
            await pause.reached.wait()
            final = tasks.create_task(finalize())
            await finalize_entered.wait()
            duplicate = tasks.create_task(replay())
            await replay_entered.wait()
            pause.resume.set()

        assert final.result()['status'] == 'cancelled'
        assert duplicate.result() == await store.get_run('run') == final.result()
        assert final.result()['metadata'] == first.result()['metadata']
        assert await store.request_cancel(run_id='run') is None
        assert [
            (event['sequence'], event['type'], event['data']['reason']) for event in await events(store, 'run')
        ] == [(1, 'run.cancel_ack', 'first')]


@pytest.mark.asyncio
async def test_quota_race_crosses_warning_threshold_and_hard_cap(tmp_path, monkeypatch):
    clock = VirtualClock()
    async with database(tmp_path / 'quota-race.sqlite', *QUOTA_MODELS) as engine:
        env = QuotaEnvironment(engine, monkeypatch, clock, limit=5)
        await env.seed(engine)
        workspace = WORKSPACES[0]
        for _ in range(3):
            assert (await env.reserve(workspace))[0]
        await drain_warnings()
        assert not env.deliveries

        reserve_barrier = asyncio.Barrier(4)
        allow_warning_claims = asyncio.Event()
        write_uow = env.manager.tenant_write_uow
        claim = quota_warning._claim

        @asynccontextmanager
        async def at_reservation_write(workspace_uuid, *, operation):
            if operation == 'message_quota.reserve':
                await reserve_barrier.wait()
            async with write_uow(workspace_uuid, operation=operation) as uow:
                yield uow

        async def at_warning_claim(*args):
            await allow_warning_claims.wait()
            return await claim(*args)

        monkeypatch.setattr(env.manager, 'tenant_write_uow', at_reservation_write)
        monkeypatch.setattr(quota_warning, '_claim', at_warning_claim)

        stage = DailyMessageQuota(env.ap)
        message = MessageChain([])
        query = Query(
            query_id=1,
            launcher_type=LauncherTypes.PERSON,
            launcher_id='sender',
            sender_id='sender',
            message_event=MessageEvent(type='FriendMessage', message_chain=message),
            message_chain=message,
            pipeline_config={},
        )
        object.__setattr__(query, '_execution_context', ExecutionContext(f'instance-{workspace}', workspace, 1))
        try:
            async with asyncio.timeout(RACE_TIMEOUT), asyncio.TaskGroup() as tasks:
                workers = [tasks.create_task(stage.process(query, 'RequireDailyMessageQuota')) for _ in range(4)]
        finally:
            allow_warning_claims.set()
        async with asyncio.timeout(RACE_TIMEOUT):
            await drain_warnings()
        results = [worker.result() for worker in workers]
        assert Counter(result.result_type for result in results) == {ResultType.CONTINUE: 2, ResultType.INTERRUPT: 2}
        for result in (item for item in results if item.result_type == ResultType.INTERRUPT):
            assert result.structured_error['error_code'] == 'daily_message_quota_exceeded'
            quota = result.structured_error['quota']
            assert quota['used'] == quota['limit'] == 5
        assert (await message_quota.message_quota_status(env.ap, workspace))['used'] == 5
        assert env.deliveries == {(workspace, clock.now.date()): 1}


@pytest.mark.asyncio
async def test_failed_warning_claim_can_retry_after_concurrent_loser(tmp_path, monkeypatch):
    clock = VirtualClock()
    async with database(tmp_path / 'quota-retry.sqlite', *QUOTA_MODELS) as engine:
        env = QuotaEnvironment(engine, monkeypatch, clock, limit=10)
        await env.seed(engine)
        workspace = WORKSPACES[0]
        for _ in range(7):
            assert (await env.reserve(workspace))[0]

        delivery = Pause()
        delivery_attempts = []

        async def fail_first_send(ap, workspace_uuid, *, used, limit, usage_date):
            delivery_attempts.append(used)
            if len(delivery_attempts) == 1:
                await delivery.wait()
                return 'failed'
            return await env.deliver(ap, workspace_uuid, used=used, limit=limit, usage_date=usage_date)

        monkeypatch.setattr(quota_warning, 'send_warning', fail_first_send)
        async with asyncio.timeout(RACE_TIMEOUT):
            assert (await env.reserve(workspace))[1]['used'] == 8
            try:
                await delivery.reached.wait()
                [winner] = quota_warning._tasks
                assert (await env.reserve(workspace))[1]['used'] == 9
                await asyncio.gather(*(quota_warning._tasks - {winner}))
            finally:
                delivery.resume.set()
                await drain_warnings()

        accepted, quota = await env.reserve(workspace)
        assert accepted and quota['used'] == quota['limit'] == 10
        await drain_warnings()
        assert env.deliveries == {(workspace, clock.now.date()): 1}, delivery_attempts


@pytest.mark.asyncio
async def test_recovery_lease_is_discoverable_after_source_scope_is_retired(tmp_path, monkeypatch):
    clock = VirtualClock()
    patch_lease_clocks(monkeypatch, clock)
    async with database(tmp_path / 'recovery-lease.sqlite', *ExecutionLeaseMachine.models) as engine:
        store = RunLedgerStore(engine)
        await create_run(store, 'source')
        source = await store.finalize_run(run_id='source', status='failed')
        clock.advance(seconds=execution_lease.LEASE_SECONDS)
        await execution_lease.run_execution_lease_tick(engine, owner_id=execution_lease.OWNER_ID)
        assert await rows(engine, ExecutionLeaseScope.owner_id) == []

        child, created = await store.create_recovery_run(
            source_run_id='source', run_id='recovery', event_id='event-recovery', metadata={}
        )
        assert created and child['status'] == 'running'
        source_after_link = await store.get_run('source')
        assert source_after_link == dict(source, updated_at=source_after_link['updated_at'])
        clock.advance(seconds=execution_lease.LEASE_SECONDS)
        await execution_lease.run_execution_lease_tick(engine, owner_id=HOSTS[1])
        assert await store.get_run('source') == source_after_link
        assert (await store.get_run('recovery'))['status'] == 'failed'
