"""Follow saved workflows through the scheduler into durable run and delivery receipts."""

import asyncio
from contextlib import asynccontextmanager
import datetime as dt
from functools import partial
import json
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.api.http.service import workflow
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.schedule import (
    ScheduledTask,
    ScheduledTaskDispatchIndex,
    ScheduledTaskRun,
    ScheduledTaskRunTarget,
    ScheduledWorkspaceCounter,
)
from langbot.pkg.entity.persistence.workflow import (
    Workflow,
    WorkflowExecution,
    WorkflowExecutionStep,
    WorkflowMemory,
    WorkflowVersion,
)
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot.pkg.persistence.repositories.schedule import SchedulerRepository
from langbot.pkg.schedule.clock import FakeClock
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.workflow.schedule_executor import WorkflowScheduledExecutor
from langbot.pkg.workflow.triggers import next_every_slot
from langbot.pkg.workspace.service import WorkspaceService
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage

pytestmark = pytest.mark.daily_semantic

WORKSPACE = '00000000-0000-0000-0000-000000000001'
ZONES = st.sampled_from(('UTC', 'Asia/Kathmandu', 'America/New_York', 'Australia/Adelaide'))


@asynccontextmanager
async def _services(*, path=None):
    fresh = path is None or not path.exists()
    async with storage(
        Workspace,
        WorkspaceExecutionState,
        WorkspaceMetadata,
        ExecutionLeaseScope,
        ScheduledTask,
        ScheduledTaskDispatchIndex,
        ScheduledTaskRun,
        ScheduledTaskRunTarget,
        ScheduledWorkspaceCounter,
        Workflow,
        WorkflowVersion,
        WorkflowExecution,
        WorkflowExecutionStep,
        WorkflowMemory,
        path=path,
    ) as manager:
        if fresh:
            await manager.execute_async(
                sa.insert(Workspace).values(uuid=WORKSPACE, instance_uuid='instance', name='Reports', slug='reports')
            )
            await manager.execute_async(
                sa.insert(WorkspaceExecutionState).values(workspace_uuid=WORKSPACE, instance_uuid='instance')
            )
        scheduler = SchedulerEngine(SchedulerRepository(manager), clock=FakeClock())
        app = SimpleNamespace(
            persistence_mgr=manager,
            instance_config=SimpleNamespace(data={}),
            scheduler_mgr=scheduler,
            platform_mgr=SimpleNamespace(bots=[]),
        )
        app.workspace_service = WorkspaceService(app, instance_uuid='instance')
        app.workflow_service = workflow.WorkflowService(app)
        scheduler.registry.register('workflow', WorkflowScheduledExecutor(app))
        try:
            yield app.workflow_service, ScheduleService(app)
        finally:
            await scheduler.shutdown()


def _graph(trigger):
    return {'nodes': [{'id': 'start', 'name': 'Start', 'type': 'start', 'config': trigger}], 'edges': []}


def _schedule(targets, **when):
    return _graph({'type': 'schedule', 'bot_uuid': 'reports', 'targets': targets, **when})


async def _fire(service, task, late=0):
    scheduler = service.ap.scheduler_mgr
    due = dt.datetime.fromisoformat(task['next_run_at'])
    scheduler.clock.set_utc(due - dt.timedelta(seconds=1))
    await scheduler.load_horizon()
    scheduler.clock.advance(1 + late)
    await asyncio.gather(*await scheduler.tick_once())
    [run] = await service.list_runs(WORKSPACE, task['uuid'])
    assert run['scheduled_for'] == task['next_run_at']
    return run


@pytest.mark.contract('semantic_workflow_cadence')
@semantic_examples
@given(
    period=st.integers(7, 1439).filter(lambda n: 60 % n != 0 and n % 60 != 0),
    zone=ZONES,
    late=st.integers(0, 7200),
)
@example(period=7, zone='Asia/Kathmandu', late=0)
@example(period=37, zone='UTC', late=3700)
async def test_workflow_intervals_stay_on_the_local_minute_grid_across_midnight(period, zone, late):
    # Start just before the final slot of a local day. Only the projection clock is fixed.
    local = ZoneInfo(zone)
    last = dt.datetime(2035, 1, 6, tzinfo=local) + dt.timedelta(minutes=1439 // period * period)
    before = last - dt.timedelta(seconds=1)
    graph = _schedule([{'type': 'person', 'id': 'inbox'}], every=period)
    async with _services() as (flows, tasks):
        with patch.object(workflow, 'next_every_slot', partial(next_every_slot, after=before)):
            await flows.create_workflow(WORKSPACE, {'graph': graph, 'timezone': zone})
        [task] = await tasks.list_schedules(WORKSPACE)
        due = last.astimezone(dt.timezone.utc).replace(tzinfo=None)
        assert dt.datetime.fromisoformat(task['next_run_at']) == due
        run = await _fire(tasks, task, late)
        # No bot is online. A missed slot and a failed attempt must both advance the grid.
        assert run['status_reason'] == ('misfire_grace_exceeded' if late > 60 else 'bot_unavailable')
        candidate = due + dt.timedelta(minutes=late // 60 + 1)
        while True:
            wall = candidate.replace(tzinfo=dt.timezone.utc).astimezone(local)
            if (wall.hour * 60 + wall.minute) % period == 0:
                break
            candidate += dt.timedelta(minutes=1)
        saved = await tasks.get_schedule(WORKSPACE, task['uuid'])
        assert dt.datetime.fromisoformat(saved['next_run_at']) == candidate


@pytest.mark.contract('semantic_workflow_reactivation')
@semantic_examples
@given(
    paused=st.booleans(),
    zone=st.sampled_from(('UTC', 'Asia/Kathmandu', 'Pacific/Marquesas')),
    minute=st.integers(0, 59),
    hour=st.integers(0, 23),
)
@example(paused=True, zone='Asia/Kathmandu', minute=20, hour=7)
@example(paused=False, zone='UTC', minute=0, hour=0)
async def test_restoring_a_schedule_start_keeps_its_identity_and_manual_pause(paused, zone, minute, hour):
    graph = _schedule([{'type': 'group', 'id': 'team'}], cron=f'{minute} {hour} * * *')
    async with _services() as (flows, tasks):
        flow = await flows.create_workflow(WORKSPACE, {'graph': graph, 'timezone': zone})
        [original] = await tasks.list_schedules(WORKSPACE)
        key = original['uuid']
        if paused:
            await tasks.pause_schedule(WORKSPACE, key)
        await flows.update_workflow(WORKSPACE, flow, {'graph': _graph({'type': 'message'})})
        assert not await tasks.list_schedules(WORKSPACE)
        horizon = dt.datetime.max
        assert not await tasks.repository.horizon_scan(horizon)

        await flows.restore_version(WORKSPACE, flow, 1)
        [restored] = await tasks.list_schedules(WORKSPACE)
        assert restored['uuid'] == key and restored['action_spec'] == original['action_spec']
        assert restored['archive_reason'] is None and restored['archived_at'] is None
        assert restored['manual_paused'] is paused
        if paused:
            assert restored['status'] == 'paused'
            assert not await tasks.repository.horizon_scan(horizon)
            restored = await tasks.resume_schedule(WORKSPACE, key)
        assert restored['status'] == 'active'
        [entry] = await tasks.repository.horizon_scan(horizon)
        assert entry['task_uuid'] == key and entry['schedule_version'] == restored['schedule_version']
        wall = entry['next_run_at'].replace(tzinfo=dt.timezone.utc).astimezone(ZoneInfo(zone))
        assert (wall.hour, wall.minute) == (hour, minute)


@pytest.mark.contract('semantic_workflow_fanout')
@semantic_examples
@given(
    recipients=st.lists(
        st.tuples(st.sampled_from(('person', 'group')), st.integers(0, 9), st.booleans()),
        min_size=1,
        max_size=5,
        unique_by=lambda r: r[:2],
    ),
    zone=ZONES,
)
@example(recipients=[('group', 1, False), ('person', 1, True)], zone='UTC')
@example(recipients=[('person', 2, False)], zone='Asia/Kathmandu')
async def test_edited_schedule_delivers_to_current_chats_and_reports_each_outcome(recipients, zone):
    calls = []
    targets = [{'type': kind, 'id': str(key)} for kind, key, _ in recipients]

    async def deliver(flow, kind, data, *, target, start):
        calls.append((flow['uuid'], kind, start, data['task_uuid'], data['run_uuid'], target))
        if not recipients[len(calls) - 1][2]:
            raise RuntimeError('chat unavailable')

    async def dispatch(fn, *args, **kwargs):
        await fn(*args, **kwargs)

    bot = SimpleNamespace(
        enable=True,
        workspace_uuid=WORKSPACE,
        bot_entity=SimpleNamespace(uuid='reports'),
        _run_event_delivery=dispatch,
        run_triggered_workflow=deliver,
    )
    async with _services() as (flows, tasks):
        tasks.ap.platform_mgr.bots.append(bot)
        slot = '2099-06-10T13:45'
        graph = _schedule([{'type': 'group', 'id': 'old'}], run_at=slot)
        flow = await flows.create_workflow(WORKSPACE, {'graph': graph, 'timezone': zone})
        [original] = await tasks.list_schedules(WORKSPACE)
        await flows.update_workflow(WORKSPACE, flow, {'graph': _schedule(targets, run_at=slot)})
        [task] = await tasks.list_schedules(WORKSPACE)
        assert task['uuid'] == original['uuid']
        local = dt.datetime.fromisoformat(slot).replace(tzinfo=ZoneInfo(zone))
        assert dt.datetime.fromisoformat(task['next_run_at']) == local.astimezone(dt.timezone.utc).replace(tzinfo=None)
        run = await _fire(tasks, task)
        assert calls == [(flow, 'schedule', 'start', task['uuid'], run['uuid'], target) for target in targets]
        assert [(t['target_index'], t['target_type'], t['target_id'], t['status']) for t in run['targets']] == [
            (index, kind, str(key), 'completed' if ok else 'failed') for index, (kind, key, ok) in enumerate(recipients)
        ]
        successes = sum(ok for _, _, ok in recipients)
        assert run['status'] == ('completed' if successes else 'failed')
        if not successes:
            assert run['status_reason'] == 'workflow_delivery_failed'
        else:
            assert run['status_reason'] == (None if successes == len(targets) else 'partial_target_failure')
            assert f'{successes}/{len(targets)}' in run['result_summary']
        final = await tasks.get_schedule(WORKSPACE, task['uuid'])
        assert final['last_run_status'] == run['status'] and final['next_run_at'] is None


@pytest.mark.contract('semantic_workflow_receipts')
@semantic_examples
@given(
    letter=st.sampled_from(('单', '📦', 'x', '"')),
    length=st.integers(1, 4200),
    replies=st.integers(1, 4),
)
@example(letter='📦', length=3998, replies=1)
@example(letter='单', length=1998, replies=2)
async def test_message_schedule_receipt_matches_the_saved_execution_and_ordered_replies(letter, length, replies):
    message = letter * length
    graph = _graph({'type': 'message'})
    outputs = []
    for index in range(replies):
        key = f'reply{index}'
        graph['edges'].append({'from': graph['nodes'][-1]['id'], 'to': key})
        graph['nodes'].append(
            {
                'id': key,
                'name': key,
                'type': 'reply',
                'config': {'text': str(index) + '>{{start.text}}'},
            }
        )
        outputs.append(f'{index}>{message}')
    async with _services() as (flows, tasks):
        flow = await flows.create_workflow(WORKSPACE, {'graph': graph})
        task = await tasks.create_schedule(
            WORKSPACE,
            {
                'name': 'Reports',
                'schedule_type': 'interval',
                'interval_seconds': 120,
                'timezone': 'UTC',
                'action_spec': {'type': 'workflow', 'workflow_uuid': flow, 'input_text': message},
            },
        )
        run = await _fire(tasks, task)
        assert run['result_summary'], run['status_reason']
        receipt = json.loads(run['result_summary'])
        assert receipt['workflow_uuid'] == flow
        result = await flows.get_execution(WORKSPACE, flow, receipt['execution_uuid'])
        assert run['status'] == 'completed', (run['status_reason'], result['error'])
        assert (result['status'], result['trigger'], result['session_id'], result['input_text']) == (
            'completed',
            'schedule',
            'schedule:' + task['uuid'],
            message,
        )
        assert [step['node_id'] for step in result['steps']] == [node['id'] for node in graph['nodes']]
        assert receipt['step_count'] == replies + 1
        assert receipt['steps'] == [
            {'name': node['name'], 'type': node['type'], 'state': 'completed'} for node in graph['nodes']
        ]
        expected = '\n'.join(outputs)
        assert (receipt['output'], receipt['truncated']) == (expected[:4000], len(expected) > 4000)


@pytest.mark.contract('semantic_workflow_pins')
@semantic_examples
@given(
    edits=st.lists(st.sampled_from(['v2', 'v3', 'v1', '报告']), min_size=1, max_size=5),
    pin=st.sampled_from(['initial', 'latest', 'none']),
)
@example(edits=['v2', 'v1'], pin='initial')
@example(edits=['v2'], pin='latest')
@example(edits=['v2', '报告'], pin='none')
async def test_scheduled_messages_run_the_pinned_revision_or_leave_no_execution(edits, pin):
    def definition(label):
        graph = _graph({'type': 'message'})
        graph['nodes'].append({'id': 'reply', 'name': 'Send', 'type': 'reply', 'config': {'text': label}})
        graph['edges'].append({'from': 'start', 'to': 'reply'})
        return graph

    async with _services() as (flows, tasks):
        flow = await flows.create_workflow(WORKSPACE, {'graph': definition('v1')})
        [first] = await flows.get_workflows(WORKSPACE)
        # Always change the definition, even when the final edit restores v1.
        for label in ['intermediate', *edits]:
            await flows.update_workflow(WORKSPACE, flow, {'graph': definition(label)})
        [current] = await flows.get_workflows(WORKSPACE)
        action = {'type': 'workflow', 'workflow_uuid': flow, 'input_text': 'Report'}
        if pin != 'none':
            action['expected_updated_at'] = (first if pin == 'initial' else current)['updated_at']
        task = await tasks.create_schedule(
            WORKSPACE,
            {'name': 'Reports', 'schedule_type': 'interval', 'interval_seconds': 120, 'action_spec': action},
        )
        run = await _fire(tasks, task)
        history = await flows.get_executions(WORKSPACE, flow)
        if pin == 'initial':
            assert (run['status'], run['status_reason']) == ('failed', 'workflow_changed')
            assert history['total'] == 0
        else:
            assert run['status'] == 'completed'
            receipt = json.loads(run['result_summary'])
            assert history['total'] == 1 and history['executions'][0]['uuid'] == receipt['execution_uuid']
            assert receipt['output'] == edits[-1]
