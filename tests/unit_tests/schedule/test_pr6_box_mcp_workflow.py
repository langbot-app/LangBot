from __future__ import annotations

from types import SimpleNamespace

import pytest

from langbot.pkg.box.schedule_executor import BoxScriptScheduledExecutor
from langbot.pkg.api.mcp.server import LangBotMCPServer
from langbot.pkg.platform.schedule_delivery import ScheduleDeliveryService
from langbot.pkg.schedule.reconciler import WorkflowScheduleReconciler
from langbot.pkg.schedule.spi import ErrorBucket, ScheduledExecutionContext


def _context(**spec):
    return ScheduledExecutionContext(
        workspace_uuid='ws',
        task_uuid='task',
        run_uuid='run',
        occurrence_key='occurrence',
        trigger_source='schedule',
        scheduled_for=None,
        timeout_seconds=30,
        action_type='box_script',
        action_spec={'type': 'box_script', 'language': 'bash', 'script_body': 'echo ok', **spec},
    )


class _Delivery:
    def __init__(self):
        self.calls = []

    async def deliver(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return 'message-1'


@pytest.mark.asyncio
async def test_box_script_rejects_disabled_box():
    delivery = _Delivery()
    executor = BoxScriptScheduledExecutor(
        SimpleNamespace(), box_service=SimpleNamespace(enabled=False), delivery_service=delivery
    )
    result = await executor.execute(_context())
    assert result.error_bucket == ErrorBucket.PERMISSION_DENIED
    assert result.status_reason == 'box_disabled'
    assert not delivery.calls


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [True, False])
async def test_box_script_output_uses_injected_platform_delivery(enabled):
    sent = []
    app = SimpleNamespace(
        bot_service=SimpleNamespace(
            get_bot=lambda *args, **kwargs: {'enable': enabled},
            send_message=lambda *args: sent.append(args),
        ),
        box_service=SimpleNamespace(
            enabled=True,
            execute_in_context=lambda context, payload: {'status': 'completed', 'exit_code': 0, 'stdout': 'ok'},
        ),
    )
    executor = BoxScriptScheduledExecutor(app, delivery_service=ScheduleDeliveryService(app))
    result = await executor.execute(
        _context(output_policy={'mode': 'bot_target', 'bot_uuid': 'bot', 'target': {'type': 'group', 'id': 'g'}})
    )
    if enabled:
        assert result.status == 'completed'
        assert sent == [('ws', 'bot', 'group', 'g', [{'type': 'Plain', 'text': 'ok'}])]
    else:
        assert result.error_bucket == ErrorBucket.SKIPPED
        assert result.status_reason == 'output_delivery_failed'
        assert not sent


@pytest.mark.asyncio
async def test_box_script_executes_in_box_and_delivers_failure_output():
    delivery = _Delivery()
    box = SimpleNamespace(
        enabled=True,
        available=True,
        execute_in_context=lambda context, payload: SimpleNamespace(
            status='completed', exit_code=1, stdout='', stderr='bad script'
        ),
    )
    executor = BoxScriptScheduledExecutor(SimpleNamespace(), box_service=box, delivery_service=delivery)
    result = await executor.execute(
        _context(
            output_policy={
                'mode': 'bot_target',
                'condition': 'on_failure',
                'bot_uuid': 'bot',
                'target': {'target_type': 'group', 'target_id': 'g'},
            }
        )
    )
    assert result.error_bucket == ErrorBucket.PERMANENT_INVALID
    assert delivery.calls
    assert delivery.calls[0][0][1:4] == ('bot', 'group', 'g')


@pytest.mark.asyncio
async def test_box_script_classifies_capacity_and_timeout():
    from langbot_plugin.box.errors import BoxCapacityExceededError

    async def capacity(*args, **kwargs):
        raise BoxCapacityExceededError('full')

    executor = BoxScriptScheduledExecutor(
        SimpleNamespace(),
        box_service=SimpleNamespace(enabled=True, available=True, execute_in_context=capacity),
        delivery_service=_Delivery(),
    )
    result = await executor.execute(_context())
    assert result.error_bucket == ErrorBucket.TEMPORARY_UNAVAILABLE

    async def timeout(*args, **kwargs):
        raise TimeoutError('late')

    executor.box.execute_in_context = timeout
    result = await executor.execute(_context())
    assert result.error_bucket == ErrorBucket.DELIVERY_UNKNOWN


@pytest.mark.asyncio
async def test_mcp_discovers_workspace_schedule_tools_only():
    names = {tool.name for tool in await LangBotMCPServer(SimpleNamespace()).mcp.list_tools()}
    assert {
        'list_schedules',
        'get_schedule',
        'preview_schedule',
        'create_schedule',
        'update_schedule',
        'pause_schedule',
        'resume_schedule',
        'archive_schedule',
        'delete_schedule',
        'trigger_schedule',
        'list_schedule_runs',
        'cancel_schedule_run',
    } <= names
    assert not any(name.startswith('schedule_self') for name in names)


class _Repository:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.archived = []
        self.targets = []

    async def list_tasks(self, workspace_uuid, include_archived=False):
        return self.rows

    async def create_task(self, workspace_uuid, values):
        row = {'uuid': f'task-{len(self.rows)}', **values}
        self.rows.append(row)
        return row

    async def update_task(self, workspace_uuid, task_uuid, values):
        row = next(row for row in self.rows if row['uuid'] == task_uuid)
        row.update(values)
        return row

    async def archive_task(self, workspace_uuid, task_uuid, *, reason):
        row = next(row for row in self.rows if row['uuid'] == task_uuid)
        row.update(status='archived', archive_reason=reason)
        self.archived.append(row)
        return row

    async def create_run_targets(self, workspace_uuid, run_uuid, targets):
        self.targets.extend(targets)
        return list(targets)


@pytest.mark.asyncio
async def test_workflow_reconcile_preserves_pause_rejects_old_revision_and_archives_deleted():
    repo = _Repository(
        [
            {
                'uuid': 'old',
                'owner_type': 'workflow',
                'owner_ref': 'wf',
                'owner_key': 'deleted',
                'source_revision': 1,
                'status': 'active',
                'manual_paused': False,
            },
            {
                'uuid': 'paused',
                'owner_type': 'workflow',
                'owner_ref': 'wf',
                'owner_key': 'start',
                'source_revision': 1,
                'status': 'paused',
                'manual_paused': True,
                'enabled': True,
            },
        ]
    )
    reconciler = WorkflowScheduleReconciler(repo)
    await reconciler.reconcile_workflow(
        'ws', 'wf', [{'start_step_id': 'start', 'schedule_type': 'interval', 'interval_seconds': 60}], source_revision=2
    )
    row = next(row for row in repo.rows if row['uuid'] == 'paused')
    assert row['manual_paused'] is True
    assert row['status'] == 'paused'
    assert repo.archived[0]['archive_reason'] == 'workflow_start_deleted'

    await reconciler.reconcile_workflow(
        'ws',
        'wf',
        [{'start_step_id': 'start', 'schedule_type': 'interval', 'interval_seconds': 120}],
        source_revision=1,
    )
    assert row['interval_seconds'] == 60


@pytest.mark.asyncio
async def test_workflow_fanout_writes_target_rows():
    repo = _Repository()
    rows = await WorkflowScheduleReconciler(repo).fan_out_targets(
        'ws', 'run', [{'type': 'group', 'id': 'a'}, {'target_type': 'person', 'target_id': 'b'}]
    )
    assert len(rows) == 2
    assert repo.targets[1]['target_type'] == 'person'
