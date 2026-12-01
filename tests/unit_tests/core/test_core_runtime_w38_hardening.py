from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.core.taskmgr import TaskWrapper
from langbot.pkg.discover import engine as discover_engine
from langbot.pkg.plugin.connector import PluginRuntimeConnector
from langbot.pkg.plugin import runtime_ops
from langbot.pkg.telemetry import telemetry as telemetry_module


@pytest.mark.asyncio
async def test_cancelled_task_wrapper_serializes_without_reading_cancelled_exception() -> None:
    app = SimpleNamespace(event_loop=asyncio.get_running_loop(), persistence_mgr=None)

    async def wait_forever() -> None:
        await asyncio.Event().wait()

    wrapper = TaskWrapper(app, wait_forever(), name='cancelled-task')
    wrapper.cancel()
    await asyncio.gather(wrapper.task, return_exceptions=True)

    runtime = wrapper.to_dict()['runtime']
    assert runtime['done'] is True
    assert runtime['exception'] is None
    assert runtime['result'] is None


@pytest.mark.parametrize('source', ['[]', 'null'])
def test_malformed_component_manifest_is_ignored(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    app = SimpleNamespace(logger=Mock())
    discovery = discover_engine.ComponentDiscoveryEngine(app)
    monkeypatch.setattr(discover_engine.importutil, 'read_resource_file', lambda _path: source)

    assert discovery.load_component_manifest('broken.yaml') is None


def test_invalid_component_manifest_yaml_is_logged_and_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    app = SimpleNamespace(logger=Mock())
    discovery = discover_engine.ComponentDiscoveryEngine(app)
    monkeypatch.setattr(discover_engine.importutil, 'read_resource_file', lambda _path: '[')

    assert discovery.load_component_manifest('broken.yaml') is None
    app.logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_plugin_connector_closes_marketplace_upgrade_task() -> None:
    app = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(
            data={
                'plugin': {
                    'enable': True,
                    'worker': {
                        'max_cpus': 1.0,
                        'max_memory_mb': 512,
                        'max_pids': 64,
                        'max_open_files': 128,
                        'max_file_size_mb': 128,
                    },
                },
                'space': {'url': ''},
            }
        ),
        deployment=SimpleNamespace(mode='oss'),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector._marketplace_upgrade_task = asyncio.create_task(asyncio.Event().wait())

    await connector.aclose()

    assert connector._marketplace_upgrade_task is None


def test_plugin_runtime_failure_messages_redact_credentials() -> None:
    fields = PluginRuntimeConnector._runtime_failure_fields(
        'installation-a',
        {
            'installation_uuid': 'installation-a',
            'message': 'request failed token=runtime-secret password=hunter2',
        },
    )

    assert 'runtime-secret' not in fields[2]
    assert 'hunter2' not in fields[2]
    assert '***' in fields[2]


def test_telemetry_log_url_drops_credentials_and_query() -> None:
    safe_log_url = getattr(telemetry_module, '_safe_log_url', lambda value: value)

    result = safe_log_url('https://user:secret@example.com/api/v1/telemetry?token=ingest-secret')

    assert result == 'https://example.com/api/v1/telemetry'
    assert 'secret' not in result
    assert 'token' not in result


def test_runtime_ops_failure_messages_redact_credentials() -> None:
    sanitize = getattr(runtime_ops, '_sanitize_failure_message', lambda value: value)

    result = sanitize('token=space-secret\npassword=hidden')

    assert 'space-secret' not in result
    assert 'hidden' not in result
    assert '***' in result
