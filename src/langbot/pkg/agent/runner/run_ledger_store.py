"""Run ledger store for Host-owned AgentRun and AgentRunEvent records."""

from __future__ import annotations

import datetime
import json
import typing
import uuid

import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from ...persistence.datetime_utils import as_naive_utc
from ...persistence.pending_reads import UNGROUPED, read_pending, workspace_lookup
from ...utils import perf
from ...persistence.dialect import PersistenceWriteTimeoutError, is_unique_violation, reserve_write_lock, upsert_insert
from ...persistence.repositories import run_ledger
from ...persistence.write_admission import run_write_transaction
from ...storage.media import MediaCache
from ...utils.inflight import inflight_hub
from ...utils.execution_lease import (
    INTERRUPTED_REASON,
    OWNER_ID as EXECUTION_OWNER_ID,
    host_execution_lease,
    host_outcome_lock,
    register_execution_scope,
    terminal_run_outcome,
)

from ...entity.persistence.agent_run import (
    AgentRun,
    AgentRunEvent,
    AgentRuntime,
    is_handoff_run,
    is_private_run,
    public_run_id,
)


UTC = datetime.timezone.utc
HANDOFF_QUEUE = '__host_eba__'
# Bound the plugin RPC independently of any consumer's display budget.
MAX_DELEGATION_RESULT_CHARS = 20_000
RUN_STATUSES = {'created', 'queued', 'claimed', 'running', 'completed', 'failed', 'cancelled', 'timeout'}
TERMINAL_STATUSES = {'completed', 'failed', 'cancelled', 'timeout'}


# Appends only need lifecycle fields from the parent, even for large authorization snapshots.
_EVENT_PARENT = load_only(
    AgentRun.deadline_at, AgentRun.status, AgentRun.status_reason, AgentRun.execution_lease_expires_at
)


class HandoffConflict(ValueError):
    """The stable request key, target, or claim no longer matches."""


def _handoff_identity(payload):
    identity = {key: payload[key] for key in ('owner', 'fingerprint')}
    if payload.get('with_files'):
        identity['with_files'] = True
    return identity


def _clear_claim(run):
    run.claimed_by_runtime_id = run.claim_token = run.claim_lease_expires_at = None


class TerminalWriteDeferred(PersistenceWriteTimeoutError):
    """The owning Host handed this terminal outcome to lease maintenance."""


class TerminalRunTransitionError(ValueError):
    """A run already in a terminal status was asked to move to another one."""


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(UTC)


def _as_utc(value: datetime.datetime | None) -> datetime.datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _datetime_to_epoch(value: datetime.datetime | None) -> int | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    else:
        value = value.astimezone(UTC)
    return int(value.timestamp())


def _epoch_to_datetime(value: typing.Any) -> datetime.datetime | None:
    if value is None:
        return None
    try:
        ts = float(value)
        if ts > 1e11:
            ts /= 1000.0
        return as_naive_utc(datetime.datetime.fromtimestamp(ts, UTC))
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _json_dumps(value: typing.Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value)


def _json_loads(value: str | None, default: typing.Any) -> typing.Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _run_metadata(run: AgentRun) -> typing.Any:
    metadata = _json_loads(run.metadata_json, {})
    if run.queue_name is not None and isinstance(metadata, dict):
        ack = metadata.get('cancel_ack')
        # Old requeues could retain an ACK from a prior attempt, even in the same second.
        if isinstance(ack, dict) and ack.get('retry_count', 0) != metadata.get('retry_count', 0):
            metadata.pop('cancel_ack')
    return metadata


def _validate_run_status(status: str) -> str:
    normalized = str(status)
    if normalized not in RUN_STATUSES:
        raise ValueError(f'Unknown run status: {normalized}')
    return normalized


def _claim_is_active(
    run: AgentRun,
    *,
    runtime_id: str | None,
    claim_token: str,
    now: datetime.datetime,
    handoff: bool = False,
) -> bool:
    if (run.queue_name == HANDOFF_QUEUE) != handoff:
        return False
    if run.status != 'claimed' or run.claim_token != claim_token:
        return False
    if runtime_id is not None and run.claimed_by_runtime_id != runtime_id:
        return False
    lease_expires_at = _as_utc(run.claim_lease_expires_at)
    return lease_expires_at is not None and lease_expires_at > now


_RUN_READ = sqlalchemy.select(
    AgentRun.run_id,
    *(c for c in AgentRun.__table__.columns if c.key not in {'run_id', 'authorization_json', 'claim_token'}),
)
_PENDING_RUNS = workspace_lookup(_RUN_READ, AgentRun.workspace_id, AgentRun.run_id)


class RunLedgerStore:
    """Store for Host-owned run lifecycle and result event facts."""

    engine: AsyncEngine

    def __init__(self, engine: AsyncEngine):
        self.engine = engine
        self._session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _run_write_tx(self, operation, *, operation_name):
        return await run_write_transaction(
            self.engine, operation, session_factory=self._session_factory, operation_name=f'ledger.{operation_name}'
        )

    async def accept_handoff(
        self, *, run_id, workspace_id, runner_id, agent_id, event_id, binding_id, payload, deadline_at, hold
    ):
        """Insert the private request and its input holds once, before acknowledging it."""
        deadline = _epoch_to_datetime(deadline_at)
        if (
            not is_handoff_run(run_id)
            or not workspace_id
            or not deadline
            or not payload.get('owner')
            or not payload.get('fingerprint')
        ):
            raise ValueError('Incomplete handoff')
        statement = (
            upsert_insert(self.engine, AgentRun)
            .values(
                run_id=run_id,
                workspace_id=workspace_id,
                runner_id=runner_id,
                agent_id=agent_id,
                event_id=event_id,
                binding_id=binding_id,
                queue_name=HANDOFF_QUEUE,
                status='queued',
                deadline_at=deadline,
                authorization_json=_json_dumps({'handoff': payload}),
            )
            .on_conflict_do_nothing(index_elements=[AgentRun.run_id])
            .returning(AgentRun)
        )

        async def write(session):
            # The first statement is a write, including on SQLite. Only the winner calls hold.
            run = await session.scalar(statement)
            if run is not None:
                await hold(session)
                return run, True
            run = await self._get_run_row(session, run_id)
            prior = _json_loads(run.authorization_json, {}).get('handoff') if run else None
            if not prior or run.workspace_id != workspace_id or _handoff_identity(prior) != _handoff_identity(payload):
                raise HandoffConflict('Request key is already in use')
            return run, False

        run, created = await self._run_write_tx(write, operation_name='accept_handoff')
        if created:
            inflight_hub.notify(workspace_id)
        return self._run_to_dict(run), created

    @staticmethod
    def _claimable(now):
        return sqlalchemy.or_(
            AgentRun.status == 'queued',
            sqlalchemy.and_(AgentRun.status == 'claimed', AgentRun.claim_lease_expires_at <= as_naive_utc(now)),
        )

    async def has_pending_handoffs(self, workspace_id: str) -> bool:
        async with self._session_factory() as session:
            return await session.scalar(
                sqlalchemy.select(
                    sqlalchemy.exists().where(
                        AgentRun.workspace_id == workspace_id,
                        AgentRun.queue_name == HANDOFF_QUEUE,
                        self._claimable(_utc_now()),
                    )
                )
            )

    async def claim_handoff(self, *, workspace_id, lease_seconds=60, run_id=None):
        """Only a Host can claim this queue and read its private dispatch payload."""
        if not workspace_id:
            raise ValueError('Workspace is required')
        query = sqlalchemy.select(AgentRun).where(
            AgentRun.workspace_id == workspace_id, AgentRun.queue_name == HANDOFF_QUEUE
        )
        if run_id is not None:
            query = query.where(AgentRun.run_id == run_id)
        run = await self._claim(query, EXECUTION_OWNER_ID, lease_seconds)
        if run is None:
            return None
        claimed = self._run_to_dict(run, include_claim_token=True)
        # The public ledger rounds timestamps to seconds. Dispatch must not truncate a short TTL.
        claimed['deadline_at'] = _as_utc(run.deadline_at).timestamp()
        claimed['handoff'] = _json_loads(run.authorization_json, {})['handoff']
        return claimed

    async def finish_handoff(
        self,
        *,
        workspace_id,
        run_id,
        status,
        status_reason,
        release,
        claim_token=None,
    ):
        """Cancel or reject a pending handoff and release its holds in the same transaction."""
        if status not in ('failed', 'cancelled', 'timeout'):
            raise ValueError('Invalid handoff outcome')

        async def write(session):
            run = await self._get_locked_run(session, run_id)
            if (
                not run
                or run.workspace_id != workspace_id
                or run.queue_name != HANDOFF_QUEUE
                or run.status not in ('queued', 'claimed')
            ):
                return None
            now = _utc_now()
            if claim_token is not None:
                if not _claim_is_active(
                    run, runtime_id=EXECUTION_OWNER_ID, claim_token=claim_token, now=now, handoff=True
                ):
                    return None
            elif status != 'cancelled' and not (status == 'timeout' and run.deadline_at <= as_naive_utc(now)):
                return None
            await release(session)
            _clear_claim(run)
            run.status, run.status_reason = status, status_reason
            run.finished_at = run.updated_at = as_naive_utc(now)
            run.authorization_json = _json_dumps(
                {'handoff': _handoff_identity(_json_loads(run.authorization_json, {})['handoff'])}
            )
            return run

        run = await self._run_write_tx(write, operation_name='finish_handoff')
        if run is None:
            return None
        inflight_hub.notify(workspace_id)
        return self._run_to_dict(run)

    async def create_run(
        self,
        *,
        run_id: str,
        event_id: str | None,
        binding_id: str | None,
        runner_id: str,
        conversation_id: str | None = None,
        thread_id: str | None = None,
        workspace_id: str | None = None,
        bot_id: str | None = None,
        agent_id: str | None = None,
        deadline_at: int | float | None = None,
        authorization: dict[str, typing.Any] | None = None,
        metadata: dict[str, typing.Any] | None = None,
        status: str = 'running',
        queue_name: str | None = None,
        priority: int = 0,
        requested_runtime_id: str | None = None,
        link_run: typing.Callable[[AsyncSession, AgentRun], typing.Awaitable[None]] | None = None,
        handoff_token: str | None = None,
    ) -> dict[str, typing.Any]:
        """Create a run, or activate a Host claim without replacing its stable identity."""
        if queue_name == HANDOFF_QUEUE or (is_handoff_run(run_id) and handoff_token is None):
            raise HandoffConflict('Reserved Host handoff')
        status = _validate_run_status(status)
        now = _utc_now()
        leased = status == 'running' and queue_name is None
        if leased:
            await register_execution_scope(self.engine, workspace_id)

        async def write(session):
            if handoff_token is not None:
                run = await self._get_locked_run(session, run_id)
                current = _utc_now()
                if (
                    not leased
                    or run is None
                    or (run.workspace_id, run.agent_id, run.runner_id, run.binding_id, run.event_id)
                    != (workspace_id, agent_id, runner_id, binding_id, event_id)
                    or not _claim_is_active(
                        run, runtime_id=EXECUTION_OWNER_ID, claim_token=handoff_token, now=current, handoff=True
                    )
                    or run.deadline_at <= as_naive_utc(current)
                ):
                    raise HandoffConflict('Handoff claim is unavailable')
                auth = dict(authorization or {})
                auth.pop('recovery_event', None)
                auth['handoff'] = _handoff_identity(_json_loads(run.authorization_json, {})['handoff'])
                run.authorization_json = _json_dumps(auth)
                run.metadata_json = _json_dumps(
                    {k: v for k, v in (metadata or {}).items() if k not in ('input', 'input_event', 'delivery')}
                )
                run.conversation_id, run.thread_id, run.bot_id = conversation_id, thread_id, bot_id
                run.deadline_at = _epoch_to_datetime(deadline_at)
                run.started_at = run.updated_at = as_naive_utc(current)
                run.status, run.queue_name = 'running', None
                _clear_claim(run)
                for key, value in host_execution_lease().items():
                    setattr(run, key, value)
                return run, True
            if link_run is None and (existing := await self._get_run_row(session, run_id)) is not None:
                return existing, False

            run = AgentRun(
                run_id=run_id,
                event_id=event_id,
                agent_id=agent_id,
                binding_id=binding_id,
                runner_id=runner_id,
                conversation_id=conversation_id,
                thread_id=thread_id,
                workspace_id=workspace_id,
                bot_id=bot_id,
                **(host_execution_lease() if leased else {}),
                status=status,
                queue_name=queue_name,
                priority=priority,
                requested_runtime_id=requested_runtime_id,
                created_at=as_naive_utc(now),
                started_at=as_naive_utc(now) if status == 'running' else None,
                updated_at=as_naive_utc(now),
                deadline_at=_epoch_to_datetime(deadline_at),
                authorization_json=_json_dumps(authorization),
                metadata_json=_json_dumps(metadata),
            )
            session.add(run)
            if link_run is not None:
                await link_run(session, run)
            return run, True

        try:
            run, created = await self._run_write_tx(write, operation_name='create_run')
        except sqlalchemy.exc.IntegrityError as exc:
            if link_run is not None or not is_unique_violation(
                exc, columns=('run_id',), constraints=('ix_agent_run_run_id',)
            ):
                raise
            existing = await self.get_run(run_id)
            if existing is None:
                raise
            return existing
        if created:
            inflight_hub.notify(run.workspace_id)
        return self._run_to_dict(run)

    async def claim_next_run(
        self,
        *,
        runtime_id: str,
        queue_name: str | None = None,
        lease_seconds: int = 60,
        runner_ids: list[str] | None = None,
        conversation_id: str | None = None,
        bot_id: str | None = None,
        workspace_id: str | None = None,
        thread_id: str | None = None,
        strict_thread: bool = False,
    ) -> dict[str, typing.Any] | None:
        """Claim the next queued or expired-leased run for a runtime."""

        query = sqlalchemy.select(AgentRun).where(
            AgentRun.queue_name.is_distinct_from(HANDOFF_QUEUE),
            sqlalchemy.or_(AgentRun.requested_runtime_id.is_(None), AgentRun.requested_runtime_id == runtime_id),
        )
        if queue_name is not None:
            query = query.where(AgentRun.queue_name == queue_name)
        if runner_ids:
            query = query.where(AgentRun.runner_id.in_(runner_ids))
        if conversation_id is not None:
            query = query.where(AgentRun.conversation_id == conversation_id)
        query = self._apply_scope_filters(query, bot_id, workspace_id, thread_id, strict_thread)
        run = await self._claim(query, runtime_id, lease_seconds)
        return self._run_to_dict(run, include_claim_token=True) if run else None

    async def _claim(self, candidates, runtime_id: str, lease_seconds: int) -> AgentRun | None:
        async def write(session):
            await reserve_write_lock(session, self.engine, AgentRun, sqlalchemy.false())
            now = _utc_now()
            lease_expires_at = now + datetime.timedelta(seconds=max(int(lease_seconds), 1))
            query = (
                candidates.where(self._claimable(now))
                .order_by(AgentRun.priority.desc(), AgentRun.id.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            result = await session.execute(query)
            run = result.scalars().first()
            if run is None:
                return None

            run.status = 'claimed'
            run.claimed_by_runtime_id = runtime_id
            run.claim_token = uuid.uuid4().hex
            run.claim_lease_expires_at = as_naive_utc(lease_expires_at)
            run.dispatch_attempts = (run.dispatch_attempts or 0) + 1
            run.last_claimed_at = as_naive_utc(now)
            run.updated_at = as_naive_utc(now)
            return run

        run = await self._run_write_tx(write, operation_name='claim_next_run')
        if run is not None:
            inflight_hub.notify(run.workspace_id)
        return run

    async def renew_claim(
        self,
        *,
        run_id: str,
        claim_token: str,
        runtime_id: str | None = None,
        lease_seconds: int = 60,
    ) -> dict[str, typing.Any] | None:
        """Extend a current claim lease if the token still matches."""

        async def write(session):
            run = await self._get_locked_run(session, run_id)
            now = _utc_now()
            if run is None or not _claim_is_active(run, runtime_id=runtime_id, claim_token=claim_token, now=now):
                return None

            run.claim_lease_expires_at = as_naive_utc(now + datetime.timedelta(seconds=max(int(lease_seconds), 1)))
            run.updated_at = as_naive_utc(now)
            return run

        run = await self._run_write_tx(write, operation_name='renew_claim')
        if run is None:
            return None
        inflight_hub.notify(run.workspace_id)
        return self._run_to_dict(run)

    async def release_claim(
        self,
        *,
        run_id: str,
        claim_token: str,
        runtime_id: str | None = None,
        status: str = 'queued',
        status_reason: str | None = None,
    ) -> dict[str, typing.Any] | None:
        """Release a current claim lease if the token still matches."""
        status = _validate_run_status(status)

        async def write(session):
            run = await self._get_locked_run(session, run_id)
            now = _utc_now()
            if run is None or not _claim_is_active(run, runtime_id=runtime_id, claim_token=claim_token, now=now):
                return None

            run.status = status
            run.status_reason = status_reason
            _clear_claim(run)
            run.updated_at = as_naive_utc(now)
            if status in TERMINAL_STATUSES:
                run.finished_at = run.finished_at or as_naive_utc(now)
            return run

        run = await self._run_write_tx(write, operation_name='release_claim')
        if run is None:
            return None
        inflight_hub.notify(run.workspace_id)
        return self._run_to_dict(run)

    async def release_expired_claims(
        self,
        *,
        now: datetime.datetime | None = None,
        status: str = 'queued',
        status_reason: str = 'claim lease expired',
        limit: int = 100,
    ) -> list[dict[str, typing.Any]]:
        """Release claimed runs whose claim lease has expired."""
        status = _validate_run_status(status)
        current_time = as_naive_utc(now or _utc_now())
        limit = min(max(int(limit), 1), 500)

        async def write(session):
            await reserve_write_lock(session, self.engine, AgentRun, sqlalchemy.false())
            result = await session.execute(
                sqlalchemy.select(AgentRun)
                .where(
                    AgentRun.status == 'claimed',
                    AgentRun.queue_name.is_distinct_from(HANDOFF_QUEUE),
                    AgentRun.claim_lease_expires_at.is_not(None),
                    AgentRun.claim_lease_expires_at <= current_time,
                )
                .order_by(AgentRun.claim_lease_expires_at.asc(), AgentRun.id.asc())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            runs = result.scalars().all()
            for run in runs:
                run.status = status
                run.status_reason = status_reason
                _clear_claim(run)
                run.updated_at = current_time
                if status in TERMINAL_STATUSES:
                    run.finished_at = run.finished_at or current_time
            return [self._run_to_dict(run) for run in runs]

        return await self._run_write_tx(write, operation_name='release_expired_claims')

    async def append_event(
        self,
        *,
        run_id: str,
        sequence: int | None,
        event_type: str,
        data: dict[str, typing.Any] | None = None,
        usage: dict[str, typing.Any] | None = None,
        source: str = 'runner',
        deadline_at: float | None = None,
        metadata: dict[str, typing.Any] | None = None,
    ) -> dict[str, typing.Any]:
        """Append one run result event.

        If the same run_id + sequence already exists, the existing row is
        returned. This supports retrying append calls idempotently.
        """

        status, reason = terminal_run_outcome(event_type, data)

        async def write(session):
            run = await self._get_locked_run(session, run_id, _EVENT_PARENT, outcome=True)
            if run is None and is_handoff_run(run_id):
                raise HandoffConflict('Handoff no longer owns an active execution lease')
            assigned_sequence = sequence
            if assigned_sequence is None:
                if run is None:
                    raise ValueError(f'Run {run_id} not found')
                assigned_sequence = await self._next_host_sequence(session, run_id)
            row, appended = await run_ledger.insert_event_once(
                session,
                run_id=run_id,
                sequence=assigned_sequence,
                event_type=event_type,
                data=data or {},
                usage=usage,
                created_at=as_naive_utc(_utc_now()),
                source=source,
                metadata=metadata,
            )
            if not appended or run is None:
                return row, appended
            if status == 'completed' and run.status == 'failed' and run.status_reason == INTERRUPTED_REASON:
                # The reaper acquired the parent lock before this completion.
                run.status, run.status_reason = status, reason
                run.finished_at = run.updated_at = row.created_at
                _clear_claim(run)
            elif run.status in TERMINAL_STATUSES:
                # A queued progress event can arrive after finalization. Keep its history, not its stale snapshot.
                return row, True
            if deadline_at is not None:
                run.deadline_at = _epoch_to_datetime(deadline_at)
            if isinstance(usage, dict):
                # Keep the cumulative snapshot for cancellation or timeout recovery.
                run.usage_json = _json_dumps(usage)
                run.updated_at = row.created_at
            return row, True

        operation = 'append_terminal_event' if status else 'append_event'
        row, appended = await self._run_write_tx(write, operation_name=operation)
        if appended:
            inflight_hub.notify_run(run_id, event_type)
        return self._event_to_dict(row)

    async def _get_locked_run(
        self, session: AsyncSession, run_id: str, *options, outcome: bool = False
    ) -> AgentRun | None:
        # Serialize sequence allocation and lifecycle decisions, returning the same locked snapshot.
        fenced = outcome and is_handoff_run(run_id)
        stmt = (
            host_outcome_lock(run_id, as_naive_utc(_utc_now()))
            if fenced
            else sqlalchemy.update(AgentRun).where(AgentRun.run_id == run_id).values(updated_at=AgentRun.updated_at)
        )
        run = await session.scalar(stmt.returning(AgentRun).options(*options))
        # The lease can expire while waiting for the writer.
        if fenced and run is not None and run.execution_lease_expires_at <= as_naive_utc(_utc_now()):
            return None
        return run

    async def _next_host_sequence(self, session: AsyncSession, run_id: str) -> int:
        maximum = await session.scalar(
            sqlalchemy.select(sqlalchemy.func.max(AgentRunEvent.sequence)).where(AgentRunEvent.run_id == run_id)
        )
        return int(maximum or 0) + 1

    async def append_audit_event(
        self,
        *,
        run_id: str,
        event_type: str,
        data: dict[str, typing.Any] | None = None,
        metadata: dict[str, typing.Any] | None = None,
    ) -> dict[str, typing.Any] | None:
        """Append a Host-authored audit event after the current max sequence."""
        if await self.get_run(run_id) is None:
            return None
        return await self.append_event(
            run_id=run_id,
            sequence=None,
            event_type=event_type,
            data=data,
            source='host',
            metadata=metadata or {},
        )

    async def pin_skill_revision(self, run_id: str, workspace_id: str, name: str, revision: str) -> str:
        """Pin a Host-owned revision without overwriting concurrent run metadata."""

        async def write(session):
            run = await self._get_run_row(session, run_id)
            if run is None or run.workspace_id != workspace_id or run.status in TERMINAL_STATUSES:
                raise ValueError('Skill activation requires an active run in the current Workspace')
            original = run.metadata_json
            metadata = MediaCache.redact_inline_images(_json_loads(original, {}))
            bindings = metadata.setdefault('activated_skills', {})
            if name in bindings:
                return str(bindings[name])
            bindings[name] = revision
            result = await session.execute(
                sqlalchemy.update(AgentRun)
                .where(
                    AgentRun.run_id == run_id,
                    AgentRun.metadata_json == original,
                    AgentRun.status.notin_(TERMINAL_STATUSES),
                )
                .values(metadata_json=_json_dumps(metadata))
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                raise ValueError('Concurrent run update; retry Skill activation')
            return revision

        return await self._run_write_tx(write, operation_name='pin_skill_revision')

    async def finalize_run(
        self,
        *,
        run_id: str,
        status: str,
        status_reason: str | None = None,
        usage: dict[str, typing.Any] | None = None,
        cost: dict[str, typing.Any] | None = None,
        metadata: dict[str, typing.Any] | None = None,
    ) -> dict[str, typing.Any] | None:
        """Update a run to a terminal or current status."""
        status = _validate_run_status(status)

        async def write(session):
            run = await self._get_locked_run(session, run_id, outcome=True)
            writable = run is not None
            if not writable and is_handoff_run(run_id):
                # A fenced writer may observe the existing outcome but never a queued claim.
                run = await self._get_run_row(session, run_id)
            if run is None or run.queue_name == HANDOFF_QUEUE:
                return None
            if not writable:
                return run
            if is_handoff_run(run_id) and status not in TERMINAL_STATUSES:
                raise HandoffConflict('Invalid handoff transition')
            now = _utc_now()

            # A Host whose lease lapsed (for example a stalled event loop) may still
            # finish the run it owns; its real outcome replaces the interruption.
            reclaim_interrupted = (
                run.status == 'failed'
                and run.status_reason == INTERRUPTED_REASON
                and run.execution_owner_id == EXECUTION_OWNER_ID
                and status in TERMINAL_STATUSES
            )
            if run.status in TERMINAL_STATUSES and run.status != status and not reclaim_interrupted:
                raise TerminalRunTransitionError(
                    f'Cannot transition terminal run {run_id} from {run.status} to {status}'
                )
            if reclaim_interrupted:
                run.finished_at = None
                run.status_reason = None

            run.status = status
            if status_reason is not None:
                run.status_reason = status_reason
            run.updated_at = as_naive_utc(now)
            if status in TERMINAL_STATUSES:
                run.finished_at = run.finished_at or as_naive_utc(now)
                _clear_claim(run)
            if usage is not None:
                run.usage_json = _json_dumps(usage)
            if cost is not None:
                run.cost_json = _json_dumps(cost)
            if metadata is not None:
                # A finalizer may replay an old snapshot of the Host's ACK or external queue attempt.
                reserved = ('cancel_ack', 'retry_count') if run.queue_name is not None else ('cancel_ack',)
                incoming_metadata = {k: v for k, v in metadata.items() if k not in reserved}
                # Discard legacy image bytes before merging; new metadata still uses the write contract.
                existing_metadata = MediaCache.redact_inline_images(_json_loads(run.metadata_json, {}))
                if isinstance(existing_metadata, dict):
                    existing_metadata.update(incoming_metadata)
                    run.metadata_json = _json_dumps(existing_metadata)
                else:
                    run.metadata_json = _json_dumps(incoming_metadata)
            return run

        operation = 'finalize_run' if status in TERMINAL_STATUSES else 'update_run'
        run = await self._run_write_tx(write, operation_name=operation)
        if run is None:
            return None
        inflight_hub.notify(run.workspace_id)
        return self._run_to_dict(run)

    async def validate_active_claim(
        self,
        *,
        run_id: str,
        runtime_id: str,
        claim_token: str,
    ) -> bool:
        """Return whether a runtime currently owns an unexpired claim lease."""
        async with self._session_factory() as session:
            run = await self._get_run_row(session, run_id)
            if run is None:
                return False
            return _claim_is_active(run, runtime_id=runtime_id, claim_token=claim_token, now=_utc_now())

    async def request_cancel(
        self,
        *,
        run_id: str,
        status_reason: str | None = None,
    ) -> dict[str, typing.Any] | None:
        """Record a cancellation request."""

        async def write(session):
            run = await self._get_locked_run(session, run_id)
            now = _utc_now()
            if run is None or run.status in TERMINAL_STATUSES or run.queue_name == HANDOFF_QUEUE:
                return None
            run.cancel_requested_at = as_naive_utc(now)
            run.updated_at = as_naive_utc(now)
            run.status_reason = status_reason or run.status_reason
            return run

        run = await self._run_write_tx(write, operation_name='request_cancel')
        if run is None:
            return None
        inflight_hub.notify(run.workspace_id)
        return self._run_to_dict(run)

    async def retry_run(
        self,
        *,
        run_id: str,
        status_reason: str | None = None,
        resume_from_sequence: int | None = None,
    ) -> dict[str, typing.Any] | None:
        """Re-queue a terminal run for another execution attempt.

        The existing run id and event history are retained. Retry metadata is
        stored on the run so dispatchers can make the next attempt observable
        and idempotent.
        """

        async def write(session):
            run = await self._get_locked_run(session, run_id)
            if run is None:
                return None
            now = _utc_now()
            if is_private_run(run_id):
                raise HandoffConflict('Private runs require a new dispatch')
            if run.status not in TERMINAL_STATUSES:
                raise ValueError(f'Run {run_id} is not terminal and cannot be retried')
            metadata = MediaCache.redact_inline_images(_json_loads(run.metadata_json, {}))
            if not isinstance(metadata, dict):
                metadata = {}
            retry_count = int(metadata.get('retry_count') or 0) + 1
            metadata['retry_count'] = retry_count
            metadata.pop('cancel_ack', None)
            metadata['retry_requested_at'] = _datetime_to_epoch(now)
            metadata['retry_reason'] = status_reason
            if resume_from_sequence is not None:
                metadata['resume_from_sequence'] = max(int(resume_from_sequence), 0)
            else:
                metadata.pop('resume_from_sequence', None)
            run.status = 'queued'
            run.status_reason = status_reason or 'retry requested'
            run.finished_at = None
            run.started_at = None
            run.cancel_requested_at = None
            run.deadline_at = None
            _clear_claim(run)
            run.metadata_json = _json_dumps(metadata)
            run.updated_at = as_naive_utc(now)
            return run

        run = await self._run_write_tx(write, operation_name='retry_run')
        if run is None:
            return None
        inflight_hub.notify(run.workspace_id)
        return self._run_to_dict(run)

    async def create_recovery_run(
        self, *, source_run_id: str, run_id: str, event_id: str, metadata: dict[str, typing.Any]
    ) -> tuple[dict[str, typing.Any], bool]:
        """Create one fresh Host execution without overwriting the source attempt."""
        source = await self.get_public_run(source_run_id)
        if source is None or source['status'] not in TERMINAL_STATUSES:
            raise ValueError('Only terminal runs can be retried or resumed')
        await register_execution_scope(self.engine, source['workspace_id'])
        now = as_naive_utc(_utc_now())

        async def write(session):
            source = await self._get_run_row(session, source_run_id)
            if source is None or source.status not in TERMINAL_STATUSES:
                raise ValueError('Only terminal runs can be retried or resumed')
            original = source.authorization_json
            source_authorization = _json_loads(original, {})
            previous_id = source_authorization.get('recovery_run_id')
            previous = await self._get_run_row(session, previous_id) if previous_id else None
            resuming = metadata.get('recovery', {}).get('mode') == 'resume'
            resume_id = source_authorization.get('resume_run_id')
            # Before resume_run_id was recorded, recovery_run_id covered either kind of attempt.
            if not resume_id and previous is not None:
                prior = _run_metadata(previous).get('recovery')
                if isinstance(prior, dict) and prior.get('mode') == 'resume':
                    source_authorization['resume_run_id'] = resume_id = previous_id
            if previous is not None and previous.status not in TERMINAL_STATUSES:
                if resuming and previous_id != resume_id:
                    raise ValueError('A retry is already running; inspect its outcome before resuming')
                return previous, False
            if resuming:
                # Keep the checkpoint owner even if an explicit retry later replaces recovery_run_id.
                if resume_id:
                    child = previous if resume_id == previous_id else await self._get_run_row(session, resume_id)
                    if child is None:
                        raise ValueError('Previous resume is unavailable; inspect its effects before retrying')
                    if child.status == 'completed':
                        return child, False
                    # A failed admission before the Runner made progress must not consume a checkpoint.
                    progress = await session.scalar(
                        sqlalchemy.select(AgentRunEvent.id)
                        .where(
                            AgentRunEvent.run_id == resume_id,
                            AgentRunEvent.source == 'runner',
                            AgentRunEvent.type.in_(
                                [
                                    'tool.call.started',
                                    'tool.call.completed',
                                    'message.completed',
                                    'state.updated',
                                    'action.requested',
                                ]
                            ),
                        )
                        .limit(1)
                    )
                    if progress is not None:
                        raise ValueError(f'Resume the latest attempt {resume_id} instead of replaying earlier work')
                source_authorization['resume_run_id'] = run_id
            source_authorization['recovery_run_id'] = run_id
            updated = await session.execute(
                sqlalchemy.update(AgentRun)
                .where(
                    AgentRun.run_id == source_run_id,
                    AgentRun.authorization_json == original,
                    AgentRun.status.in_(TERMINAL_STATUSES),
                )
                .values(authorization_json=_json_dumps(source_authorization))
                .execution_options(synchronize_session=False)
            )
            if updated.rowcount != 1:
                raise ValueError('Concurrent recovery request; retry the request')
            child = AgentRun(
                run_id=run_id,
                event_id=event_id,
                binding_id=source.binding_id,
                agent_id=source.agent_id,
                runner_id=source.runner_id,
                conversation_id=source.conversation_id,
                thread_id=source.thread_id,
                workspace_id=source.workspace_id,
                bot_id=source.bot_id,
                status='running',
                created_at=now,
                started_at=now,
                updated_at=now,
                metadata_json=_json_dumps(metadata),
                **host_execution_lease(),
            )
            session.add(child)
            return child, True

        run, created = await self._run_write_tx(write, operation_name='create_recovery_run')
        if created:
            inflight_hub.notify(run.workspace_id)
        return self._run_to_dict(run), created

    async def delegation_receipt(self, workspace_id, run_id, owner, *, can_read_files):
        """Project a final answer only. Private events, diagnostics and partial replies stay in the ledger."""
        if not is_handoff_run(run_id) or owner[0] != 'plugin':
            raise FileNotFoundError('Dispatch not found')
        async with self._session_factory() as session:
            run = await session.scalar(
                sqlalchemy.select(AgentRun).where(AgentRun.run_id == run_id, AgentRun.workspace_id == workspace_id)
            )
            handoff = _json_loads(run.authorization_json, {}).get('handoff', {}) if run else {}
            if handoff.get('owner') != owner:
                raise FileNotFoundError('Dispatch not found')
            text = ''
            withheld = bool(handoff.get('with_files')) and not can_read_files
            if run.status == 'completed' and not withheld:
                # A terminal event can omit its message. Stream past trailing tool
                # results without loading the full transcript into memory.
                replies = await session.stream_scalars(
                    sqlalchemy.select(AgentRunEvent.data_json)
                    .where(
                        AgentRunEvent.run_id == run_id,
                        AgentRunEvent.source == 'runner',
                        AgentRunEvent.type.in_(['run.completed', 'message.completed']),
                    )
                    .order_by(AgentRunEvent.sequence.desc())
                    .execution_options(yield_per=8)
                )
                try:
                    async for data in replies:
                        message = _json_loads(data, {}).get('message')
                        if isinstance(message, dict) and message.get('role') == 'assistant':
                            content = message.get('content')
                            if isinstance(content, str):
                                text = content
                            elif isinstance(content, list):
                                text = ''.join(
                                    part['text']
                                    for part in content
                                    if isinstance(part, dict)
                                    and part.get('type') == 'text'
                                    and isinstance(part.get('text'), str)
                                )
                            break
                finally:
                    await replies.close()
            return {
                'run_id': run_id,
                'status': run.status,
                'status_reason': run.status_reason
                if run.status_reason in {'dispatch_rejected', 'caller_cancelled', 'expired'}
                else None,
                'started_at': _as_utc(run.started_at).isoformat() if run.started_at else None,
                'finished_at': _as_utc(run.finished_at).isoformat() if run.finished_at else None,
                'result_summary': text[:MAX_DELEGATION_RESULT_CHARS],
                'truncated': len(text) > MAX_DELEGATION_RESULT_CHARS,
                'result_withheld': withheld,
                'with_files': bool(handoff.get('with_files')),
            }

    async def get_run_authorization(self, run_id: str) -> dict[str, typing.Any]:
        """Read Host-only recovery provenance, never plugin-supplied metadata."""
        async with self._session_factory() as session:
            run = await self._get_run_row(session, run_id)
            return _json_loads(run.authorization_json, {}) if run is not None else {}

    async def authorize_recovery_run(
        self, run_id: str, *, authorization: dict, deadline_at: float | None, runner_diagnostics: dict | None = None
    ) -> None:
        """Replace inherited authority with grants rebuilt from the current configuration."""

        async def write(session):
            run = await self._get_locked_run(session, run_id)
            if run is None or run.status != 'running' or is_private_run(run_id):
                raise ValueError('Recovery run is no longer active')
            run.authorization_json = _json_dumps(authorization)
            run.deadline_at = _epoch_to_datetime(deadline_at)
            if runner_diagnostics is not None:
                run.metadata_json = _json_dumps({**_run_metadata(run), 'runner_diagnostics': runner_diagnostics})

        return await self._run_write_tx(write, operation_name='authorize_recovery_run')

    async def acknowledge_cancel(
        self,
        *,
        run_id: str,
        reason: str | None = None,
        cleanup_confirmed: bool = True,
        expected_retry_count: int | None = None,
        admin_audit: dict[str, typing.Any] | None = None,
    ) -> dict[str, typing.Any] | None:
        """Record pending or confirmed cleanup once per attempt, with its Host audit."""
        cleanup_confirmed = bool(cleanup_confirmed)

        async def write(session):
            run = await self._get_locked_run(session, run_id)
            if run is None or run.queue_name == HANDOFF_QUEUE:
                return None, None
            metadata = MediaCache.redact_inline_images(_run_metadata(run))
            if not isinstance(metadata, dict):
                metadata = {}
            attempt = int(metadata.get('retry_count') or 0) if run.queue_name is not None else 0
            if expected_retry_count is None:
                if attempt:
                    raise ValueError('expected_retry_count is required for a requeued external run')
            elif type(expected_retry_count) is not int or expected_retry_count < 0 or expected_retry_count != attempt:
                raise ValueError('expected_retry_count does not match this run attempt')
            previous = metadata.get('cancel_ack')
            previous_state = previous.get('cleanup_confirmed') if isinstance(previous, dict) else None
            if previous_state is True and not cleanup_confirmed:
                return run, None
            now = as_naive_utc(_utc_now())
            data = {'cleanup_confirmed': cleanup_confirmed, 'reason': reason}
            if attempt:
                data['retry_count'] = attempt
            if previous_state is cleanup_confirmed:
                last_event = await session.scalar(
                    sqlalchemy.select(AgentRunEvent.data_json)
                    .where(
                        AgentRunEvent.run_id == run_id,
                        AgentRunEvent.type == 'run.cancel_ack',
                        AgentRunEvent.source == 'host',
                    )
                    .order_by(AgentRunEvent.sequence.desc())
                    .limit(1)
                )
                last_payload = _json_loads(last_event, None)
                if (
                    isinstance(last_payload, dict)
                    and last_payload.get('retry_count', 0) == attempt
                    and last_payload.get('cleanup_confirmed') is cleanup_confirmed
                ):
                    return run, None
                # Older Hosts could commit the ACK without its event. Audit this retry at its actual time.
            else:
                metadata['cancel_ack'] = {'acknowledged_at': _datetime_to_epoch(now), **data}
                run.metadata_json = _json_dumps(metadata)
            run.updated_at = now
            sequence = await self._next_host_sequence(session, run_id)
            events = [('run.cancel_ack', data, None)]
            if admin_audit is not None:
                events.append(('admin.run_cancel_ack', admin_audit, {'permission': admin_audit['permission']}))
            for index, (kind, payload, event_metadata) in enumerate(events):
                session.add(
                    AgentRunEvent(
                        run_id=run_id,
                        sequence=sequence + index,
                        type=kind,
                        data_json=_json_dumps(payload),
                        source='host',
                        metadata_json=_json_dumps(event_metadata),
                        created_at=now,
                    )
                )
            return run, events[-1][0]

        run, event_type = await self._run_write_tx(write, operation_name='acknowledge_cancel')
        if event_type is not None:
            inflight_hub.notify(run.workspace_id)
            inflight_hub.notify_run(run_id, event_type)
        return self._run_to_dict(run) if run is not None else None

    async def get_public_run(self, run_id: str):
        """Generic trace and control callers must still check their own scope."""
        if is_private_run(run_id):
            return None
        return await self.get_run(run_id)

    async def get_run(
        self, run_id: str, *, manager=None, workspace_uuid: str | None = None
    ) -> dict[str, typing.Any] | None:
        """Get one run by run_id."""
        with perf.span('ledger.get', run_id=run_id):
            perf.sample_ready_delay()
            row = UNGROUPED
            if workspace_uuid is not None and manager is not None:
                row = await read_pending(manager, workspace_uuid, _PENDING_RUNS, run_id, oss_engine=self.engine)
            if row is UNGROUPED:
                statement = _RUN_READ.where(AgentRun.run_id == run_id)
                if workspace_uuid is not None:
                    statement = statement.where(AgentRun.workspace_id == workspace_uuid)
                async with self._session_factory() as session:
                    row = (await session.execute(statement)).first()
            return self._run_to_dict(row) if row is not None else None

    async def get_cancel_reason(self, run_id: str) -> str | None:
        """Read a fresh cancellation marker without hydrating the whole run."""
        with perf.span('ledger.cancel_read', run_id=run_id):
            async with self._session_factory() as session:
                result = await session.execute(
                    sqlalchemy.select(AgentRun.status_reason).where(
                        AgentRun.run_id == run_id, AgentRun.cancel_requested_at.is_not(None)
                    )
                )
                row = result.first()
                if row is None:
                    return None
                return row.status_reason or 'cancel_requested'

    async def find_active_runs_for_conversation(
        self,
        *,
        workspace_id: str,
        bot_id: str | None,
        conversation_id: str,
        runner_id: str | None = None,
        thread_id: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, typing.Any]]:
        """Return non-terminal runs for one conversation across all replicas."""

        now = as_naive_utc(_utc_now())
        stmt = sqlalchemy.select(AgentRun.run_id, AgentRun.authorization_json).where(
            AgentRun.workspace_id == workspace_id,
            AgentRun.conversation_id == conversation_id,
            AgentRun.status.notin_(TERMINAL_STATUSES),
        )
        if bot_id is not None:
            stmt = stmt.where(AgentRun.bot_id == bot_id)
        if runner_id is not None:
            stmt = stmt.where(AgentRun.runner_id == runner_id)
        if thread_id is None:
            stmt = stmt.where(AgentRun.thread_id.is_(None))
        else:
            stmt = stmt.where(AgentRun.thread_id == thread_id)
        stmt = stmt.where(
            sqlalchemy.or_(
                AgentRun.execution_lease_expires_at.is_(None),
                AgentRun.execution_lease_expires_at > now,
            )
        )
        stmt = stmt.order_by(AgentRun.id.desc()).limit(max(1, int(limit)))
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()
        return [
            {
                'run_id': row.run_id,
                'authorization': _json_loads(row.authorization_json, {}) or {},
            }
            for row in rows
        ]

    async def register_runtime(
        self,
        *,
        runtime_id: str,
        status: str = 'online',
        display_name: str | None = None,
        endpoint: str | None = None,
        version: str | None = None,
        capabilities: dict[str, typing.Any] | None = None,
        labels: dict[str, typing.Any] | None = None,
        metadata: dict[str, typing.Any] | None = None,
        heartbeat_deadline_seconds: int = 60,
    ) -> dict[str, typing.Any]:
        """Create or update a runtime registry row and record a heartbeat."""

        async def write(session):
            now = _utc_now()
            runtime = await self._get_runtime_row(session, runtime_id)
            if runtime is None:
                runtime = AgentRuntime(runtime_id=runtime_id, created_at=as_naive_utc(now))
                session.add(runtime)

            runtime.status = status
            runtime.display_name = display_name
            runtime.endpoint = endpoint
            runtime.version = version
            runtime.capabilities_json = _json_dumps(capabilities or {})
            runtime.labels_json = _json_dumps(labels or {})
            runtime.metadata_json = _json_dumps(metadata or {})
            runtime.last_heartbeat_at = as_naive_utc(now)
            runtime.heartbeat_deadline_at = as_naive_utc(
                now + datetime.timedelta(seconds=max(int(heartbeat_deadline_seconds), 1))
            )
            runtime.updated_at = as_naive_utc(now)
            return runtime

        return self._runtime_to_dict(await self._run_write_tx(write, operation_name='register_runtime'))

    async def heartbeat_runtime(
        self,
        *,
        runtime_id: str,
        status: str = 'online',
        heartbeat_deadline_seconds: int = 60,
        capabilities: dict[str, typing.Any] | None = None,
        labels: dict[str, typing.Any] | None = None,
        metadata: dict[str, typing.Any] | None = None,
    ) -> dict[str, typing.Any] | None:
        """Refresh a runtime heartbeat."""

        async def write(session):
            now = _utc_now()
            runtime = await self._get_runtime_row(session, runtime_id)
            if runtime is None:
                return None

            runtime.status = status
            runtime.last_heartbeat_at = as_naive_utc(now)
            runtime.heartbeat_deadline_at = as_naive_utc(
                now + datetime.timedelta(seconds=max(int(heartbeat_deadline_seconds), 1))
            )
            runtime.updated_at = as_naive_utc(now)
            if capabilities is not None:
                runtime.capabilities_json = _json_dumps(capabilities)
            if labels is not None:
                runtime.labels_json = _json_dumps(labels)
            if metadata is not None:
                existing_metadata = _json_loads(runtime.metadata_json, {})
                if isinstance(existing_metadata, dict):
                    existing_metadata.update(metadata)
                    runtime.metadata_json = _json_dumps(existing_metadata)
                else:
                    runtime.metadata_json = _json_dumps(metadata)
            return self._runtime_to_dict(runtime)

        return await self._run_write_tx(write, operation_name='heartbeat_runtime')

    async def get_runtime(self, runtime_id: str) -> dict[str, typing.Any] | None:
        """Get one runtime by runtime_id."""
        async with self._session_factory() as session:
            row = await self._get_runtime_row(session, runtime_id)
            return self._runtime_to_dict(row) if row is not None else None

    async def list_runtimes(
        self,
        *,
        statuses: list[str] | None = None,
        labels: dict[str, str] | None = None,
        limit: int = 100,
    ) -> tuple[list[dict[str, typing.Any]], int]:
        """List runtime registry rows.

        Args:
            statuses: Filter by status list
            labels: Filter by labels (key-value pairs)
            limit: Maximum number of rows to return

        Returns:
            Tuple of (runtimes, total_count).
        """
        limit = min(max(int(limit), 1), 500)
        async with self._session_factory() as session:
            # Build base query with status filter
            base_query = sqlalchemy.select(AgentRuntime)
            if statuses:
                base_query = base_query.where(AgentRuntime.status.in_(statuses))

            # Get total count (before label filtering)
            if not labels:
                # Simple case - can count directly in DB
                count_query = sqlalchemy.select(sqlalchemy.func.count(AgentRuntime.id))
                if statuses:
                    count_query = count_query.where(AgentRuntime.status.in_(statuses))
                count_result = await session.execute(count_query)
                total_count = count_result.scalar() or 0

                # Get items
                query = base_query.order_by(AgentRuntime.id.asc()).limit(limit)
                result = await session.execute(query)
                runtimes = [self._runtime_to_dict(row) for row in result.scalars().all()]
            else:
                # Need to fetch all and filter by labels in Python
                query = base_query.order_by(AgentRuntime.id.asc())
                result = await session.execute(query)
                all_runtimes = [self._runtime_to_dict(row) for row in result.scalars().all()]

                # Filter by labels
                runtimes = [
                    rt for rt in all_runtimes if all(rt.get('labels', {}).get(k) == v for k, v in labels.items())
                ]
                total_count = len(runtimes)

                # Apply limit after filtering
                runtimes = runtimes[:limit]

            return runtimes, total_count

    async def mark_stale_runtimes(
        self,
        *,
        now: datetime.datetime | None = None,
        stale_status: str = 'stale',
        stale_after_seconds: int | float | None = None,
    ) -> list[dict[str, typing.Any]]:
        """Mark runtimes stale when their heartbeat deadline has passed."""
        current_time = as_naive_utc(now or _utc_now())
        stale_conditions: list[typing.Any] = [
            sqlalchemy.and_(
                AgentRuntime.heartbeat_deadline_at.is_not(None),
                AgentRuntime.heartbeat_deadline_at < current_time,
            )
        ]
        if stale_after_seconds is not None:
            try:
                stale_after_delta = datetime.timedelta(seconds=max(float(stale_after_seconds), 0))
            except (TypeError, ValueError):
                stale_after_delta = None
            if stale_after_delta is not None:
                stale_conditions.append(
                    sqlalchemy.and_(
                        AgentRuntime.last_heartbeat_at.is_not(None),
                        AgentRuntime.last_heartbeat_at < current_time - stale_after_delta,
                    )
                )

        async def write(session):
            result = await session.execute(
                sqlalchemy.select(AgentRuntime).where(
                    sqlalchemy.or_(*stale_conditions),
                    AgentRuntime.status != stale_status,
                )
            )
            runtimes = result.scalars().all()
            for runtime in runtimes:
                runtime.status = stale_status
                runtime.updated_at = current_time
            return [self._runtime_to_dict(runtime) for runtime in runtimes]

        return await self._run_write_tx(write, operation_name='mark_stale_runtimes')

    async def list_runs(
        self,
        *,
        conversation_id: str | None = None,
        statuses: list[str] | None = None,
        before_id: int | None = None,
        limit: int = 50,
        bot_id: str | None = None,
        workspace_id: str | None = None,
        thread_id: str | None = None,
        strict_thread: bool = False,
        runner_id: str | None = None,
        binding_id: str | None = None,
        agent_id: str | None = None,
    ) -> tuple[list[dict[str, typing.Any]], int | None, bool, int]:
        """Page runs by scope.

        Returns:
            Tuple of (items, next_cursor, has_more, total_count).
        """
        limit = min(max(int(limit), 1), 100)
        agent_filter = sqlalchemy.or_(
            AgentRun.agent_id == agent_id,
            sqlalchemy.and_(
                AgentRun.agent_id.is_(None),
                sqlalchemy.or_(
                    AgentRun.binding_id.startswith(f'agent_{agent_id}_', autoescape=True),
                    AgentRun.binding_id.startswith(f'debug:{agent_id}:', autoescape=True),
                ),
            ),
        )
        async with self._session_factory() as session:
            query = sqlalchemy.select(AgentRun).where(public_run_id(AgentRun.run_id))
            if agent_id is not None:
                query = query.where(agent_filter)
            if conversation_id is not None:
                query = query.where(AgentRun.conversation_id == conversation_id)
            if statuses:
                query = query.where(AgentRun.status.in_(statuses))
            if runner_id is not None:
                query = query.where(AgentRun.runner_id == runner_id)
            if binding_id is not None:
                query = query.where(AgentRun.binding_id == binding_id)
            query = self._apply_scope_filters(query, bot_id, workspace_id, thread_id, strict_thread)
            total_count = await session.scalar(query.with_only_columns(sqlalchemy.func.count(AgentRun.id)))
            if before_id is not None:
                query = query.where(AgentRun.id < before_id)
            query = query.order_by(AgentRun.id.desc()).limit(limit + 1)

            result = await session.execute(query)
            rows = result.scalars().all()
            items = [self._run_to_dict(row) for row in rows[:limit]]
            has_more = len(rows) > limit
            next_cursor = items[-1]['id'] if items and has_more else None

            return items, next_cursor, has_more, total_count

    async def page_run_events(
        self,
        *,
        run_id: str,
        before_sequence: int | None = None,
        after_sequence: int | None = None,
        limit: int = 50,
        direction: str = 'forward',
    ) -> tuple[list[dict[str, typing.Any]], int | None, int | None, bool]:
        """Page result events for one run."""
        if is_private_run(run_id):
            return [], None, None, False
        limit = min(max(int(limit), 1), 100)
        direction = direction if direction in {'forward', 'backward'} else 'forward'
        async with self._session_factory() as session:
            query = sqlalchemy.select(AgentRunEvent).where(AgentRunEvent.run_id == run_id)
            if before_sequence is not None:
                query = query.where(AgentRunEvent.sequence < before_sequence)
            if after_sequence is not None:
                query = query.where(AgentRunEvent.sequence > after_sequence)

            if direction == 'backward':
                query = query.order_by(AgentRunEvent.sequence.desc())
            else:
                query = query.order_by(AgentRunEvent.sequence.asc())
            query = query.limit(limit + 1)

            result = await session.execute(query)
            rows = result.scalars().all()
            items = [self._event_to_dict(row) for row in rows[:limit]]
            has_more = len(rows) > limit

            if direction == 'backward':
                next_cursor = items[-1]['sequence'] if items and has_more else None
                prev_cursor = items[0]['sequence'] if items else None
            else:
                next_cursor = items[-1]['sequence'] if items and has_more else None
                prev_cursor = items[0]['sequence'] if items else None
            return items, next_cursor, prev_cursor, has_more

    async def _get_run_row(
        self,
        session: AsyncSession,
        run_id: str,
    ) -> AgentRun | None:
        result = await session.execute(sqlalchemy.select(AgentRun).where(AgentRun.run_id == run_id))
        return result.scalars().first()

    async def _get_runtime_row(
        self,
        session: AsyncSession,
        runtime_id: str,
    ) -> AgentRuntime | None:
        result = await session.execute(sqlalchemy.select(AgentRuntime).where(AgentRuntime.runtime_id == runtime_id))
        return result.scalars().first()

    def _apply_scope_filters(
        self,
        query: typing.Any,
        bot_id: str | None,
        workspace_id: str | None,
        thread_id: str | None,
        strict_thread: bool,
    ) -> typing.Any:
        if bot_id is not None:
            query = query.where(AgentRun.bot_id == bot_id)
        if workspace_id is not None:
            query = query.where(AgentRun.workspace_id == workspace_id)
        if strict_thread:
            if thread_id is None:
                query = query.where(AgentRun.thread_id.is_(None))
            else:
                query = query.where(AgentRun.thread_id == thread_id)
        return query

    def _run_to_dict(self, row: AgentRun, *, include_claim_token: bool = False) -> dict[str, typing.Any]:
        data = {
            'id': row.id,
            'run_id': row.run_id,
            'event_id': row.event_id,
            'agent_id': row.agent_id,
            'binding_id': row.binding_id,
            'runner_id': row.runner_id,
            'conversation_id': row.conversation_id,
            'thread_id': row.thread_id,
            'workspace_id': row.workspace_id,
            'bot_id': row.bot_id,
            'status': row.status,
            'status_reason': row.status_reason,
            'queue_name': row.queue_name,
            'priority': row.priority,
            'requested_runtime_id': row.requested_runtime_id,
            'claimed_by_runtime_id': row.claimed_by_runtime_id,
            'claim_lease_expires_at': _datetime_to_epoch(row.claim_lease_expires_at),
            'dispatch_attempts': row.dispatch_attempts,
            'last_claimed_at': _datetime_to_epoch(row.last_claimed_at),
            'created_at': _datetime_to_epoch(row.created_at),
            'created_at_ms': round(_as_utc(row.created_at).timestamp() * 1000) if row.created_at else None,
            'started_at_ms': round(_as_utc(row.started_at).timestamp() * 1000) if row.started_at else None,
            'finished_at_ms': round(_as_utc(row.finished_at).timestamp() * 1000) if row.finished_at else None,
            'started_at': _datetime_to_epoch(row.started_at),
            'finished_at': _datetime_to_epoch(row.finished_at),
            'updated_at': _datetime_to_epoch(row.updated_at),
            'deadline_at': _datetime_to_epoch(row.deadline_at),
            'cancel_requested_at': _datetime_to_epoch(row.cancel_requested_at),
            'usage': _json_loads(row.usage_json, None),
            'cost': _json_loads(row.cost_json, None),
            'metadata': _run_metadata(row),
        }
        if include_claim_token:
            data['claim_token'] = row.claim_token
        return data

    def _runtime_to_dict(self, row: AgentRuntime) -> dict[str, typing.Any]:
        return {
            'id': row.id,
            'runtime_id': row.runtime_id,
            'status': row.status,
            'display_name': row.display_name,
            'endpoint': row.endpoint,
            'version': row.version,
            'capabilities': _json_loads(row.capabilities_json, {}),
            'labels': _json_loads(row.labels_json, {}),
            'metadata': _json_loads(row.metadata_json, {}),
            'last_heartbeat_at': _datetime_to_epoch(row.last_heartbeat_at),
            'heartbeat_deadline_at': _datetime_to_epoch(row.heartbeat_deadline_at),
            'created_at': _datetime_to_epoch(row.created_at),
            'updated_at': _datetime_to_epoch(row.updated_at),
        }

    def _event_to_dict(self, row: AgentRunEvent) -> dict[str, typing.Any]:
        return {
            'id': row.id,
            'run_id': row.run_id,
            'sequence': row.sequence,
            'type': row.type,
            'data': _json_loads(row.data_json, {}),
            'usage': _json_loads(row.usage_json, None),
            'created_at': _datetime_to_epoch(row.created_at),
            'source': row.source,
            'metadata': _json_loads(row.metadata_json, {}),
        }

    async def get_run_stats(
        self,
        *,
        start_time: int,
        end_time: int,
        runner_id: str | None = None,
    ) -> dict[str, typing.Any]:
        """Get run statistics within a time window.

        Args:
            start_time: Unix timestamp for start of window
            end_time: Unix timestamp for end of window
            runner_id: Optional filter by runner

        Returns:
            Dict with status counts, rates, and duration stats.
        """
        from sqlalchemy import func

        start_dt = _epoch_to_datetime(start_time)
        end_dt = _epoch_to_datetime(end_time)

        async with self._session_factory() as session:
            # Base filter for time window
            base_filter = [
                AgentRun.created_at >= start_dt,
                AgentRun.created_at <= end_dt,
            ]
            if runner_id:
                base_filter.append(AgentRun.runner_id == runner_id)

            # Count by status
            status_query = (
                sqlalchemy.select(AgentRun.status, func.count(AgentRun.id).label('count'))
                .where(*base_filter)
                .group_by(AgentRun.status)
            )
            status_result = await session.execute(status_query)
            status_counts = {row.status: row.count for row in status_result}

            total_count = sum(status_counts.values())
            completed_count = status_counts.get('completed', 0)
            failed_count = status_counts.get('failed', 0) + status_counts.get('timeout', 0)

            # Calculate rates
            window_hours = max((end_time - start_time) / 3600, 0.001)
            throughput = total_count / window_hours if total_count > 0 else 0
            success_rate = completed_count / total_count if total_count > 0 else None
            failure_rate = failed_count / total_count if total_count > 0 else None

            # Duration stats for completed runs - compute in Python for DB compatibility
            avg_duration_seconds = None
            avg_queue_wait_seconds = None

            # Fetch completed runs with timing data
            timing_query = sqlalchemy.select(
                AgentRun.started_at,
                AgentRun.finished_at,
                AgentRun.created_at,
            ).where(
                AgentRun.status == 'completed',
                AgentRun.started_at.is_not(None),
                AgentRun.finished_at.is_not(None),
                *base_filter,
            )
            timing_result = await session.execute(timing_query)
            timing_rows = timing_result.all()

            if timing_rows:
                durations = []
                for row in timing_rows:
                    if row.finished_at and row.started_at:
                        delta = row.finished_at - row.started_at
                        durations.append(delta.total_seconds())
                if durations:
                    avg_duration_seconds = round(sum(durations) / len(durations), 2)

            # Queue wait time - compute in Python
            queue_query = sqlalchemy.select(
                AgentRun.created_at,
                AgentRun.started_at,
            ).where(AgentRun.started_at.is_not(None), *base_filter)
            queue_result = await session.execute(queue_query)
            queue_rows = queue_result.all()

            if queue_rows:
                waits = []
                for row in queue_rows:
                    if row.started_at and row.created_at:
                        delta = row.started_at - row.created_at
                        wait_seconds = delta.total_seconds()
                        if wait_seconds >= 0:  # Only count positive waits
                            waits.append(wait_seconds)
                if waits:
                    avg_queue_wait_seconds = round(sum(waits) / len(waits), 2)

            return {
                'start_time': start_time,
                'end_time': end_time,
                'total_count': total_count,
                'created_count': status_counts.get('created', 0),
                'queued_count': status_counts.get('queued', 0),
                'claimed_count': status_counts.get('claimed', 0),
                'running_count': status_counts.get('running', 0),
                'completed_count': completed_count,
                'failed_count': status_counts.get('failed', 0),
                'cancelled_count': status_counts.get('cancelled', 0),
                'timeout_count': status_counts.get('timeout', 0),
                'throughput_per_hour': round(throughput, 2),
                'success_rate': round(success_rate, 4) if success_rate is not None else None,
                'failure_rate': round(failure_rate, 4) if failure_rate is not None else None,
                'avg_duration_seconds': avg_duration_seconds,
                'p50_duration_seconds': None,  # Requires more complex calculation
                'p95_duration_seconds': None,
                'p99_duration_seconds': None,
                'avg_queue_wait_seconds': avg_queue_wait_seconds,
            }

    async def get_runtime_stats(self) -> dict[str, typing.Any]:
        """Get runtime registry statistics.

        Returns:
            Dict with counts, heartbeat health, and capacity.
        """
        from sqlalchemy import func

        now = _utc_now()

        async with self._session_factory() as session:
            # Count by status
            status_query = sqlalchemy.select(AgentRuntime.status, func.count(AgentRuntime.id).label('count')).group_by(
                AgentRuntime.status
            )
            status_result = await session.execute(status_query)
            status_counts = {row.status: row.count for row in status_result}

            total_count = sum(status_counts.values())
            online_count = status_counts.get('online', 0)
            stale_count = status_counts.get('stale', 0)

            # Heartbeat age stats - compute in Python for DB compatibility
            avg_heartbeat_age = None
            max_heartbeat_age = None

            heartbeat_query = sqlalchemy.select(AgentRuntime.last_heartbeat_at).where(
                AgentRuntime.last_heartbeat_at.is_not(None)
            )
            heartbeat_result = await session.execute(heartbeat_query)
            heartbeat_rows = heartbeat_result.all()

            if heartbeat_rows:
                ages = []
                for row in heartbeat_rows:
                    heartbeat_at = _as_utc(row.last_heartbeat_at)
                    if heartbeat_at:
                        delta = now - heartbeat_at
                        age_seconds = delta.total_seconds()
                        if age_seconds >= 0:
                            ages.append(age_seconds)
                if ages:
                    avg_heartbeat_age = round(sum(ages) / len(ages), 2)
                    max_heartbeat_age = round(max(ages), 2)

            active_runs_query = sqlalchemy.select(func.count(AgentRun.id)).where(
                AgentRun.status.in_(['running', 'claimed'])
            )
            active_runs_result = await session.execute(active_runs_query)
            active_runs = active_runs_result.scalar() or 0
            claimed_runs_query = sqlalchemy.select(func.count(AgentRun.id)).where(AgentRun.status == 'claimed')
            claimed_runs_result = await session.execute(claimed_runs_query)
            claimed_runs = claimed_runs_result.scalar() or 0

            return {
                'total_count': total_count,
                'online_count': online_count,
                'stale_count': stale_count,
                'avg_heartbeat_age_seconds': avg_heartbeat_age,
                'max_heartbeat_age_seconds': max_heartbeat_age,
                'active_runs': active_runs,
                'claimed_runs': claimed_runs,
            }

    async def get_runner_stats(
        self,
        *,
        start_time: int,
        end_time: int,
        limit: int = 50,
    ) -> list[dict[str, typing.Any]]:
        """Get runner-aggregated statistics.

        Args:
            start_time: Unix timestamp for start of window
            end_time: Unix timestamp for end of window
            limit: Maximum number of runners to return

        Returns:
            List of dicts with per-runner statistics.
        """
        from sqlalchemy import func

        start_dt = _epoch_to_datetime(start_time)
        end_dt = _epoch_to_datetime(end_time)
        limit = min(max(limit, 1), 100)

        async with self._session_factory() as session:
            # Aggregate runs by runner_id
            query = (
                sqlalchemy.select(
                    AgentRun.runner_id,
                    func.count(AgentRun.id).label('total'),
                    func.sum(
                        sqlalchemy.case((AgentRun.status.in_(['queued', 'claimed', 'running']), 1), else_=0)
                    ).label('active'),
                    func.sum(sqlalchemy.case((AgentRun.status == 'completed', 1), else_=0)).label('completed'),
                    func.sum(sqlalchemy.case((AgentRun.status.in_(['failed', 'timeout']), 1), else_=0)).label('failed'),
                )
                .where(
                    AgentRun.created_at >= start_dt,
                    AgentRun.created_at <= end_dt,
                    AgentRun.runner_id.is_not(None),
                )
                .group_by(AgentRun.runner_id)
                .order_by(func.count(AgentRun.id).desc())
                .limit(limit)
            )

            result = await session.execute(query)
            rows = result.all()

            stats = []
            for row in rows:
                runner_id = row.runner_id or 'unknown'
                total = row.total or 0
                completed = row.completed or 0
                failed = row.failed or 0
                success_rate = completed / total if total > 0 else None

                stats.append(
                    {
                        'runner_id': runner_id,
                        'runner_label': None,  # Would need to join with runner descriptors
                        'plugin_identity': None,
                        'total_runs': total,
                        'active_runs': row.active or 0,
                        'completed_runs': completed,
                        'failed_runs': failed,
                        'success_rate': round(success_rate, 4) if success_rate is not None else None,
                        'avg_duration_seconds': None,  # Would need more complex query
                    }
                )

            return stats
