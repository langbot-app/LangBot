from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.core.app import Application
from langbot.pkg.core.entities import LifecycleControlScope
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.utils.inflight import InflightHub


@pytest.mark.asyncio
@pytest.mark.parametrize('prior_cancel', [False, True])
async def test_overlapping_platform_shutdown_does_not_cancel_query_cleanup_again(prior_cancel) -> None:
    app = Application()
    app.instance_config = SimpleNamespace(data={})
    app.event_loop = asyncio.get_running_loop()
    app.task_mgr = AsyncTaskManager(app)
    running = asyncio.Event()
    ready = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    async def query():
        if prior_cancel:
            # Catch an earlier cancellation without clearing the Task counter.
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
        running.set()
        try:
            await asyncio.Event().wait()
        finally:
            # Hold the connection close across the later PLATFORM cancellation.
            closing.set()
            await release.wait()
            closed.set()

    async def stop_platform():
        await closing.wait()
        app.task_mgr.cancel_by_scope(LifecycleControlScope.PLATFORM)
        release.set()

    app.platform_mgr = SimpleNamespace(shutdown=stop_platform)
    wrapper = app.task_mgr.create_task(
        query(), kind='query', scopes=[LifecycleControlScope.APPLICATION, LifecycleControlScope.PLATFORM]
    )
    if prior_cancel:
        await asyncio.wait_for(ready.wait(), 2)
        wrapper.cancel()
    await asyncio.wait_for(running.wait(), 2)
    await asyncio.wait_for(app.shutdown(), timeout=2)
    assert wrapper.task.cancelled()
    assert wrapper.task.cancelling() == 1 + int(prior_cancel)
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('awaits_runtime_close', [False, True])
async def test_shutdown_allows_http_to_drain_but_bounds_wait_for_runtime(monkeypatch, awaits_runtime_close):
    app = Application()
    app.instance_config = SimpleNamespace(data={})
    app.event_loop = asyncio.get_running_loop()
    app.task_mgr = AsyncTaskManager(app)
    entered = asyncio.Event()
    runtime_closed = asyncio.Event()
    order = []

    async def stop_scheduler(*, drain_timeout):
        order.append('scheduler')

    async def server():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            order.append('draining')
            if awaits_runtime_close:
                await runtime_closed.wait()
            else:
                await asyncio.sleep(0)
            order.append('http')

    async def close_runtime():
        order.append('runtime')
        runtime_closed.set()

    if awaits_runtime_close:
        monkeypatch.setattr('langbot.pkg.core.app._HTTP_DRAIN_SECONDS', 0.01)
    app.scheduler_mgr = SimpleNamespace(shutdown=stop_scheduler)
    app.http_ctrl = SimpleNamespace(server_task=app.task_mgr.create_task(server()).task)
    app.plugin_connector = SimpleNamespace(aclose=close_runtime)
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.wait_for(app.shutdown(), timeout=2)
    assert order[:2] == ['scheduler', 'draining']
    assert order[2:] == (['runtime', 'http'] if awaits_runtime_close else ['http', 'runtime'])


@pytest.mark.asyncio
async def test_shutdown_ends_idle_monitoring_streams_before_http_drain_and_rejects_late_watchers() -> None:
    app = Application()
    hub = InflightHub()
    loader = AsyncMock(return_value={'items': []})
    streams = [hub.watch('workspace', loader, shutdown=app.shutdown_started) for _ in range(2)]
    for stream in streams:
        assert (await anext(stream))['kind'] == 'snapshot'
    hub.track('workspace', ['run'])
    producer = hub.channels['workspace']['task']
    viewers = [asyncio.create_task(anext(stream, None)) for stream in streams]
    await asyncio.sleep(0)
    assert not app.stopping and not any(task.done() for task in viewers)
    app.task_mgr = SimpleNamespace(
        cancel_by_scope=lambda scope: None, tasks=[SimpleNamespace(task=task) for task in viewers]
    )

    await asyncio.wait_for(app.shutdown(), timeout=2)

    assert app.stopping and all(task.result() is None for task in viewers)
    assert producer.done() and not hub.channels and not hub.run_workspaces
    late = hub.watch('workspace', loader, shutdown=app.shutdown_started)
    assert await anext(late, None) is None
    loader.assert_awaited_once()


@pytest.mark.asyncio
async def test_monitoring_disconnect_and_shutdown_do_not_leak_snapshot_tasks() -> None:
    app = Application()
    hub = InflightHub()
    loading = asyncio.Event()
    closed = asyncio.Event()

    async def blocked_snapshot():
        loading.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    stream = hub.watch('workspace', blocked_snapshot, shutdown=app.shutdown_started)
    listener = asyncio.create_task(anext(stream))
    await asyncio.wait_for(loading.wait(), 2)
    listener.cancel()
    with pytest.raises(asyncio.CancelledError):
        await listener
    await app.shutdown()
    assert closed.is_set() and not hub.channels


@pytest.mark.asyncio
async def test_shutdown_closes_mcp_session_manager_once() -> None:
    app = Application()
    stop_session_manager = AsyncMock()
    app.platform_mgr = SimpleNamespace(shutdown=AsyncMock())
    app.tool_mgr = SimpleNamespace(shutdown=AsyncMock())
    app.model_mgr = SimpleNamespace(shutdown=AsyncMock())
    app.box_service = SimpleNamespace(shutdown=AsyncMock())
    app.plugin_connector = SimpleNamespace(aclose=AsyncMock())
    app.telemetry = SimpleNamespace(shutdown=AsyncMock())
    app.vector_db_mgr = SimpleNamespace(shutdown=AsyncMock())
    app.storage_mgr = SimpleNamespace(shutdown=AsyncMock())
    manifest_provider = SimpleNamespace(aclose=AsyncMock())
    app.deployment = SimpleNamespace(manifest_provider=manifest_provider)
    persistence_engine = SimpleNamespace(dispose=AsyncMock())
    app.persistence_mgr = SimpleNamespace(db=SimpleNamespace(engine=persistence_engine))
    app.http_ctrl = SimpleNamespace(mcp_mount=SimpleNamespace(stop_session_manager=stop_session_manager))

    await app.shutdown()
    await app.shutdown()

    stop_session_manager.assert_awaited_once()
    app.platform_mgr.shutdown.assert_awaited_once()
    app.tool_mgr.shutdown.assert_awaited_once()
    app.model_mgr.shutdown.assert_awaited_once()
    app.box_service.shutdown.assert_awaited_once()
    app.plugin_connector.aclose.assert_awaited_once()
    app.telemetry.shutdown.assert_awaited_once()
    app.vector_db_mgr.shutdown.assert_awaited_once()
    app.storage_mgr.shutdown.assert_awaited_once()
    manifest_provider.aclose.assert_awaited_once()
    persistence_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispose_tracks_only_one_shutdown_task() -> None:
    app = Application()
    app.event_loop = asyncio.get_running_loop()

    app.dispose()
    shutdown_task = app._shutdown_task
    app.dispose()

    assert shutdown_task is not None
    assert app._shutdown_task is shutdown_task
    await shutdown_task

    app.dispose()
    assert app._shutdown_task is shutdown_task


@pytest.mark.asyncio
async def test_runtime_resource_stats_are_aggregate_and_constant_time() -> None:
    app = Application()
    app.event_loop = asyncio.get_running_loop()
    app.blocking_executor = SimpleNamespace(
        snapshot=lambda: {
            'inflight': 3,
            'running': 2,
            'pending': 1,
            'rejected_total': 4,
        }
    )
    app.task_mgr = SimpleNamespace(get_stats=lambda: {'total': 5, 'completed': 2})
    app.query_pool = SimpleNamespace(
        queries=[object()],
        cached_queries={},
        active_query_count_by_workspace={'workspace-a': 1},
    )
    app.model_mgr = SimpleNamespace(
        loaded_workspaces=1,
        evictions_total=2,
        lazy_loads_total=3,
        provider_dict={'provider': object()},
        llm_model_dict={},
        embedding_model_dict={},
        rerank_model_dict={},
    )
    app.platform_mgr = SimpleNamespace(_bots_by_key={})
    app.pipeline_mgr = SimpleNamespace(_pipelines_by_key={})
    app.rag_mgr = SimpleNamespace(knowledge_bases={})
    app.plugin_connector = SimpleNamespace(
        _known_desired_states={'installation': object()},
        _runtime_available=lambda: True,
    )
    app.persistence_mgr = SimpleNamespace(
        get_resource_stats=lambda: {
            'configured_capacity': 20,
            'checked_out': 3,
        }
    )
    app.directory_projection_service = SimpleNamespace(
        resource_snapshot=lambda: {
            'active_workspaces': 10,
            'max_active_workspaces': 1000,
        }
    )
    app.tool_mgr = SimpleNamespace(
        mcp_tool_loader=SimpleNamespace(
            _sessions={},
            _hosted_mcp_tasks=[],
            _host_dispatch_tasks=set(),
        )
    )
    app.telemetry = SimpleNamespace(send_tasks=[])

    stats = app.get_runtime_resource_stats()

    assert stats['asyncio_tasks'] >= 1
    assert stats['event_loop'] == {
        'running': False,
        'samples_total': 0,
        'last_lag_ms': 0,
        'recent_p95_lag_ms': 0,
        'recent_max_lag_ms': 0,
        'max_lag_ms': 0,
    }
    assert stats['blocking_executor']['rejected_total'] == 4
    assert stats['application_tasks'] == {
        'total': 5,
        'completed': 2,
    }
    assert stats['database_pool'] == {
        'configured_capacity': 20,
        'checked_out': 3,
    }
    assert stats['directory'] == {
        'active_workspaces': 10,
        'max_active_workspaces': 1000,
    }
    assert stats['query_pool'] == {
        'queued': 1,
        'cached': 0,
        'active_workspaces': 1,
    }
    assert stats['models']['providers'] == 1
    assert stats['models']['loaded_workspaces'] == 1
    assert stats['models']['evictions_total'] == 2
    assert stats['models']['lazy_loads_total'] == 3
    assert stats['runtimes']['plugin_installations'] == 1
    assert stats['runtimes']['plugin_runtime_connected'] is True


@pytest.mark.asyncio
async def test_start_plugin_runtime_initialization_bypasses_after_commit_gate() -> None:
    app = Application()
    app.plugin_connector = SimpleNamespace(initialize=AsyncMock())
    app.task_mgr = SimpleNamespace(create_task=AsyncMock())

    task = app._start_plugin_runtime_initialization()
    await task

    app.plugin_connector.initialize.assert_awaited_once_with()
    app.task_mgr.create_task.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_cancels_plugin_runtime_initialization_task() -> None:
    app = Application()
    app._plugin_runtime_initialization_task = asyncio.create_task(asyncio.sleep(60))
    app.task_mgr = SimpleNamespace(cancel_by_scope=lambda *_: None, tasks=[])
    app.event_loop_monitor = SimpleNamespace(stop=AsyncMock())
    app.http_ctrl = SimpleNamespace(mcp_mount=None)
    app.platform_mgr = None
    app.tool_mgr = None
    app.model_mgr = None
    app.box_service = None
    app.plugin_connector = None
    app.telemetry = None
    app.vector_db_mgr = None
    app.storage_mgr = None
    app.persistence_mgr = SimpleNamespace(db=SimpleNamespace(engine=SimpleNamespace(dispose=AsyncMock())))
    app.deployment = None

    await app.shutdown()

    assert app._plugin_runtime_initialization_task.cancelled()
