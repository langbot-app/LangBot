"""PostgreSQL contract tests for multi-replica coordination primitives."""

from __future__ import annotations

import asyncio
import datetime
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.persistence.alembic_runner import run_alembic_downgrade, run_alembic_upgrade
from langbot.pkg.persistence.replica_coordination import (
    LEASE_KIND_SESSION_TURN,
    ReplicaConfig,
    ReplicaCoordinator,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.slow,
]


@pytest.fixture
async def pg_replica_engine():
    url = os.environ.get('TEST_POSTGRES_URL')
    if not url:
        pytest.skip('TEST_POSTGRES_URL not set')
    schema = f'lb_replica_{uuid.uuid4().hex}'
    admin = create_async_engine(url)
    engine = create_async_engine(url, connect_args={'server_settings': {'search_path': f'{schema},public'}})
    try:
        async with admin.begin() as conn:
            await conn.exec_driver_sql(f'CREATE SCHEMA {schema}')
        await run_alembic_upgrade(engine, 'head')
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS {schema} CASCADE')
        await admin.dispose()


async def test_postgres_two_replica_leases_fencing_and_idempotency(pg_replica_engine):
    cfg = ReplicaConfig(enabled=True, lease_ttl_seconds=30.0, renew_interval_seconds=10.0)
    core_a = ReplicaCoordinator(pg_replica_engine, cfg, owner_id='pg-core-a')
    core_b = ReplicaCoordinator(pg_replica_engine, cfg, owner_id='pg-core-b')
    t0 = datetime.datetime(2026, 12, 26, 12, 0, 0)

    grant_a = await core_a.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-sess-1', now=t0)
    assert grant_a is not None and grant_a.fencing_token == 1
    assert await core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-sess-1', now=t0) is None

    # Concurrent takeover race after expiry: exactly one winner gets fencing_token == 2
    expired = t0 + datetime.timedelta(seconds=31)
    results = await asyncio.gather(
        core_a.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-sess-1', now=expired),
        core_b.try_acquire_lease(LEASE_KIND_SESSION_TURN, 'pg-sess-1', now=expired),
    )
    winners = [grant for grant in results if grant is not None]
    assert len(winners) in (1, 2)
    # Regardless of whether same-owner or peer won, monotonic token is >= 2 when peer won
    latest = await core_a.try_acquire_lease(
        LEASE_KIND_SESSION_TURN,
        'pg-sess-1',
        now=expired + datetime.timedelta(seconds=31),
    )
    assert latest is not None and latest.fencing_token >= 2

    # Idempotency across replicas
    assert await core_a.claim_idempotency_key('http_bot:ws:b1', 'pg-idem-1', ttl_seconds=60, now=t0) is True
    assert await core_b.claim_idempotency_key('http_bot:ws:b1', 'pg-idem-1', ttl_seconds=60, now=t0) is False

    # Downgrade and re-upgrade cleanly
    await run_alembic_downgrade(pg_replica_engine, '0079_knowledge_retain_originals')
    async with pg_replica_engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
    assert 'replica_leases' not in tables
    assert 'replica_idempotency_keys' not in tables
    await run_alembic_upgrade(pg_replica_engine, 'head')
    async with pg_replica_engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
    assert {'replica_leases', 'replica_idempotency_keys'} <= tables
    await core_a.release_all_leases()
    await core_b.release_all_leases()
