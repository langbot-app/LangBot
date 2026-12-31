"""Database-independent scheduled-task repository.

All database-specific write admission and upsert details stay in this module.
Callers receive domain records and never need to inspect the active dialect.
"""

from __future__ import annotations

import contextlib
import copy
import datetime
import inspect
import typing
import uuid

import sqlalchemy as sa

from ...entity.errors.schedule import ScheduleChanged
from ...entity.persistence.schedule import (
    ScheduledTask,
    ScheduledTaskDispatchIndex,
    ScheduledTaskRun,
    ScheduledTaskRunTarget,
    ScheduledWorkspaceCounter,
)
from ...entity.persistence.workflow import Workflow
from ..datetime_utils import as_naive_utc
from ..dialect import reserve_write_lock, upsert_insert
from ..tenant_uow import TenantUnitOfWork


TERMINAL_RUN_STATUSES = frozenset({'completed', 'failed', 'skipped', 'misfired', 'cancelled', 'interrupted'})
FAILURE_BUCKETS = frozenset({'temporary_unavailable', 'permanent_invalid', 'permission_denied', 'delivery_unknown'})
_UNSET = object()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _as_dict(value: typing.Any) -> dict[str, typing.Any]:
    if isinstance(value, dict):
        return dict(value)
    if value is None:
        return {}
    raise TypeError('scheduled task values must be a mapping')


class WorkflowProjectionSuperseded(Exception):
    """A newer workflow definition now owns the schedule projection."""


class SchedulerRepository:
    """CRUD, dispatch indexing, CAS claiming and run completion in one API."""

    def __init__(self, persistence: typing.Any, *, after_commit: typing.Callable[..., typing.Any] | None = None):
        self.persistence = persistence
        self.engine = (
            persistence.get_db_engine() if callable(getattr(persistence, 'get_db_engine', None)) else persistence
        )
        self._after_commit: list[typing.Callable[..., typing.Any]] = []
        self._workflow_revision: tuple[str, str] | None = None
        if after_commit is not None:
            self._after_commit.append(after_commit)

    def register_after_commit(self, callback: typing.Callable[..., typing.Any]) -> None:
        self._after_commit.append(callback)

    def for_workflow_revision(self, workflow_uuid: str, revision: str) -> SchedulerRepository:
        """Bind a single projection without changing the shared scheduler."""
        projection = copy.copy(self)
        projection._workflow_revision = (workflow_uuid, revision)
        return projection

    @contextlib.asynccontextmanager
    async def _edit_uow(self, workspace_uuid: str):
        async with self._write_uow(workspace_uuid) as uow:
            if self._workflow_revision is not None:
                # A workflow can change after the reconciler snapshots its starts.
                # Lock the source before the task, including new and archived starts.
                workflow_uuid, expected = self._workflow_revision
                await reserve_write_lock(
                    uow, self.engine, Workflow, Workflow.workspace_uuid == workspace_uuid, sa.false()
                )
                current = await uow.execute(
                    sa.select(Workflow.config_revision)
                    .where(Workflow.workspace_uuid == workspace_uuid, Workflow.uuid == workflow_uuid)
                    .with_for_update()
                )
                if current.scalar_one_or_none() != expected:
                    raise WorkflowProjectionSuperseded
            yield uow

    async def _notify(self, task: ScheduledTask | None) -> None:
        if task is None:
            return
        for callback in self._after_commit:
            result = callback(task)
            if inspect.isawaitable(result):
                await result

    async def _lease(self, workspace_uuid: str, owner_id: str | None = None) -> dict[str, typing.Any]:
        """Register this host's lease scope, then return fields for a running row.

        Running rows share the Host execution lease: the lease tick renews them
        while this process lives and reaps them (as ``interrupted``) once it
        dies. A per-row random owner would never be renewed, so long runs would
        be reaped after one lease period while still executing.
        """
        from ...utils import execution_lease

        if callable(getattr(self.engine, 'begin', None)):
            await execution_lease.register_execution_scope(self.engine, workspace_uuid)
        lease = execution_lease.host_execution_lease()
        if owner_id:
            lease['execution_owner_id'] = owner_id
        lease['execution_lease_expires_at'] = as_naive_utc(lease['execution_lease_expires_at'])
        return lease

    def _write_uow(self, workspace_uuid: str):
        if callable(getattr(self.persistence, 'tenant_write_uow', None)):
            return self.persistence.tenant_write_uow(workspace_uuid, operation='schedule')
        return TenantUnitOfWork(self.engine, workspace_uuid)

    def execution_scope(self, workspace_uuid: str):
        """Database scope of one scheduled action; Cloud persistence rejects unscoped access."""
        if getattr(getattr(self.persistence, 'mode', None), 'value', None) == 'cloud_runtime':
            return self.persistence.tenant_scope(workspace_uuid)
        return contextlib.nullcontext()

    def _read_uow(self, workspace_uuid: str):
        if callable(getattr(self.persistence, 'tenant_uow', None)):
            return self.persistence.tenant_uow(workspace_uuid)
        return TenantUnitOfWork(self.engine, workspace_uuid)

    @staticmethod
    def _normalize_values(values: dict[str, typing.Any]) -> dict[str, typing.Any]:
        for key in (
            'run_at',
            'next_run_at',
            'last_run_at',
            'circuit_open_until',
            'created_at',
            'updated_at',
            'archived_at',
        ):
            if key in values:
                values[key] = as_naive_utc(values[key])
        return values

    @staticmethod
    def _dispatch_enabled(task: ScheduledTask) -> bool:
        return bool(
            task.enabled and task.status == 'active' and not task.manual_paused and task.next_run_at is not None
        )

    async def _sync_dispatch(self, uow: TenantUnitOfWork, task: ScheduledTask) -> None:
        enabled = self._dispatch_enabled(task)
        statement = upsert_insert(self.engine, ScheduledTaskDispatchIndex).values(
            task_uuid=task.uuid,
            workspace_uuid=task.workspace_uuid,
            enabled=enabled,
            next_run_at=as_naive_utc(task.next_run_at),
            schedule_version=task.schedule_version,
            updated_at=_now(),
        )
        statement = statement.on_conflict_do_update(
            index_elements=[ScheduledTaskDispatchIndex.task_uuid],
            set_={
                'workspace_uuid': statement.excluded.workspace_uuid,
                'enabled': statement.excluded.enabled,
                'next_run_at': statement.excluded.next_run_at,
                'schedule_version': statement.excluded.schedule_version,
                'updated_at': statement.excluded.updated_at,
            },
        )
        await uow.execute(statement)

    async def create_task(
        self,
        workspace_uuid: str,
        values: typing.Mapping[str, typing.Any] | None = None,
        *,
        before_commit=None,
        **kwargs: typing.Any,
    ) -> ScheduledTask:
        data = _as_dict(values)
        data.update(kwargs)
        data['workspace_uuid'] = workspace_uuid
        data.setdefault('uuid', str(uuid.uuid4()))
        data.setdefault('owner_type', 'user')
        data.setdefault('description', '')
        data.setdefault('enabled', True)
        data.setdefault('manual_paused', False)
        data.setdefault('status', 'active')
        data.setdefault('timezone', 'UTC')
        data.setdefault('jitter_seconds', 0)
        data.setdefault('misfire_policy', 'skip')
        data.setdefault('concurrency_policy', 'forbid')
        data.setdefault('timeout_seconds', 300)
        data.setdefault('retry_policy_json', {'max_attempts': 0})
        data.setdefault('circuit_state', 'closed')
        data.setdefault('consecutive_failures', 0)
        data.setdefault('schedule_version', 1)
        data.setdefault('recent_runs_json', [])
        self._normalize_values(data)
        async with self._edit_uow(workspace_uuid) as uow:
            if (
                self._workflow_revision is not None
                and data['owner_type'] == 'workflow'
                and data.get('owner_ref') == self._workflow_revision[0]
                and data.get('owner_key')
            ):
                # Two projections of the same revision may both have seen an empty list.
                # Recheck under the source lock without resetting a pause or the next tick.
                query = self._owner_query(workspace_uuid, 'workflow', data['owner_ref'], data['owner_key'])
                existing = (await uow.execute(query.with_for_update())).scalar_one_or_none()
                if existing is not None:
                    if existing.status == 'archived':
                        raise ScheduleChanged('Schedule was archived during projection')
                    return existing
            task = ScheduledTask(**data)
            uow.session.add(task)
            await uow.flush()
            if before_commit:
                await before_commit(uow, task)
            await self._sync_dispatch(uow, task)
        await self._notify(task)
        return task

    async def get_task(self, workspace_uuid: str, task_uuid: str) -> ScheduledTask | None:
        async with self._read_uow(workspace_uuid) as uow:
            return (
                await uow.execute(
                    sa.select(ScheduledTask).where(
                        ScheduledTask.workspace_uuid == workspace_uuid,
                        ScheduledTask.uuid == task_uuid,
                    )
                )
            ).scalar_one_or_none()

    @staticmethod
    def _owner_query(workspace_uuid: str, owner_type: str, owner_ref: str, owner_key: str):
        return sa.select(ScheduledTask).where(
            ScheduledTask.workspace_uuid == workspace_uuid,
            ScheduledTask.owner_type == owner_type,
            ScheduledTask.owner_ref == owner_ref,
            ScheduledTask.owner_key == owner_key,
        )

    async def get_task_by_owner_key(
        self, workspace_uuid: str, owner_type: str, owner_ref: str, owner_key: str
    ) -> ScheduledTask | None:
        async with self._read_uow(workspace_uuid) as uow:
            query = self._owner_query(workspace_uuid, owner_type, owner_ref, owner_key)
            return (await uow.execute(query)).scalar_one_or_none()

    async def list_tasks(self, workspace_uuid: str, *, include_archived: bool = False) -> list[ScheduledTask]:
        async with self._read_uow(workspace_uuid) as uow:
            statement = sa.select(ScheduledTask).where(ScheduledTask.workspace_uuid == workspace_uuid)
            if not include_archived:
                statement = statement.where(ScheduledTask.status != 'archived')
            return list((await uow.execute(statement.order_by(ScheduledTask.updated_at.desc()))).scalars())

    async def _locked_task(self, uow, workspace_uuid, task_uuid, expected_version=None):
        # SQLite ignores FOR UPDATE. Reserve its writer without changing the task or its revision.
        await reserve_write_lock(
            uow, self.engine, ScheduledTask, ScheduledTask.workspace_uuid == workspace_uuid, sa.false()
        )
        task = (
            await uow.execute(
                sa.select(ScheduledTask)
                .where(ScheduledTask.workspace_uuid == workspace_uuid, ScheduledTask.uuid == task_uuid)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if task is not None and expected_version is not None and task.schedule_version != expected_version:
            raise ScheduleChanged('Schedule changed during editing')
        return task

    async def update_task(
        self,
        workspace_uuid: str,
        task_uuid: str,
        values: typing.Mapping[str, typing.Any] | None = None,
        *,
        before_commit=None,
        expected_version=None,
        **kwargs: typing.Any,
    ) -> ScheduledTask | None:
        changes = _as_dict(values)
        changes.update(kwargs)
        changes.pop('workspace_uuid', None)
        self._normalize_values(changes)
        async with self._edit_uow(workspace_uuid) as uow:
            task = await self._locked_task(uow, workspace_uuid, task_uuid, expected_version)
            if task is None:
                return None
            # Only reconciliation can re-project a removed workflow start node.
            if (
                task.status == 'archived'
                and changes.get('status') != 'archived'
                and not (task.owner_type == 'workflow' and 'source_revision' in changes)
            ):
                raise ValueError('archived schedules cannot be modified')
            await self._apply_update(uow, task, changes, before_commit)
        await self._notify(task)
        return task

    async def _apply_update(self, uow, task, changes, before_commit):
        for key, value in changes.items():
            if key not in {'uuid', 'created_at'}:
                setattr(task, key, value)
        task.schedule_version += 1
        task.updated_at = _now()
        if before_commit:
            await before_commit(uow, task)
        await uow.flush()
        await self._sync_dispatch(uow, task)

    async def pause_task(self, workspace_uuid: str, task_uuid: str) -> ScheduledTask | None:
        return await self.update_task(workspace_uuid, task_uuid, manual_paused=True, status='paused', next_run_at=None)

    async def retire_workflow_occurrences(self, uow, workspace_uuid, workflow_uuid, starts):
        """Invalidate old one-shot versions before a concurrent resume can override a source edit."""
        result = await uow.execute(
            sa.select(ScheduledTask)
            .where(
                ScheduledTask.workspace_uuid == workspace_uuid,
                ScheduledTask.owner_type == 'workflow',
                ScheduledTask.owner_ref == workflow_uuid,
                ScheduledTask.owner_key.in_(starts),
                ScheduledTask.schedule_type == 'once',
                ScheduledTask.status != 'archived',
            )
            .order_by(ScheduledTask.uuid)
            .with_for_update()
        )
        rows = result.scalars().all()
        # The normal projection reuses the identity and any manual pause.
        changes = dict(self._archive('workflow_start_deleted'), user_overridden_schedule=False)
        for task in rows:
            await self._apply_update(uow, task, changes, None)

        async def notify():
            for task in rows:
                await self._notify(task)

        return notify

    async def resume_task(
        self,
        workspace_uuid: str,
        task_uuid: str,
        *,
        next_run_at: datetime.datetime | None = None,
        run_at: datetime.datetime | None | object = _UNSET,
        expected_version: int | None = None,
    ) -> ScheduledTask | None:
        values: dict[str, typing.Any] = {
            'manual_paused': False,
            'status': 'active',
            # A once task that fired (or a completed bounded task) was disabled by
            # _finish_task_if_exhausted; resuming it must make it dispatchable.
            'enabled': True,
            'next_run_at': next_run_at,
        }
        if run_at is not _UNSET:
            values['run_at'] = run_at

        async def mark_resume(_, task):
            if task.owner_type == 'workflow' and task.schedule_type == 'once' and run_at is not _UNSET:
                task.user_overridden_schedule = True

        return await self.update_task(
            workspace_uuid, task_uuid, values, expected_version=expected_version, before_commit=mark_resume
        )

    @staticmethod
    def _archive(reason):
        return dict(status='archived', enabled=False, next_run_at=None, archive_reason=reason, archived_at=_now())

    async def archive_task(
        self, workspace_uuid: str, task_uuid: str, *, reason: str = 'user_archived', before_commit=None
    ) -> ScheduledTask | None:
        return await self.update_task(workspace_uuid, task_uuid, self._archive(reason), before_commit=before_commit)

    async def archive_plugin_tasks(
        self,
        uow: TenantUnitOfWork,
        workspace_uuid: str,
        installation_uuid: str,
        *,
        creator: str,
        dependent,
        before_commit,
    ) -> typing.Callable[[], typing.Awaitable[None]] | None:
        """Retire installation-owned tasks and dependent user tasks atomically."""
        result = await uow.execute(
            sa.select(ScheduledTask)
            .where(
                ScheduledTask.workspace_uuid == workspace_uuid,
                sa.or_(
                    sa.and_(ScheduledTask.owner_type == 'plugin', ScheduledTask.owner_ref == installation_uuid),
                    sa.and_(ScheduledTask.owner_type == 'user', ScheduledTask.created_by == creator),
                ),
                ScheduledTask.status != 'archived',
            )
            .order_by(ScheduledTask.uuid)
            .with_for_update()
        )
        rows = [task for task in result.scalars() if task.owner_type == 'plugin' or dependent(task)]
        changes = self._archive('plugin_uninstalled')
        for task in rows:
            await self._apply_update(uow, task, changes, before_commit)

        async def notify():
            for task in rows:
                await self._notify(task)

        return notify if rows else None

    async def delete_task(self, workspace_uuid: str, task_uuid: str, *, before_commit=None) -> bool:
        async with self._write_uow(workspace_uuid) as uow:
            task = await self._locked_task(uow, workspace_uuid, task_uuid)
            if task is None:
                return False
            if before_commit:
                await before_commit(uow, task)
            await uow.execute(
                sa.delete(ScheduledTaskDispatchIndex).where(
                    ScheduledTaskDispatchIndex.workspace_uuid == workspace_uuid,
                    ScheduledTaskDispatchIndex.task_uuid == task_uuid,
                )
            )
            result = await uow.execute(
                sa.delete(ScheduledTask).where(
                    ScheduledTask.workspace_uuid == workspace_uuid, ScheduledTask.uuid == task_uuid
                )
            )
            # ``SchedulerEngine.on_task_changed`` treats a disabled task with
            # no next occurrence as a removal. Keep that snapshot available
            # after the row is deleted so the timing wheel drops stale work.
            task.enabled = False
            task.status = 'archived'
            task.manual_paused = True
            task.next_run_at = None
            task.schedule_version += 1
        await self._notify(task)
        return bool(result.rowcount)

    async def horizon_scan(
        self, horizon_utc: datetime.datetime, *, limit: int | None = None
    ) -> list[dict[str, typing.Any]]:
        index = ScheduledTaskDispatchIndex
        query = (
            sa.select(index)
            .where(index.enabled.is_(True), index.next_run_at <= as_naive_utc(horizon_utc))
            .order_by(index.next_run_at, index.task_uuid)
        )
        rows = []
        cursor = None
        async with self.engine.connect() as connection:
            while limit is None or len(rows) < limit:
                size = 1000 if limit is None else min(1000, limit - len(rows))
                page = query
                if cursor is not None:
                    page = page.where(sa.tuple_(index.next_run_at, index.task_uuid) > cursor)
                result = await connection.execute(page.limit(size))
                batch = result.mappings().all()
                rows.extend(dict(row) for row in batch)
                if len(batch) < size:
                    break
                cursor = (batch[-1]['next_run_at'], batch[-1]['task_uuid'])
        return rows

    async def list_due_retries(self, now: datetime.datetime) -> list[tuple[str, str, str]]:
        # Even an exhausted one-shot has a dispatch row. Read its run ledger under tenant RLS.
        async with self.engine.connect() as connection:
            workspaces = (
                (await connection.execute(sa.select(ScheduledTaskDispatchIndex.workspace_uuid).distinct()))
                .scalars()
                .all()
            )
        retries = []
        for workspace_uuid in workspaces:
            async with self._read_uow(workspace_uuid) as uow:
                result = await uow.execute(
                    sa.select(ScheduledTaskRun.task_uuid, ScheduledTaskRun.uuid)
                    .where(
                        ScheduledTaskRun.workspace_uuid == workspace_uuid,
                        ScheduledTaskRun.status == 'retry_scheduled',
                        ScheduledTaskRun.scheduled_for <= as_naive_utc(now),
                    )
                    .order_by(ScheduledTaskRun.scheduled_for, ScheduledTaskRun.uuid)
                )
                retries.extend((workspace_uuid, task_uuid, run_uuid) for task_uuid, run_uuid in result)
        return retries

    async def _counter(self, uow: TenantUnitOfWork, workspace_uuid: str) -> ScheduledWorkspaceCounter:
        counter = (
            await uow.execute(
                sa.select(ScheduledWorkspaceCounter)
                .where(ScheduledWorkspaceCounter.workspace_uuid == workspace_uuid)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if counter is None:
            statement = (
                upsert_insert(self.engine, ScheduledWorkspaceCounter)
                .values(workspace_uuid=workspace_uuid, running_count=0, updated_at=_now())
                .on_conflict_do_nothing(index_elements=[ScheduledWorkspaceCounter.workspace_uuid])
            )
            await uow.execute(statement)
            counter = (
                await uow.execute(
                    sa.select(ScheduledWorkspaceCounter)
                    .where(ScheduledWorkspaceCounter.workspace_uuid == workspace_uuid)
                    .with_for_update()
                )
            ).scalar_one()
        return counter

    @staticmethod
    def _next_due(task: ScheduledTask, due: datetime.datetime) -> datetime.datetime | None:
        if task.remaining_runs is not None and task.remaining_runs <= 1:
            return None
        if task.schedule_type == 'interval' and task.interval_seconds:
            return due + datetime.timedelta(seconds=task.interval_seconds)
        if task.schedule_type == 'once':
            return None
        # Cron parsing belongs to the scheduler kernel. Keep the repository's
        # ledger safe when a caller has not supplied the calculated next value.
        return due + datetime.timedelta(minutes=1)

    @staticmethod
    def _next_due_after_misfire(task: ScheduledTask, now: datetime.datetime) -> datetime.datetime | None:
        if task.remaining_runs is not None and task.remaining_runs <= 1:
            return None
        if task.schedule_type == 'interval' and task.interval_seconds:
            return now + datetime.timedelta(seconds=task.interval_seconds)
        if task.schedule_type == 'once':
            return None
        # The parser owns full cron semantics.  This conservative minute
        # advance keeps a skipped occurrence out of the past until the engine
        # supplies the next calculated cron value on the following horizon.
        return now + datetime.timedelta(minutes=1)

    @staticmethod
    def _finish_task_if_exhausted(task: ScheduledTask, next_due: datetime.datetime | None) -> None:
        task.next_run_at = next_due
        if next_due is None:
            task.status = 'completed'
            task.enabled = False

    @staticmethod
    def _summary(run: ScheduledTaskRun) -> dict[str, typing.Any]:
        return {
            'run_uuid': run.uuid,
            'status': run.status,
            'scheduled_for': run.scheduled_for.isoformat(),
            'finished_at': run.finished_at.isoformat() if run.finished_at else None,
        }

    @staticmethod
    def _push_summary(task: ScheduledTask, summary: dict[str, typing.Any]) -> None:
        history = list(task.recent_runs_json or [])
        history = [item for item in history if item.get('run_uuid') != summary.get('run_uuid')]
        task.recent_runs_json = [*history, summary][-5:]

    async def _insert_skipped(
        self,
        uow: TenantUnitOfWork,
        task: ScheduledTask,
        due: datetime.datetime,
        occurrence_key: str,
        reason: str,
        now: datetime.datetime,
        *,
        next_due_override: datetime.datetime | None | object = _UNSET,
        status: str = 'skipped',
        error_bucket: str = 'skipped',
    ) -> ScheduledTaskRun:
        if next_due_override is _UNSET:
            next_due = self._next_due(task, due)
        else:
            next_due = next_due_override
        run = ScheduledTaskRun(
            uuid=str(uuid.uuid4()),
            workspace_uuid=task.workspace_uuid,
            task_uuid=task.uuid,
            occurrence_key=occurrence_key,
            trigger_source='schedule',
            scheduled_for=due,
            status=status,
            status_reason=reason,
            error_bucket=error_bucket,
            attempt=1,
            created_at=now,
            finished_at=now,
        )
        uow.session.add(run)
        self._finish_task_if_exhausted(task, next_due)
        # Admission/circuit/concurrency skips do not consume an occurrence.
        # A misfire is a consumed occurrence because its grace window expired.
        if status != 'skipped' and task.remaining_runs is not None:
            task.remaining_runs = max(task.remaining_runs - 1, 0)
        task.updated_at = now
        task.last_run_at = due
        task.last_run_status = status
        self._push_summary(task, self._summary(run))
        await uow.flush()
        await self._sync_dispatch(uow, task)
        return run

    async def claim_due(
        self,
        workspace_uuid: str,
        task_uuid: str,
        schedule_version: int,
        due_utc: datetime.datetime,
        *,
        execution_owner_id: str | None = None,
        max_concurrent_runs: int = 5,
        occurrence_key: str | None = None,
        now: datetime.datetime | None = None,
        next_run_at: datetime.datetime | None | object = _UNSET,
        misfire_grace_seconds: int = 60,
    ) -> ScheduledTaskRun | None:
        due_utc = as_naive_utc(due_utc)
        now = as_naive_utc(now or _now())
        occurrence_key = occurrence_key or f'sched:{due_utc.isoformat()}'
        lease = await self._lease(workspace_uuid, execution_owner_id)
        async with self._write_uow(workspace_uuid) as uow:
            # The version change is the claim. SQLite takes its writer lock on this
            # statement, and a concurrent PostgreSQL claimant must still match the version.
            task = (
                await uow.execute(
                    sa.update(ScheduledTask)
                    .where(
                        ScheduledTask.workspace_uuid == workspace_uuid,
                        ScheduledTask.uuid == task_uuid,
                        ScheduledTask.enabled.is_(True),
                        ScheduledTask.status == 'active',
                        ScheduledTask.manual_paused.is_(False),
                        ScheduledTask.schedule_version == schedule_version,
                        ScheduledTask.next_run_at == due_utc,
                        ~sa.exists().where(
                            ScheduledTaskRun.workspace_uuid == workspace_uuid,
                            ScheduledTaskRun.task_uuid == task_uuid,
                            ScheduledTaskRun.occurrence_key == occurrence_key,
                        ),
                    )
                    .values(schedule_version=ScheduledTask.schedule_version + 1, updated_at=ScheduledTask.updated_at)
                    .returning(ScheduledTask)
                )
            ).scalar_one_or_none()
            if task is None:
                return None
            if (
                task.misfire_policy == 'skip'
                and misfire_grace_seconds >= 0
                and (now - due_utc).total_seconds() > misfire_grace_seconds
            ):
                return await self._insert_skipped(
                    uow,
                    task,
                    due_utc,
                    occurrence_key,
                    'misfire_grace_exceeded',
                    now,
                    next_due_override=(
                        self._next_due_after_misfire(task, now) if next_run_at is _UNSET else next_run_at
                    ),
                    status='misfired',
                    error_bucket='skipped',
                )
            if task.circuit_state == 'open' and task.circuit_open_until and task.circuit_open_until > now:
                return await self._insert_skipped(
                    uow,
                    task,
                    due_utc,
                    occurrence_key,
                    'circuit_open',
                    now,
                    next_due_override=(self._next_due(task, due_utc) if next_run_at is _UNSET else next_run_at),
                )
            if task.circuit_state == 'open' and task.circuit_open_until and task.circuit_open_until <= now:
                task.circuit_state = 'half_open'
            if task.concurrency_policy == 'forbid':
                active = (
                    await uow.execute(
                        sa.select(sa.func.count())
                        .select_from(ScheduledTaskRun)
                        .where(
                            ScheduledTaskRun.workspace_uuid == workspace_uuid,
                            ScheduledTaskRun.task_uuid == task.uuid,
                            ScheduledTaskRun.status == 'running',
                        )
                    )
                ).scalar_one()
                if active:
                    return await self._insert_skipped(
                        uow,
                        task,
                        due_utc,
                        occurrence_key,
                        'task_concurrency_limit',
                        now,
                        next_due_override=(self._next_due(task, due_utc) if next_run_at is _UNSET else next_run_at),
                    )
            counter = await self._counter(uow, workspace_uuid)
            if counter.running_count >= max(1, max_concurrent_runs):
                return await self._insert_skipped(
                    uow,
                    task,
                    due_utc,
                    occurrence_key,
                    'workspace_concurrency_limit',
                    now,
                    next_due_override=(self._next_due(task, due_utc) if next_run_at is _UNSET else next_run_at),
                )
            next_due = (
                as_naive_utc(next_run_at)
                if next_run_at is not _UNSET and next_run_at is not None
                else None
                if next_run_at is None
                else self._next_due(task, due_utc)
            )
            run = ScheduledTaskRun(
                uuid=str(uuid.uuid4()),
                workspace_uuid=workspace_uuid,
                task_uuid=task.uuid,
                occurrence_key=occurrence_key,
                trigger_source='schedule',
                scheduled_for=due_utc,
                started_at=now,
                status='running',
                attempt=1,
                **lease,
                created_at=now,
            )
            counter.running_count += 1
            counter.updated_at = now
            self._finish_task_if_exhausted(task, next_due)
            if task.remaining_runs is not None:
                task.remaining_runs = max(task.remaining_runs - 1, 0)
            task.updated_at = now
            task.last_run_at = due_utc
            task.last_run_status = 'running'
            self._push_summary(task, self._summary(run))
            uow.session.add(run)
            await uow.flush()
            await self._sync_dispatch(uow, task)
        await self._notify(task)
        return run

    claim = claim_due

    @staticmethod
    async def bind_agent_run(attempt, session, run) -> None:
        """Claim one live attempt in the same transaction that creates the agent ledger."""
        linked = await session.scalar(
            sa.update(ScheduledTaskRun)
            .where(
                ScheduledTaskRun.uuid == attempt.run_uuid,
                ScheduledTaskRun.workspace_uuid == attempt.workspace_uuid,
                ScheduledTaskRun.workspace_uuid == run.workspace_id,
                ScheduledTaskRun.task_uuid == attempt.task_uuid,
                ScheduledTaskRun.attempt == attempt.attempt,
                ScheduledTaskRun.status == 'running',
                ScheduledTaskRun.execution_owner_id == run.execution_owner_id,
                ScheduledTaskRun.execution_lease_expires_at > _now(),
                ScheduledTaskRun.agent_run_id.is_(None),
            )
            .values(agent_run_id=run.run_id)
            .returning(ScheduledTaskRun.uuid)
        )
        if linked is None:
            raise RuntimeError('Scheduled attempt is no longer available')

    async def _locked_run(self, uow, workspace_uuid, run_uuid, *conditions):
        # SQLite ignores FOR UPDATE. Take its writer reservation before deciding
        # which finalizer owns the status change and the running-count decrement.
        run = ScheduledTaskRun
        await reserve_write_lock(uow, self.engine, run, run.workspace_uuid == workspace_uuid, sa.false())
        result = await uow.execute(
            sa.select(run)
            .where(run.workspace_uuid == workspace_uuid, run.uuid == run_uuid, *conditions)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def complete_run(
        self,
        workspace_uuid: str,
        run_uuid: str,
        status: str,
        *,
        error_bucket: str | None = None,
        status_reason: str | None = None,
        result_summary: str | None = None,
        agent_run_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        finished_at: datetime.datetime | None = None,
    ) -> ScheduledTaskRun | None:
        if status not in TERMINAL_RUN_STATUSES:
            raise ValueError(f'unsupported terminal scheduled run status: {status}')
        finished_at = as_naive_utc(finished_at or _now())
        async with self._write_uow(workspace_uuid) as uow:
            run = await self._locked_run(uow, workspace_uuid, run_uuid)
            if run is None:
                return None
            # A rejected second claimant cannot finish the winning attempt or trigger retries.
            # Only a scheduler timeout or shutdown can close a linked run without its ID.
            applied = run.status == 'running' and (
                run.agent_run_id is None
                or run.agent_run_id == agent_run_id
                or (agent_run_id is None and error_bucket == 'delivery_unknown')
            )
            setattr(run, '_completion_applied', applied)
            if not applied:
                return run
            run.status = status
            run.error_bucket = error_bucket
            run.status_reason = status_reason
            run.result_summary = result_summary
            # Legacy and conversation executors only report their run ID at completion.
            if run.agent_run_id is None:
                run.agent_run_id = agent_run_id
            run.error_code = error_code
            run.error_message = error_message
            run.finished_at = finished_at
            counter = await self._counter(uow, workspace_uuid)
            counter.running_count = max(counter.running_count - 1, 0)
            counter.updated_at = finished_at
            task = (
                await uow.execute(
                    sa.select(ScheduledTask)
                    .where(ScheduledTask.workspace_uuid == workspace_uuid, ScheduledTask.uuid == run.task_uuid)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if task is not None:
                task.last_run_status = status
                task.last_run_at = run.scheduled_for
                if status == 'completed':
                    task.consecutive_failures = 0
                    task.circuit_state = 'closed'
                    task.circuit_open_until = None
                elif status in {'failed', 'interrupted'}:
                    previous_state = task.circuit_state
                    task.consecutive_failures += 1
                    if task.circuit_state == 'half_open' or task.consecutive_failures >= 5:
                        task.circuit_state = 'open'
                        task.circuit_open_until = finished_at + datetime.timedelta(minutes=5)
                        if previous_state != 'open':
                            setattr(run, '_circuit_opened', True)
                            setattr(run, 'circuit_opened', True)
                self._push_summary(task, self._summary(run))
                task.updated_at = finished_at
                await self._sync_dispatch(uow, task)
            await uow.flush()
        return run

    async def schedule_retry(
        self,
        workspace_uuid: str,
        task_uuid: str,
        *,
        scheduled_for: datetime.datetime,
        attempt: int,
        occurrence_key: str,
        trigger_source: str = 'retry',
    ) -> ScheduledTaskRun | None:
        """Persist a delayed retry without changing the primary task cursor."""
        now = _now()
        scheduled_for = as_naive_utc(scheduled_for)
        async with self._write_uow(workspace_uuid) as uow:
            task = (
                await uow.execute(
                    sa.select(ScheduledTask).where(
                        ScheduledTask.workspace_uuid == workspace_uuid,
                        ScheduledTask.uuid == task_uuid,
                    )
                )
            ).scalar_one_or_none()
            if task is None:
                return None
            existing = (
                await uow.execute(
                    sa.select(ScheduledTaskRun).where(
                        ScheduledTaskRun.task_uuid == task_uuid,
                        ScheduledTaskRun.occurrence_key == occurrence_key,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing
            run = ScheduledTaskRun(
                uuid=str(uuid.uuid4()),
                workspace_uuid=workspace_uuid,
                task_uuid=task_uuid,
                occurrence_key=occurrence_key,
                trigger_source=trigger_source,
                scheduled_for=scheduled_for,
                status='retry_scheduled',
                attempt=attempt,
                created_at=now,
            )
            uow.session.add(run)
            await uow.flush()
            return run

    async def claim_retry(self, workspace_uuid: str, run_uuid: str) -> ScheduledTaskRun | None:
        now = _now()
        lease = await self._lease(workspace_uuid)
        async with self._write_uow(workspace_uuid) as uow:
            pending = (
                await uow.execute(
                    sa.select(ScheduledTaskRun.task_uuid).where(
                        ScheduledTaskRun.workspace_uuid == workspace_uuid,
                        ScheduledTaskRun.uuid == run_uuid,
                        ScheduledTaskRun.status == 'retry_scheduled',
                    )
                )
            ).scalar_one_or_none()
            if pending is None:
                return None
            task = await self._locked_task(uow, workspace_uuid, pending)
            # A finished once/bounded task is disabled as ``completed`` but its
            # last occurrence may still retry; a user stop must not.
            stopped = task is None or task.manual_paused or task.status in {'archived', 'paused'}
            if not stopped and not task.enabled and task.status != 'completed':
                stopped = True
            if stopped:
                # Paused, archived or deleted after the failure: the retry is
                # dropped instead of running a snapshot the user stopped.
                await uow.execute(
                    sa.update(ScheduledTaskRun)
                    .where(
                        ScheduledTaskRun.workspace_uuid == workspace_uuid,
                        ScheduledTaskRun.uuid == run_uuid,
                        ScheduledTaskRun.status == 'retry_scheduled',
                    )
                    .values(status='skipped', error_bucket='skipped', status_reason='task_not_active', finished_at=now)
                )
                return None
            run = (
                await uow.execute(
                    sa.update(ScheduledTaskRun)
                    .where(
                        ScheduledTaskRun.workspace_uuid == workspace_uuid,
                        ScheduledTaskRun.uuid == run_uuid,
                        ScheduledTaskRun.status == 'retry_scheduled',
                    )
                    .values(
                        status='running',
                        started_at=now,
                        **lease,
                    )
                    .returning(ScheduledTaskRun)
                )
            ).scalar_one_or_none()
            if run is None:
                return None
            counter = await self._counter(uow, workspace_uuid)
            counter.running_count += 1
            counter.updated_at = now
            await uow.flush()
            return run

    async def trigger_task(
        self,
        workspace_uuid: str,
        task_uuid: str,
        *,
        occurrence_key: str | None = None,
        expected_version: int | None = None,
    ) -> ScheduledTaskRun | None:
        """Create a manually-triggered run using the same CAS safeguards."""
        occurrence_key = occurrence_key or f'manual:{uuid.uuid4()}'
        now = _now()
        lease = await self._lease(workspace_uuid)
        async with self._write_uow(workspace_uuid) as uow:
            task = await self._locked_task(uow, workspace_uuid, task_uuid, expected_version)
            if task is None:
                return None
            existing = (
                await uow.execute(
                    sa.select(ScheduledTaskRun).where(
                        ScheduledTaskRun.workspace_uuid == workspace_uuid,
                        ScheduledTaskRun.task_uuid == task_uuid,
                        ScheduledTaskRun.occurrence_key == occurrence_key,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                # A running receipt belongs to the original dispatcher even before ledger creation.
                existing._replayed = True
                return existing
            # Closing a task blocks new work, but its retained receipts can still be replayed.
            if task.status == 'archived' or not task.enabled:
                return None
            counter = await self._counter(uow, workspace_uuid)
            if counter.running_count >= 5:
                task.schedule_version += 1
                skipped = await self._insert_skipped(
                    uow,
                    task,
                    now,
                    occurrence_key,
                    'workspace_concurrency_limit',
                    now,
                    next_due_override=task.next_run_at,
                )
                skipped.trigger_source = 'manual'
                run = None
            else:
                skipped = None
                run = ScheduledTaskRun(
                    uuid=str(uuid.uuid4()),
                    workspace_uuid=workspace_uuid,
                    task_uuid=task_uuid,
                    occurrence_key=occurrence_key,
                    trigger_source='manual',
                    scheduled_for=now,
                    started_at=now,
                    status='running',
                    **lease,
                    created_at=now,
                )
                counter.running_count += 1
                counter.updated_at = now
                uow.session.add(run)
            await uow.flush()
        if skipped is not None:
            # The skip bumped schedule_version; the wheel must reload the
            # pending occurrence or its versioned claim would silently fail.
            await self._notify(task)
            return skipped
        return run

    async def create_run_targets(
        self,
        workspace_uuid: str,
        run_uuid: str,
        targets: typing.Iterable[typing.Mapping[str, typing.Any]],
    ) -> list[ScheduledTaskRunTarget]:
        """Insert the target rows for one fan-out run idempotently."""

        rows: list[ScheduledTaskRunTarget] = []
        async with self._write_uow(workspace_uuid) as uow:
            for index, values in enumerate(targets):
                data = _as_dict(values)
                data.setdefault('target_index', index)
                data['workspace_uuid'] = workspace_uuid
                data['run_uuid'] = run_uuid
                existing = (
                    await uow.execute(
                        sa.select(ScheduledTaskRunTarget).where(
                            ScheduledTaskRunTarget.workspace_uuid == workspace_uuid,
                            ScheduledTaskRunTarget.run_uuid == run_uuid,
                            ScheduledTaskRunTarget.target_index == int(data['target_index']),
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    existing = ScheduledTaskRunTarget(**data)
                    uow.session.add(existing)
                rows.append(existing)
            await uow.flush()
        return rows

    async def list_run_targets(self, workspace_uuid: str, run_uuid: str) -> list[ScheduledTaskRunTarget]:
        async with self._read_uow(workspace_uuid) as uow:
            result = await uow.execute(
                sa.select(ScheduledTaskRunTarget)
                .where(
                    ScheduledTaskRunTarget.workspace_uuid == workspace_uuid,
                    ScheduledTaskRunTarget.run_uuid == run_uuid,
                )
                .order_by(ScheduledTaskRunTarget.target_index)
            )
            return list(result.scalars())

    async def get_run(self, workspace_uuid: str, task_uuid: str, run_uuid: str) -> ScheduledTaskRun | None:
        async with self._read_uow(workspace_uuid) as uow:
            result = await uow.execute(
                sa.select(ScheduledTaskRun).where(
                    ScheduledTaskRun.workspace_uuid == workspace_uuid,
                    ScheduledTaskRun.task_uuid == task_uuid,
                    ScheduledTaskRun.uuid == run_uuid,
                )
            )
            return result.scalar_one_or_none()

    async def list_runs(self, workspace_uuid: str, task_uuid: str, *, limit: int = 50) -> list[ScheduledTaskRun]:
        async with self._read_uow(workspace_uuid) as uow:
            result = await uow.execute(
                sa.select(ScheduledTaskRun)
                .where(
                    ScheduledTaskRun.workspace_uuid == workspace_uuid,
                    ScheduledTaskRun.task_uuid == task_uuid,
                )
                .order_by(ScheduledTaskRun.created_at.desc())
                .limit(max(1, min(limit, 1000)))
            )
            runs = list(result.scalars())
            if not runs:
                return runs
            targets_result = await uow.execute(
                sa.select(ScheduledTaskRunTarget)
                .where(
                    ScheduledTaskRunTarget.workspace_uuid == workspace_uuid,
                    ScheduledTaskRunTarget.run_uuid.in_([run.uuid for run in runs]),
                )
                .order_by(ScheduledTaskRunTarget.run_uuid, ScheduledTaskRunTarget.target_index)
            )
            targets_by_run: dict[str, list[ScheduledTaskRunTarget]] = {}
            for target in targets_result.scalars():
                targets_by_run.setdefault(target.run_uuid, []).append(target)
            for run in runs:
                setattr(run, 'targets', targets_by_run.get(run.uuid, []))
            return runs

    async def cancel_run(self, workspace_uuid: str, task_uuid: str, run_uuid: str) -> ScheduledTaskRun | None:
        async with self._write_uow(workspace_uuid) as uow:
            run = await self._locked_run(
                uow,
                workspace_uuid,
                run_uuid,
                ScheduledTaskRun.task_uuid == task_uuid,
                ScheduledTaskRun.status == 'running',
            )
            if run is None:
                return None
            run.status = 'cancelled'
            run.status_reason = 'user_cancelled'
            run.finished_at = _now()
            counter = await self._counter(uow, workspace_uuid)
            counter.running_count = max(counter.running_count - 1, 0)
            counter.updated_at = run.finished_at
            await uow.flush()
            return run

    async def record_target(
        self, workspace_uuid: str, run_uuid: str, target_index: int, **values: typing.Any
    ) -> ScheduledTaskRunTarget:
        self._normalize_values(values)
        async with self._write_uow(workspace_uuid) as uow:
            target = (
                await uow.execute(
                    sa.select(ScheduledTaskRunTarget)
                    .where(
                        ScheduledTaskRunTarget.workspace_uuid == workspace_uuid,
                        ScheduledTaskRunTarget.run_uuid == run_uuid,
                        ScheduledTaskRunTarget.target_index == target_index,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if target is None:
                target = ScheduledTaskRunTarget(
                    uuid=str(uuid.uuid4()), workspace_uuid=workspace_uuid, run_uuid=run_uuid, target_index=target_index
                )
                uow.session.add(target)
            for key, value in values.items():
                if key not in {'uuid', 'workspace_uuid', 'run_uuid', 'target_index'}:
                    setattr(target, key, value)
            await uow.flush()
            return target

    async def cleanup_terminal_runs(
        self, workspace_uuid: str, cutoff: datetime.datetime, *, batch_size: int = 1000
    ) -> int:
        cutoff = as_naive_utc(cutoff)
        async with self._write_uow(workspace_uuid) as uow:
            ids = (
                (
                    await uow.execute(
                        sa.select(ScheduledTaskRun.uuid)
                        .where(
                            ScheduledTaskRun.workspace_uuid == workspace_uuid,
                            ScheduledTaskRun.status.in_(TERMINAL_RUN_STATUSES),
                            ScheduledTaskRun.finished_at < cutoff,
                        )
                        .order_by(ScheduledTaskRun.finished_at)
                        .limit(batch_size)
                    )
                )
                .scalars()
                .all()
            )
            if not ids:
                return 0
            result = await uow.execute(sa.delete(ScheduledTaskRun).where(ScheduledTaskRun.uuid.in_(ids)))
            return int(result.rowcount or 0)

    async def reconcile_workspace_counter(self, workspace_uuid: str) -> int:
        async with self._write_uow(workspace_uuid) as uow:
            counter = await self._counter(uow, workspace_uuid)
            running_count = (
                await uow.execute(
                    sa.select(sa.func.count())
                    .select_from(ScheduledTaskRun)
                    .where(
                        ScheduledTaskRun.workspace_uuid == workspace_uuid,
                        ScheduledTaskRun.status == 'running',
                    )
                )
            ).scalar_one()
            counter.running_count = int(running_count)
            counter.updated_at = _now()
            return counter.running_count
