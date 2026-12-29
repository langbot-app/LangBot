"""Unit and multi-replica coordination tests for same-database Core horizontal scaling."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner import session_controls
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.runner.event import ActorContext
from langbot_plugin.api.entities.builtin.runner.input import AgentInput
from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
from langbot.pkg.agent.runner.host_models import (
    AgentBinding,
    AgentEventEnvelope,
    BindingScope,
    DeliveryPolicy,
    LegacyRunnerIdentity,
    StatePolicy,
)
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.runner.session_registry import AgentRunSessionRegistry
from langbot.pkg.api.http.context import ExecutionContext, PrincipalContext, PrincipalType
from langbot.pkg.core.stages.load_config import (
    _RUNTIME_POLICY_DEFAULTS,
    _apply_env_overrides_to_config,
)
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.persistence.alembic_runner import run_alembic_downgrade, run_alembic_upgrade
from langbot.pkg.persistence.replica_coordination import (
    LEASE_KIND_MAINTENANCE,
    LEASE_KIND_SESSION_SYNC,
    LEASE_KIND_SESSION_TURN,
    LEASE_KIND_WORKFLOW_SLOT,
    ReplicaConfig,
    ReplicaCoordinator,
    ReplicaLeaseBusyError,
    build_session_lease_key,
    validate_replica_config,
)
from langbot.pkg.pipeline import pool as pipeline_pool
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.platform import botmgr
from langbot.pkg.platform.adapters.http_bot.adapter import HttpBotAdapter
from langbot.pkg.workflow.scheduler import WorkflowScheduler

MIGRATION = importlib.import_module('langbot.pkg.persistence.alembic.versions.0080_replica_coordination')


async def _make_sqlite_engine(tmp_path: Path, name: str = 'replica.db'):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / name}')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine


def _valid_pg_config(**replica_overrides):
    replica = {
        'enabled': True,
        'lease_ttl_seconds': 30,
        'renew_interval_seconds': 10,
        'session_wait_poll_seconds': 0.25,
        **replica_overrides,
    }
    return {
        'database': {'use': 'postgresql'},
        'system': {'instance_id': 'instance-shared-pg'},
        'replica': replica,
    }


def test_validate_replica_config_defaults_and_fail_closed_guards():
    cfg = validate_replica_config({'database': {'use': 'sqlite'}, 'system': {'instance_id': ''}})
    assert cfg.enabled is False
    assert cfg.lease_ttl_seconds == 30.0
    assert cfg.renew_interval_seconds == 10.0
    assert cfg.session_wait_poll_seconds == 0.25

    valid = validate_replica_config(_valid_pg_config())
    assert valid.enabled is True
    assert valid.lease_ttl_seconds == 30.0

    # Fail-closed on SQLite
    sqlite_cfg = _valid_pg_config()
    sqlite_cfg['database']['use'] = 'sqlite'
    with pytest.raises(ValueError, match='postgresql'):
        validate_replica_config(sqlite_cfg)

    # Fail-closed on missing explicit instance_id
    no_instance = _valid_pg_config()
    no_instance['system']['instance_id'] = ''
    with pytest.raises(ValueError, match='system.instance_id'):
        validate_replica_config(no_instance)

    # Fail-closed on invalid lease / renew bounds
    with pytest.raises(ValueError, match='lease_ttl_seconds'):
        validate_replica_config(_valid_pg_config(lease_ttl_seconds=10))
    with pytest.raises(ValueError, match='renew_interval_seconds'):
        validate_replica_config(_valid_pg_config(lease_ttl_seconds=30, renew_interval_seconds=11))
    with pytest.raises(ValueError, match='session_wait_poll_seconds'):
        validate_replica_config(_valid_pg_config(session_wait_poll_seconds=10))
    with pytest.raises(ValueError, match='boolean'):
        validate_replica_config(_valid_pg_config(enabled='true'))


def test_replica_env_overrides_coerce_native_types(monkeypatch):
    cfg = {'replica': dict(_RUNTIME_POLICY_DEFAULTS['replica'])}
    monkeypatch.setenv('REPLICA__ENABLED', 'true')
    monkeypatch.setenv('REPLICA__LEASE_TTL_SECONDS', '45')
    monkeypatch.setenv('REPLICA__RENEW_INTERVAL_SECONDS', '15')
    monkeypatch.setenv('REPLICA__SESSION_WAIT_POLL_SECONDS', '0.5')
    updated = _apply_env_overrides_to_config(cfg)
    assert updated['replica']['enabled'] is True
    assert updated['replica']['lease_ttl_seconds'] == 45
    assert updated['replica']['renew_interval_seconds'] == 15
    assert updated['replica']['session_wait_poll_seconds'] == 0.5


@pytest.mark.asyncio
async def test_migration_0080_upgrade_idempotent_and_downgrade(tmp_path: Path):
    db_path = tmp_path / 'migration_0080.db'
    engine = create_async_engine(f'sqlite+aiosqlite:///{db_path}')
    try:
        await run_alembic_upgrade(engine, 'head')
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
        assert 'replica_leases' in tables
        assert 'replica_idempotency_keys' in tables
        assert 'replica_fencing_counters' in tables

        # Downgrade only 0080 and verify clean removal
        await run_alembic_downgrade(engine, '0079_knowledge_retain_originals')
        async with engine.connect() as conn:
            tables_after_down = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
        assert 'replica_leases' not in tables_after_down
        assert 'replica_idempotency_keys' not in tables_after_down
        assert 'replica_fencing_counters' not in tables_after_down

        # Upgrade back to head
        await run_alembic_upgrade(engine, 'head')
        async with engine.connect() as conn:
            tables_after_reup = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
        assert {'replica_leases', 'replica_idempotency_keys', 'replica_fencing_counters'} <= tables_after_reup
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_two_replicas_lease_fencing_takeover_and_release(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True, lease_ttl_seconds=30.0, renew_interval_seconds=10.0)
        core_a = ReplicaCoordinator(engine, cfg, owner_id='replica-a')
        core_b = ReplicaCoordinator(engine, cfg, owner_id='replica-b')
        base = datetime.datetime(2026, 12, 26, 12, 0, 0)

        # Core A wins initial lease with fencing_token == 1
        grant_a = await core_a.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'sess-1', now=base)
        assert grant_a is not None
        assert grant_a.owner_id == 'replica-a'
        assert grant_a.fencing_token == 1
        assert await core_b.is_lease_held_by_other(LEASE_KIND_SESSION_TURN, 'sess-1', now=base) is True

        # Core B cannot acquire while Core A's lease is live
        assert await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'sess-1', now=base) is None

        # Same-owner refresh keeps fencing_token stable
        grant_a2 = await core_a.try_acquire_lease(
            LEASE_KIND_SESSION_TURN,
            'sess-1',
            now=base + datetime.timedelta(seconds=5),
        )
        assert grant_a2 is not None
        assert grant_a2.fencing_token == 1

        # After TTL passes, Core B takes over with monotonic fencing_token == 2
        after_expiry = base + datetime.timedelta(seconds=36)
        grant_b = await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'sess-1', now=after_expiry)
        assert grant_b is not None
        assert grant_b.owner_id == 'replica-b'
        assert grant_b.fencing_token == 2

        # Stale owner Core A cannot renew or release Core B's lease
        assert await core_a.renew_lease(grant_a, now=after_expiry) is None
        assert await core_a.release_lease(grant_a) is False
        assert await core_b.is_lease_held_by_other(LEASE_KIND_SESSION_TURN, 'sess-1', now=after_expiry) is False

        # Core A acquires another lease; graceful release_all_leases only drops Core A's leases
        grant_a_other = await core_a.try_acquire_lease(LEASE_KIND_MAINTENANCE, 'maint-1', now=after_expiry)
        assert grant_a_other is not None
        released_count = await core_a.release_all_leases()
        assert released_count == 1
        assert await core_b.is_lease_held_by_other(LEASE_KIND_MAINTENANCE, 'maint-1', now=after_expiry) is False

        # Core B's lease is still intact until Core B releases it
        assert await core_b.release_lease(grant_b) is True
        assert await core_a.is_lease_held_by_other(LEASE_KIND_SESSION_TURN, 'sess-1', now=after_expiry) is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_hold_lease_renewal_loss_callback_and_reentrancy(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True, lease_ttl_seconds=30.0, renew_interval_seconds=1.0)
        core_a = ReplicaCoordinator(engine, cfg, owner_id='replica-a')
        core_b = ReplicaCoordinator(engine, cfg, owner_id='replica-b')

        # Re-entrant nested hold_lease in same task must not deadlock or release early
        async with core_a.hold_lease(LEASE_KIND_SESSION_TURN, 'sess-reentrant', renew_interval=5.0) as outer:
            assert await core_b.is_lease_held_by_other(LEASE_KIND_SESSION_TURN, 'sess-reentrant') is True
            async with core_a.hold_lease(LEASE_KIND_SESSION_TURN, 'sess-reentrant', renew_interval=5.0) as inner:
                assert inner is outer
            # Still held after inner exits
            assert await core_b.is_lease_held_by_other(LEASE_KIND_SESSION_TURN, 'sess-reentrant') is True
        assert await core_b.is_lease_held_by_other(LEASE_KIND_SESSION_TURN, 'sess-reentrant') is False

        # Lease loss fires callback immediately when another replica supersedes the lease
        lost_event = asyncio.Event()
        grant = await core_a.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'sess-fence', ttl_seconds=30.0)
        assert grant is not None
        # Simulate lease already expired and taken over by Core B
        future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=60)
        takeover = await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'sess-fence', ttl_seconds=30.0, now=future)
        assert takeover is not None and takeover.fencing_token == grant.fencing_token + 1

        async with core_a.maintain_lease(
            grant,
            renew_interval=0.05,
            on_lost=lost_event.set,
            reentrant=False,
        ) as held:
            await asyncio.wait_for(lost_event.wait(), timeout=2.0)
            assert held.lost is True

        # acquire_lease_wait waits until peer releases
        grant_b = await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'sess-wait')
        assert grant_b is not None

        async def _release_soon():
            await asyncio.sleep(0.08)
            await core_b.release_lease(grant_b)

        releaser = asyncio.create_task(_release_soon())
        try:
            async with core_a.hold_lease(
                LEASE_KIND_SESSION_TURN,
                'sess-wait',
                poll_interval=0.02,
                renew_interval=5.0,
            ) as waited:
                assert waited.owner_id == 'replica-a'
        finally:
            await releaser
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_local_holder_exclusivity_across_tasks_on_same_core(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True, lease_ttl_seconds=30.0, renew_interval_seconds=5.0)
        core_a = ReplicaCoordinator(engine, cfg, owner_id='replica-a')
        core_b = ReplicaCoordinator(engine, cfg, owner_id='replica-b')
        acquired = asyncio.Event()
        release = asyncio.Event()

        async def _holder():
            async with core_a.hold_lease(LEASE_KIND_SESSION_TURN, 'sess-local') as held:
                assert held.owner_id == 'replica-a'
                acquired.set()
                await release.wait()

        holder_task = asyncio.create_task(_holder())
        await asyncio.wait_for(acquired.wait(), timeout=2.0)
        try:
            # Another local task on the same Core must not receive the same-owner refresh.
            assert await core_a.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'sess-local') is None
            with pytest.raises(ReplicaLeaseBusyError):
                async with core_a.hold_lease(LEASE_KIND_SESSION_TURN, 'sess-local', fail_fast=True):
                    pass
            # Once the local holder exits, both local and peer coordination proceed normally.
            assert await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'sess-local') is None
        finally:
            release.set()
            await holder_task
        peer_grant = await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'sess-local')
        assert peer_grant is not None
        assert await core_b.release_lease(peer_grant) is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stale_release_cannot_drop_newer_generation(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True)
        core_a = ReplicaCoordinator(engine, cfg, owner_id='A')
        core_b = ReplicaCoordinator(engine, cfg, owner_id='B')
        key = (LEASE_KIND_SESSION_TURN, 'case01')

        first = await core_a.try_acquire_lease(*key)
        assert first is not None
        assert await core_a.release_lease(first) is True
        second = await core_a.try_acquire_lease(*key)
        assert second is not None
        assert second.fencing_token > first.fencing_token
        assert await core_b.try_acquire_lease(*key) is None

        # A delayed duplicate release of the old generation must not drop the newer lease.
        assert await core_a.release_lease(first) is False
        assert await core_b.try_acquire_lease(*key) is None
        renewed = await core_a.renew_lease(second)
        assert renewed is not None
        assert renewed.fencing_token == second.fencing_token
        assert await core_a.release_lease(second) is True

        # Expired-row pruning must not reset generations when the resource is leased again.
        old_time = datetime.datetime(2026, 12, 26, 12, 0, 0)
        before_prune = await core_a.try_acquire_lease(*key, ttl_seconds=10, now=old_time)
        assert before_prune is not None
        pruned = await core_a.prune_expired(older_than_seconds=1, now=old_time + datetime.timedelta(seconds=100))
        assert pruned['leases'] == 1
        after_prune = await core_b.try_acquire_lease(*key, now=old_time + datetime.timedelta(seconds=100))
        assert after_prune is not None
        assert after_prune.fencing_token > before_prune.fencing_token
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reentrancy_is_limited_to_the_owning_task(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True, lease_ttl_seconds=30.0, renew_interval_seconds=5.0)
        core_a = ReplicaCoordinator(engine, cfg, owner_id='replica-a')

        async def _reenter_in_same_task():
            async with core_a.hold_lease(LEASE_KIND_SESSION_TURN, 'case02', fail_fast=True) as nested:
                return nested

        async def _child_attempt():
            async with core_a.hold_lease(LEASE_KIND_SESSION_TURN, 'case02', fail_fast=True):
                return 'acquired'

        async with core_a.hold_lease(LEASE_KIND_SESSION_TURN, 'case02', fail_fast=True) as outer:
            # Same task/context reentrancy reuses the live handle.
            assert await _reenter_in_same_task() is outer
            # Independent tasks inherit ContextVar copies but must see the lease as busy.
            with pytest.raises(ReplicaLeaseBusyError):
                await asyncio.create_task(_child_attempt())
        # After the owning task releases, a fresh acquisition succeeds.
        async with core_a.hold_lease(LEASE_KIND_SESSION_TURN, 'case02', fail_fast=True) as next_lease:
            assert next_lease is not outer
            assert next_lease.fencing_token > outer.fencing_token
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cross_replica_idempotency_and_pruning(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True)
        core_a = ReplicaCoordinator(engine, cfg, owner_id='replica-a')
        core_b = ReplicaCoordinator(engine, cfg, owner_id='replica-b')
        t0 = datetime.datetime(2026, 12, 26, 12, 0, 0)

        assert await core_a.claim_idempotency_key('http_bot:ws:bot', 'idem-1', ttl_seconds=60, now=t0) is True
        # Duplicate across replicas is rejected
        assert await core_b.claim_idempotency_key('http_bot:ws:bot', 'idem-1', ttl_seconds=60, now=t0) is False
        # Core B cannot release Core A's key
        assert await core_b.release_idempotency_key('http_bot:ws:bot', 'idem-1') is False
        # After expiry, Core B can claim the key cleanly
        t_exp = t0 + datetime.timedelta(seconds=61)
        assert await core_b.claim_idempotency_key('http_bot:ws:bot', 'idem-1', ttl_seconds=60, now=t_exp) is True
        # Core A cannot release Core B's key, Core B can
        assert await core_a.release_idempotency_key('http_bot:ws:bot', 'idem-1') is False
        assert await core_b.release_idempotency_key('http_bot:ws:bot', 'idem-1') is True

        # Prune removes only rows older than grace window; reacquisition keeps a newer generation
        old_time = t0 - datetime.timedelta(seconds=1000)
        old_grant = await core_a.try_acquire_lease(LEASE_KIND_WORKFLOW_SLOT, 'old-slot', ttl_seconds=10, now=old_time)
        await core_a.try_acquire_lease(LEASE_KIND_WORKFLOW_SLOT, 'fresh-slot', ttl_seconds=600, now=t0)
        pruned = await core_a.prune_expired(older_than_seconds=300, now=t0)
        assert pruned['leases'] == 1
        assert await core_b.is_lease_held_by_other(LEASE_KIND_WORKFLOW_SLOT, 'fresh-slot', now=t0) is True
        reacquired = await core_b.try_acquire_lease(LEASE_KIND_WORKFLOW_SLOT, 'old-slot', ttl_seconds=10, now=t0)
        assert reacquired is not None
        assert reacquired.fencing_token > old_grant.fencing_token
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pipeline_controller_serializes_same_session_across_replicas_and_fences_loss(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(
            enabled=True,
            lease_ttl_seconds=30.0,
            renew_interval_seconds=1.0,
            session_wait_poll_seconds=0.03,
        )
        coord_a = ReplicaCoordinator(engine, cfg, owner_id='core-a')
        coord_b = ReplicaCoordinator(engine, cfg, owner_id='core-b')

        timeline: list[tuple[str, str, str]] = []
        spawned_tasks: list[asyncio.Task] = []
        gate_a = asyncio.Event()
        gate_b = asyncio.Event()

        def _make_ap(coord: ReplicaCoordinator):
            ap = MagicMock()
            ap.replica_coordinator = coord
            ap.logger = MagicMock()
            ap.instance_config = SimpleNamespace(
                data={'concurrency': {'pipeline': 4, 'session': 1}, 'system': {'disabled_adapters': []}}
            )
            ap.query_pool = pipeline_pool.QueryPool()
            ap.persistence_mgr = MagicMock()
            ap.persistence_mgr.mode = None
            ap.persistence_mgr.tenant_scope = None
            ap.task_mgr = MagicMock()

            def _create_task(coro, **_kwargs):
                task = asyncio.create_task(coro)
                spawned_tasks.append(task)
                return task

            ap.task_mgr.create_task = _create_task
            ap.workspace_service = MagicMock()
            binding = SimpleNamespace(
                instance_uuid='inst-1',
                workspace_uuid='ws-1',
                placement_generation=1,
            )
            ap.workspace_service.get_execution_binding = AsyncMock(return_value=binding)

            class _FakePipeline:
                def __init__(self, replica_name: str):
                    self._replica = replica_name
                    self.pipeline_entity = SimpleNamespace(config={})

                async def run(self, query):
                    timeline.append((self._replica, query.session_id, 'start'))
                    if query.variables.get('wait_gate'):
                        await gate_a.wait()
                    if query.variables.get('hold_until_lost'):
                        await asyncio.sleep(5)
                    timeline.append((self._replica, query.session_id, 'end'))

            pipelines = {'p1': _FakePipeline('core-a'), 'p2': _FakePipeline('core-b')}
            ap.pipeline_mgr = MagicMock()
            ap.pipeline_mgr.get_pipeline_by_uuid = AsyncMock(side_effect=lambda _ctx, pid: pipelines[pid])

            session_obj = SimpleNamespace(_semaphore=asyncio.Semaphore(1))
            ap.sess_mgr = MagicMock()
            ap.sess_mgr.get_scheduling_session = MagicMock(return_value=session_obj)
            ap.sess_mgr.get_session = AsyncMock(return_value=session_obj)
            return ap

        ap_a = _make_ap(coord_a)
        ap_b = _make_ap(coord_b)
        ctrl_a = Controller(ap_a)
        ctrl_b = Controller(ap_b)

        ctx = ExecutionContext(
            instance_uuid='inst-1',
            workspace_uuid='ws-1',
            placement_generation=1,
            bot_uuid='bot-1',
            trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
        )

        def _make_query(query_id: str, session_id: str, pipeline_uuid: str, **vars_):
            q = SimpleNamespace(
                query_id=query_id,
                query_uuid=query_id,
                bot_uuid='bot-1',
                pipeline_uuid=pipeline_uuid,
                launcher_type=SimpleNamespace(value='person'),
                launcher_id=session_id,
                sender_id=session_id,
                session_id=session_id,
                variables=dict(vars_),
                _execution_context=pipeline_pool.bind_execution_context(
                    ctx,
                    bot_uuid='bot-1',
                    pipeline_uuid=pipeline_uuid,
                    query_uuid=query_id,
                ),
            )
            return q

        # Enqueue two turns for the SAME session on Core A and Core B, plus a distinct session on Core B
        q_a_same = _make_query('q1', 'group_shared', 'p1', wait_gate=True)
        q_b_diff = _make_query('q2', 'group_other', 'p2')
        q_b_same = _make_query('q3', 'group_shared', 'p2')

        ap_a.query_pool.queries.append(q_a_same)
        ap_b.query_pool.queries.append(q_b_diff)
        ap_b.query_pool.queries.append(q_b_same)

        consumer_a = asyncio.create_task(ctrl_a.consumer())
        consumer_b = asyncio.create_task(ctrl_b.consumer())
        try:
            # Wait until Core A starts q1 and Core B finishes q2 (different session must not block!)
            for _ in range(100):
                if ('core-a', 'group_shared', 'start') in timeline and (
                    'core-b',
                    'group_other',
                    'end',
                ) in timeline:
                    break
                await asyncio.sleep(0.02)
            assert ('core-a', 'group_shared', 'start') in timeline
            assert ('core-b', 'group_other', 'end') in timeline
            # Critical invariant: Core B must NOT have started q3 for group_shared while Core A holds the lease!
            assert ('core-b', 'group_shared', 'start') not in timeline

            # Release Core A's q1 -> Core A finishes and releases lease -> Core B now acquires and runs q3!
            gate_a.set()
            for _ in range(150):
                if ('core-b', 'group_shared', 'end') in timeline:
                    break
                await asyncio.sleep(0.02)
            assert ('core-a', 'group_shared', 'end') in timeline
            assert ('core-b', 'group_shared', 'start') in timeline
            assert ('core-b', 'group_shared', 'end') in timeline
            # Strict serial ordering across replicas: Core A ended before Core B started
            end_a_idx = timeline.index(('core-a', 'group_shared', 'end'))
            start_b_idx = timeline.index(('core-b', 'group_shared', 'start'))
            assert end_a_idx < start_b_idx
        finally:
            gate_a.set()
            gate_b.set()
            consumer_a.cancel()
            consumer_b.cancel()
            for task in list(spawned_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(consumer_a, consumer_b, *spawned_tasks, return_exceptions=True)
            spawned_tasks.clear()

        # Verify lease-loss fencing cancels an active query on Core A if Core B takes over
        timeline.clear()
        q_fenced = _make_query('q_fenced', 'group_fenced', 'p1', hold_until_lost=True)
        ap_a.query_pool.queries.append(q_fenced)
        consumer_a2 = asyncio.create_task(ctrl_a.consumer())
        try:
            for _ in range(100):
                if ('core-a', 'group_fenced', 'start') in timeline:
                    break
                await asyncio.sleep(0.02)
            assert ('core-a', 'group_fenced', 'start') in timeline
            # Force-expire Core A's lease and let Core B take over
            future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=60)
            session_key = build_session_lease_key('ws-1', 'bot-1', 'person_group_fenced')
            takeover = await coord_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, session_key, now=future)
            assert takeover is not None and takeover.fencing_token >= 2
            # Wait for Core A's renewal loop to detect lease loss and finish the fenced query task
            for _ in range(100):
                if spawned_tasks and all(t.done() for t in spawned_tasks):
                    break
                await asyncio.sleep(0.05)
            assert all(t.done() for t in spawned_tasks)
            assert ('core-a', 'group_fenced', 'end') not in timeline
        finally:
            consumer_a2.cancel()
            for task in list(spawned_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(consumer_a2, *spawned_tasks, return_exceptions=True)
            spawned_tasks.clear()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cross_replica_stop_command_and_remote_cancel_watcher(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True)
        coord_a = ReplicaCoordinator(engine, cfg, owner_id='core-a')
        coord_b = ReplicaCoordinator(engine, cfg, owner_id='core-b')

        # Seed an active run from Core A into RunLedgerStore
        store_a = RunLedgerStore(engine)
        await store_a.create_run(
            run_id='run-remote-1',
            event_id='evt-1',
            binding_id='bind-1',
            runner_id='runner-1',
            conversation_id='person_user1',
            bot_id='bot-1',
            workspace_id='ws-1',
            thread_id=None,
            authorization={
                'runner_id': 'runner-1',
                'binding_id': 'bind-1',
                'conversation_id': 'person_user1',
                'bot_id': 'bot-1',
                'workspace_id': 'ws-1',
                'trigger_actor': 'user1',
            },
            deadline_at=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5),
        )

        # Core B has an empty local SessionRegistry, simulating /stop landing on peer Core B
        ap_b = MagicMock()
        ap_b.replica_coordinator = coord_b
        ap_b.persistence_mgr = MagicMock()
        ap_b.persistence_mgr.get_db_engine = MagicMock(return_value=engine)
        orch_b = AgentRunOrchestrator(ap_b, MagicMock())
        orch_b._session_registry = SimpleNamespace(find_active_target=AsyncMock(return_value=None))

        def _stop_event(actor_id: str):
            return AgentEventEnvelope(
                event_id='evt-stop',
                event_type='command',
                source='platform',
                workspace_id='ws-1',
                bot_id='bot-1',
                conversation_id='person_user1',
                actor=ActorContext(actor_type='user', actor_id=actor_id),
                input=AgentInput(text='/stop'),
                delivery=DeliveryContext(surface='platform'),
            )

        # Wrong actor is denied
        denied_query = SimpleNamespace(variables={})
        denied = await orch_b.cancel_active_from_event(_stop_event('user2'), 'runner-1', query=denied_query)
        assert denied is None
        assert denied_query.variables.get('_stop_command_denied') is True

        # Matching actor writes durable cancel_requested_at to PostgreSQL/SQLite ledger
        cancelled_id = await orch_b.cancel_active_from_event(_stop_event('user1'), 'runner-1')
        assert cancelled_id == 'run-remote-1'
        assert await store_a.get_cancel_reason('run-remote-1') == 'cancelled by stop command'

        # Now verify Core A's remote cancel watcher interrupts a blocked Runner stream within ~1s
        ap_a = SimpleNamespace(
            replica_coordinator=coord_a,
            logger=MagicMock(),
            persistence_mgr=SimpleNamespace(
                get_db_engine=MagicMock(return_value=engine),
                mode=None,
                tenant_scope=None,
            ),
            monitoring_service=SimpleNamespace(link_execution_message=AsyncMock()),
            artifact_service=SimpleNamespace(bind_run_inputs=AsyncMock(), release_run_inputs=AsyncMock()),
            artifact_publication_service=None,
            alert_service=None,
            box_service=SimpleNamespace(
                resolve_workspace_selection=AsyncMock(return_value={'backend': 'local', 'e2b': None}),
                client=None,
            ),
            model_mgr=None,
            tool_mgr=None,
            skill_mgr=None,
            rag_mgr=None,
            workspace_service=SimpleNamespace(
                get_execution_binding=AsyncMock(
                    return_value=SimpleNamespace(instance_uuid='inst-1', workspace_uuid='ws-1', placement_generation=1)
                ),
                get_workspace_language=AsyncMock(return_value='en_US'),
            ),
            instance_config=SimpleNamespace(data={'system': {}, 'concurrency': {'pipeline': 4}}),
        )

        orch_a = AgentRunOrchestrator(ap_a, MagicMock())
        orch_a._session_registry = AgentRunSessionRegistry()
        stream_closed = asyncio.Event()

        async def _slow_invoke(_descriptor, _context):
            try:
                yield {'type': 'run.started', 'run_id': _context['run_id'], 'sequence': 1, 'data': {}}
                await asyncio.sleep(30)
            finally:
                stream_closed.set()

        from langbot.pkg.agent.runner.invoker import RunnerInvoker

        orch_a.invoker = RunnerInvoker(orch_a)
        orch_a.invoker.invoke = _slow_invoke
        orch_a.context_builder = SimpleNamespace(
            build_context_from_event=AsyncMock(
                return_value={
                    'run_id': 'run-remote-2',
                    'conversation': {'workspace_id': 'ws-1', 'conversation_id': 'person_user2'},
                    'resources': {'llm_models': [], 'tools': [], 'skills': [], 'knowledge_bases': []},
                    'delivery': {'supports_streaming': False, 'interactions': {}},
                    'runtime': {'metadata': {'workspace_id': 'ws-1'}},
                    'context': {'available_apis': {}},
                }
            )
        )
        orch_a.resource_builder = SimpleNamespace(
            build_resources=AsyncMock(return_value={}),
            installations_for_run=AsyncMock(return_value=(None, {})),
            build_resources_from_binding=AsyncMock(return_value={'storage': {}, 'knowledge_bases': [], 'tools': []}),
            automatic_knowledge_config=MagicMock(side_effect=lambda _ec, _d, b, *_a: b.runner_config),
        )
        from langbot.pkg.agent.runner.result_normalizer import AgentResultNormalizer

        orch_a.result_normalizer = AgentResultNormalizer(ap_a)
        orch_a.binding_resolver = SimpleNamespace(
            resolve_from_event=AsyncMock(
                return_value=AgentBinding(
                    binding_id='bind-1',
                    processor_type='agent',
                    processor_id='agent-1',
                    agent_id='agent-1',
                    runner_id='runner-1',
                    scope=BindingScope(level='conversation'),
                    state_policy=StatePolicy(enable_state=True, state_scopes=['conversation']),
                    delivery_policy=DeliveryPolicy(enable_reply=False, enable_interactions=False),
                )
            )
        )
        orch_a.interaction_manager = SimpleNamespace(store=SimpleNamespace(cancel_orphaned_pending=AsyncMock()))

        descriptor = SimpleNamespace(
            id='runner-1',
            usages={'agent'},
            plugin_version='1.0.0',
            config_schema=[],
            get_plugin_id=lambda: 'langbot-team/LocalAgent',
            supports_interactions=lambda: False,
            supports_steering=lambda: False,
            raw_manifest={},
        )
        orch_a.registry = SimpleNamespace(get=AsyncMock(return_value=descriptor))

        binding = AgentBinding(
            binding_id='bind-1',
            processor_type='agent',
            processor_id='agent-1',
            agent_id='agent-1',
            runner_id='runner-1',
            scope=BindingScope(level='conversation'),
            state_policy=StatePolicy(enable_state=True, state_scopes=['conversation']),
            delivery_policy=DeliveryPolicy(enable_reply=False, enable_interactions=False),
        )
        exec_ctx = ExecutionContext(
            instance_uuid='inst-1',
            workspace_uuid='ws-1',
            placement_generation=1,
            bot_uuid='bot-1',
            trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
        )
        event2 = AgentEventEnvelope(
            event_id='evt-2',
            event_type='message.received',
            source='platform',
            workspace_id='ws-1',
            bot_id='bot-1',
            conversation_id='person_user2',
            actor=ActorContext(actor_type='user', actor_id='user2'),
            input=AgentInput(text='long task'),
            delivery=DeliveryContext(surface='platform'),
        )

        async def _consume():
            async for _ in orch_a.run(event2, binding, adapter_context={'_execution_context': exec_ctx}):
                pass

        run_task = asyncio.create_task(_consume())
        # Wait until Core A registers run-remote-2 in DB
        for _ in range(100):
            if run_task.done():
                run_task.result()
            rec = await store_a.get_run('run-remote-2')
            if rec is not None and rec['status'] == 'running':
                break
            await asyncio.sleep(0.02)
        if run_task.done():
            run_task.result()
        # Trigger /stop from Core B
        cancelled = await orch_b.cancel_active_from_event(event2, 'runner-1')
        assert cancelled == 'run-remote-2'
        from langbot.pkg.agent.runner.errors import RunnerExecutionError

        with pytest.raises(RunnerExecutionError):
            await asyncio.wait_for(run_task, timeout=5.0)
        assert stream_closed.is_set()
        final_rec = await store_a.get_run('run-remote-2')
        assert final_rec is not None
        assert final_rec['status'] == 'cancelled'
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_session_controls_cross_replica_exclusivity(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True)
        coord_a = ReplicaCoordinator(engine, cfg, owner_id='core-a')
        coord_b = ReplicaCoordinator(engine, cfg, owner_id='core-b')
        ap_b = MagicMock()
        ap_b.replica_coordinator = coord_b
        orch_b = SimpleNamespace(
            ap=ap_b,
            session_admission=session_controls.SessionAdmission(),
        )
        descriptor = SimpleNamespace(
            id='runner-1',
            raw_manifest={'metadata': {'session_controls': {'commands': ['new'], 'owners_config': 'owners'}}},
        )
        binding = AgentBinding(
            binding_id='bind-1',
            processor_type='agent',
            processor_id='agent-1',
            agent_id='agent-1',
            runner_id='runner-1',
            runner_config={'owners': '{"bot-1": "user1"}'},
            scope=BindingScope(level='conversation'),
            state_policy=StatePolicy(enable_state=True, state_scopes=['conversation']),
            delivery_policy=DeliveryPolicy(enable_reply=False, enable_interactions=False),
        )
        event = AgentEventEnvelope(
            event_id='evt-1',
            event_type='message.received',
            source='host_adapter',
            workspace_id='ws-1',
            bot_id='bot-1',
            conversation_id='person_user1',
            legacy_identity=LegacyRunnerIdentity(session_id='person_user1'),
            actor=ActorContext(actor_type='user', actor_id='user1'),
            input=AgentInput(text='/new'),
            delivery=DeliveryContext(surface='platform'),
        )
        scope_tuple = session_controls.scope(event, binding)
        lease_key = build_session_lease_key(
            str(scope_tuple[0] or ''),
            str(scope_tuple[1] or ''),
            str(scope_tuple[4] or ''),
            str(scope_tuple[5] or '') or None,
        )
        ctx = ExecutionContext(
            instance_uuid='inst-1',
            workspace_uuid='ws-1',
            placement_generation=1,
            bot_uuid='bot-1',
            trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
        )
        acquired_a = asyncio.Event()
        release_a = asyncio.Event()

        async def _hold_on_core_a():
            async with coord_a.hold_lease(LEASE_KIND_SESSION_TURN, lease_key):
                acquired_a.set()
                await release_a.wait()

        holder_task = asyncio.create_task(_hold_on_core_a())
        await asyncio.wait_for(acquired_a.wait(), timeout=2.0)
        try:
            with pytest.raises(session_controls.SessionBusy):
                await session_controls.session_operation(orch_b, ctx, event, binding, descriptor, 'new')
        finally:
            release_a.set()
            await holder_task
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stateful_bot_classification_startup_skip_and_failover(tmp_path: Path):
    assert botmgr.is_stateless_webhook_adapter('http_bot') is True
    assert botmgr.is_stateless_webhook_adapter('officialaccount') is True
    assert botmgr.is_stateless_webhook_adapter('wecom') is True
    assert botmgr.is_stateless_webhook_adapter('lark', {'enable-webhook': True}) is True
    assert botmgr.is_stateless_webhook_adapter('lark', {'enable-webhook': False}) is False
    assert botmgr.is_stateless_webhook_adapter('slack', {'socket_mode': False}) is True
    assert botmgr.is_stateless_webhook_adapter('slack', {'socket_mode': True}) is False
    assert botmgr.is_stateless_webhook_adapter('zalo', {'connection_mode': 'webhook'}) is True
    assert botmgr.is_stateless_webhook_adapter('zalo', {'connection_mode': 'polling'}) is False
    assert botmgr.is_stateless_webhook_adapter('telegram') is False
    assert botmgr.is_stateless_webhook_adapter('discord') is False
    assert botmgr.is_stateless_webhook_adapter('unknown_custom_adapter') is False

    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True, lease_ttl_seconds=30.0, renew_interval_seconds=1.0)
        coord_a = ReplicaCoordinator(engine, cfg, owner_id='core-a')
        coord_b = ReplicaCoordinator(engine, cfg, owner_id='core-b')

        def _make_manager(coord: ReplicaCoordinator):
            ap = MagicMock()
            ap.replica_coordinator = coord
            ap.logger = MagicMock()
            ap.instance_config = SimpleNamespace(data={'system': {'disabled_adapters': []}})
            ap.workspace_service = SimpleNamespace(
                instance_uuid='inst-1',
                list_active_workspace_uuids=AsyncMock(return_value=[]),
            )
            ap.persistence_mgr = SimpleNamespace(execute_async=AsyncMock(return_value=SimpleNamespace(all=lambda: [])))
            ap.storage_mgr = MagicMock()
            ap.storage_mgr.storage_provider = MagicMock()
            ap.storage_mgr.storage_provider.delete_dir_recursive = AsyncMock()
            ap.discover = MagicMock()
            ap.discover.get_components_by_kind = MagicMock(return_value=[])
            ap.task_mgr = MagicMock()
            mgr = botmgr.PlatformManager(ap)
            return mgr, ap

        mgr_a, ap_a = _make_manager(coord_a)
        mgr_b, ap_b = _make_manager(coord_b)

        # Multi-replica startup must NOT wipe shared bot_log_images
        await mgr_a.initialize()
        ap_a.storage_mgr.storage_provider.delete_dir_recursive.assert_not_awaited()

        # Two stateful bots compete for lease; when Core A releases its lease, Core B takes over
        started_a = asyncio.Event()
        started_b = asyncio.Event()
        paused_a = asyncio.Event()

        def _make_stateful_bot(started: asyncio.Event, paused: asyncio.Event | None = None):
            bot = MagicMock()
            bot.enable = True
            bot._shutdown_started = False
            bot.workspace_uuid = 'ws-1'
            bot.execution_context = SimpleNamespace(instance_uuid='inst-1', workspace_uuid='ws-1', bot_uuid='bot-tg')
            bot.bot_entity = SimpleNamespace(uuid='bot-tg', adapter='telegram', adapter_config={})
            bot.adapter_status = 'starting'
            bot.task_wrapper = None

            async def _cancel_wrapper():
                wrapper = bot.task_wrapper
                bot.task_wrapper = None
                if wrapper is not None and not wrapper.task.done():
                    wrapper.task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await wrapper.task

            async def _run():
                bot.adapter_status = 'running'

                async def _serve():
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        raise

                bot.task_wrapper = SimpleNamespace(
                    id=f'wrapper-{id(bot)}',
                    task=asyncio.create_task(_serve()),
                )
                started.set()

            async def _shutdown():
                bot._shutdown_started = True
                await _cancel_wrapper()

            async def _pause():
                bot.adapter_status = 'standby'
                await _cancel_wrapper()
                if paused is not None:
                    paused.set()

            bot.run = AsyncMock(side_effect=_run)
            bot.shutdown = AsyncMock(side_effect=_shutdown)
            bot.pause_for_lease_loss = AsyncMock(side_effect=_pause)
            return bot

        bot_a = _make_stateful_bot(started_a, paused_a)
        bot_b = _make_stateful_bot(started_b)
        mgr_a.bots = [bot_a]
        mgr_b.bots = [bot_b]

        await mgr_a.run()
        await mgr_b.run()
        await asyncio.wait_for(started_a.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        assert not started_b.is_set()
        assert bot_b.adapter_status == 'standby'

        # Core A shuts down -> releases lease -> Core B automatically takes over
        await mgr_a.shutdown()
        await asyncio.wait_for(started_b.wait(), timeout=2.0)
        assert bot_b.adapter_status == 'running'
        await mgr_b.shutdown()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_http_bot_cross_replica_idempotency_and_sync_exclusivity(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True, lease_ttl_seconds=30.0, renew_interval_seconds=5.0)
        coord_a = ReplicaCoordinator(engine, cfg, owner_id='core-a')
        coord_b = ReplicaCoordinator(engine, cfg, owner_id='core-b')

        def _make_http_adapter(coord: ReplicaCoordinator):
            ap = MagicMock()
            ap.replica_coordinator = coord
            adapter = HttpBotAdapter(
                config={'inbound_secret': 'secret', 'signature_required': False, 'callback_url': ''},
                logger=MagicMock(spec=AbstractEventLogger),
                ap=ap,
            )
            adapter.set_bot_uuid('11111111-1111-4111-8111-111111111111')
            adapter.set_workspace_uuid('ws-1')
            return adapter

        adapter_a = _make_http_adapter(coord_a)
        adapter_b = _make_http_adapter(coord_b)

        # Core A accepts Idempotency-Key; Core B rejects duplicate with 409
        assert await adapter_a._reserve_idempotency_key_async('idem-cross-1') == 'accepted'
        assert await adapter_b._reserve_idempotency_key_async('idem-cross-1') == 'duplicate'
        # Releasing on Core A allows retry to succeed on Core B
        await adapter_a._release_idempotency_key_async('idem-cross-1')
        assert await adapter_b._reserve_idempotency_key_async('idem-cross-1') == 'accepted'

        # Concurrent /sync for the same session across Core A and Core B -> Core B fails fast with 409
        entered_a = asyncio.Event()
        release_a = asyncio.Event()

        async def _slow_listener(_event, _adapter):
            entered_a.set()
            await release_a.wait()

        import quart

        event = SimpleNamespace(chat_id='sess-sync-1', chat_type='person', source_platform_object={})
        release_a.set()
        sync_key = build_session_lease_key('ws-1', '11111111-1111-4111-8111-111111111111', 'sess-sync-1')
        app = quart.Quart(__name__)
        async with coord_a.hold_lease(LEASE_KIND_SESSION_SYNC, sync_key, reentrant=False):
            async with app.app_context():
                resp, status = await adapter_b._run_sync(event, _slow_listener, 'sess-sync-1', 'msg-2')
                assert status == 409
                body = await resp.get_json()
                assert body['code'] == 40901
                assert 'already in flight' in body['msg']
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_workflow_scheduler_fires_once_across_replicas(tmp_path: Path):
    engine = await _make_sqlite_engine(tmp_path)
    try:
        cfg = ReplicaConfig(enabled=True)
        coord_a = ReplicaCoordinator(engine, cfg, owner_id='core-a')
        coord_b = ReplicaCoordinator(engine, cfg, owner_id='core-b')
        fired: list[str] = []

        def _make_scheduler(coord: ReplicaCoordinator, replica_name: str):
            bot = MagicMock()
            bot.enable = True
            bot.workspace_uuid = 'ws-1'
            bot.execution_context = SimpleNamespace(workspace_uuid='ws-1')

            async def _run_event_delivery(fn, *args, **kwargs):
                if fn == 'workflows_with_trigger':
                    return [
                        {
                            'uuid': 'wf-1',
                            'timezone': 'UTC',
                            'triggers': [
                                {
                                    'type': 'schedule',
                                    'bot_uuid': 'bot-1',
                                    'cron': '* * * * *',
                                    'targets': [{'type': 'person', 'id': 'u1'}],
                                    'start': 'start-1',
                                }
                            ],
                        }
                    ]
                return await fn(*args, **kwargs)

            async def _run_triggered(_workflow, _kind, _payload, **_kwargs):
                fired.append(replica_name)

            bot._run_event_delivery = _run_event_delivery
            bot.run_triggered_workflow = _run_triggered
            bot.bot_entity = SimpleNamespace(uuid='bot-1')

            ap = MagicMock()
            ap.replica_coordinator = coord
            ap.logger = MagicMock()
            ap.platform_mgr = SimpleNamespace(bots=[bot])
            ap.workflow_service = SimpleNamespace(workflows_with_trigger='workflows_with_trigger')
            return WorkflowScheduler(ap)

        sched_a = _make_scheduler(coord_a, 'core-a')
        sched_b = _make_scheduler(coord_b, 'core-b')
        moment = datetime.datetime(2026, 12, 26, 12, 0, tzinfo=datetime.timezone.utc)

        await sched_a.tick(moment)
        await sched_b.tick(moment)
        assert fired == ['core-a']
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_oss_startup_migration_lock_passes_through_on_sqlite_and_locks_postgres():
    ap = MagicMock()
    ap.logger = MagicMock()
    from langbot.pkg.persistence.mgr import PersistenceManager

    mgr = PersistenceManager(ap)
    # SQLite engine passes through without advisory SQL
    sqlite_engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        mgr.get_db_engine = MagicMock(return_value=sqlite_engine)
        async with mgr._oss_startup_migration_lock():
            pass
    finally:
        await sqlite_engine.dispose()

    # PostgreSQL dialect acquires and releases the advisory lock
    executed: list[str] = []

    class _FakePGConn:
        async def scalar(self, stmt, _params):
            sql_text = str(stmt)
            executed.append(sql_text)
            return True

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    fake_pg_engine = SimpleNamespace(
        dialect=SimpleNamespace(name='postgresql'),
        connect=lambda: _FakePGConn(),
    )
    mgr.get_db_engine = MagicMock(return_value=fake_pg_engine)
    async with mgr._oss_startup_migration_lock():
        executed.append('body')
    assert len(executed) == 3
    assert 'pg_try_advisory_lock' in executed[0]
    assert executed[1] == 'body'
    assert 'pg_advisory_unlock' in executed[2]
