"""PostgreSQL contract tests for multi-replica coordination primitives."""

from __future__ import annotations

import asyncio
import datetime
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.persistence.alembic_runner import run_alembic_downgrade, run_alembic_upgrade
from langbot.pkg.persistence.replica_coordination import (
    LEASE_KIND_SESSION_TURN,
    LEASE_KIND_WORKFLOW_SLOT,
    ReplicaConfig,
    ReplicaCoordinator,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.slow,
]

_BOOTSTRAP_EXCLUDED_TABLES = {
    'monitoring_session_receipts',
    'replica_leases',
    'replica_idempotency_keys',
    'replica_fencing_counters',
}


@pytest.fixture
async def pg_replica_engine():
    url = os.environ.get('TEST_POSTGRES_URL')
    if not url:
        pytest.skip('TEST_POSTGRES_URL not set')
    base_url = sa.engine.make_url(url)
    database_name = f'lb_replica_{uuid.uuid4().hex[:16]}'
    admin = create_async_engine(base_url, isolation_level='AUTOCOMMIT')
    engine = None
    try:
        async with admin.connect() as conn:
            await conn.exec_driver_sql(f'CREATE DATABASE {database_name}')
        engine = create_async_engine(base_url.set(database=database_name))
        # Match PersistenceManager.create_tables: bootstrap the current ORM
        # tables (minus deferred/replica migrations) before running Alembic.
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync,
                    tables=[
                        table for table in Base.metadata.sorted_tables if table.name not in _BOOTSTRAP_EXCLUDED_TABLES
                    ],
                )
            )
        await run_alembic_upgrade(engine, 'head')
        yield engine
    finally:
        if engine is not None:
            await engine.dispose()
        async with admin.connect() as conn:
            await conn.exec_driver_sql(f'DROP DATABASE IF EXISTS {database_name}')
        await admin.dispose()


async def test_postgres_two_replica_leases_fencing_and_idempotency(pg_replica_engine):
    cfg = ReplicaConfig(enabled=True, lease_ttl_seconds=30.0, renew_interval_seconds=10.0)
    seed_core = ReplicaCoordinator(pg_replica_engine, cfg, owner_id='pg-core-a')
    core_a = ReplicaCoordinator(pg_replica_engine, cfg, owner_id='pg-core-a')
    core_b = ReplicaCoordinator(pg_replica_engine, cfg, owner_id='pg-core-b')
    t0 = datetime.datetime(2026, 12, 26, 12, 0, 0)

    grant_a = await seed_core.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-sess-1', now=t0)
    assert grant_a is not None and grant_a.fencing_token == 1
    assert await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-sess-1', now=t0) is None

    # Concurrent takeover race after expiry: exactly one winner takes the next generation.
    expired = t0 + datetime.timedelta(seconds=31)
    results = await asyncio.gather(
        core_a.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-sess-1', now=expired),
        core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-sess-1', now=expired),
    )
    winners = [grant for grant in results if grant is not None]
    assert len(winners) == 1
    assert winners[0].fencing_token > grant_a.fencing_token
    latest = await core_a.try_acquire_lease(
        LEASE_KIND_SESSION_TURN,
        'pg-sess-1',
        now=expired + datetime.timedelta(seconds=31),
    )
    assert latest is not None and latest.fencing_token > winners[0].fencing_token

    # A delayed duplicate release from an older generation must not drop a newer lease.
    first = await core_a.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-case01', now=t0)
    assert first is not None
    assert await core_a.release_lease(first) is True
    second = await core_a.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-case01', now=t0)
    assert second is not None
    assert second.fencing_token > first.fencing_token
    assert await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-case01', now=t0) is None
    assert await core_a.release_lease(first) is False
    assert await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-case01', now=t0) is None
    renewed = await core_a.renew_lease(second, now=t0)
    assert renewed is not None and renewed.fencing_token == second.fencing_token
    assert await core_a.release_lease(second) is True

    # Pruning expired rows does not reset the fencing generation for a resource.
    old_time = datetime.datetime(2024, 1, 1, 12, 0, 0)
    pruned_grant = await core_a.try_acquire_lease(
        LEASE_KIND_WORKFLOW_SLOT,
        'pg-old-slot',
        ttl_seconds=10.0,
        now=old_time,
    )
    assert pruned_grant is not None
    pruned = await core_a.prune_expired(older_than_seconds=1.0, now=old_time + datetime.timedelta(seconds=100))
    assert pruned['leases'] >= 1
    reacquired = await core_b.try_acquire_lease(
        LEASE_KIND_WORKFLOW_SLOT,
        'pg-old-slot',
        ttl_seconds=10.0,
        now=old_time + datetime.timedelta(seconds=100),
    )
    assert reacquired is not None
    assert reacquired.fencing_token > pruned_grant.fencing_token

    # Idempotency across replicas
    assert await core_a.claim_idempotency_key('http_bot:ws:b1', 'pg-idem-1', ttl_seconds=60, now=t0) is True
    assert await core_b.claim_idempotency_key('http_bot:ws:b1', 'pg-idem-1', ttl_seconds=60, now=t0) is False

    # Downgrade and re-upgrade cleanly.
    await run_alembic_downgrade(pg_replica_engine, '0079_knowledge_retain_originals')
    async with pg_replica_engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
    assert 'replica_leases' not in tables
    assert 'replica_idempotency_keys' not in tables
    assert 'replica_fencing_counters' not in tables
    await run_alembic_upgrade(pg_replica_engine, 'head')
    async with pg_replica_engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
    assert {'replica_leases', 'replica_idempotency_keys', 'replica_fencing_counters'} <= tables
    await core_a.release_all_leases()
    await core_b.release_all_leases()
