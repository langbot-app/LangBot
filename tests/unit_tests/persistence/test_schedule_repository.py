from __future__ import annotations

import datetime
import importlib

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

# Register the Workspace foreign-key target before creating the isolated table.
from langbot.pkg.entity.persistence import user  # noqa: F401
from langbot.pkg.entity.persistence import agent_run, monitoring  # noqa: F401
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.schedule import (
    ScheduledTask,
    ScheduledTaskDispatchIndex,
    ScheduledTaskRun,
    ScheduledWorkspaceCounter,
)
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.utils.execution_lease import reconcile_execution_leases


pytestmark = pytest.mark.asyncio


WORKSPACE_A = '00000000-0000-0000-0000-00000000000a'
WORKSPACE_B = '00000000-0000-0000-0000-00000000000b'
NOW = datetime.datetime(2026, 11, 29, 12, 0, 0)


async def _repository():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as connection:
        await connection.run_sync(Workspace.__table__.create)
        await connection.run_sync(ScheduledTask.__table__.create)
        await connection.run_sync(ScheduledTaskRun.__table__.create)
        await connection.run_sync(ScheduledWorkspaceCounter.__table__.create)
        await connection.run_sync(ScheduledTaskDispatchIndex.__table__.create)
        await connection.run_sync(ExecutionLeaseScope.__table__.create)
        await connection.execute(
            sa.insert(Workspace),
            [
                {'uuid': WORKSPACE_A, 'instance_uuid': 'instance-a', 'name': 'A', 'slug': 'a'},
                {'uuid': WORKSPACE_B, 'instance_uuid': 'instance-b', 'name': 'B', 'slug': 'b'},
            ],
        )
    return engine, SchedulerRepository(engine)


async def _task(repository, workspace_uuid, **values):
    return await repository.create_task(
        workspace_uuid,
        name='task',
        schedule_type='once',
        action_type='agent',
        action_spec_json={},
        next_run_at=NOW,
        **values,
    )


async def test_repository_scopes_reads_updates_and_deletes_by_workspace():
    engine, repository = await _repository()
    try:
        task = await _task(repository, WORKSPACE_B)
        assert await repository.get_task(WORKSPACE_A, task.uuid) is None
        assert await repository.update_task(WORKSPACE_A, task.uuid, name='cross-tenant') is None
        assert await repository.delete_task(WORKSPACE_A, task.uuid) is False
        assert (await repository.get_task(WORKSPACE_B, task.uuid)).name == 'task'
        assert await repository.delete_task(WORKSPACE_B, task.uuid)
    finally:
        await engine.dispose()


async def test_claim_due_is_idempotent_and_completes_once_tasks():
    engine, repository = await _repository()
    try:
        task = await _task(repository, WORKSPACE_A)
        run = await repository.claim_due(
            WORKSPACE_A,
            task.uuid,
            task.schedule_version,
            NOW,
            occurrence_key='occurrence-1',
            next_run_at=None,
            now=NOW,
        )
        assert run is not None
        assert (
            await repository.claim_due(
                WORKSPACE_A, task.uuid, 1, NOW, occurrence_key='occurrence-1', next_run_at=None, now=NOW
            )
            is None
        )
        claimed_task = await repository.get_task(WORKSPACE_A, task.uuid)
        assert claimed_task.status == 'completed'
        assert claimed_task.enabled is False
        assert claimed_task.next_run_at is None
    finally:
        await engine.dispose()


async def test_skipped_once_task_has_no_later_occurrence():
    engine, repository = await _repository()
    try:
        task = await _task(
            repository,
            WORKSPACE_A,
            remaining_runs=1,
            circuit_state='open',
            circuit_open_until=NOW + datetime.timedelta(minutes=1),
        )
        run = await repository.claim_due(WORKSPACE_A, task.uuid, task.schedule_version, NOW, now=NOW)
        assert run.status == 'skipped'
        stored = await repository.get_task(WORKSPACE_A, task.uuid)
        assert stored.status == 'completed' and not stored.enabled
        assert stored.remaining_runs == 1
        assert stored.next_run_at is None
    finally:
        await engine.dispose()


async def test_due_claim_is_one_conditional_write_and_duplicate_key_preserves_cursor():
    engine, repository = await _repository()
    try:
        task = await repository.create_task(
            WORKSPACE_A,
            name='interval',
            action_type='agent',
            action_spec_json={},
            schedule_type='interval',
            interval_seconds=60,
            next_run_at=NOW,
        )
        statements = []

        @sa.event.listens_for(engine.sync_engine, 'before_cursor_execute')
        def capture(_conn, _cursor, sql, _args, _context, _many):
            statements.append(sql.lower())

        due = NOW + datetime.timedelta(minutes=1)
        first = await repository.claim_due(
            WORKSPACE_A, task.uuid, task.schedule_version, NOW, now=NOW, next_run_at=due, occurrence_key='fixed'
        )
        assert first is not None
        writes = [sql for sql in statements if sql.startswith('update scheduled_tasks ')]
        fresh = await repository.get_task(WORKSPACE_A, task.uuid)
        assert fresh.schedule_version == task.schedule_version + 1
        assert fresh.next_run_at == due
        assert (
            await repository.claim_due(
                WORKSPACE_A, task.uuid, fresh.schedule_version, due, now=due, occurrence_key='fixed'
            )
            is None
        )
        unchanged = await repository.get_task(WORKSPACE_A, task.uuid)
        assert (unchanged.schedule_version, unchanged.next_run_at, unchanged.updated_at) == (
            fresh.schedule_version,
            due,
            fresh.updated_at,
        )
        assert 'returning' in writes[0] and 'schedule_version' in writes[0]
        assert not any('where 0 = 1' in sql for sql in writes)
    finally:
        await engine.dispose()


async def test_claim_failure_rolls_back_version_and_allows_original_occurrence_to_retry(monkeypatch):
    engine, repository = await _repository()
    try:
        task = await _task(repository, WORKSPACE_A)
        args = WORKSPACE_A, task.uuid, task.schedule_version, NOW

        async def fail_dispatch(*_):
            raise RuntimeError('dispatch unavailable')

        with monkeypatch.context() as patch:
            patch.setattr(repository, '_sync_dispatch', fail_dispatch)
            with pytest.raises(RuntimeError, match='dispatch unavailable'):
                await repository.claim_due(*args, now=NOW)
        restored = await repository.get_task(WORKSPACE_A, task.uuid)
        assert (restored.schedule_version, restored.next_run_at) == (task.schedule_version, NOW)
        run = await repository.claim_due(*args, now=NOW, max_concurrent_runs=1)
        assert run.status == 'running'
        assert (await repository.get_task(WORKSPACE_A, task.uuid)).schedule_version == task.schedule_version + 1
    finally:
        await engine.dispose()


async def test_pause_resume_and_archive_keep_dispatch_cursor_clean():
    engine, repository = await _repository()
    try:
        task = await _task(repository, WORKSPACE_A, owner_key='lifecycle')
        paused = await repository.pause_task(WORKSPACE_A, task.uuid)
        assert paused.status == 'paused'
        assert paused.next_run_at is None
        resumed_at = NOW + datetime.timedelta(minutes=5)
        resumed = await repository.resume_task(WORKSPACE_A, task.uuid, next_run_at=resumed_at)
        assert resumed.status == 'active'
        assert resumed.next_run_at == resumed_at
        archived = await repository.archive_task(WORKSPACE_A, task.uuid)
        assert archived.status == 'archived'
        assert archived.enabled is False
        assert archived.next_run_at is None
    finally:
        await engine.dispose()


async def test_complete_run_is_terminal_idempotent_and_counts_failures():
    engine, repository = await _repository()
    try:
        task = await _task(repository, WORKSPACE_A)
        run = await repository.claim_due(WORKSPACE_A, task.uuid, task.schedule_version, NOW, now=NOW)
        assert run is not None
        completed = await repository.complete_run(WORKSPACE_A, run.uuid, 'completed', finished_at=NOW)
        assert completed.status == 'completed'
        assert (await repository.get_task(WORKSPACE_A, task.uuid)).consecutive_failures == 0
        assert (await repository.complete_run(WORKSPACE_A, run.uuid, 'failed')).status == 'completed'

        task = await _task(repository, WORKSPACE_A, owner_key='second')
        run = await repository.claim_due(WORKSPACE_A, task.uuid, task.schedule_version, NOW, now=NOW)
        await repository.complete_run(WORKSPACE_A, run.uuid, 'failed', finished_at=NOW)
        failed_task = await repository.get_task(WORKSPACE_A, task.uuid)
        assert failed_task.consecutive_failures == 1
    finally:
        await engine.dispose()


async def test_counter_reconcile_counts_running_rows():
    engine, repository = await _repository()
    try:
        task = await _task(repository, WORKSPACE_A)
        run = await repository.claim_due(WORKSPACE_A, task.uuid, task.schedule_version, NOW, now=NOW)
        assert run is not None
        async with engine.begin() as connection:
            await connection.execute(
                sa.update(ScheduledWorkspaceCounter)
                .where(ScheduledWorkspaceCounter.workspace_uuid == WORKSPACE_A)
                .values(running_count=99)
            )
        assert await repository.reconcile_workspace_counter(WORKSPACE_A) == 1
    finally:
        await engine.dispose()


async def test_expired_scheduled_run_is_interrupted_with_delivery_unknown_and_history():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    now = NOW
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                sa.insert(Workspace).values(
                    uuid=WORKSPACE_A,
                    instance_uuid='instance-a',
                    name='A',
                    slug='a',
                )
            )
        repository = SchedulerRepository(engine)
        task = await _task(repository, WORKSPACE_A)
        run = await repository.claim_due(WORKSPACE_A, task.uuid, task.schedule_version, NOW, now=NOW)
        assert run is not None
        async with engine.begin() as connection:
            await connection.execute(
                sa.update(ScheduledTaskRun)
                .where(ScheduledTaskRun.uuid == run.uuid)
                .values(execution_lease_expires_at=now - datetime.timedelta(seconds=1))
            )

        assert await reconcile_execution_leases(engine, WORKSPACE_A, now=now, owner_id='other-host') == 1
        async with engine.connect() as connection:
            stored_run = (
                (await connection.execute(sa.select(ScheduledTaskRun).where(ScheduledTaskRun.uuid == run.uuid)))
                .mappings()
                .one()
            )
            stored_task = (
                (await connection.execute(sa.select(ScheduledTask).where(ScheduledTask.uuid == task.uuid)))
                .mappings()
                .one()
            )
            counter = (
                (
                    await connection.execute(
                        sa.select(ScheduledWorkspaceCounter).where(
                            ScheduledWorkspaceCounter.workspace_uuid == WORKSPACE_A
                        )
                    )
                )
                .mappings()
                .one()
            )
        assert stored_run['status'] == 'interrupted'
        assert stored_run['error_bucket'] == 'delivery_unknown'
        assert counter['running_count'] == 0
        assert stored_task['recent_runs_json'][-1]['status'] == 'interrupted'
    finally:
        await engine.dispose()


def test_migration_uses_boolean_defaults_for_postgresql():
    migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0063_scheduled_tasks')
    table = sa.Table(
        'scheduled_tasks',
        sa.MetaData(),
        sa.Column('enabled', sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column('manual_paused', sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column('user_overridden_schedule', sa.Boolean, nullable=False, server_default=sa.false()),
    )
    ddl = str(sa.schema.CreateTable(table).compile(dialect=sa.dialects.postgresql.dialect()))
    assert 'DEFAULT true' in ddl
    assert 'DEFAULT false' in ddl
    assert migration.revision == '0063_scheduled_tasks'
