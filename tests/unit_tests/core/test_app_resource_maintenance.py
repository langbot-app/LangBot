from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from langbot.pkg.core.app import Application


pytestmark = pytest.mark.asyncio


class _TaskManager:
    def __init__(self, stop: asyncio.Event) -> None:
        self.stop = stop
        self.tasks: list[asyncio.Task] = []

    def create_task(self, coro, *, name='', **_kwargs):
        task = asyncio.create_task(coro, name=name)
        self.tasks.append(task)
        return SimpleNamespace(task=task)

    async def wait_all(self) -> None:
        await self.stop.wait()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


async def _wait_forever() -> None:
    await asyncio.Event().wait()


@pytest.mark.session_summary
@pytest.mark.contract('summary_backfill')
async def test_failed_summary_initialization_prevents_producer_startup():
    application = Application()
    bindings = [SimpleNamespace(workspace_uuid=name) for name in ('ready', 'pending', 'next')]
    application.workspace_service = SimpleNamespace(list_active_execution_bindings=AsyncMock(return_value=bindings))
    initialize = AsyncMock(side_effect=[None, RuntimeError('summary initialization failed')])
    application.monitoring_service = SimpleNamespace(initialize_session_summaries=initialize)
    started = []
    application.event_loop_monitor = SimpleNamespace(start=lambda: started.append(True))
    with pytest.raises(RuntimeError, match='summary initialization failed'):
        await application.run()
    assert initialize.await_args_list == [call('ready'), call('pending')]
    assert started == []


@pytest.mark.session_summary
@pytest.mark.contract('summary_backfill')
async def test_cloud_summary_checks_do_not_scan_workspaces_before_producers():
    application = Application()
    application.deployment = SimpleNamespace(multi_workspace_enabled=True)
    application.workspace_service = AsyncMock()
    application.monitoring_service = AsyncMock()

    def producers_starting():
        raise RuntimeError('starting producers')

    application.event_loop_monitor = SimpleNamespace(start=producers_starting)
    with pytest.raises(RuntimeError, match='starting producers'):
        await application.run()
    application.workspace_service.list_active_execution_bindings.assert_not_awaited()
    application.monitoring_service.initialize_session_summaries.assert_not_awaited()


async def test_resource_maintenance_waits_and_shares_workspace_discovery(monkeypatch) -> None:
    async def idle_leases(_ap):
        await _wait_forever()

    monkeypatch.setattr('langbot.pkg.utils.execution_lease.maintain_execution_leases', idle_leases)

    stop = asyncio.Event()
    completed = asyncio.Event()
    discovery_calls = 0
    job_calls: list[str] = []

    async def list_bindings():
        nonlocal discovery_calls
        discovery_calls += 1
        return [
            SimpleNamespace(
                instance_uuid='instance',
                workspace_uuid='workspace',
                placement_generation=1,
            )
        ]

    async def cleanup_monitoring(_context, _retention_days, *, batch_size):
        assert batch_size == 10
        job_calls.append('monitoring')
        return {}

    async def cleanup_storage(_context):
        job_calls.append('storage')
        completed.set()
        return {}

    application = Application()
    application.event_loop = asyncio.get_running_loop()
    application.event_loop_monitor = SimpleNamespace(start=lambda: None)
    application.task_mgr = _TaskManager(stop)
    application.plugin_connector = SimpleNamespace(initialize=lambda: asyncio.sleep(0), schedule_reconnect=lambda: None)
    application.platform_mgr = SimpleNamespace(run=_wait_forever)
    application.ctrl = SimpleNamespace(run=_wait_forever)
    application.http_ctrl = SimpleNamespace(run=_wait_forever)
    application.telemetry = None
    application.workspace_collaboration_service = None
    application.workspace_service = SimpleNamespace(list_active_execution_bindings=list_bindings)
    application.monitoring_service = SimpleNamespace(
        initialize_session_summaries=AsyncMock(), cleanup_expired_records=cleanup_monitoring
    )
    application.maintenance_service = SimpleNamespace(cleanup_expired_files=cleanup_storage)
    application.instance_config = SimpleNamespace(
        data={
            'monitoring': {
                'auto_cleanup': {
                    'enabled': True,
                    'retention_days': 30,
                    'delete_batch_size': 10,
                    'check_interval_hours': 0.00002,
                }
            },
            'storage': {
                'cleanup': {
                    'enabled': True,
                    'check_interval_hours': 0.00002,
                }
            },
        }
    )
    application.logger = SimpleNamespace(
        info=lambda *_args, **_kwargs: None,
        warning=lambda *_args, **_kwargs: None,
        error=lambda *_args, **_kwargs: None,
        debug=lambda *_args, **_kwargs: None,
    )

    async def no_web_info() -> None:
        return None

    application.print_web_access_info = no_web_info
    run_task = asyncio.create_task(application.run())
    try:
        await asyncio.sleep(0.01)
        application.monitoring_service.initialize_session_summaries.assert_awaited_once_with('workspace')
        assert discovery_calls == 1  # Startup only.
        await asyncio.wait_for(completed.wait(), timeout=1)
        assert discovery_calls == 2  # One shared lookup for both maintenance jobs.
        assert job_calls == ['monitoring', 'storage']
    finally:
        stop.set()
        await asyncio.wait_for(run_task, timeout=1)
