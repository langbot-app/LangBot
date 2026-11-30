from types import SimpleNamespace

import pytest

from langbot.pkg.api.context import (
    PrincipalContext,
    PrincipalType,
    RequestContext,
    WorkspaceContext,
)
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.plugin.schedule_executor import PluginScheduledExecutor
from langbot.pkg.schedule.spi import ErrorBucket, ScheduledExecutionContext


def _request(*, run_id=None):
    return RequestContext(
        instance_uuid='instance',
        placement_generation=1,
        request_id='request',
        auth_type='plugin',
        principal=PrincipalContext(
            PrincipalType.PLUGIN,
            installation_uuid='installation',
            run_id=run_id,
        ),
        workspace=WorkspaceContext('workspace', None, None, frozenset()),
    )


def test_schedule_self_scope_requires_plugin_without_run_id():
    assert ScheduleService._plugin_owner(_request()) == ('workspace', 'installation')
    with pytest.raises(PermissionError):
        ScheduleService._plugin_owner(_request(run_id='runner'))


def _context(**spec):
    return ScheduledExecutionContext(
        workspace_uuid='workspace',
        task_uuid='task',
        run_uuid='run',
        occurrence_key='occurrence',
        trigger_source='schedule',
        scheduled_for=None,
        action_type='plugin_handler',
        action_spec={
            'type': 'plugin_handler',
            'installation_uuid': 'installation',
            'handler_key': 'daily',
            'payload': {'value': 1},
            **spec,
        },
    )


def _app(dispatch, *, enabled=True):
    binding = SimpleNamespace(workspace_uuid='workspace')
    connector = SimpleNamespace(
        _known_desired_states={
            'installation': SimpleNamespace(binding=binding, enabled=enabled),
        },
        trigger_scheduled_task=dispatch,
    )
    return SimpleNamespace(plugin_connector=connector, scheduler_mgr=SimpleNamespace(repository=None))


@pytest.mark.asyncio
async def test_plugin_executor_dispatches_with_binding():
    calls = []

    async def dispatch(binding, **data):
        calls.append((binding, data))
        return {'result': {'ok': True}}

    result = await PluginScheduledExecutor(_app(dispatch)).execute(_context())

    assert result.status == 'completed'
    assert calls[0][1]['handler_key'] == 'daily'
    assert calls[0][1]['payload'] == {'value': 1}


@pytest.mark.asyncio
async def test_plugin_executor_skips_disabled_plugin():
    async def dispatch(*args, **kwargs):
        raise AssertionError('disabled plugins must not be called')

    result = await PluginScheduledExecutor(_app(dispatch, enabled=False)).execute(_context())

    assert result.error_bucket == ErrorBucket.SKIPPED
    assert result.status_reason == 'plugin_disabled'


@pytest.mark.asyncio
async def test_plugin_executor_marks_missing_handler_for_rebind():
    async def dispatch(*args, **kwargs):
        from langbot_plugin.entities.io.errors import ActionCallError

        raise ActionCallError('scheduled handler not found')

    updates = []
    alerts = []
    app = _app(dispatch)
    app.scheduler_mgr.repository = SimpleNamespace(update_task=lambda *args, **kwargs: updates.append((args, kwargs)))
    app.scheduler_mgr.alert_notifier = lambda *args: alerts.append(args)

    result = await PluginScheduledExecutor(app).execute(_context())

    assert result.error_bucket == ErrorBucket.PERMANENT_INVALID
    assert result.status_reason == 'needs_rebind'
    assert updates[0][1]['status'] == 'needs_rebind'
    assert alerts[0][1] == 'needs_rebind'


@pytest.mark.asyncio
async def test_plugin_executor_treats_runtime_timeout_as_delivery_unknown():
    async def dispatch(*args, **kwargs):
        from langbot_plugin.entities.io.errors import ActionCallTimeoutError

        raise ActionCallTimeoutError('timed out')

    result = await PluginScheduledExecutor(_app(dispatch)).execute(_context())

    assert result.error_bucket == ErrorBucket.DELIVERY_UNKNOWN
