"""Two editors of the same record, including edits that return to a previous state."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.entity.errors.schedule import ScheduleChanged
from langbot.pkg.entity.persistence.workflow import Workflow, WorkflowVersion
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.unit_tests.schedule.test_engine_integration import WORKSPACE, _repository, _task

pytestmark = pytest.mark.daily_semantic


@pytest.mark.contract('semantic_workflow_revisions')
@semantic_examples
@given(
    edits=st.lists(
        st.tuples(st.sampled_from(['Orders', '退款', 'Review']), st.sampled_from(['UTC', 'Asia/Kathmandu'])),
        min_size=1,
        max_size=5,
    ),
    stale_restore=st.booleans(),
)
@example(edits=[('Orders', 'UTC'), ('Orders', 'UTC'), ('Orders', 'Asia/Kathmandu')], stale_restore=True)
@example(edits=[('退款', 'UTC')], stale_restore=False)
async def test_restoring_the_original_definition_does_not_revalidate_an_old_editor(edits, stale_restore):
    graph = {'nodes': [{'id': 'start', 'type': 'start', 'name': '', 'config': {'type': 'message'}}], 'edges': []}
    async with storage(Workflow, WorkflowVersion) as manager:
        service = WorkflowService(SimpleNamespace(persistence_mgr=manager))
        service._reconcile_schedules = AsyncMock()
        await manager.execute_async(
            sa.insert(Workflow).values(uuid='flow', workspace_uuid=WORKSPACE, name='Inbox', graph=graph)
        )
        original = await service.get_workflow(WORKSPACE, 'flow')
        revision = original['config_revision']
        history = [('Inbox', 'UTC')]
        for name, zone in edits:
            await service.update_workflow(
                WORKSPACE, 'flow', {'name': name, 'timezone': zone, 'config_revision': revision}
            )
            revision = (await service.get_workflow(WORKSPACE, 'flow'))['config_revision']
            if (name, zone) != history[-1]:
                history.append((name, zone))

        await service.restore_version(WORKSPACE, 'flow', 1, expected_revision=revision)
        history.append(history[0])
        restored = await service.get_workflow(WORKSPACE, 'flow')
        assert (restored['name'], restored['timezone'], restored['graph']) == (*history[0], graph)
        assert restored['config_revision'] not in (original['config_revision'], revision)

        # The second editor still displays precisely what is persisted, but missed the intervening writes.
        service._reconcile_schedules.reset_mock()
        with pytest.raises(ApplicationAPIException) as conflict:
            if stale_restore:
                await service.restore_version(WORKSPACE, 'flow', 2, expected_revision=original['config_revision'])
            else:
                await service.update_workflow(
                    WORKSPACE, 'flow', {'name': 'Obsolete', 'config_revision': original['config_revision']}
                )
        assert conflict.value.error.status_code == 409
        service._reconcile_schedules.assert_not_awaited()
        refreshed = await service.get_workflow(WORKSPACE, 'flow')
        assert refreshed == restored

        await service.update_workflow(
            WORKSPACE, 'flow', {'name': 'Done', 'config_revision': refreshed['config_revision']}
        )
        history.append(('Done', 'UTC'))
        versions = await service.list_versions(WORKSPACE, 'flow')
        assert [(row['version'], row['name'], row['timezone']) for row in reversed(versions)] == [
            (i, name, zone) for i, (name, zone) in enumerate(history, start=1)
        ]


async def _abort_after_flush(uow, task):
    await uow.flush()
    raise RuntimeError('aborted edit')


@pytest.mark.contract('semantic_schedule_revisions')
@semantic_examples
@given(actions=st.lists(st.tuples(st.integers(0, 1), st.booleans()), min_size=1, max_size=6))
@example(actions=[(0, True), (1, False), (0, True), (0, False)])
async def test_stale_and_aborted_schedule_edits_leave_only_committed_revisions_dispatchable(actions):
    database, repository = await _repository()
    try:
        tasks = [await _task(repository, owner_key=key) for key in ('orders', 'returns')]
        due = dt.datetime(2026, 1, 1, 9)
        expected = {task.uuid: (1, 'scheduled task', due) for task in tasks}
        notifications = []
        repository.register_after_commit(lambda task: notifications.append((task.uuid, task.schedule_version)))
        committed = []
        for step, (index, stale_resume) in enumerate(actions, start=1):
            key = tasks[index].uuid
            version, name, next_run = expected[key]
            if next_run is None:
                next_run = due + dt.timedelta(days=step)
                await repository.resume_task(WORKSPACE, key, next_run_at=next_run, expected_version=version)
            else:
                next_run = None
                await repository.pause_task(WORKSPACE, key)
            committed.append((key, version + 1))

            with pytest.raises(ScheduleChanged):
                if stale_resume:
                    await repository.resume_task(WORKSPACE, key, next_run_at=due, expected_version=version)
                else:
                    await repository.update_task(WORKSPACE, key, name='Obsolete', expected_version=version)

            # After a failed transaction the editor can retry the same revision.
            current = await repository.get_task(WORKSPACE, key)
            assert (current.schedule_version, current.name, current.next_run_at) == (version + 1, name, next_run)
            with pytest.raises(RuntimeError, match='aborted edit'):
                await repository.update_task(
                    WORKSPACE, key, name='Discarded', expected_version=version + 1, before_commit=_abort_after_flush
                )
            unchanged = await repository.get_task(WORKSPACE, key)
            assert (unchanged.schedule_version, unchanged.name, unchanged.next_run_at) == (version + 1, name, next_run)
            await repository.update_task(WORKSPACE, key, name=f'Edit {step}', expected_version=version + 1)
            committed.append((key, version + 2))
            expected[key] = (version + 2, f'Edit {step}', next_run)

            assert notifications == committed
            rows = await repository.list_tasks(WORKSPACE)
            assert {row.uuid: (row.schedule_version, row.name, row.next_run_at) for row in rows} == expected
            dispatch = await repository.horizon_scan(due + dt.timedelta(days=len(actions)))
            assert {row['task_uuid']: (row['schedule_version'], row['next_run_at']) for row in dispatch} == {
                key: (version, when) for key, (version, _, when) in expected.items() if when is not None
            }
    finally:
        await database.dispose()
