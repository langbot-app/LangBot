from __future__ import annotations

from dataclasses import replace
import asyncio
import hashlib
import os
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest


from langbot_plugin.box.client import BoxRuntimeClient, ActionRPCBoxClient
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxBackendUnavailableError,
    BoxError,
    BoxRuntimeUnavailableError,
    BoxSessionConflictError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from langbot_plugin.box.models import (
    SandboxAdmissionPolicy,
    BUILTIN_PROFILES,
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxHostMountMode,
    BoxNetworkMode,
    BoxSessionInfo,
    BoxSpec,
)
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.security import (
    BOX_CONTROL_TOKEN_HEADER,
    BOX_INSTANCE_HEADER,
    BOX_PLACEMENT_GENERATION_HEADER,
    BOX_WORKSPACE_HEADER,
)
from langbot.pkg.box.binding import BoxRunContext, BoxRunPhase, run_context
from langbot.pkg.box.service import BoxService
from langbot.pkg.box.transfers import BoxTransferCoordinator
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.agent.runner.input_media import read_component_bytes
from langbot.pkg.entity.shared_sandbox import SharedSandbox

from tests.utils.box import (
    BOX_CONTEXT as _CONTEXT,
    BOX_ACTION_CONTEXT as _ACTION_CONTEXT,
    FakeBackend,
    InProcessBoxRuntimeClient,
    docker_box,
    make_app,
    make_query,
    make_selected_file,
)


@pytest.mark.asyncio
async def test_docker_fixture_surfaces_cleanup_errors_and_restores_app(tmp_path, monkeypatch):
    app = make_app(Mock(), enabled=False)
    config = app.instance_config.data['box']
    original = dict(config)
    shutdown = AsyncMock(side_effect=RuntimeError('could not stop session'))
    monkeypatch.setattr('tests.utils.box.FixtureDockerBackend.is_available', AsyncMock(return_value=True))
    monkeypatch.setattr(BoxRuntime, 'initialize', AsyncMock())
    monkeypatch.setattr(BoxRuntime, 'shutdown', shutdown)
    with pytest.raises(RuntimeError, match='could not stop session'):
        async with docker_box(app, tmp_path) as box:
            assert app.box_service is box
            assert config['enabled'] and config['backend'] == 'docker'
    shutdown.assert_awaited_once()
    assert not hasattr(app, 'box_service')
    assert config == original


@pytest.mark.asyncio
async def test_box_service_without_explicit_client_initializes_internal_connector(monkeypatch: pytest.MonkeyPatch):
    connector = Mock()
    connector.client = Mock()
    connector.initialize = AsyncMock()

    monkeypatch.setattr('langbot.pkg.box.service.BoxRuntimeConnector', Mock(return_value=connector))

    service = BoxService(make_app(Mock()))
    await service.initialize()

    assert service.client is connector.client
    connector.initialize.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['offline', 'incompatible', 'wrapped-incompatible'])
async def test_network_startup_distinguishes_offline_and_incompatible_runtime(failure):
    from langbot_plugin.box import errors

    compatibility = getattr(errors, 'BoxRuntimeCompatibilityError', None)
    if compatibility is None:
        pytest.skip('typed network compatibility requires the coordinated SDK')
    app = make_app(Mock())
    app.instance_config.data['box']['file_transfer_mode'] = 'network'
    error = errors.BoxRuntimeUnavailableError('offline')
    if failure == 'incompatible':
        error = compatibility('unsupported protocol')
    elif failure == 'wrapped-incompatible':
        error.__cause__ = compatibility('unsupported protocol')
    client = Mock(spec=BoxRuntimeClient)
    client.initialize = AsyncMock(side_effect=error)
    service = BoxService(app, client=client)
    if failure == 'offline':
        await service.initialize()
        assert service.available is False
    else:
        with pytest.raises(errors.BoxRuntimeUnavailableError):
            await service.initialize()


@pytest.mark.asyncio
async def test_cloud_initialize_validation_failure_closes_connector_and_cancels_reconnect(
    monkeypatch: pytest.MonkeyPatch,
):
    logger = Mock()
    app = make_app(logger)
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    app.instance_config.data['box'].update(
        {
            'backend': 'nsjail',
            'runtime': {'endpoint': 'ws://box:5410'},
            'admission': SandboxAdmissionPolicy(required=True, workspace_quota_mb=32).model_dump(),
        }
    )
    connector = Mock()
    connector.client = Mock(spec=BoxRuntimeClient)
    connector.initialize = AsyncMock()
    connector.aclose = AsyncMock()
    connector.runtime_disconnect_callback = Mock()
    monkeypatch.setattr('langbot.pkg.box.service.BoxRuntimeConnector', Mock(return_value=connector))
    service = BoxService(app)
    readiness_error = BoxValidationError('Cloud Box nsjail isolation readiness failed')
    service._verify_cloud_runtime = AsyncMock(side_effect=readiness_error)
    reconnect_task = asyncio.create_task(asyncio.Event().wait())
    service._reconnect_task = reconnect_task
    service._reconnecting = True

    with pytest.raises(BoxValidationError) as exc_info:
        await service.initialize()

    assert exc_info.value is readiness_error
    assert service.available is False
    assert service._closing is True
    assert service._reconnecting is False
    assert service._reconnect_task is None
    assert reconnect_task.cancelled()
    assert connector.runtime_disconnect_callback is None
    connector.aclose.assert_awaited_once()


def test_box_service_never_assumes_shared_filesystem_or_emits_host_path(tmp_path):
    logger = Mock()
    host_root = tmp_path / 'box'
    service = BoxService(make_app(logger, host_root=str(host_root)), client=Mock(spec=BoxRuntimeClient))

    assert not hasattr(service, 'shares_filesystem_with_box')
    assert not hasattr(service, 'host_root')
    assert not hasattr(service, 'default_workspace')
    spec = service.build_spec({'cmd': 'echo hi', 'session_id': 'private-workspace'})
    assert spec.host_path is None
    assert not (host_root / 'default').exists()


@pytest.mark.asyncio
async def test_cloud_initialize_succeeds_without_shared_volume(tmp_path):
    logger = Mock()
    backend = FakeBackend(logger)
    backend.name = 'nsjail'
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'runtime-data')
    app = make_app(logger)
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    app.instance_config.data['box'].update(
        {
            'backend': 'nsjail',
            'runtime': {'endpoint': 'ws://box:5410'},
            'admission': SandboxAdmissionPolicy(required=True, workspace_quota_mb=32).model_dump(),
        }
    )
    runtime.init(app.instance_config.data['box'])
    backend.strict_readiness_checks = ('namespace_isolation',)
    backend.get_readiness = AsyncMock(return_value={'available': True, 'namespace_isolation': True})
    service = BoxService(app, client=InProcessBoxRuntimeClient(logger, runtime))

    await service.initialize()

    assert service.available is True
    await service.shutdown()
    await runtime.shutdown()


def test_box_build_spec_injects_local_default_env():
    logger = Mock()
    app = make_app(logger)
    app.instance_config.data['box']['local']['env'] = {'JENKINS_BASE_URL': 'https://jenkins.example.com'}
    service = BoxService(app, client=Mock())

    spec = service.build_spec({'cmd': 'echo hi', 'session_id': 'default-env'})

    assert spec.env == {'JENKINS_BASE_URL': 'https://jenkins.example.com'}


def test_box_build_spec_per_call_env_overrides_local_default():
    logger = Mock()
    app = make_app(logger)
    app.instance_config.data['box']['local']['env'] = {
        'JENKINS_BASE_URL': 'https://default.example.com',
        'KEEP_ME': 'yes',
    }
    service = BoxService(app, client=Mock())

    spec = service.build_spec(
        {'cmd': 'echo hi', 'session_id': 'override-env', 'env': {'JENKINS_BASE_URL': 'https://override.example.com'}}
    )

    assert spec.env == {'JENKINS_BASE_URL': 'https://override.example.com', 'KEEP_ME': 'yes'}


def test_box_build_spec_ignores_invalid_local_env_entries():
    logger = Mock()
    app = make_app(logger)
    app.instance_config.data['box']['local']['env'] = {
        'OK': 'value',
        '': 'empty-key',
        '   ': 'blank-key',
        'BAD_VALUE': 123,
        3: 'non-string-key',
    }
    service = BoxService(app, client=Mock())

    spec = service.build_spec({'cmd': 'echo hi', 'session_id': 'invalid-env'})

    assert spec.env == {'OK': 'value'}

    app.instance_config.data['box']['local']['env'] = 'not-a-dict'
    service = BoxService(app, client=Mock())
    spec = service.build_spec({'cmd': 'echo hi', 'session_id': 'non-dict-env'})

    assert spec.env == {}


def test_box_build_spec_ignores_local_env_in_multi_workspace_deployment():
    logger = Mock()
    app = make_app(logger)
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    app.instance_config.data['box'].update(
        {
            'backend': 'nsjail',
            'runtime': {'endpoint': 'ws://box:5410'},
            'admission': SandboxAdmissionPolicy(required=True, workspace_quota_mb=32).model_dump(),
        }
    )
    app.instance_config.data['box']['local']['env'] = {'JENKINS_BASE_URL': 'https://jenkins.example.com'}
    service = BoxService(app, client=Mock())

    spec = service.build_spec({'cmd': 'echo hi', 'session_id': 'cloud-env', 'env': {'PER_CALL': '1'}})

    assert service.default_env == {}
    assert spec.env == {'PER_CALL': '1'}
    logger.warning.assert_any_call('box.local.env is ignored in multi-workspace deployments.')


@pytest.mark.asyncio
async def test_box_service_get_sessions_delegates_to_client():
    client = Mock()
    client.get_sessions = AsyncMock(return_value=[{'session_id': 'test-session'}])

    service = BoxService(make_app(Mock()), client=client)
    service._available = True

    sessions = await service.get_sessions(_CONTEXT)

    assert sessions == [{'session_id': 'test-session'}]
    client.get_sessions.assert_awaited_once_with(action_context=_ACTION_CONTEXT)


@pytest.mark.asyncio
async def test_box_service_get_sessions_raises_typed_error_when_runtime_unavailable():
    client = Mock()
    client.get_sessions = AsyncMock()

    service = BoxService(make_app(Mock()), client=client)
    service._available = False

    with pytest.raises(BoxRuntimeUnavailableError):
        await service.get_sessions(_CONTEXT)
    client.get_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_box_service_get_storage_analysis_is_binding_checked_and_scoped():
    client = Mock()
    client.get_storage_analysis = AsyncMock(return_value={'total_size_bytes': 42, 'directories': []})

    service = BoxService(make_app(Mock()), client=client)
    service._available = True

    result = await service.get_storage_analysis(_CONTEXT)

    assert result == {'total_size_bytes': 42, 'directories': []}
    client.get_storage_analysis.assert_awaited_once_with(action_context=_ACTION_CONTEXT)


@pytest.mark.asyncio
async def test_box_service_relay_connection_is_binding_checked_and_scoped():
    app = make_app(Mock())
    client = Mock()
    client.get_managed_process_websocket_url = Mock(
        return_value='ws://box/v1/sessions/physical/managed-process/server-a/ws'
    )
    connector = Mock()
    connector.ws_relay_base_url = 'http://box:5410'
    connector.get_relay_headers = Mock(
        return_value={
            BOX_CONTROL_TOKEN_HEADER: 'secret',
            BOX_INSTANCE_HEADER: _CONTEXT.instance_uuid,
            BOX_WORKSPACE_HEADER: _CONTEXT.workspace_uuid,
            BOX_PLACEMENT_GENERATION_HEADER: '1',
        }
    )
    service = BoxService(app, client=client)
    service._runtime_connector = connector

    url, headers = await service.get_managed_process_websocket_connection(
        _CONTEXT,
        'mcp-shared',
        'server-a',
    )

    assert url == 'ws://box/v1/sessions/physical/managed-process/server-a/ws'
    assert headers[BOX_WORKSPACE_HEADER] == _CONTEXT.workspace_uuid
    assert headers[BOX_PLACEMENT_GENERATION_HEADER] == '1'
    app.workspace_service.get_execution_binding.assert_awaited_once_with(
        _CONTEXT.workspace_uuid,
        expected_generation=_CONTEXT.placement_generation,
    )
    action_context = connector.get_relay_headers.call_args.args[0]
    assert action_context == _ACTION_CONTEXT
    client.get_managed_process_websocket_url.assert_called_once_with(
        'mcp-shared',
        'http://box:5410',
        'server-a',
        action_context=_ACTION_CONTEXT,
    )


@pytest.mark.asyncio
async def test_box_service_relay_connection_rejects_stale_binding():
    app = make_app(Mock())
    app.workspace_service.get_execution_binding.return_value = SimpleNamespace(
        instance_uuid=_CONTEXT.instance_uuid,
        workspace_uuid=_CONTEXT.workspace_uuid,
        placement_generation=2,
    )
    client = Mock()
    service = BoxService(app, client=client)
    service._runtime_connector = Mock()

    with pytest.raises(BoxValidationError, match='stale Workspace placement'):
        await service.get_managed_process_websocket_connection(
            _CONTEXT,
            'mcp-shared',
            'server-a',
        )

    service._runtime_connector.get_relay_headers.assert_not_called()


def test_box_service_dispose_delegates_to_internal_connector(monkeypatch: pytest.MonkeyPatch):
    connector = Mock()
    connector.client = Mock()

    monkeypatch.setattr('langbot.pkg.box.service.BoxRuntimeConnector', Mock(return_value=connector))

    service = BoxService(make_app(Mock()))
    service.dispose()

    connector.dispose.assert_called_once()


@pytest.mark.asyncio
async def test_box_service_dispose_schedules_shutdown_on_event_loop(monkeypatch: pytest.MonkeyPatch):
    connector = Mock()
    connector.client = Mock()
    connector.dispose = Mock()

    monkeypatch.setattr('langbot.pkg.box.service.BoxRuntimeConnector', Mock(return_value=connector))

    app = make_app(Mock())
    loop = asyncio.get_running_loop()
    app.event_loop = loop

    service = BoxService(app)
    service.shutdown = AsyncMock()

    service.dispose()
    await asyncio.sleep(0)

    connector.dispose.assert_not_called()
    service.shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_box_service_shutdown_reaps_connector_when_runtime_rpc_is_offline(
    monkeypatch: pytest.MonkeyPatch,
):
    connector = Mock()
    connector.client = Mock()
    connector.client.shutdown = AsyncMock(side_effect=RuntimeError('offline'))
    connector.aclose = AsyncMock()

    monkeypatch.setattr('langbot.pkg.box.service.BoxRuntimeConnector', Mock(return_value=connector))

    service = BoxService(make_app(Mock()))
    await service.shutdown()

    connector.client.shutdown.assert_awaited_once()
    connector.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_box_service_reconnect_restores_availability(
    monkeypatch: pytest.MonkeyPatch,
):
    app = make_app(Mock())
    service = BoxService(app, client=Mock(spec=BoxRuntimeClient))
    connector = Mock()
    connector.reconnect = AsyncMock()
    monkeypatch.setattr('langbot.pkg.box.service.asyncio.sleep', AsyncMock())

    await service._reconnect_loop(connector)

    connector.reconnect.assert_awaited_once()
    assert service.available is True


@pytest.mark.asyncio
async def test_reconnect_backs_off_after_disconnect_callback_and_failure(monkeypatch):
    service = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    service._reconnect_task = asyncio.current_task()
    connector = Mock()
    delays = []
    monkeypatch.setattr('langbot.pkg.box.service.asyncio.sleep', AsyncMock(side_effect=delays.append))

    async def reconnect():
        if connector.reconnect.await_count <= 3:
            await service._on_runtime_disconnect(connector)
            raise ConnectionError('refused')

    connector.reconnect = AsyncMock(side_effect=reconnect)
    await service._reconnect_loop(connector)

    assert delays == [3, 6, 12, 24]
    assert service.available is True


@pytest.mark.asyncio
async def test_reconnect_limits_immediate_retries_after_verification_disconnect(monkeypatch):
    service = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    service._reconnect_task = asyncio.current_task()
    connector = Mock(reconnect=AsyncMock())
    delays = []
    monkeypatch.setattr('langbot.pkg.box.service.asyncio.sleep', AsyncMock(side_effect=delays.append))

    async def verify():
        if connector.reconnect.await_count <= 2:
            await service._on_runtime_disconnect(connector)

    service._verify_cloud_runtime = verify
    await service._reconnect_loop(connector)

    assert delays == [3, 0, 3]
    assert service.available is True


@pytest.mark.asyncio
async def test_cloud_box_service_reconnect_restores_runtime_only(
    monkeypatch: pytest.MonkeyPatch,
):
    app = make_app(Mock())
    service = BoxService(app, client=Mock(spec=BoxRuntimeClient))
    service._cloud_managed = True
    connector = Mock()
    connector.reconnect = AsyncMock()
    service._verify_cloud_runtime = AsyncMock()
    monkeypatch.setattr('langbot.pkg.box.service.asyncio.sleep', AsyncMock())

    await service._reconnect_loop(connector)

    connector.reconnect.assert_awaited_once()
    service._verify_cloud_runtime.assert_awaited_once()
    assert service.available is True


@pytest.mark.asyncio
async def test_box_runtime_reuses_request_session(tmp_path):
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'box')
    await runtime.initialize()

    first = BoxSpec.model_validate({'cmd': 'echo first', 'session_id': 'req-1'})
    second = BoxSpec.model_validate({'cmd': 'echo second', 'session_id': 'req-1'})

    await runtime.execute(first, action_context=_ACTION_CONTEXT)
    await runtime.execute(second, action_context=_ACTION_CONTEXT)

    assert backend.start_calls == ['req-1']
    assert backend.exec_calls == [('req-1', 'echo first'), ('req-1', 'echo second')]
    await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['success', 'exit_error', 'box_error', 'timeout'])
async def test_execution_telemetry_counts_sandbox_outcomes(outcome):
    from langbot.pkg.telemetry import trace
    from tests.unit_tests.telemetry.test_trace import make_counters

    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    app = make_app(logger)
    _, counters = make_counters()
    app.telemetry = SimpleNamespace(execution=counters)
    service = BoxService(app, client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()
    if outcome == 'box_error':
        service.client.execute = AsyncMock(side_effect=BoxError('backend failed'))
    elif outcome in {'exit_error', 'timeout'}:
        service.client.execute = AsyncMock(
            return_value=BoxExecutionResult(
                session_id='person_test_user',
                backend_name='fake',
                status=BoxExecutionStatus.TIMED_OUT if outcome == 'timeout' else BoxExecutionStatus.COMPLETED,
                exit_code=None if outcome == 'timeout' else 1,
                stdout='',
                stderr='private output',
                duration_ms=1,
            )
        )
    binding = trace.bind()
    try:
        if outcome == 'box_error':
            with pytest.raises(BoxError):
                await service.execute_tool({'command': 'private command'}, make_query())
        else:
            await service.execute_tool({'command': 'private command'}, make_query())
        expected = {'execs': 1}
        if outcome != 'success':
            expected['errors'] = 1
        assert binding.state.features == {'sandbox': expected}
    finally:
        trace.unbind_root(binding)
        await service.shutdown()


@pytest.mark.asyncio
async def test_box_client_timings_use_only_the_bound_run_id():
    logger = Mock()
    runtime = BoxRuntime(logger=logger, backends=[FakeBackend(logger)])
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()
    try:
        with patch('langbot.pkg.box.service.perf') as timing:
            result = await service.execute_tool({'command': 'private command'}, make_query(7))
        assert result['ok'] is True
        assert [(call.args, call.kwargs) for call in timing.span.call_args_list] == [
            ((stage,), {'run_id': 'run-7'}) for stage in ('box.placement', 'box.client', 'box.revalidate')
        ]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_box_service_defaults_session_id_from_query():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    result = await service.execute_tool({'command': 'pwd'}, make_query(7))

    assert result['session_id'] == 'person_test_user'
    assert result['ok'] is True
    assert backend.start_calls == ['person_test_user']


@pytest.mark.asyncio
async def test_box_service_fails_closed_when_backend_unavailable():
    logger = Mock()
    backend = FakeBackend(logger, available=False)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    with pytest.raises(BoxBackendUnavailableError):
        await service.execute_tool({'command': 'echo hello'}, make_query(9))


@pytest.mark.asyncio
async def test_box_service_rejects_caller_host_mount_and_allocates_runtime_workspace(tmp_path):
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'runtime-box')
    host_dir = tmp_path / 'mounted-workspace'
    host_dir.mkdir()
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()
    try:
        with pytest.raises(BoxAdmissionError, match='Host filesystem mounts are not supported'):
            await service.execute_spec_payload(
                {
                    'cmd': 'pwd',
                    'host_path': str(host_dir),
                    'host_path_mode': BoxHostMountMode.READ_WRITE.value,
                    'session_id': 'person_test_user',
                },
                make_query(11),
            )
        assert backend.start_calls == []

        result = await service.execute_tool({'command': 'pwd'}, make_query(15))
        assert result['ok'] is True
        assert backend.start_calls == ['person_test_user']
        assert backend.exec_calls == [('person_test_user', 'pwd')]
        assert '.langbot-network-workspaces' in (backend.start_specs[0].host_path or '')
    finally:
        await service.shutdown()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_box_runtime_rejects_resource_limit_conflict_in_same_session(tmp_path):
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'box')
    await runtime.initialize()

    first = BoxSpec.model_validate({'cmd': 'echo first', 'session_id': 'req-resource', 'cpus': 1.0})
    second = BoxSpec.model_validate({'cmd': 'echo second', 'session_id': 'req-resource', 'cpus': 2.0})

    await runtime.execute(first, action_context=_ACTION_CONTEXT)

    with pytest.raises(BoxSessionConflictError):
        await runtime.execute(second, action_context=_ACTION_CONTEXT)
    await runtime.shutdown()


# ── Truncation tests ──────────────────────────────────────────────────


class FakeBackendWithOutput(FakeBackend):
    """FakeBackend that returns configurable stdout/stderr."""

    def __init__(self, logger: Mock, stdout: str = '', stderr: str = ''):
        super().__init__(logger)
        self._stdout = stdout
        self._stderr = stderr

    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        self.exec_calls.append((session.session_id, spec.cmd))
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=self.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout=self._stdout,
            stderr=self._stderr,
            duration_ms=5,
        )


class FakeBackendWritingFiles(FakeBackend):
    """Fake backend that writes files into the mounted host workspace during exec."""

    def __init__(self, logger: Mock, files_to_write: list[tuple[str, int]]):
        super().__init__(logger)
        self._files_to_write = files_to_write

    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        self.exec_calls.append((session.session_id, spec.cmd))
        if session.host_path:
            for relative_path, size in self._files_to_write:
                host_path = os.path.join(session.host_path, relative_path)
                os.makedirs(os.path.dirname(host_path), exist_ok=True)
                with open(host_path, 'wb') as f:
                    f.write(b'x' * size)
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=self.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout='wrote files',
            stderr='',
            duration_ms=5,
        )


@pytest.mark.asyncio
async def test_truncate_short_output_unchanged():
    logger = Mock()
    backend = FakeBackendWithOutput(logger, stdout='hello world')
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime), output_limit_chars=100)
    await service.initialize()

    result = await service.execute_tool({'command': 'echo hello'}, make_query(20))

    assert result['stdout'] == 'hello world'
    assert result['stdout_truncated'] is False


@pytest.mark.asyncio
async def test_truncate_preserves_head_and_tail():
    logger = Mock()
    # Build output: "AAAA...BBB..." where each section is identifiable
    head_marker = 'HEAD_START|'
    tail_marker = '|TAIL_END'
    filler = 'x' * 500
    big_output = f'{head_marker}{filler}{tail_marker}'

    backend = FakeBackendWithOutput(logger, stdout=big_output)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    limit = 100
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime), output_limit_chars=limit)
    await service.initialize()

    result = await service.execute_tool({'command': 'cat big'}, make_query(21))

    assert result['stdout_truncated'] is True
    stdout = result['stdout']
    # Head part should contain the head marker
    assert stdout.startswith(head_marker)
    # Tail part should contain the tail marker
    assert stdout.endswith(tail_marker)
    # Should contain the truncation notice
    assert 'characters truncated' in stdout
    assert len(stdout) <= limit


@pytest.mark.asyncio
async def test_truncate_at_exact_limit_not_truncated():
    logger = Mock()
    exact_output = 'a' * 200
    backend = FakeBackendWithOutput(logger, stdout=exact_output)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime), output_limit_chars=200)
    await service.initialize()

    result = await service.execute_tool({'command': 'echo a'}, make_query(22))

    assert result['stdout'] == exact_output
    assert result['stdout_truncated'] is False


@pytest.mark.asyncio
async def test_truncate_stderr_independently():
    logger = Mock()
    backend = FakeBackendWithOutput(logger, stdout='short', stderr='E' * 300)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime), output_limit_chars=100)
    await service.initialize()

    result = await service.execute_tool({'command': 'fail'}, make_query(23))

    assert result['stdout_truncated'] is False
    assert result['stderr_truncated'] is True
    assert 'characters truncated' in result['stderr']
    assert len(result['stderr']) <= 100


# ── Profile tests ─────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize('profile_name,network', [('default', BoxNetworkMode.ON), ('offline', BoxNetworkMode.OFF)])
async def test_profile_default_provides_defaults(profile_name, network):
    """When tool call omits network/image, profile defaults are used."""
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger, profile=profile_name), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    result = await service.execute_tool({'command': 'echo hi'}, make_query(30))

    assert result['ok'] is True
    spec = backend.start_specs[0]
    profile = BUILTIN_PROFILES[profile_name]
    assert spec.network == network
    assert spec.image == profile.image
    assert spec.timeout_sec == profile.timeout_sec


@pytest.mark.asyncio
async def test_profile_unlocked_field_can_be_overridden():
    """Spec payload can override unlocked profile fields."""
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    result = await service.execute_spec_payload(
        {'cmd': 'echo hi', 'timeout_sec': 60, 'network': 'off', 'session_id': 'person_test_user'},
        make_query(31),
    )

    assert result['ok'] is True
    spec = backend.start_specs[0]
    assert spec.timeout_sec == 60
    assert spec.network == BoxNetworkMode.OFF


@pytest.mark.asyncio
async def test_profile_locked_field_cannot_be_overridden():
    """offline_readonly profile locks network and host_path_mode."""
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(
        make_app(logger, profile='offline_readonly'), client=InProcessBoxRuntimeClient(logger, runtime)
    )
    await service.initialize()

    result = await service.execute_spec_payload(
        {'cmd': 'echo hi', 'network': 'on', 'host_path_mode': 'rw', 'session_id': 'person_test_user'},
        make_query(32),
    )

    assert result['ok'] is True
    spec = backend.start_specs[0]
    assert spec.network == BoxNetworkMode.OFF
    assert spec.host_path_mode == BoxHostMountMode.READ_ONLY


@pytest.mark.asyncio
async def test_profile_timeout_clamped_to_max():
    """timeout_sec exceeding max_timeout_sec is clamped."""
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    result = await service.execute_tool({'command': 'echo hi', 'timeout_sec': 999}, make_query(33))

    assert result['ok'] is True
    spec = backend.start_specs[0]
    # default profile max_timeout_sec = 120
    assert spec.timeout_sec == 120


@pytest.mark.asyncio
@pytest.mark.parametrize('timeout_value', ['999', 999.0])
async def test_profile_timeout_clamped_for_coercible_inputs(timeout_value):
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    await service.execute_tool({'command': 'echo hi', 'timeout_sec': timeout_value}, make_query(34))

    spec = backend.start_specs[0]
    assert spec.timeout_sec == 120


def test_unknown_profile_raises_error():
    """Config referencing a non-existent profile name raises immediately."""
    logger = Mock()
    runtime = BoxRuntime(logger=logger, backends=[FakeBackend(logger)], session_ttl_sec=300)
    with pytest.raises(BoxValidationError, match='unknown box profile'):
        BoxService(make_app(logger, profile='nonexistent'), client=InProcessBoxRuntimeClient(logger, runtime))


def test_builtin_profiles_are_consistent():
    """Basic sanity check on all built-in profiles."""
    assert 'default' in BUILTIN_PROFILES
    assert 'offline' in BUILTIN_PROFILES
    assert 'offline_readonly' in BUILTIN_PROFILES
    assert 'network_basic' in BUILTIN_PROFILES
    assert 'network_extended' in BUILTIN_PROFILES

    default = BUILTIN_PROFILES['default']
    assert default.network == BoxNetworkMode.ON
    assert BUILTIN_PROFILES['offline'] == default.model_copy(update={'name': 'offline', 'network': BoxNetworkMode.OFF})

    offline = BUILTIN_PROFILES['offline_readonly']
    assert offline.network == BoxNetworkMode.OFF
    assert offline.host_path_mode == BoxHostMountMode.READ_ONLY
    assert 'network' in offline.locked
    assert 'host_path_mode' in offline.locked
    assert 'read_only_rootfs' in offline.locked
    assert offline.max_timeout_sec <= BUILTIN_PROFILES['default'].max_timeout_sec

    basic = BUILTIN_PROFILES['network_basic']
    assert basic.network == BoxNetworkMode.ON
    assert basic.read_only_rootfs is True

    extended = BUILTIN_PROFILES['network_extended']
    assert extended.network == BoxNetworkMode.ON
    assert extended.read_only_rootfs is False
    assert extended.cpus > BUILTIN_PROFILES['default'].cpus
    assert extended.memory_mb > BUILTIN_PROFILES['default'].memory_mb


@pytest.mark.asyncio
async def test_profile_default_applies_resource_limits(monkeypatch):
    """Default profile resource limits are applied to BoxSpec."""
    profile = BUILTIN_PROFILES['default'].model_copy(
        update={
            'cpus': 0.75,
            'memory_mb': 320,
            'pids_limit': 37,
            'read_only_rootfs': False,
            'workspace_quota_mb': 19,
        }
    )
    monkeypatch.setitem(BUILTIN_PROFILES, 'default', profile)
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    await service.execute_tool({'command': 'echo hi'}, make_query(40))

    spec = backend.start_specs[0]
    profile = BUILTIN_PROFILES['default']
    assert spec.cpus == profile.cpus
    assert spec.memory_mb == profile.memory_mb
    assert spec.pids_limit == profile.pids_limit
    assert spec.read_only_rootfs == profile.read_only_rootfs
    assert spec.workspace_quota_mb == profile.workspace_quota_mb


@pytest.mark.asyncio
async def test_box_service_applies_workspace_quota_from_config(tmp_path):
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'box')
    app = make_app(logger, workspace_quota_mb=32)
    service = BoxService(app, client=InProcessBoxRuntimeClient(logger, runtime))

    await service.initialize()
    try:
        await service.execute_tool({'command': 'echo hi'}, make_query(43))
        assert backend.start_specs[0].workspace_quota_mb == 32
    finally:
        await service.shutdown()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_box_service_rejects_and_cleans_up_when_execution_exceeds_workspace_quota(tmp_path):
    logger = Mock()
    backend = FakeBackendWritingFiles(logger, files_to_write=[('output.bin', 2 * 1024 * 1024)])
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'box')
    app = make_app(logger, workspace_quota_mb=1)
    service = BoxService(app, client=InProcessBoxRuntimeClient(logger, runtime))

    await service.initialize()
    try:
        with pytest.raises(BoxValidationError, match='workspace quota exceeded'):
            await service.execute_tool({'command': 'generate-output'}, make_query(45))

        assert backend.start_calls == ['person_test_user']
        assert backend.stop_calls == ['person_test_user']
    finally:
        await service.shutdown()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_profile_offline_readonly_locks_read_only_rootfs():
    """offline_readonly locks read_only_rootfs so it cannot be overridden."""
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(
        make_app(logger, profile='offline_readonly'), client=InProcessBoxRuntimeClient(logger, runtime)
    )
    await service.initialize()

    await service.execute_spec_payload(
        {'cmd': 'echo hi', 'read_only_rootfs': False, 'session_id': 'person_test_user'}, make_query(41)
    )

    spec = backend.start_specs[0]
    assert spec.read_only_rootfs is True


@pytest.mark.asyncio
async def test_profile_network_extended_has_relaxed_limits():
    """network_extended profile provides higher resource limits."""
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(
        make_app(logger, profile='network_extended'), client=InProcessBoxRuntimeClient(logger, runtime)
    )
    await service.initialize()

    await service.execute_tool({'command': 'echo hi'}, make_query(42))

    spec = backend.start_specs[0]
    assert spec.network == BoxNetworkMode.ON
    assert spec.cpus == 2.0
    assert spec.memory_mb == 1024
    assert spec.read_only_rootfs is False


def test_box_spec_validates_resource_limits():
    """BoxSpec rejects invalid resource limit values."""
    with pytest.raises(Exception):
        BoxSpec.model_validate({'cmd': 'echo', 'session_id': 's1', 'cpus': 0})
    with pytest.raises(Exception):
        BoxSpec.model_validate({'cmd': 'echo', 'session_id': 's1', 'memory_mb': 10})
    with pytest.raises(Exception):
        BoxSpec.model_validate({'cmd': 'echo', 'session_id': 's1', 'pids_limit': 0})
    with pytest.raises(Exception):
        BoxSpec.model_validate({'cmd': 'echo', 'session_id': 's1', 'workspace_quota_mb': -1})


# ── Observability tests ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_runtime_get_status_reports_backend_and_sessions(tmp_path):
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'box')
    await runtime.initialize()

    status = await runtime.get_status()
    assert status['backend']['name'] == 'fake'
    assert status['backend']['available'] is True
    assert status['active_sessions'] == 0

    await runtime.execute(
        BoxSpec.model_validate({'cmd': 'echo', 'session_id': 'obs-1'}), action_context=_ACTION_CONTEXT
    )
    status = await runtime.get_status()
    assert status['active_sessions'] == 1
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_runtime_get_sessions_returns_session_info(tmp_path):
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'box')
    await runtime.initialize()

    await runtime.execute(
        BoxSpec.model_validate({'cmd': 'echo', 'session_id': 'obs-2'}), action_context=_ACTION_CONTEXT
    )
    sessions = runtime.get_sessions()
    assert len(sessions) == 1
    assert sessions[0]['session_id'] == 'obs-2'
    assert sessions[0]['backend_name'] == 'fake'
    assert 'created_at' in sessions[0]
    assert 'last_used_at' in sessions[0]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_runtime_get_backend_info_when_no_backend():
    logger = Mock()
    backend = FakeBackend(logger, available=False)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()

    info = await runtime.get_backend_info()
    assert info['name'] is None
    assert info['available'] is False


@pytest.mark.asyncio
async def test_workspace_selection_reuses_connected_runtime_backend_info():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    client = InProcessBoxRuntimeClient(logger, runtime)
    client.get_backend_info = AsyncMock(return_value={'name': 'fake', 'available': True})
    service = BoxService(make_app(logger), client=client)
    await service.initialize()

    with patch(
        'langbot.pkg.box.settings.get_settings',
        new=AsyncMock(return_value={'backend': None, 'e2b': {}, 'limits': {}}),
    ):
        first = await service.resolve_workspace_selection(_CONTEXT)
        second = await service.resolve_workspace_selection(_CONTEXT)

    assert first['backend'] == second['backend'] == 'fake'
    client.get_backend_info.assert_awaited_once()


@pytest.mark.asyncio
async def test_service_records_errors_on_failure():
    logger = Mock()
    backend = FakeBackend(logger, available=False)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    with pytest.raises(Exception):
        await service.execute_tool({'command': 'echo hello'}, make_query(50))

    errors = service.get_recent_errors(_CONTEXT)
    assert len(errors) == 1
    assert errors[0]['type'] == 'BoxBackendUnavailableError'
    assert errors[0]['query_id'] == '50'
    assert 'timestamp' in errors[0]


@pytest.mark.asyncio
async def test_service_error_ring_buffer_capped():
    logger = Mock()
    backend = FakeBackend(logger, available=False)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    for i in range(60):
        with pytest.raises(Exception):
            await service.execute_tool({'command': 'fail'}, make_query(100 + i))

    errors = service.get_recent_errors(_CONTEXT)
    assert len(errors) == 50
    # Oldest should have been evicted, newest kept
    assert errors[0]['query_id'] == '110'
    assert errors[-1]['query_id'] == '159'


@pytest.mark.asyncio
async def test_service_get_status_aggregates_runtime_and_profile():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    status = await service.get_status(_CONTEXT)
    assert status['profile'] == 'default'
    assert status['backend']['name'] == 'fake'
    assert status['backend']['available'] is True
    assert status['active_sessions'] == 0
    assert status['recent_error_count'] == 0


# ── In-process RPC client/server tests ─────────────────────────────────


class _QueueConnection:
    """In-process Connection backed by asyncio Queues — no real IO."""

    def __init__(self, rx: asyncio.Queue[str], tx: asyncio.Queue[str]):
        self._rx = rx
        self._tx = tx

    async def send(self, message: str) -> None:
        await self._tx.put(message)

    async def receive(self) -> str:
        return await self._rx.get()

    async def close(self) -> None:
        pass


def _make_queue_connection_pair():
    """Return (client_conn, server_conn) linked by queues."""
    c2s: asyncio.Queue[str] = asyncio.Queue()
    s2c: asyncio.Queue[str] = asyncio.Queue()
    client_conn = _QueueConnection(rx=s2c, tx=c2s)
    server_conn = _QueueConnection(rx=c2s, tx=s2c)
    return client_conn, server_conn


async def _make_rpc_pair(runtime: BoxRuntime):
    """Create an in-process (ActionRPCBoxClient, server_task, client_task) connected via queues."""
    from langbot_plugin.box.server import BoxServerHandler
    from langbot_plugin.runtime.io.handler import Handler

    client_conn, server_conn = _make_queue_connection_pair()

    server_handler = BoxServerHandler(
        server_conn,
        runtime,
        host_control_authenticated=True,
        trusted_instance_uuid=_CONTEXT.instance_uuid,
    )
    server_task = asyncio.create_task(server_handler.run())

    client_handler = Handler.__new__(Handler)
    Handler.__init__(client_handler, client_conn)
    client_task = asyncio.create_task(client_handler.run())

    client = ActionRPCBoxClient(logger=Mock())
    client.set_handler(client_handler)

    return client, server_task, client_task


@pytest.mark.asyncio
async def test_rpc_client_execute():
    """ActionRPCBoxClient correctly calls server and parses result."""
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()

    client, server_task, client_task = await _make_rpc_pair(runtime)
    try:
        spec = BoxSpec.model_validate({'cmd': 'echo remote', 'session_id': 'r-1'})
        result = await client.execute(spec, action_context=_ACTION_CONTEXT)

        assert result.session_id == 'r-1'
        assert result.status == BoxExecutionStatus.COMPLETED
        assert result.exit_code == 0
        assert result.stdout == 'executed: echo remote'
    finally:
        server_task.cancel()
        client_task.cancel()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_rpc_client_get_sessions():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()

    client, server_task, client_task = await _make_rpc_pair(runtime)
    try:
        spec = BoxSpec.model_validate({'cmd': 'echo hi', 'session_id': 'r-2'})
        await client.execute(spec, action_context=_ACTION_CONTEXT)

        sessions = await client.get_sessions(action_context=_ACTION_CONTEXT)
        assert len(sessions) == 1
        assert sessions[0]['session_id'] == 'r-2'
    finally:
        server_task.cancel()
        client_task.cancel()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_rpc_generation_advance_retires_old_session_and_rejects_old_context():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()
    second_context = _ACTION_CONTEXT.model_copy(update={'placement_generation': 2})

    client, server_task, client_task = await _make_rpc_pair(runtime)
    try:
        spec = BoxSpec.model_validate({'cmd': 'echo generation', 'session_id': 'shared'})
        await client.execute(spec, action_context=_ACTION_CONTEXT)
        await client.execute(spec, action_context=second_context)

        assert len(backend.start_calls) == 2
        assert backend.start_calls[0] != backend.start_calls[1]
        assert backend.stop_calls == [backend.start_calls[0]]
        assert [session['session_id'] for session in await client.get_sessions(action_context=second_context)] == [
            'shared'
        ]
        with pytest.raises(BoxError, match='Stale Box placement generation'):
            await client.execute(spec, action_context=_ACTION_CONTEXT)
    finally:
        server_task.cancel()
        client_task.cancel()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_rpc_client_get_status():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()

    client, server_task, client_task = await _make_rpc_pair(runtime)
    try:
        status = await client.get_status(action_context=_ACTION_CONTEXT)

        assert status['backend']['name'] == 'fake'
        assert status['backend']['available'] is True
        assert status['active_sessions'] == 0
        await client.execute(BoxSpec(cmd='true', session_id='status-session'), action_context=_ACTION_CONTEXT)
        status = await client.get_status(action_context=_ACTION_CONTEXT)
        assert status['active_sessions'] == 1
        assert status['managed_processes'] == 0
        assert status['session_ttl_sec'] == 300
    finally:
        server_task.cancel()
        client_task.cancel()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_rpc_client_get_backend_info():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()

    client, server_task, client_task = await _make_rpc_pair(runtime)
    try:
        info = await client.get_backend_info()

        assert info['name'] == 'fake'
        assert info['available'] is True
    finally:
        server_task.cancel()
        client_task.cancel()
        await runtime.shutdown()


# ── RPC-based delete/create/conflict tests ────────────────────────────


@pytest.mark.asyncio
async def test_rpc_client_delete_session():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()

    client, server_task, client_task = await _make_rpc_pair(runtime)
    try:
        spec = BoxSpec.model_validate({'cmd': 'echo hi', 'session_id': 'r-del-1'})
        await client.execute(spec, action_context=_ACTION_CONTEXT)

        physical_session_id = backend.start_calls[0]
        await client.delete_session('r-del-1', action_context=_ACTION_CONTEXT)

        assert backend.stop_calls == [physical_session_id]
        sessions = await client.get_sessions(action_context=_ACTION_CONTEXT)
        assert len(sessions) == 0
    finally:
        server_task.cancel()
        client_task.cancel()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_rpc_client_delete_session_raises_not_found():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()

    client, server_task, client_task = await _make_rpc_pair(runtime)
    try:
        with pytest.raises(BoxSessionNotFoundError):
            await client.delete_session('nonexistent', action_context=_ACTION_CONTEXT)
    finally:
        server_task.cancel()
        client_task.cancel()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_rpc_client_create_session():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()

    client, server_task, client_task = await _make_rpc_pair(runtime)
    try:
        spec = BoxSpec.model_validate({'cmd': 'placeholder', 'session_id': 'r-create-1'})
        info = await client.create_session(spec, action_context=_ACTION_CONTEXT)
        assert info['session_id'] == 'r-create-1'
        assert info['backend_name'] == 'fake'

        sessions = await client.get_sessions(action_context=_ACTION_CONTEXT)
        assert len(sessions) == 1
    finally:
        server_task.cancel()
        client_task.cancel()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_rpc_client_exec_raises_conflict_error():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    await runtime.initialize()

    client, server_task, client_task = await _make_rpc_pair(runtime)
    try:
        spec1 = BoxSpec.model_validate({'cmd': 'echo first', 'session_id': 'r-conflict-1', 'network': 'off'})
        await client.execute(spec1, action_context=_ACTION_CONTEXT)

        spec2 = BoxSpec.model_validate({'cmd': 'echo second', 'session_id': 'r-conflict-1', 'network': 'on'})
        with pytest.raises(BoxSessionConflictError):
            await client.execute(spec2, action_context=_ACTION_CONTEXT)
    finally:
        server_task.cancel()
        client_task.cancel()
        await runtime.shutdown()


# ── BoxHostMountMode.NONE tests ─────────────────────────────────────


class TestBoxHostMountModeNone:
    def test_none_mode_is_valid_enum(self):
        assert BoxHostMountMode.NONE.value == 'none'

    def test_spec_with_none_mode_skips_workdir_check(self):
        """When host_path_mode is NONE, workdir validation is skipped."""
        spec = BoxSpec(
            session_id='test',
            cmd='echo hi',
            host_path='/home/user/data',
            host_path_mode=BoxHostMountMode.NONE,
            workdir='/opt/custom',  # Not under /workspace, should be allowed
        )
        assert spec.host_path_mode == BoxHostMountMode.NONE
        assert spec.workdir == '/opt/custom'

    def test_spec_with_rw_mode_requires_workspace_workdir(self):
        """When host_path_mode is RW, workdir must be under mount_path."""
        with pytest.raises(Exception):
            BoxSpec(
                session_id='test',
                cmd='echo hi',
                host_path='/home/user/data',
                host_path_mode=BoxHostMountMode.READ_WRITE,
                workdir='/opt/custom',
            )

    def test_spec_with_ro_mode_requires_workspace_workdir(self):
        """When host_path_mode is RO, workdir must be under mount_path."""
        with pytest.raises(Exception):
            BoxSpec(
                session_id='test',
                cmd='echo hi',
                host_path='/home/user/data',
                host_path_mode=BoxHostMountMode.READ_ONLY,
                workdir='/opt/custom',
            )

    def test_spec_with_custom_mount_path_allows_matching_workdir(self):
        spec = BoxSpec(
            session_id='test',
            cmd='echo hi',
            host_path='/home/user/data',
            host_path_mode=BoxHostMountMode.READ_WRITE,
            mount_path='/project',
            workdir='/project/src',
        )
        assert spec.mount_path == '/project'
        assert spec.workdir == '/project/src'

    def test_spec_with_custom_mount_path_rejects_outside_workdir(self):
        with pytest.raises(Exception):
            BoxSpec(
                session_id='test',
                cmd='echo hi',
                host_path='/home/user/data',
                host_path_mode=BoxHostMountMode.READ_WRITE,
                mount_path='/project',
                workdir='/workspace',
            )


class TestBoxDisabledByConfig:
    """``box.enabled = false`` must keep the BoxService usable as a status
    surface but skip every connection attempt and report unavailable."""

    @pytest.mark.asyncio
    async def test_initialize_skips_connector_when_disabled(self):
        logger = Mock()
        app = make_app(logger, enabled=False)
        client = Mock(spec=BoxRuntimeClient)
        client.initialize = AsyncMock()
        service = BoxService(app, client=client)

        await service.initialize()

        # The client must not be touched; we did not even open a connection.
        client.initialize.assert_not_awaited()
        assert service.enabled is False
        assert service.available is False
        # The reason is captured so the dashboard / UI can show it.
        assert 'disabled' in service._connector_error.lower()

    @pytest.mark.asyncio
    async def test_get_status_reports_disabled(self):
        logger = Mock()
        service = BoxService(make_app(logger, enabled=False), client=Mock(spec=BoxRuntimeClient))
        await service.initialize()

        status = await service.get_status(_CONTEXT)

        assert status['available'] is False
        assert status['enabled'] is False
        assert 'disabled' in status['connector_error'].lower()

    @pytest.mark.asyncio
    async def test_get_status_distinguishes_enabled_but_unavailable(self):
        logger = Mock()
        client = Mock(spec=BoxRuntimeClient)
        client.initialize = AsyncMock(side_effect=RuntimeError('docker daemon not running'))
        service = BoxService(make_app(logger, enabled=True), client=client)

        await service.initialize()

        status = await service.get_status(_CONTEXT)
        assert status['available'] is False
        assert status['enabled'] is True
        assert 'docker daemon' in status['connector_error']

    @pytest.mark.asyncio
    async def test_get_status_downgrades_available_when_backend_dead(self):
        """The connector can be healthy while the runtime reports no usable
        backend (operator selected nsjail but binary missing, Docker daemon
        crashed after handshake, ...). The top-level ``available`` must
        reflect the combined state so the dashboard / useBoxStatus hook /
        skill_service gate stay consistent with the native-tool gate."""
        logger = Mock()
        client = Mock(spec=BoxRuntimeClient)
        client.initialize = AsyncMock()
        client.get_status = AsyncMock(
            return_value={
                'backend': {'name': 'nsjail', 'available': False},
                'active_sessions': 0,
            }
        )
        service = BoxService(make_app(logger, enabled=True), client=client)
        await service.initialize()

        status = await service.get_status(_CONTEXT)
        assert status['available'] is False
        assert status['enabled'] is True
        # The detailed backend object is preserved for the dialog
        assert status['backend'] == {'name': 'nsjail', 'available': False}
        assert 'nsjail' in status['connector_error']

    @pytest.mark.asyncio
    async def test_get_status_keeps_available_true_when_backend_ok(self):
        logger = Mock()
        client = Mock(spec=BoxRuntimeClient)
        client.initialize = AsyncMock()
        client.get_status = AsyncMock(
            return_value={
                'backend': {'name': 'docker', 'available': True},
                'active_sessions': 2,
            }
        )
        service = BoxService(make_app(logger, enabled=True), client=client)
        await service.initialize()

        status = await service.get_status(_CONTEXT)
        assert status['available'] is True
        assert status['backend'] == {'name': 'docker', 'available': True}
        # No spurious connector_error overlay when everything is healthy
        assert 'connector_error' not in status or not status['connector_error']

    @pytest.mark.asyncio
    async def test_disconnect_callback_is_no_op_when_disabled(self):
        logger = Mock()
        service = BoxService(make_app(logger, enabled=False), client=Mock(spec=BoxRuntimeClient))

        # Should be safe to fire; must not flip reconnect state on a disabled
        # service. If it tried to schedule a reconnect, the test would hang.
        await service._on_runtime_disconnect(connector=Mock())

        assert service._reconnecting is False


@pytest.mark.asyncio
async def test_disconnect_callback_does_not_schedule_on_closing_event_loop(
    monkeypatch: pytest.MonkeyPatch,
):
    service = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    closed_loop = Mock()
    closed_loop.is_closed.return_value = True
    monkeypatch.setattr('langbot.pkg.box.service.asyncio.get_running_loop', Mock(return_value=closed_loop))

    await service._on_runtime_disconnect(connector=Mock())

    closed_loop.create_task.assert_not_called()
    assert service._reconnect_task is None
    assert service._reconnecting is False


@pytest.mark.asyncio
async def test_disconnect_callback_closes_reconnect_coroutine_when_task_creation_races_with_loop_close(
    monkeypatch: pytest.MonkeyPatch,
):
    service = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    loop = Mock()
    loop.is_closed.return_value = False
    loop.create_task.side_effect = RuntimeError('event loop is closed')
    monkeypatch.setattr('langbot.pkg.box.service.asyncio.get_running_loop', Mock(return_value=loop))

    async def reconnect():
        await asyncio.Event().wait()

    reconnect_coroutine = reconnect()
    service._reconnect_loop = Mock(return_value=reconnect_coroutine)

    await service._on_runtime_disconnect(connector=Mock())

    loop.create_task.assert_called_once_with(reconnect_coroutine)
    assert reconnect_coroutine.cr_frame is None
    assert service._reconnect_task is None
    assert service._reconnecting is False


def test_disconnect_callback_does_not_schedule_without_running_event_loop():
    service = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    callback = service._on_runtime_disconnect(connector=Mock())

    with pytest.raises(StopIteration):
        callback.send(None)

    assert service._reconnect_task is None
    assert service._reconnecting is False


# ── Attachment passthrough (inbound) ───────────────────────────────────────


class TestAttachmentHelpers:
    def test_sanitize_attachment_name_strips_traversal(self):
        assert BoxTransferCoordinator.sanitize_attachment_name('../../etc/passwd', 'fb') == 'passwd'
        assert BoxTransferCoordinator.sanitize_attachment_name('/a/b/c.png', 'fb') == 'c.png'
        assert BoxTransferCoordinator.sanitize_attachment_name('a b c.txt', 'fb') == 'a_b_c.txt'
        assert BoxTransferCoordinator.sanitize_attachment_name('', 'fallback.bin') == 'fallback.bin'
        assert BoxTransferCoordinator.sanitize_attachment_name('...', 'fb.bin') == 'fb.bin'
        # weird unicode / shell chars dropped, but keeps a usable name
        out = BoxTransferCoordinator.sanitize_attachment_name('rm -rf $(x).png', 'fb')
        assert '/' not in out and '$' not in out and out.endswith('.png')

    @pytest.mark.parametrize(
        'path,kind,mime',
        [
            ('chart.png', 'Image', 'image/png'),
            ('clip.mp3', 'Voice', 'audio/mp3'),
            ('report.pdf', 'File', 'application/pdf'),
            ('sub/dir/photo.JPG', 'Image', 'image/jpeg'),
            ('noext', 'File', 'application/octet-stream'),
            ('empty.txt', 'File', 'text/plain'),
        ],
    )
    def test_classify_verified_outbound_file(self, path, kind, mime):
        content = b'' if path == 'empty.txt' else b'example'
        item = make_selected_file(path, content)
        assert item['type'] == kind and item['mime_type'] == mime
        assert item['content'] is content and 'base64' not in item
        assert item['name'] == path.rsplit('/', 1)[-1]
        assert item['_outbox_path'] == '/workspace/' + path

    def test_transfer_limits_fit_runtime_batch_contract(self):
        from langbot_plugin.box.client import DeleteMatchingFiles, SnapshotFiles

        limits = dict(
            io_scope='run',
            max_file_bytes=BoxService.ATTACHMENT_MAX_BYTES,
            max_total_bytes=BoxService.ATTACHMENT_MAX_TOTAL_BYTES,
        )
        paths = [f'/workspace/outbox/run/{i}' for i in range(BoxService.ATTACHMENT_MAX_FILES)]
        SnapshotFiles(paths=paths, snapshot_id='a' * 32, **limits)
        DeleteMatchingFiles(digests=dict.fromkeys(paths, 'b' * 64), **limits)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('cancel_during_cleanup', [False, True])
    async def test_failed_upload_drains_cleanup_without_replacing_its_error(self, cancel_during_cleanup):
        from langbot.pkg.box.binding import BoxRunGuard

        logger = Mock()
        box = BoxService(make_app(logger), client=Mock(spec=BoxRuntimeClient))
        query = make_query()
        box.require_workspace_sandbox = AsyncMock(return_value=_CONTEXT)
        upload_error = OSError('original upload failure')
        box.client.upload_file = AsyncMock(side_effect=upload_error)
        started, release = asyncio.Event(), asyncio.Event()

        async def fail_cleanup(*args, **kwargs):
            started.set()
            await release.wait()
            raise RuntimeError('secondary cleanup failure')

        box._execute_spec_payload_result = AsyncMock(side_effect=fail_cleanup)
        transfer = asyncio.create_task(
            box._transfers.write_input(
                BoxRunGuard(query), '/workspace/inbox/query-42', 'a', b'a', hashlib.sha256(b'a').hexdigest()
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            if cancel_during_cleanup:
                for _ in range(2):
                    transfer.cancel()
                    await asyncio.sleep(0)
                    assert not transfer.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError if cancel_during_cleanup else OSError) as error:
            await asyncio.wait_for(transfer, timeout=5)
        if not cancel_during_cleanup:
            assert error.value is upload_error
        box._execute_spec_payload_result.assert_awaited_once()
        request = box._execute_spec_payload_result.await_args.kwargs['file_request']
        assert request.digests == {'/workspace/inbox/query-42/a': hashlib.sha256(b'a').hexdigest()}
        assert request.io_scope == run_context(query).binding.io_scope
        logger.warning.assert_called_with('Failed to clean network incomplete attachment')

    @pytest.mark.asyncio
    async def test_component_to_bytes_from_data_uri(self):
        import base64

        raw = b'hello-bytes'
        data_uri = 'data:text/plain;base64,' + base64.b64encode(raw).decode()
        component = SimpleNamespace(base64=data_uri, url=None, path=None)
        result = await read_component_bytes(component)
        assert result is not None
        data, mime = result
        assert data == raw
        assert mime == 'text/plain'

    @pytest.mark.asyncio
    async def test_component_to_bytes_returns_none_when_empty(self):
        component = SimpleNamespace(base64=None, url=None, path=None)
        assert await read_component_bytes(component) is None

    @pytest.mark.asyncio
    async def test_component_to_bytes_rejects_oversized_base64(self):
        component = SimpleNamespace(
            base64='data:application/octet-stream;base64,' + ('A' * 12),
            url=None,
            path=None,
        )

        assert await read_component_bytes(component, max_bytes=4) is None


class TestInboundAttachmentNetworkTransfer:
    def _service(self) -> BoxService:
        service = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
        service._available = True
        return service

    @pytest.mark.asyncio
    async def test_materialize_inbound_uploads_over_rpc_and_describes(self):
        import base64

        import langbot_plugin.api.entities.builtin.platform.message as platform_message

        service = self._service()
        uploaded = []

        async def fake_upload_file(session_id, path, content, *, action_context=None, expected_session_generation=None):
            uploaded.append((session_id, path, content, action_context))
            return {'path': path, 'size': len(content)}

        service.client.upload_file = AsyncMock(side_effect=fake_upload_file)

        img_bytes = b'\x89PNG\r\n\x1a\n fake png'
        img_b64 = 'data:image/png;base64,' + base64.b64encode(img_bytes).decode()

        query = make_query()
        query.message_chain = platform_message.MessageChain(
            [
                platform_message.Plain(text='please resize this'),
                platform_message.Image(base64=img_b64),
            ]
        )

        descriptors = (await RunnerBoxService(service).import_attachments(query, None))['items']
        assert len(descriptors) == 1
        d = descriptors[0]
        assert d['type'] == 'Image'
        scope = run_context(query).binding.input_scope('att-1')
        assert d['path'] == f'/workspace/inbox/{scope}/image_1.png'
        assert d['size'] == len(img_bytes)
        assert len(uploaded) == 1
        assert uploaded[0][1] == d['path']
        assert uploaded[0][2] == img_bytes
        run_context(query).release()

    @pytest.mark.asyncio
    async def test_materialize_inbound_noop_without_attachments(self):
        import langbot_plugin.api.entities.builtin.platform.message as platform_message

        service = self._service()
        query = make_query()
        query.message_chain = platform_message.MessageChain([platform_message.Plain(text='just text')])
        service.client.upload_file = AsyncMock()
        assert await RunnerBoxService(service).import_attachments(query, None) == {'items': []}
        service.client.upload_file.assert_not_called()

    @pytest.mark.asyncio
    async def test_passthrough_noop_when_unavailable(self):
        service = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
        service._available = False
        query = make_query()
        assert await service.materialize_inbound_attachment(query, 'att-1', Mock()) is None


@pytest.mark.asyncio
async def test_execution_cannot_override_runner_bound_session():
    logger = Mock()
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    service = BoxService(make_app(logger), client=InProcessBoxRuntimeClient(logger, runtime))
    await service.initialize()

    with pytest.raises(BoxValidationError, match='session_id must match the bound Box'):
        await service.execute_spec_payload({'cmd': 'true', 'session_id': 'other-box'}, make_query())

    assert backend.start_calls == []


@pytest.mark.skipif('backend' not in BoxSpec.model_fields, reason='requires in-tree Box SDK')
def test_workspace_admin_caps_also_constrain_inherited_defaults_and_numeric_strings():
    app = make_app(Mock())
    app.instance_config.data['box']['workspace_limit_caps'] = {
        'memory_mb': 64,
        'cpus': 0.5,
        'pids_limit': 16,
        'timeout_sec': 5,
        'idle_ttl_sec': 60,
        'max_sessions': 2,
        'workspace_quota_mb': 10,
    }
    box = BoxService(app, client=Mock())
    for payload in ({}, {'memory_mb': '2048', 'cpus': '4', 'pids_limit': '512', 'timeout_sec': '90'}):
        spec = box.build_spec({'session_id': 'limits', 'backend': 'docker', **payload})
        assert spec.memory_mb == 64 and spec.cpus == 0.5 and spec.pids_limit == 16
        assert spec.timeout_sec == 5 and spec.idle_ttl_sec == 60 and spec.workspace_max_sessions == 2
        assert spec.workspace_quota_mb == 10


@pytest.mark.skipif('backend' not in BoxSpec.model_fields, reason='requires in-tree Box SDK')
def test_workspace_limit_defaults_and_optional_caps():
    app = make_app(Mock())
    box = BoxService(app, client=Mock())
    assert box.workspace_limit_caps() == {}
    assert box.workspace_limit_defaults() == {
        'timeout_sec': 30,
        'idle_ttl_sec': 300,
        'max_sessions': 64,
        'cpus': 1.0,
        'memory_mb': 512,
        'pids_limit': 128,
        'workspace_quota_mb': None,
    }
    # Explicit workspace timeout above profile max_timeout_sec is honored when uncapped.
    assert box.build_spec({'session_id': 'ws-timeout', 'timeout_sec': 300}, max_timeout_sec=300).timeout_sec == 300
    # Untrusted caller timeout without workspace override stays clamped to profile max_timeout_sec.
    assert box.build_spec({'session_id': 'caller-timeout', 'timeout_sec': 999}).timeout_sec == 120

    app.instance_config.data['box']['workspace_limit_defaults'] = {
        'timeout_sec': 180,
        'max_sessions': 128,
        'cpus': 2.0,
        'memory_mb': 1024,
    }
    defaults = box.workspace_limit_defaults()
    assert defaults['timeout_sec'] == 180
    assert defaults['max_sessions'] == 128
    assert defaults['cpus'] == 2.0
    assert defaults['memory_mb'] == 1024
    assert box.workspace_limit_caps() == {}

    spec = box.build_spec({'session_id': 'from-defaults', 'backend': 'docker'})
    assert spec.timeout_sec == 180
    assert spec.workspace_max_sessions == 128
    assert spec.cpus == 2.0
    assert spec.memory_mb == 1024

    app.instance_config.data['box']['workspace_limit_caps'] = {
        'max_sessions': 32,
        'memory_mb': 2048,
    }
    assert box.workspace_limit_caps() == {'max_sessions': 32, 'memory_mb': 2048}
    assert box.workspace_limit_defaults()['max_sessions'] == 32
    assert box.workspace_limit_defaults()['memory_mb'] == 1024
    capped = box.build_spec({'session_id': 'capped', 'backend': 'docker', 'memory_mb': 4096})
    assert capped.workspace_max_sessions == 32
    assert capped.memory_mb == 2048


@pytest.mark.asyncio
async def test_sync_runtime_max_sessions_raises_runtime_limit_when_needed():
    app = make_app(Mock())
    app.instance_config.data['box']['limits'] = {'max_sessions': 64, 'max_managed_processes': 64}
    client = Mock(spec=BoxRuntimeClient)
    client.init = AsyncMock()
    box = BoxService(app, client=client)
    box._available = True

    await box._sync_runtime_max_sessions(32)
    client.init.assert_not_awaited()

    await box._sync_runtime_max_sessions(128)
    client.init.assert_awaited_once_with({'limits': {'max_sessions': 128, 'max_managed_processes': 64}})

    # Repeating with same or lower value does not re-send INIT.
    await box._sync_runtime_max_sessions(128)
    await box._sync_runtime_max_sessions(96)
    assert client.init.await_count == 1


def test_default_template_can_build_a_box_with_the_installed_sdk():
    import yaml

    template = pathlib.Path(__file__).resolve().parents[3] / 'src/langbot/templates/config.yaml'
    app = make_app(Mock())
    app.instance_config.data = yaml.safe_load(template.read_text())
    box = BoxService(app, client=Mock())
    spec = box.build_spec({'session_id': 'fresh-install'})
    assert spec.session_id == 'fresh-install' and spec.timeout_sec > 0


@pytest.mark.asyncio
async def test_timeout_recovery_reacquires_fresh_generation_while_external_delete_stays_fenced():
    from langbot.pkg.box.runner import RunnerBoxService
    from langbot_plugin.box.errors import BoxSessionNotFoundError

    class _TimeoutOnceBackend(FakeBackend):
        def __init__(self, logger: Mock):
            super().__init__(logger)
            self.name = 'docker'
            self.fail_next_timeout = True

        async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
            if self.fail_next_timeout:
                self.fail_next_timeout = False
                self.exec_calls.append((session.session_id, spec.cmd))
                return BoxExecutionResult(
                    session_id=session.session_id,
                    backend_name=self.name,
                    status=BoxExecutionStatus.TIMED_OUT,
                    exit_code=None,
                    stderr='Command timed out after 1 seconds.',
                    duration_ms=1000,
                )
            return await super().exec(session, spec)

    logger = Mock()
    backend = _TimeoutOnceBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    app = make_app(logger)
    service = BoxService(app, client=InProcessBoxRuntimeClient(logger, runtime))
    runner = RunnerBoxService(service)
    await service.initialize()
    try:
        box_info = await runner.acquire(_CONTEXT, {'reuse_key': 'timeout-recovery'})
        query = make_query(1, bound=False)
        await runner.bind(_CONTEXT, query, 'run-timeout', box_info['id'])
        first_gen = run_context(query).binding.session_generation
        assert first_gen

        timed_out = await service.execute_tool({'command': 'sleep 3', 'timeout_sec': 1}, query)
        assert timed_out['status'] == 'timed_out'
        assert run_context(query).binding.timed_out_reset is True
        assert run_context(query).binding.session_generation == first_gen
        # Runtime dropped the timed-out session; cleanup on the retired generation stays a safe no-op.
        assert runtime.get_sessions() == []

        recovered = await service.execute_tool({'command': 'echo RECOVERED'}, query)
        assert recovered['ok'] is True
        assert run_context(query).binding.timed_out_reset is False
        second_gen = run_context(query).binding.session_generation
        assert second_gen and second_gen != first_gen

        # External deletion without timeout must still be fenced by generation.
        await runtime.delete_session(box_info['id'])
        with pytest.raises(BoxSessionNotFoundError, match='generation'):
            await service.execute_tool({'command': 'echo SHOULD_FAIL'}, query)
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_shared_code_acquires_once_and_pins_backend_limits_and_generation():
    logger = Mock()
    backend = FakeBackend(logger)
    backend.name = 'docker'
    runtime = BoxRuntime(logger=logger, backends=[backend])
    client = InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True)
    client.create_session = AsyncMock(wraps=client.create_session)
    client.execute = AsyncMock(wraps=client.execute)
    service = BoxService(make_app(logger), client=client)
    selection = {
        'backend': 'docker',
        'e2b': None,
        'limits': {'revision': 'rev1', 'config': {'memory_mb': 256}},
    }
    service.resolve_workspace_selection = AsyncMock(return_value=selection)
    shared = SharedSandbox.for_workflow(_CONTEXT.workspace_uuid, 'first')
    await service.initialize()
    try:
        for step in ('one', 'two'):
            await service.execute_in_context(_CONTEXT, {'cmd': step}, shared_sandbox=shared)
            spec = client.execute.await_args.args[0]
            assert spec.session_id == shared.scope + '-limits-rev1-backend-docker'
            assert spec.expected_session_generation
            assert (spec.session_id, spec.expected_session_generation) == shared.receipt
        client.create_session.assert_awaited_once()
        selection['limits']['revision'] = 'rev2'
        with pytest.raises(BoxSessionNotFoundError, match='configuration changed'):
            await service.execute_in_context(_CONTEXT, {'cmd': 'three'}, shared_sandbox=shared)
        assert len(backend.start_calls) == 1
        assert [cmd for _, cmd in backend.exec_calls] == ['one', 'two']
    finally:
        await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('after_recovery', ['reuse', 'delete', 'timeout', 'recover_again'])
async def test_delayed_retirement_on_same_binding(tmp_path, after_recovery):
    from langbot.pkg.box.runner import RunnerBoxService

    class TimeoutBackend(FakeBackend):
        async def exec(self, session, spec):
            result = await super().exec(session, spec)
            if spec.cmd == 'slow':
                return result.model_copy(update={'status': BoxExecutionStatus.TIMED_OUT})
            return result

    logger = Mock()
    backend = TimeoutBackend(logger)
    backend.name = 'docker'
    runtime = BoxRuntime(logger=logger, backends=[backend], data_dir=tmp_path)
    client = InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True)
    service = BoxService(make_app(logger), client=client)
    runner = RunnerBoxService(service)
    await service.initialize()
    try:
        sibling, query = make_query(1, bound=False), make_query(2, bound=False)
        for current in (sibling, query):
            box = await runner.acquire(_CONTEXT, {'reuse_key': 'shared'})
            await runner.bind(_CONTEXT, current, str(current.query_id), box['id'])
        binding = run_context(query).binding
        first = binding.session_generation
        assert (await service.execute_tool({'command': 'slow'}, sibling))['status'] == 'timed_out'
        starts = len(backend.start_calls)
        rejected, release = asyncio.Event(), asyncio.Event()
        attempts = []
        execute = client.execute

        async def delayed_reply(spec, **kwargs):
            if spec.cmd == 'delayed':
                attempts.append(spec.expected_session_generation)
            try:
                return await execute(spec, **kwargs)
            except BoxSessionRetiredByTimeoutError:
                if spec.cmd == 'delayed':
                    rejected.set()
                    await release.wait()
                raise

        with patch.object(client, 'execute', delayed_reply):
            pending = asyncio.create_task(service.execute_tool({'command': 'delayed'}, query))
            try:
                await asyncio.wait_for(rejected.wait(), timeout=5)
                assert (await service.execute_tool({'command': 'winner'}, query))['ok']
                second = binding.session_generation
                assert second != first
                if after_recovery == 'delete':
                    await client.delete_session(binding.session_id, action_context=_ACTION_CONTEXT)
                elif after_recovery in ('timeout', 'recover_again'):
                    assert (await service.execute_tool({'command': 'slow'}, query))['status'] == 'timed_out'
                    if after_recovery == 'recover_again':
                        assert (await service.execute_tool({'command': 'winner2'}, query))['ok']
            finally:
                release.set()
                await asyncio.gather(pending, return_exceptions=True)
            if after_recovery == 'delete':
                with pytest.raises(BoxSessionNotFoundError) as error:
                    await pending
                assert not isinstance(error.value, BoxSessionRetiredByTimeoutError)
            else:
                assert (await pending)['ok']
        latest = binding.session_generation
        assert attempts == [first, latest]
        assert binding.is_timeout_recovery_ancestor(first, latest)
        if after_recovery in ('timeout', 'recover_again'):
            assert latest != second and binding.recovered_generations[second] == latest
            assert len(backend.start_calls) == starts + 2
        else:
            assert latest == second and len(backend.start_calls) == starts + 1
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_workflow_cleanup_never_removes_an_unowned_session():
    client = Mock(spec=BoxRuntimeClient)
    service = BoxService(make_app(Mock()), client=client)
    shared = SharedSandbox.for_workflow(_CONTEXT.workspace_uuid, 'run')
    await service.release_ephemeral_sandbox(_CONTEXT, shared)
    scheduled = SharedSandbox(_CONTEXT.workspace_uuid, 'scheduled-' + '1' * 64)
    scheduled.pin({'session_id': scheduled.scope, 'session_generation': 'group'})
    await service.release_ephemeral_sandbox(_CONTEXT, scheduled)
    shared.pin({'session_id': shared.scope + '-backend-docker', 'session_generation': 'original'})
    with pytest.raises(BoxValidationError, match='another Workspace'):
        await service.release_ephemeral_sandbox('other', shared)
    client.get_session.assert_not_awaited()
    # Legacy peers cannot make this atomic. Leave it to the normal reaper.
    await service.release_ephemeral_sandbox(_CONTEXT, shared)
    client.get_session.assert_not_awaited()
    client.delete_session_generation.assert_not_awaited()
    client.delete_session.assert_not_awaited()
    client.capabilities = frozenset({'conditional_session_delete'})
    client.delete_session_generation.side_effect = BoxSessionNotFoundError('replaced')
    await service.release_ephemeral_sandbox(_CONTEXT, shared)
    client.delete_session_generation.assert_awaited_once_with(
        shared.receipt[0], 'original', action_context=_ACTION_CONTEXT
    )
    client.delete_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_workflow_cleanup_finishes_before_propagating_cancellation():
    client = Mock(spec=BoxRuntimeClient)
    service = BoxService(make_app(Mock()), client=client)
    shared = SharedSandbox.for_workflow(_CONTEXT.workspace_uuid, 'run')
    shared.pin({'session_id': shared.scope + '-backend-docker', 'session_generation': 'original'})
    entered, resume = asyncio.Event(), asyncio.Event()

    async def get_session(*args, **kwargs):
        entered.set()
        await resume.wait()
        return {'session_generation': 'original'}

    client.capabilities = frozenset({'conditional_session_delete'})
    client.delete_session_generation.side_effect = get_session
    task = asyncio.create_task(service.release_ephemeral_sandbox(_CONTEXT, shared))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    client.delete_session_generation.assert_awaited_once_with(
        shared.receipt[0], 'original', action_context=_ACTION_CONTEXT
    )
    client.delete_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_workspace_is_per_run_and_never_adopts_a_shared_workflow():
    query = SimpleNamespace()
    service = AsyncMock()
    first = BoxRunContext.start(query, None, _CONTEXT, {})
    first.activate('eba_one', private_workspace=True)
    owned = first.shared
    assert owned.owner == 'run'
    owned.pin({'session_id': owned.scope, 'session_generation': 'first'})
    await first.finish(service)
    service.release_ephemeral_sandbox.assert_awaited_once_with(_CONTEXT, owned)
    second = BoxRunContext.start(query, None, _CONTEXT, {})
    second.activate('eba_two', private_workspace=True)
    assert second.shared.scope != owned.scope
    await second.finish(service)

    shared = SharedSandbox.for_workflow(_CONTEXT.workspace_uuid, 'workflow')
    shared.pin({'session_id': shared.scope, 'session_generation': 'group'})
    third = BoxRunContext.start(query, None, _CONTEXT, {'_sandbox_scope': shared})
    with pytest.raises(BoxValidationError, match='cannot share'):
        third.activate('eba_three', private_workspace=True)
    await third.finish(service)
    normal = BoxRunContext.start(query, None, _CONTEXT, {})
    normal.activate('eba_external_event')
    assert normal.shared is None
    await normal.finish(service)
    service.release_ephemeral_sandbox.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('stale', [False, True])
async def test_run_cleanup_defers_second_cancel_during_placement_check(stale):
    client = Mock(spec=BoxRuntimeClient)
    client.capabilities = frozenset({'conditional_session_delete'})
    service = BoxService(make_app(Mock()), client=client)
    shared = SharedSandbox.for_run(_CONTEXT.workspace_uuid, 'run')
    shared.pin({'session_id': shared.scope, 'session_generation': 'original'})
    run = BoxRunContext(run_id='run', execution_context=_CONTEXT, shared=shared)
    started, checking, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def lookup(workspace, *, expected_generation):
        checking.set()
        await resume.wait()
        return replace(_CONTEXT, placement_generation=expected_generation + int(stale))

    async def invoke():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await run.finish(service)

    service.ap.workspace_service.get_execution_binding.side_effect = lookup
    task = asyncio.create_task(invoke())
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    await asyncio.wait_for(checking.wait(), timeout=5)
    task.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert run.phase is BoxRunPhase.CLOSED
    client.delete_session.assert_not_awaited()
    if stale:
        client.delete_session_generation.assert_not_awaited()
        service.ap.logger.warning.assert_called_once()
    else:
        client.delete_session_generation.assert_awaited_once_with(
            shared.scope, 'original', action_context=_ACTION_CONTEXT
        )


@pytest.mark.asyncio
async def test_shared_code_rejects_foreign_workspace_and_caller_chosen_identity():
    service = BoxService(make_app(Mock()), client=Mock())
    shared = SharedSandbox.for_workflow(_CONTEXT.workspace_uuid, 'run')
    with pytest.raises(BoxValidationError, match='another Workspace'):
        await service.execute_in_context('foreign', {'cmd': 'true'}, shared_sandbox=shared)
    for field in (
        'session_id',
        'expected_session_generation',
        'durable_workspace',
        'durable_turn_id',
        'managed_turn_id',
    ):
        with pytest.raises(BoxValidationError, match='own sandbox identity'):
            await service.execute_in_context(_CONTEXT, {'cmd': 'true', field: 'other'}, shared_sandbox=shared)
    with pytest.raises(BoxValidationError, match='own sandbox identity'):
        await service.execute_in_context(_CONTEXT, {'cmd': 'true'}, shared_sandbox=shared, ephemeral=True)
    service.client.create_session.assert_not_called()
    service.client.execute.assert_not_called()


@pytest.mark.asyncio
async def test_shared_runner_cannot_rebuild_empty_session_after_timeout():
    service = BoxService(make_app(Mock()), client=Mock())
    query = make_query()
    shared = SharedSandbox.for_workflow(_CONTEXT.workspace_uuid, 'run')
    run_context(query).shared = shared
    run_context(query).binding.timed_out_reset = True
    run_context(query).binding.handle = replace(run_context(query).binding.handle, generation='expired')
    with pytest.raises(BoxSessionNotFoundError, match='expired'):
        await service.execute_tool({'command': 'true'}, query)
    service.client.create_session.assert_not_called()
    service.client.execute.assert_not_called()


@pytest.mark.asyncio
async def test_timeout_recovery_rejects_unrelated_generation():
    service = BoxService(make_app(Mock()), client=Mock())
    query = make_query()
    binding = run_context(query).binding
    binding.handle = replace(binding.handle, generation='unrelated')
    binding.recovered_generations.update({'g1': 'g2', 'g2': 'g1'})
    with pytest.raises(BoxValidationError, match='does not match'):
        await service._recover_timed_out_binding(query, binding, retired_generation='g1')


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['binding', 'outputs', 'turn', 'generation', 'placement'])
async def test_timeout_recovery_rechecks_waiting_caller(change):
    service = BoxService(make_app(Mock()), client=Mock())
    query = make_query()
    binding = run_context(query).binding
    binding.handle = replace(binding.handle, generation='g2')
    binding.recovered_generations['g1'] = 'g2'
    turn = SimpleNamespace(run_id=binding.run_id, closed=False)
    run_context(query).agent_turn = turn
    async with binding.recovery_lock:
        pending = asyncio.create_task(service._recover_timed_out_binding(query, binding, retired_generation='g1'))
        await asyncio.sleep(0)
        assert not pending.done()
        if change == 'binding':
            run_context(query).binding = None
        elif change == 'outputs':
            run_context(query).outputs.closed = True
        elif change == 'turn':
            turn.closed = True
        elif change == 'generation':
            binding.handle = replace(binding.handle, generation='unrelated')
        else:
            service.ap.workspace_service.get_execution_binding = AsyncMock(
                side_effect=BoxValidationError('stale placement')
            )
    with pytest.raises(BoxValidationError):
        await pending


@pytest.mark.asyncio
async def test_ephemeral_workflow_code_releases_suffixed_session_and_preserves_peer_sessions():
    from langbot.pkg.workflow import operations as workflow_operations

    class _ScriptedBackend(FakeBackend):
        def __init__(self, logger: Mock):
            super().__init__(logger)
            self.name = 'docker'
            self.stopped_ids: list[str] = []
            self.next_result: tuple[int, str, str] = (0, '{"ok": true}', '')
            self.block_event: asyncio.Event | None = None
            self.started_exec_event: asyncio.Event | None = None

        async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
            self.exec_calls.append((session.session_id, spec.cmd))
            if self.started_exec_event is not None:
                self.started_exec_event.set()
            if self.block_event is not None:
                await self.block_event.wait()
            code, out, err = self.next_result
            return BoxExecutionResult(
                session_id=session.session_id,
                backend_name=self.name,
                status=BoxExecutionStatus.COMPLETED,
                exit_code=code,
                stdout=out,
                stderr=err,
                duration_ms=2,
            )

        async def stop_session(self, session: BoxSessionInfo):
            self.stopped_ids.append(session.session_id)
            await super().stop_session(session)

    logger = Mock()
    backend = _ScriptedBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], session_ttl_sec=300)
    app = make_app(logger)
    service = BoxService(app, client=InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True))
    service.resolve_workspace_selection = AsyncMock(
        return_value={
            'backend': 'docker',
            'e2b': None,
            'limits': {'revision': 'rev1', 'config': {'memory_mb': 256}},
        }
    )
    app.box_service = service
    await service.initialize()
    wf_runtime = SimpleNamespace(execution_context=_CONTEXT)
    try:
        # Start a peer session in the same workspace and verify workflow code never touches it.
        await service.execute_in_context(_CONTEXT, {'session_id': 'peer-session', 'cmd': 'echo peer'})
        peer_sessions = await service.get_sessions(_CONTEXT)
        assert [item['session_id'] for item in peer_sessions] == ['peer-session-limits-rev1-backend-docker']

        # 1. Happy path: suffixed ephemeral session is created, executed, and immediately torn down.
        backend.next_result = (0, '{"sum": 3}', '')
        out = await workflow_operations.code({'code': 'return {"sum": 3}', 'inputs': {}}, app, wf_runtime)
        assert out == {'sum': 3}
        assert [item['session_id'] for item in await service.get_sessions(_CONTEXT)] == [
            'peer-session-limits-rev1-backend-docker'
        ]
        assert len(backend.stopped_ids) == 1
        assert backend.stopped_ids[-1].endswith('-limits-rev1-backend-docker')

        # 2. Non-dict JSON and non-zero exit still release the ephemeral session without masking errors.
        backend.next_result = (0, '[1, 2]', '')
        with pytest.raises(ValueError, match='JSON object'):
            await workflow_operations.code({'code': 'return [1, 2]'}, app, wf_runtime)
        assert len(backend.stopped_ids) == 2

        backend.next_result = (1, '', 'boom')
        with pytest.raises(ValueError, match='boom'):
            await workflow_operations.code({'code': 'raise RuntimeError("boom")'}, app, wf_runtime)
        assert len(backend.stopped_ids) == 3
        assert [item['session_id'] for item in await service.get_sessions(_CONTEXT)] == [
            'peer-session-limits-rev1-backend-docker'
        ]

        # 3. Cancellation while exec is in flight still shields session cleanup and re-raises CancelledError.
        backend.block_event = asyncio.Event()
        backend.started_exec_event = asyncio.Event()
        task = asyncio.create_task(workflow_operations.code({'code': 'return {}'}, app, wf_runtime))
        await backend.started_exec_event.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        backend.block_event = None
        backend.started_exec_event = None
        assert len(backend.stopped_ids) == 4
        assert [item['session_id'] for item in await service.get_sessions(_CONTEXT)] == [
            'peer-session-limits-rev1-backend-docker'
        ]

        # 4. Guardrails reject caller-supplied session_id or durable_workspace on ephemeral calls.
        with pytest.raises(BoxValidationError, match='session_id'):
            await service.execute_in_context(_CONTEXT, {'session_id': 'caller', 'cmd': 'true'}, ephemeral=True)
        with pytest.raises(BoxValidationError, match='durable'):
            await service.execute_in_context(
                _CONTEXT, {'durable_workspace': 'assistant', 'cmd': 'true'}, ephemeral=True
            )
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_ephemeral_workflow_code_preserves_cloud_global_session():
    from langbot.pkg.workflow import operations as workflow_operations

    logger = Mock()
    app = make_app(logger)
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    app.instance_config.data['box'] = {
        'enabled': True,
        'backend': 'nsjail',
        'runtime': {'endpoint': 'ws://box:5410'},
        'admission': {
            'required': True,
            'logical_session_id': 'global',
            'required_backend': 'nsjail',
            'max_sessions': 1,
            'max_managed_processes': 0,
            'max_grant_ttl_sec': 120,
            'max_timeout_sec': 30,
            'cpus': 1.0,
            'memory_mb': 256,
            'pids_limit': 64,
            'read_only_rootfs': True,
            'workspace_quota_mb': 64,
        },
    }
    client = Mock()
    client.upload_file = AsyncMock()
    client.download_file = AsyncMock()
    client.prepare_artifact = AsyncMock()
    client.cleanup_run_files = AsyncMock()
    client.delete_session = AsyncMock()
    client.execute = AsyncMock(
        return_value=BoxExecutionResult(
            session_id='global',
            backend_name='nsjail',
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout='{"cloud": true}',
            stderr='',
            duration_ms=1,
        )
    )
    service = BoxService(app, client=client)
    service._available = True
    service._validated_execution_context = AsyncMock(return_value=_CONTEXT)
    service._require_validated_workspace_sandbox = AsyncMock()
    service._sync_runtime_max_sessions = AsyncMock()
    app.box_service = service

    result = await workflow_operations.code(
        {'code': 'return {"cloud": True}'}, app, SimpleNamespace(execution_context=_CONTEXT)
    )
    assert result == {'cloud': True}
    executed_spec = client.execute.await_args.args[0]
    assert executed_spec.session_id == 'global'
    client.delete_session.assert_not_awaited()

    # An explicitly shared workflow must never be silently routed into that global session.
    service._require_validated_workspace_sandbox.return_value = SimpleNamespace(custom_scope=False)
    shared = SharedSandbox.for_workflow(_CONTEXT.workspace_uuid, 'cloud')
    with pytest.raises(BoxValidationError, match='Isolated'):
        await service.execute_in_context(_CONTEXT, {'cmd': 'true'}, shared_sandbox=shared)
    client.create_session.assert_not_called()
    client.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_ephemeral_cleanup_propagates_caller_cancel_after_execute_error_and_ignores_not_found():
    logger = Mock()
    app = make_app(logger)
    client = Mock()
    client.upload_file = AsyncMock()
    client.download_file = AsyncMock()
    client.prepare_artifact = AsyncMock()
    client.cleanup_run_files = AsyncMock()

    entered_delete = asyncio.Event()
    finish_delete = asyncio.Event()
    deleted_ids: list[str] = []

    async def slow_delete(session_id: str, *, action_context=None):
        deleted_ids.append(session_id)
        entered_delete.set()
        await finish_delete.wait()

    client.execute = AsyncMock(side_effect=BoxError('exec boom'))
    client.delete_session = AsyncMock(side_effect=slow_delete)

    service = BoxService(app, client=client)
    service._validated_execution_context = AsyncMock(return_value=_CONTEXT)
    service._require_validated_workspace_sandbox = AsyncMock()
    service.resolve_workspace_selection = AsyncMock(return_value={'backend': 'docker', 'e2b': None, 'limits': {}})
    service._sync_runtime_max_sessions = AsyncMock()

    # P1: execute raises BoxError, then caller cancels while delete_session is in flight.
    # Cleanup must still finish AND CancelledError must win (with BoxError chained as __context__).
    task = asyncio.create_task(service.execute_in_context(_CONTEXT, {'cmd': 'false'}, ephemeral=True))
    await entered_delete.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish_delete.set()
    with pytest.raises(asyncio.CancelledError) as exc_info:
        await task
    assert isinstance(exc_info.value.__context__, BoxError)
    assert len(deleted_ids) == 1 and deleted_ids[0].endswith('-backend-docker')
    logger.warning.assert_not_called()

    # P2: BoxSessionNotFoundError during delete_session is treated as already-cleaned, no warning logged.
    client.execute = AsyncMock(
        return_value=BoxExecutionResult(
            session_id='gone',
            backend_name='docker',
            status=BoxExecutionStatus.TIMED_OUT,
            exit_code=None,
            stdout='',
            stderr='timed out',
            duration_ms=10,
        )
    )
    client.delete_session = AsyncMock(side_effect=BoxSessionNotFoundError('already reaped'))
    res = await service.execute_in_context(_CONTEXT, {'cmd': 'sleep 9'}, ephemeral=True)
    assert res.status == BoxExecutionStatus.TIMED_OUT
    logger.warning.assert_not_called()

    # Same-turn completion + caller cancellation still propagates CancelledError.
    same_turn_task: asyncio.Task | None = None

    async def finish_and_cancel_parent(session_id: str, *, action_context=None):
        await asyncio.sleep(0)
        assert same_turn_task is not None
        same_turn_task.cancel()

    client.execute = AsyncMock(side_effect=BoxError('exec boom 2'))
    client.delete_session = AsyncMock(side_effect=finish_and_cancel_parent)
    same_turn_task = asyncio.create_task(service.execute_in_context(_CONTEXT, {'cmd': 'false'}, ephemeral=True))
    with pytest.raises(asyncio.CancelledError):
        await same_turn_task
    logger.warning.assert_not_called()

    # TimeoutError raised by delete_session itself is logged as cleanup failure, not swallowed silently.
    client.execute = AsyncMock(
        return_value=BoxExecutionResult(
            session_id='ok',
            backend_name='docker',
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout='{}',
            stderr='',
            duration_ms=1,
        )
    )
    client.delete_session = AsyncMock(side_effect=TimeoutError('rpc delete timed out'))
    res_ok = await service.execute_in_context(_CONTEXT, {'cmd': 'true'}, ephemeral=True)
    assert res_ok.ok is True
    logger.warning.assert_called_once()


def test_runtime_ops_summary_aggregates_errors_without_tenant_data(monkeypatch: pytest.MonkeyPatch):
    connector = Mock()
    connector.client = Mock()
    connector.uses_websocket = Mock(return_value=True)
    connector.ws_relay_base_url = 'http://box:5410/'
    monkeypatch.setattr('langbot.pkg.box.service.BoxRuntimeConnector', Mock(return_value=connector))
    service = BoxService(make_app(Mock()))
    service._recent_errors.append(
        {'type': 'BoxError', 'message': 'secret detail', 'workspace_uuid': 'ws-1', 'query_id': 'q'}
    )
    service._recent_errors.append({'type': 'BoxError', 'workspace_uuid': 'ws-2'})

    summary = service.runtime_ops_summary()

    assert summary['recent_errors'] == {'buffered': 2, 'by_type': {'BoxError': 2}}
    assert summary['usage_reporting']['acked_total'] == 0
    assert 'ws-1' not in repr(summary) and 'secret detail' not in repr(summary)
    assert service.runtime_readiness_url() == ('http://box:5410/readyz' if service.enabled else None)

    connector.uses_websocket.return_value = False
    assert service.runtime_readiness_url() is None


@pytest.mark.asyncio
async def test_explicit_node_limit_remains_fixed_on_workspace_change():
    app = make_app(Mock())
    config = app.instance_config.data['box']
    config.update(limits={'max_sessions': 8}, allow_workspace_capacity_expansion=False)
    client = Mock(spec=BoxRuntimeClient)
    client.init = AsyncMock()
    box = BoxService(app, client=client)
    box._available = True
    await box._sync_runtime_max_sessions(128)
    client.init.assert_not_awaited()
    assert box.workspace_limit_caps()['max_sessions'] == 8
    assert box.build_spec({'session_id': 'fixed', 'workspace_max_sessions': 99}).workspace_max_sessions == 8
    config['workspace_limit_caps'] = {'max_sessions': 3}
    assert box.workspace_limit_caps()['max_sessions'] == 3
