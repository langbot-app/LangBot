"""PostgreSQL-backed coordination primitives for multi-replica Core deployments.

All SQL and dialect handling stays inside ``pkg/persistence/`` so callers in
higher layers interact only through typed methods and async context managers.
Lease acquisition uses atomic conditional UPDATE/INSERT statements that remain
compatible with PgBouncer transaction pooling and never pin a pooled connection
for the lifetime of an LLM turn.
"""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import contextvars
import dataclasses
import datetime
import hashlib
import json
import logging
import math
import os
import random
import time
import typing
import uuid

import sqlalchemy
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ..entity.persistence.replica import ReplicaFencingCounter, ReplicaIdempotencyKey, ReplicaLease
from .datetime_utils import as_naive_utc

DEFAULT_LEASE_TTL_SECONDS = 30.0
DEFAULT_RENEW_INTERVAL_SECONDS = 10.0
DEFAULT_SESSION_WAIT_POLL_SECONDS = 0.25
MIN_LEASE_TTL_SECONDS = 15.0
MIN_RENEW_INTERVAL_SECONDS = 1.0
MAX_SESSION_WAIT_POLL_SECONDS = 5.0
DEFAULT_PRUNE_GRACE_SECONDS = 300.0
_DEFAULT_PRUNE_BATCH = 500
_FENCING_COUNTER_NAME = 'lease_fencing_token'

LEASE_KIND_SESSION_TURN = 'session_turn'
LEASE_KIND_SESSION_SYNC = 'session_sync'
LEASE_KIND_STATEFUL_BOT = 'stateful_bot'
LEASE_KIND_WORKFLOW_SLOT = 'workflow_slot'
LEASE_KIND_MAINTENANCE = 'maintenance'

# Track leases currently held by this asyncio task so nested Agent execution
# inside a Pipeline turn never deadlocks on the same canonical session key.
_HELD_LEASES: contextvars.ContextVar[dict[tuple[str, str], HeldReplicaLease] | None] = contextvars.ContextVar(
    'langbot_replica_held_leases',
    default=None,
)


class ReplicaLeaseBusyError(RuntimeError):
    """Raised when another replica currently holds a requested exclusive lease."""


class ReplicaLeaseLostError(RuntimeError):
    """Raised when a held lease expires or is superseded by another replica."""


@dataclasses.dataclass(frozen=True)
class ReplicaConfig:
    """Validated runtime settings for same-database multi-replica coordination."""

    enabled: bool = False
    lease_ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS
    renew_interval_seconds: float = DEFAULT_RENEW_INTERVAL_SECONDS
    session_wait_poll_seconds: float = DEFAULT_SESSION_WAIT_POLL_SECONDS


@dataclasses.dataclass(frozen=True)
class ReplicaLeaseGrant:
    """Immutable snapshot of one acquired lease and its fencing token."""

    resource_kind: str
    resource_key: str
    owner_id: str
    fencing_token: int
    acquired_at: datetime.datetime
    expires_at: datetime.datetime


@dataclasses.dataclass
class HeldReplicaLease:
    """Live handle for an actively renewed lease."""

    grant: ReplicaLeaseGrant
    lost: bool = False
    renewed: bool = False
    owner_task: asyncio.Task[None] | None = None
    _on_lost: collections.abc.Callable[[], None] | None = None
    _renew_task: asyncio.Task[None] | None = None

    @property
    def resource_kind(self) -> str:
        return self.grant.resource_kind

    @property
    def resource_key(self) -> str:
        return self.grant.resource_key

    @property
    def owner_id(self) -> str:
        return self.grant.owner_id

    @property
    def fencing_token(self) -> int:
        return self.grant.fencing_token

    def mark_lost(self) -> None:
        if self.lost:
            return
        self.lost = True
        callback = self._on_lost
        if callback is not None:
            try:
                callback()
            except Exception:
                logging.getLogger(__name__).warning(
                    'Replica lease loss callback failed for %s/%s',
                    self.resource_kind,
                    self.resource_key,
                    exc_info=True,
                )


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _validate_positive_float(value: typing.Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{name} must be a finite number')
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f'{name} must be a positive finite number')
    return parsed


def validate_replica_config(
    config: dict[str, typing.Any],
    *,
    require_explicit_instance_id: bool = True,
) -> ReplicaConfig:
    """Validate the ``replica`` configuration section and backend prerequisites.

    When ``replica.enabled`` is false, invalid tuning fields still fail closed
    so misconfiguration is surfaced early rather than silently ignored on a
    later rollout.
    """

    if not isinstance(config, dict):
        raise ValueError('Configuration root must be a mapping')

    raw_replica = config.get('replica')
    if raw_replica is None:
        raw_replica = {}
    if not isinstance(raw_replica, dict):
        raise ValueError('replica must be a mapping')

    enabled = raw_replica.get('enabled', False)
    if not isinstance(enabled, bool):
        raise ValueError('replica.enabled must be a boolean')

    lease_ttl_seconds = _validate_positive_float(
        raw_replica.get('lease_ttl_seconds', DEFAULT_LEASE_TTL_SECONDS),
        'replica.lease_ttl_seconds',
    )
    renew_interval_seconds = _validate_positive_float(
        raw_replica.get('renew_interval_seconds', DEFAULT_RENEW_INTERVAL_SECONDS),
        'replica.renew_interval_seconds',
    )
    session_wait_poll_seconds = _validate_positive_float(
        raw_replica.get('session_wait_poll_seconds', DEFAULT_SESSION_WAIT_POLL_SECONDS),
        'replica.session_wait_poll_seconds',
    )

    if lease_ttl_seconds < MIN_LEASE_TTL_SECONDS:
        raise ValueError(f'replica.lease_ttl_seconds must be >= {MIN_LEASE_TTL_SECONDS:g}')
    if renew_interval_seconds < MIN_RENEW_INTERVAL_SECONDS:
        raise ValueError(f'replica.renew_interval_seconds must be >= {MIN_RENEW_INTERVAL_SECONDS:g}')
    if renew_interval_seconds > lease_ttl_seconds / 3.0:
        raise ValueError('replica.renew_interval_seconds must be <= replica.lease_ttl_seconds / 3')
    if session_wait_poll_seconds > MAX_SESSION_WAIT_POLL_SECONDS:
        raise ValueError(f'replica.session_wait_poll_seconds must be <= {MAX_SESSION_WAIT_POLL_SECONDS:g}')

    if enabled:
        database_cfg = config.get('database')
        if not isinstance(database_cfg, dict) or database_cfg.get('use') != 'postgresql':
            raise ValueError('replica.enabled requires database.use to be set to postgresql')
        if require_explicit_instance_id:
            system_cfg = config.get('system')
            instance_id = system_cfg.get('instance_id') if isinstance(system_cfg, dict) else ''
            if not isinstance(instance_id, str) or not instance_id.strip():
                raise ValueError(
                    'replica.enabled requires an explicit non-empty system.instance_id shared by all replicas'
                )

    return ReplicaConfig(
        enabled=enabled,
        lease_ttl_seconds=lease_ttl_seconds,
        renew_interval_seconds=renew_interval_seconds,
        session_wait_poll_seconds=session_wait_poll_seconds,
    )


def build_session_lease_key(
    workspace_uuid: str,
    bot_uuid: str,
    session_scope: str,
    thread_id: str | None = None,
) -> str:
    """Return a deterministic fixed-length lease key for one conversation scope."""

    raw = '\x1f'.join(
        (
            str(workspace_uuid or '').strip(),
            str(bot_uuid or '').strip(),
            str(session_scope or '').strip(),
            str(thread_id or '').strip(),
        )
    )
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _current_held_map() -> dict[tuple[str, str], HeldReplicaLease]:
    current = _HELD_LEASES.get()
    return current if current is not None else {}


def current_held_lease(resource_kind: str, resource_key: str) -> HeldReplicaLease | None:
    """Return the live lease for ``(resource_kind, resource_key)`` held by this task, if any.

    Inherited ContextVar values in independent child tasks do not count as
    same-task reentrancy: only the task that actually acquired the lease may
    reuse its handle.
    """

    held = _current_held_map().get((resource_kind, resource_key))
    if held is None or held.lost:
        return None
    try:
        current_task = asyncio.current_task()
    except RuntimeError:
        current_task = None
    if held.owner_task is not None and held.owner_task is not current_task:
        return None
    return held


class ReplicaCoordinator:
    """Coordinates leases and idempotency across Core replicas sharing one database."""

    def __init__(
        self,
        engine: AsyncEngine | None,
        config: ReplicaConfig | None = None,
        *,
        owner_id: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._engine = engine
        self.config = config or ReplicaConfig()
        self.owner_id = owner_id or str(uuid.uuid4())
        self._logger = logger or logging.getLogger(__name__)
        self._session_factory: async_sessionmaker[AsyncSession] | None = (
            async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False) if engine is not None else None
        )
        # Local holder tracking prevents concurrent asyncio tasks on the same
        # Core from both succeeding via the same-owner DB refresh path and
        # releasing the lease while a peer task is still running.
        self._local_holders: dict[tuple[str, str], tuple[asyncio.Task[None] | None, int, float]] = {}
        self._renew_tasks: set[asyncio.Task[None]] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        if self._session_factory is None:
            raise RuntimeError('ReplicaCoordinator has no initialized database engine')
        return self._session_factory

    async def try_acquire_lease(
        self,
        resource_kind: str,
        resource_key: str,
        *,
        ttl_seconds: float | None = None,
        metadata: dict[str, typing.Any] | None = None,
        now: datetime.datetime | None = None,
    ) -> ReplicaLeaseGrant | None:
        """Atomically acquire or renew a fenced lease.

        Returns ``None`` if another replica currently holds an unexpired lease
        for ``(resource_kind, resource_key)``.
        """

        if not resource_kind or len(resource_kind) > 64:
            raise ValueError('resource_kind must be 1..64 characters')
        if not resource_key or len(resource_key) > 255:
            raise ValueError('resource_key must be 1..255 characters')

        ttl = self.config.lease_ttl_seconds if ttl_seconds is None else _validate_positive_float(ttl_seconds, 'ttl')
        current_time = as_naive_utc(now or _utc_now())
        expires_at = as_naive_utc(current_time + datetime.timedelta(seconds=ttl))
        metadata_json = (
            json.dumps({'owner_id': self.owner_id, 'pid': os.getpid(), **metadata}, separators=(',', ':'))
            if metadata is not None
            else json.dumps({'owner_id': self.owner_id, 'pid': os.getpid()}, separators=(',', ':'))
        )

        key = (resource_kind, resource_key)
        current_task = asyncio.current_task()
        monotonic_now = time.monotonic()
        holder = self._local_holders.get(key)
        if holder is not None:
            holder_task, _holder_token, holder_deadline = holder
            if holder_deadline <= monotonic_now or (holder_task is not None and holder_task.done()):
                self._local_holders.pop(key, None)
                holder = None
        if holder is not None and holder[0] is not current_task:
            return None

        # Reserve locally before awaiting the database so concurrent local tasks
        # cannot both pass the same-owner refresh condition.
        self._local_holders[key] = (
            current_task,
            holder[1] if holder is not None else 0,
            monotonic_now + max(ttl, 30.0),
        )
        acquired_grant: ReplicaLeaseGrant | None = None
        try:
            async with self.session_factory() as session:
                async with session.begin():
                    lease_columns = (
                        ReplicaLease.resource_kind,
                        ReplicaLease.resource_key,
                        ReplicaLease.owner_id,
                        ReplicaLease.fencing_token,
                        ReplicaLease.acquired_at,
                        ReplicaLease.expires_at,
                    )
                    # 1. Refresh an unexpired lease already owned by this replica without
                    # changing its generation.
                    refresh_stmt = (
                        sqlalchemy.update(ReplicaLease)
                        .where(
                            ReplicaLease.resource_kind == resource_kind,
                            ReplicaLease.resource_key == resource_key,
                            ReplicaLease.owner_id == self.owner_id,
                            ReplicaLease.expires_at > current_time,
                        )
                        .values(
                            expires_at=expires_at,
                            metadata_json=metadata_json,
                        )
                        .returning(*lease_columns)
                    )
                    row = (await session.execute(refresh_stmt)).one_or_none()
                    if row is None:
                        active_other = await session.scalar(
                            sqlalchemy.select(ReplicaLease.resource_key).where(
                                ReplicaLease.resource_kind == resource_kind,
                                ReplicaLease.resource_key == resource_key,
                                ReplicaLease.expires_at > current_time,
                            )
                        )
                        if active_other is not None:
                            return None
                        # 2. Allocate a durable monotonic generation before takeover or insert.
                        fencing_token = await self._next_fencing_token(session)
                        takeover_stmt = (
                            sqlalchemy.update(ReplicaLease)
                            .where(
                                ReplicaLease.resource_kind == resource_kind,
                                ReplicaLease.resource_key == resource_key,
                                ReplicaLease.expires_at <= current_time,
                            )
                            .values(
                                owner_id=self.owner_id,
                                fencing_token=fencing_token,
                                acquired_at=current_time,
                                expires_at=expires_at,
                                metadata_json=metadata_json,
                            )
                            .returning(*lease_columns)
                        )
                        row = (await session.execute(takeover_stmt)).one_or_none()
                        if row is None:
                            insert_values = dict(
                                resource_kind=resource_kind,
                                resource_key=resource_key,
                                owner_id=self.owner_id,
                                fencing_token=fencing_token,
                                acquired_at=current_time,
                                expires_at=expires_at,
                                metadata_json=metadata_json,
                            )
                            stmt = self._build_do_nothing_insert(
                                session,
                                ReplicaLease,
                                insert_values,
                                ['resource_kind', 'resource_key'],
                            ).returning(*lease_columns)
                            row = (await session.execute(stmt)).one_or_none()
                    if row is not None:
                        acquired_grant = ReplicaLeaseGrant(
                            resource_kind=row.resource_kind,
                            resource_key=row.resource_key,
                            owner_id=row.owner_id,
                            fencing_token=int(row.fencing_token),
                            acquired_at=row.acquired_at,
                            expires_at=row.expires_at,
                        )
            return acquired_grant
        finally:
            if acquired_grant is None:
                if holder is not None:
                    self._local_holders[key] = holder
                else:
                    self._local_holders.pop(key, None)
            else:
                self._local_holders[key] = (
                    current_task,
                    acquired_grant.fencing_token,
                    time.monotonic() + max(ttl, 30.0),
                )
                if len(self._local_holders) > 2048:
                    self._prune_local_holders()

    async def _next_fencing_token(self, session: AsyncSession) -> int:
        """Return the next durable global fencing generation inside ``session``."""

        seed_stmt = self._build_do_nothing_insert(
            session,
            ReplicaFencingCounter,
            {'name': _FENCING_COUNTER_NAME, 'value': 0},
            ['name'],
        )
        await session.execute(seed_stmt)
        stmt = (
            sqlalchemy.update(ReplicaFencingCounter)
            .where(ReplicaFencingCounter.name == _FENCING_COUNTER_NAME)
            .values(value=ReplicaFencingCounter.value + 1)
            .returning(ReplicaFencingCounter.value)
        )
        return int((await session.execute(stmt)).scalar_one())

    def _prune_local_holders(self) -> None:
        monotonic_now = time.monotonic()
        for key, (holder_task, _token, deadline) in list(self._local_holders.items()):
            if deadline <= monotonic_now or (holder_task is not None and holder_task.done()):
                self._local_holders.pop(key, None)

    @staticmethod
    def _build_do_nothing_insert(
        session: AsyncSession,
        model: type,
        values: dict[str, typing.Any],
        index_elements: list[str],
    ):
        dialect_name = session.bind.dialect.name if session.bind is not None else ''
        if dialect_name == 'postgresql':
            return pg_insert(model).values(**values).on_conflict_do_nothing(index_elements=index_elements)
        return sqlite_insert(model).values(**values).on_conflict_do_nothing(index_elements=index_elements)

    async def cancel_active_renewals(self) -> None:
        """Cancel all background lease renewal tasks owned by this coordinator."""

        tasks = [task for task in self._renew_tasks if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def renew_lease(
        self,
        lease: ReplicaLeaseGrant,
        *,
        ttl_seconds: float | None = None,
        now: datetime.datetime | None = None,
    ) -> ReplicaLeaseGrant | None:
        """Renew a still-unexpired lease if this replica still holds the exact fencing token."""

        ttl = self.config.lease_ttl_seconds if ttl_seconds is None else _validate_positive_float(ttl_seconds, 'ttl')
        current_time = as_naive_utc(now or _utc_now())
        new_expires_at = as_naive_utc(current_time + datetime.timedelta(seconds=ttl))

        async with self.session_factory() as session:
            async with session.begin():
                stmt = (
                    sqlalchemy.update(ReplicaLease)
                    .where(
                        ReplicaLease.resource_kind == lease.resource_kind,
                        ReplicaLease.resource_key == lease.resource_key,
                        ReplicaLease.owner_id == lease.owner_id,
                        ReplicaLease.fencing_token == lease.fencing_token,
                        ReplicaLease.expires_at > current_time,
                    )
                    .values(expires_at=new_expires_at)
                    .returning(ReplicaLease.expires_at)
                )
                updated = (await session.execute(stmt)).scalar_one_or_none()
                if updated is None:
                    return None
                return dataclasses.replace(lease, expires_at=updated)

    async def is_lease_held_by_other(
        self,
        resource_kind: str,
        resource_key: str,
        *,
        now: datetime.datetime | None = None,
    ) -> bool:
        """Return whether another replica currently owns an unexpired lease."""

        current_time = as_naive_utc(now or _utc_now())
        async with self.session_factory() as session:
            stmt = sqlalchemy.select(ReplicaLease.owner_id).where(
                ReplicaLease.resource_kind == resource_kind,
                ReplicaLease.resource_key == resource_key,
                ReplicaLease.expires_at > current_time,
                ReplicaLease.owner_id != self.owner_id,
            )
            return (await session.execute(stmt)).scalar_one_or_none() is not None

    async def release_lease(self, lease: ReplicaLeaseGrant) -> bool:
        """Release a lease only if this replica still owns its exact fencing token."""

        try:
            async with self.session_factory() as session:
                async with session.begin():
                    stmt = (
                        sqlalchemy.delete(ReplicaLease)
                        .where(
                            ReplicaLease.resource_kind == lease.resource_kind,
                            ReplicaLease.resource_key == lease.resource_key,
                            ReplicaLease.owner_id == lease.owner_id,
                            ReplicaLease.fencing_token == lease.fencing_token,
                        )
                        .returning(ReplicaLease.resource_key)
                    )
                    return (await session.execute(stmt)).scalar_one_or_none() is not None
        finally:
            key = (lease.resource_kind, lease.resource_key)
            holder = self._local_holders.get(key)
            if holder is not None and holder[1] == lease.fencing_token:
                self._local_holders.pop(key, None)

    async def release_all_leases(self) -> int:
        """Release every lease currently owned by this replica (used on graceful shutdown)."""

        try:
            async with self.session_factory() as session:
                async with session.begin():
                    stmt = (
                        sqlalchemy.delete(ReplicaLease)
                        .where(ReplicaLease.owner_id == self.owner_id)
                        .returning(ReplicaLease.resource_key)
                    )
                    deleted = (await session.execute(stmt)).scalars().all()
                    if deleted:
                        self._logger.info('Released %d replica lease(s) for owner %s', len(deleted), self.owner_id)
                    return len(deleted)
        finally:
            self._local_holders.clear()

    async def claim_idempotency_key(
        self,
        namespace: str,
        idempotency_key: str,
        *,
        ttl_seconds: float = 600.0,
        now: datetime.datetime | None = None,
    ) -> bool:
        """Atomically claim an idempotency key across replicas.

        Returns ``True`` if newly claimed (or if an expired key was replaced),
        and ``False`` if a non-expired reservation already exists.
        """

        if not namespace or len(namespace) > 128:
            raise ValueError('namespace must be 1..128 characters')
        if not idempotency_key or len(idempotency_key) > 255:
            raise ValueError('idempotency_key must be 1..255 characters')

        ttl = _validate_positive_float(ttl_seconds, 'ttl_seconds')
        current_time = as_naive_utc(now or _utc_now())
        expires_at = as_naive_utc(current_time + datetime.timedelta(seconds=ttl))

        async with self.session_factory() as session:
            async with session.begin():
                # Replace an expired key atomically first so retries after TTL succeed.
                replace_stmt = (
                    sqlalchemy.update(ReplicaIdempotencyKey)
                    .where(
                        ReplicaIdempotencyKey.namespace == namespace,
                        ReplicaIdempotencyKey.idempotency_key == idempotency_key,
                        ReplicaIdempotencyKey.expires_at <= current_time,
                    )
                    .values(
                        owner_id=self.owner_id,
                        created_at=current_time,
                        expires_at=expires_at,
                    )
                    .returning(ReplicaIdempotencyKey.idempotency_key)
                )
                if (await session.execute(replace_stmt)).scalar_one_or_none() is not None:
                    return True

                insert_values = dict(
                    namespace=namespace,
                    idempotency_key=idempotency_key,
                    owner_id=self.owner_id,
                    created_at=current_time,
                    expires_at=expires_at,
                )
                insert_stmt = self._build_do_nothing_insert(
                    session,
                    ReplicaIdempotencyKey,
                    insert_values,
                    ['namespace', 'idempotency_key'],
                )
                inserted = (
                    await session.execute(insert_stmt.returning(ReplicaIdempotencyKey.idempotency_key))
                ).scalar_one_or_none()
                return inserted is not None

    async def release_idempotency_key(
        self,
        namespace: str,
        idempotency_key: str,
    ) -> bool:
        """Release an idempotency key owned by this replica (e.g. rejected pre-execution)."""

        async with self.session_factory() as session:
            async with session.begin():
                stmt = (
                    sqlalchemy.delete(ReplicaIdempotencyKey)
                    .where(
                        ReplicaIdempotencyKey.namespace == namespace,
                        ReplicaIdempotencyKey.idempotency_key == idempotency_key,
                        ReplicaIdempotencyKey.owner_id == self.owner_id,
                    )
                    .returning(ReplicaIdempotencyKey.idempotency_key)
                )
                return (await session.execute(stmt)).scalar_one_or_none() is not None

    async def prune_expired(
        self,
        *,
        older_than_seconds: float = DEFAULT_PRUNE_GRACE_SECONDS,
        batch_size: int = _DEFAULT_PRUNE_BATCH,
        now: datetime.datetime | None = None,
    ) -> dict[str, int]:
        """Delete bounded batches of expired lease and idempotency records."""

        current_time = as_naive_utc(now or _utc_now())
        lease_cutoff = as_naive_utc(current_time - datetime.timedelta(seconds=max(0.0, older_than_seconds)))
        idempotency_cutoff = as_naive_utc(current_time - datetime.timedelta(seconds=max(0.0, older_than_seconds)))
        limit = max(1, int(batch_size))

        async with self.session_factory() as session:
            async with session.begin():
                expired_leases = (
                    await session.execute(
                        sqlalchemy.select(ReplicaLease.resource_kind, ReplicaLease.resource_key)
                        .where(ReplicaLease.expires_at <= lease_cutoff)
                        .limit(limit)
                    )
                ).all()
                deleted_leases = 0
                for kind, key in expired_leases:
                    res = await session.execute(
                        sqlalchemy.delete(ReplicaLease).where(
                            ReplicaLease.resource_kind == kind,
                            ReplicaLease.resource_key == key,
                            ReplicaLease.expires_at <= lease_cutoff,
                        )
                    )
                    deleted_leases += int(res.rowcount or 0)

                expired_keys = (
                    await session.execute(
                        sqlalchemy.select(ReplicaIdempotencyKey.namespace, ReplicaIdempotencyKey.idempotency_key)
                        .where(ReplicaIdempotencyKey.expires_at <= idempotency_cutoff)
                        .limit(limit)
                    )
                ).all()
                deleted_keys = 0
                for ns, key in expired_keys:
                    res = await session.execute(
                        sqlalchemy.delete(ReplicaIdempotencyKey).where(
                            ReplicaIdempotencyKey.namespace == ns,
                            ReplicaIdempotencyKey.idempotency_key == key,
                            ReplicaIdempotencyKey.expires_at <= idempotency_cutoff,
                        )
                    )
                    deleted_keys += int(res.rowcount or 0)

                return {'leases': deleted_leases, 'idempotency_keys': deleted_keys}

    async def acquire_lease_wait(
        self,
        resource_kind: str,
        resource_key: str,
        *,
        ttl_seconds: float | None = None,
        wait_timeout: float | None = None,
        poll_interval: float | None = None,
        metadata: dict[str, typing.Any] | None = None,
    ) -> ReplicaLeaseGrant:
        """Wait until ``(resource_kind, resource_key)`` can be leased or raise busy/timeout."""

        existing = current_held_lease(resource_kind, resource_key)
        if existing is not None:
            return existing.grant

        base_poll = self.config.session_wait_poll_seconds if poll_interval is None else max(0.02, poll_interval)
        deadline = None if wait_timeout is None else time.monotonic() + max(0.0, wait_timeout)

        while True:
            grant = await self.try_acquire_lease(
                resource_kind,
                resource_key,
                ttl_seconds=ttl_seconds,
                metadata=metadata,
            )
            if grant is not None:
                return grant
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ReplicaLeaseBusyError(f'Timed out waiting for replica lease {resource_kind}/{resource_key}')
                delay = min(base_poll * random.uniform(0.85, 1.15), remaining)
            else:
                delay = base_poll * random.uniform(0.85, 1.15)
            await asyncio.sleep(delay)

    def start_lease_renewal(
        self,
        lease: ReplicaLeaseGrant,
        *,
        ttl_seconds: float | None = None,
        renew_interval: float | None = None,
        on_lost: collections.abc.Callable[[], None] | None = None,
    ) -> HeldReplicaLease:
        """Wrap an acquired grant in a ``HeldReplicaLease`` with background renewal."""

        interval = (
            self.config.renew_interval_seconds
            if renew_interval is None
            else _validate_positive_float(renew_interval, 'renew_interval')
        )
        held = HeldReplicaLease(grant=lease, owner_task=asyncio.current_task(), _on_lost=on_lost)

        async def _renew_loop() -> None:
            while not held.lost:
                await asyncio.sleep(interval)
                if held.lost:
                    return
                try:
                    renewed = await self.renew_lease(held.grant, ttl_seconds=ttl_seconds)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._logger.warning(
                        'Failed to renew replica lease %s/%s (token=%d): %s',
                        lease.resource_kind,
                        lease.resource_key,
                        lease.fencing_token,
                        exc,
                    )
                    held.mark_lost()
                    return
                if renewed is None:
                    self._logger.warning(
                        'Lost replica lease %s/%s (owner=%s token=%d)',
                        lease.resource_kind,
                        lease.resource_key,
                        lease.owner_id,
                        lease.fencing_token,
                    )
                    held.mark_lost()
                    return
                held.grant = renewed

        task = asyncio.create_task(_renew_loop(), name=f'replica-lease-{lease.resource_kind}')
        self._renew_tasks.add(task)
        task.add_done_callback(self._renew_tasks.discard)
        held._renew_task = task
        return held

    async def stop_lease_renewal(self, held: HeldReplicaLease, *, release: bool = True) -> None:
        """Cancel background renewal for ``held`` and optionally release the lease."""

        task: asyncio.Task[None] | None = getattr(held, '_renew_task', None)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if release:
            with contextlib.suppress(Exception):
                await self.release_lease(held.grant)

    @contextlib.asynccontextmanager
    async def maintain_lease(
        self,
        lease: ReplicaLeaseGrant,
        *,
        ttl_seconds: float | None = None,
        renew_interval: float | None = None,
        on_lost: collections.abc.Callable[[], None] | None = None,
        reentrant: bool = True,
    ) -> collections.abc.AsyncIterator[HeldReplicaLease]:
        """Keep ``lease`` renewed for the duration of the block and release on exit.

        When ``reentrant=True`` and the current task already holds a live lease
        for the same ``(resource_kind, resource_key)``, yields the existing
        handle without re-acquiring or prematurely releasing it.
        """

        existing = current_held_lease(lease.resource_kind, lease.resource_key) if reentrant else None
        if existing is not None:
            yield existing
            return

        held = self.start_lease_renewal(
            lease,
            ttl_seconds=ttl_seconds,
            renew_interval=renew_interval,
            on_lost=on_lost,
        )
        key = (lease.resource_kind, lease.resource_key)
        prev_map = _HELD_LEASES.get()
        next_map = dict(prev_map) if prev_map is not None else {}
        next_map[key] = held
        token = _HELD_LEASES.set(next_map)
        try:
            yield held
        finally:
            _HELD_LEASES.reset(token)
            await self.stop_lease_renewal(held, release=True)

    @contextlib.asynccontextmanager
    async def hold_lease(
        self,
        resource_kind: str,
        resource_key: str,
        *,
        ttl_seconds: float | None = None,
        renew_interval: float | None = None,
        wait_timeout: float | None = None,
        poll_interval: float | None = None,
        fail_fast: bool = False,
        on_lost: collections.abc.Callable[[], None] | None = None,
        metadata: dict[str, typing.Any] | None = None,
        reentrant: bool = True,
    ) -> collections.abc.AsyncIterator[HeldReplicaLease]:
        """Acquire, maintain, and fenced-release one exclusive lease."""

        if not self.enabled:
            synthetic = ReplicaLeaseGrant(
                resource_kind=resource_kind,
                resource_key=resource_key,
                owner_id=self.owner_id,
                fencing_token=0,
                acquired_at=as_naive_utc(_utc_now()),
                expires_at=as_naive_utc(_utc_now() + datetime.timedelta(seconds=self.config.lease_ttl_seconds)),
            )
            yield HeldReplicaLease(grant=synthetic, owner_task=asyncio.current_task())
            return

        existing = current_held_lease(resource_kind, resource_key) if reentrant else None
        if existing is not None:
            yield existing
            return

        if fail_fast:
            grant = await self.try_acquire_lease(
                resource_kind,
                resource_key,
                ttl_seconds=ttl_seconds,
                metadata=metadata,
            )
            if grant is None:
                raise ReplicaLeaseBusyError(f'Replica lease {resource_kind}/{resource_key} is held by another replica')
        else:
            grant = await self.acquire_lease_wait(
                resource_kind,
                resource_key,
                ttl_seconds=ttl_seconds,
                wait_timeout=wait_timeout,
                poll_interval=poll_interval,
                metadata=metadata,
            )

        async with self.maintain_lease(
            grant,
            ttl_seconds=ttl_seconds,
            renew_interval=renew_interval,
            on_lost=on_lost,
            reentrant=False,
        ) as held:
            yield held
