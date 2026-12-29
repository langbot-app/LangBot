"""A cancellation and a late completion must consume exactly one running slot."""

import asyncio
import sqlite3

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.schedule import ScheduledWorkspaceCounter
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from tests.unit_tests.schedule.test_engine_integration import WORKSPACE, _task


@pytest.mark.parametrize('cancel_first', [True, False])
async def test_only_one_finalizer_can_close_a_running_attempt(tmp_path, monkeypatch, cancel_first):
    url = f'sqlite+aiosqlite:///{tmp_path / "scheduler.db"}'
    primary = create_async_engine(url)
    # Fail fast on contention so the test can release the first writer and retry the second.
    replica = create_async_engine(url, connect_args={'timeout': 0})
    try:
        async with primary.begin() as conn:
            await conn.exec_driver_sql('PRAGMA journal_mode=WAL')
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                sa.insert(Workspace).values(
                    uuid=WORKSPACE, instance_uuid='instance', name='Workspace', slug='workspace'
                )
            )
        first, second = SchedulerRepository(primary), SchedulerRepository(replica)
        task = await _task(first)
        run = await first.trigger_task(WORKSPACE, task.uuid)
        # With just one run, clamping the counter to zero can hide a second decrement.
        sibling = await second.trigger_task(WORKSPACE, task.uuid)

        selected = asyncio.Event()
        resume = asyncio.Event()
        counter = first._counter

        async def pause_before_accounting(uow, workspace_uuid):
            # Both paths have selected a running row but have not flushed its new status yet.
            selected.set()
            await resume.wait()
            return await counter(uow, workspace_uuid)

        monkeypatch.setattr(first, '_counter', pause_before_accounting)

        async def finish(repository, cancel):
            if cancel:
                return await repository.cancel_run(WORKSPACE, task.uuid, run.uuid)
            return await repository.complete_run(WORKSPACE, run.uuid, 'completed')

        busy = object()

        async def compete():
            await selected.wait()
            try:
                return await finish(second, not cancel_first)
            except sa.exc.OperationalError as exc:
                if getattr(exc.orig, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY:
                    raise
                return busy
            finally:
                resume.set()

        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            left = group.create_task(finish(first, cancel_first))
            right = group.create_task(compete())

        a, b = left.result(), right.result()
        if b is busy:
            b = await finish(second, not cancel_first)
        cancellation, completion = (a, b) if cancel_first else (b, a)
        assert (cancellation is not None) != completion._completion_applied
        expected = 'cancelled' if cancellation is not None else 'completed'
        assert completion.status == expected
        stored = await second.get_run(WORKSPACE, task.uuid, run.uuid)
        assert stored.status == expected
        assert (await second.get_run(WORKSPACE, task.uuid, sibling.uuid)).status == 'running'
        async with replica.connect() as conn:
            assert await conn.scalar(sa.select(ScheduledWorkspaceCounter.running_count)) == 1
    finally:
        await replica.dispose()
        await primary.dispose()
