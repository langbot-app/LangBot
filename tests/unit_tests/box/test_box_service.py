from __future__ import annotations

import asyncio
import hashlib
import logging
import pathlib
import secrets
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import ValidationError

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
    BOX_CONTROL_TOKEN_ENV,
    BOX_CONTROL_TOKEN_HEADER,
    BOX_INSTANCE_HEADER,
    BOX_PLACEMENT_GENERATION_HEADER,
    BOX_WORKSPACE_HEADER,
)
from langbot_plugin.box.tenancy import namespace_session_id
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


LOGGER = logging.getLogger(__name__)


def cloud_app():
    app = make_app(LOGGER)
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    app.instance_config.data['box'].update(
        backend='nsjail',
        runtime={'endpoint': 'ws://box:5410'},
        admission=SandboxAdmissionPolicy(required=True, workspace_quota_mb=32).model_dump(),
    )
    return app


@asynccontextmanager
async def running_box(tmp_path, *, backend=None, output_limit_chars=4000, **config):
    """Exercise Core and the in-process SDK with only the execution backend simulated."""
    backend = backend or FakeBackend(LOGGER)
    runtime = BoxRuntime(logger=LOGGER, backends=[backend], data_dir=tmp_path / 'runtime')
    service = BoxService(
        make_app(LOGGER, **config),
        client=InProcessBoxRuntimeClient(LOGGER, runtime),
        output_limit_chars=output_limit_chars,
    )
    try:
        await service.initialize()
        yield service, backend
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_docker_fixture_surfaces_cleanup_errors_and_restores_app(tmp_path, monkeypatch):
    app = make_app(LOGGER, enabled=False)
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

    service = BoxService(make_app(LOGGER))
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
    app = make_app(LOGGER)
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
    app = cloud_app()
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
    host_root = tmp_path / 'box'
    service = BoxService(make_app(LOGGER, host_root=str(host_root)))
    spec = service.build_spec({'cmd': 'echo hi', 'session_id': 'private-workspace'})
    assert spec.host_path is None
    assert not host_root.exists()


@pytest.mark.asyncio
async def test_cloud_initialize_succeeds_without_shared_volume(tmp_path):
    backend = FakeBackend(LOGGER)
    backend.name = 'nsjail'
    runtime = BoxRuntime(logger=LOGGER, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'runtime-data')
    app = cloud_app()
    runtime.init(app.instance_config.data['box'])
    backend.strict_readiness_checks = ('namespace_isolation',)
    backend.get_readiness = AsyncMock(return_value={'available': True, 'namespace_isolation': True})
    service = BoxService(app, client=InProcessBoxRuntimeClient(LOGGER, runtime))

    await service.initialize()

    assert service.available is True
    await service.shutdown()
    await runtime.shutdown()


def test_local_env_overrides_are_limited_to_the_current_request():
    app = make_app(LOGGER)
    app.instance_config.data['box']['local']['env'] = {
        'ORIGIN': 'default',
        'KEEP': 'yes',
        '': 'empty-key',
        '   ': 'blank-key',
        'INVALID': 123,
        3: 'non-string-key',
    }
    service = BoxService(app)
    first = service.build_spec({'session_id': 'one', 'env': {'ORIGIN': 'request', 'EXTRA': 'once'}})
    second = service.build_spec({'session_id': 'two'})
    assert first.env == {'ORIGIN': 'request', 'KEEP': 'yes', 'EXTRA': 'once'}
    assert second.env == {'ORIGIN': 'default', 'KEEP': 'yes'}

    app.instance_config.data['box']['local']['env'] = 'not-a-dict'
    assert BoxService(app).build_spec({'session_id': 'invalid'}).env == {}


def test_cloud_env_does_not_inherit_operator_values(caplog):
    app = cloud_app()
    app.instance_config.data['box']['local']['env'] = {'ORIGIN': 'local'}
    spec = BoxService(app).build_spec({'session_id': 'cloud-env', 'env': {'PER_CALL': '1'}})
    assert spec.env == {'PER_CALL': '1'}
    assert any('box.local.env' in message for message in caplog.messages)


@pytest.mark.asyncio
async def test_box_service_relay_connection_uses_current_placement(monkeypatch):
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv(BOX_CONTROL_TOKEN_ENV, token)
    app = make_app(LOGGER)
    app.instance_config.data['box']['runtime']['endpoint'] = 'wss://box.example:5410'
    service = BoxService(app)
    url, headers = await service.get_managed_process_websocket_connection(_CONTEXT, 'mcp-shared', 'server-a')
    physical = namespace_session_id(_ACTION_CONTEXT, 'mcp-shared')
    assert url == f'wss://box.example:5410/v1/sessions/{physical}/managed-process/server-a/ws'
    assert headers[BOX_CONTROL_TOKEN_HEADER] == token
    assert headers[BOX_INSTANCE_HEADER] == _CONTEXT.instance_uuid
    assert headers[BOX_WORKSPACE_HEADER] == _CONTEXT.workspace_uuid
    assert headers[BOX_PLACEMENT_GENERATION_HEADER] == '1'
    assert service.runtime_readiness_url() == 'https://box.example:5410/readyz'

    app.workspace_service.get_execution_binding.return_value = replace(_CONTEXT, placement_generation=2)
    with pytest.raises(BoxValidationError, match='stale Workspace placement'):
        await service.get_managed_process_websocket_connection(_CONTEXT, 'mcp-shared', 'server-a')


def test_box_service_dispose_delegates_to_internal_connector(monkeypatch: pytest.MonkeyPatch):
    connector = Mock()
    connector.client = Mock()

    monkeypatch.setattr('langbot.pkg.box.service.BoxRuntimeConnector', Mock(return_value=connector))

    service = BoxService(make_app(LOGGER))
    service.dispose()

    connector.dispose.assert_called_once()


@pytest.mark.asyncio
async def test_box_service_dispose_schedules_shutdown_on_event_loop(monkeypatch: pytest.MonkeyPatch):
    connector = Mock()
    connector.client = Mock()
    connector.dispose = Mock()

    monkeypatch.setattr('langbot.pkg.box.service.BoxRuntimeConnector', Mock(return_value=connector))

    app = make_app(LOGGER)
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

    service = BoxService(make_app(LOGGER))
    await service.shutdown()

    connector.client.shutdown.assert_awaited_once()
    connector.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_box_service_reconnect_restores_availability(
    monkeypatch: pytest.MonkeyPatch,
):
    app = make_app(LOGGER)
    service = BoxService(app, client=Mock(spec=BoxRuntimeClient))
    connector = Mock()
    connector.reconnect = AsyncMock()
    monkeypatch.setattr('langbot.pkg.box.service.asyncio.sleep', AsyncMock())

    await service._reconnect_loop(connector)

    connector.reconnect.assert_awaited_once()
    assert service.available is True


@pytest.mark.asyncio
async def test_reconnect_backs_off_after_disconnect_callback_and_failure(monkeypatch):
    service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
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
    service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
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
    app = make_app(LOGGER)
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
async def test_runtime_reuses_session_and_rejects_conflicting_limits(tmp_path):
    backend = FakeBackend(LOGGER)
    runtime = BoxRuntime(logger=LOGGER, backends=[backend], data_dir=tmp_path / 'box')
    await runtime.initialize()
    try:
        for command in ('first', 'second'):
            await runtime.execute(BoxSpec(cmd=command, session_id='shared', cpus=1.0), action_context=_ACTION_CONTEXT)
        with pytest.raises(BoxSessionConflictError):
            await runtime.execute(
                BoxSpec(cmd='conflict', session_id='shared', cpus=2.0), action_context=_ACTION_CONTEXT
            )
        assert backend.start_calls == ['shared']
        assert backend.exec_calls == [('shared', 'first'), ('shared', 'second')]
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['success', 'exit_error', 'box_error', 'timeout'])
async def test_execution_telemetry_counts_sandbox_outcomes(tmp_path, outcome):
    from langbot.pkg.telemetry import trace
    from tests.unit_tests.telemetry.test_trace import make_counters

    class OutcomeBackend(FakeBackend):
        async def exec(self, session, spec):
            if outcome == 'box_error':
                raise BoxError('backend failed')
            result = await super().exec(session, spec)
            if outcome == 'timeout':
                return result.model_copy(update={'status': BoxExecutionStatus.TIMED_OUT, 'exit_code': None})
            if outcome == 'exit_error':
                return result.model_copy(update={'exit_code': 1, 'stderr': 'private output'})
            return result

    async with running_box(tmp_path, backend=OutcomeBackend(LOGGER)) as (service, _):
        _, counters = make_counters()
        service.ap.telemetry = SimpleNamespace(execution=counters)
        binding = trace.bind()
        try:
            if outcome == 'box_error':
                with pytest.raises(BoxError):
                    await service.execute_tool({'command': 'private command'}, make_query())
            else:
                result = await service.execute_tool({'command': 'private command'}, make_query())
                assert result['ok'] is (outcome == 'success')
            expected = {'execs': 1} if outcome == 'success' else {'execs': 1, 'errors': 1}
            assert binding.state.features == {'sandbox': expected}
        finally:
            trace.unbind_root(binding)


@pytest.mark.asyncio
async def test_box_client_timings_use_only_the_bound_run_id(tmp_path):
    async with running_box(tmp_path) as (service, _):
        with patch('langbot.pkg.box.service.perf') as timing:
            result = await service.execute_tool({'command': 'private command'}, make_query(7))
        assert result['ok'] is True
        assert [(call.args, call.kwargs) for call in timing.span.call_args_list] == [
            ((stage,), {'run_id': 'run-7'}) for stage in ('box.placement', 'box.client', 'box.revalidate')
        ]


@pytest.mark.asyncio
async def test_rejected_host_mount_cannot_affect_query_workspace(tmp_path):
    host_dir = tmp_path / 'mounted-workspace'
    host_dir.mkdir()
    async with running_box(tmp_path) as (service, backend):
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
        assert result['ok'] and result['session_id'] == 'person_test_user'
        assert backend.start_calls == ['person_test_user']
        assert backend.exec_calls == [('person_test_user', 'pwd')]
        workspace = pathlib.Path(backend.start_specs[0].host_path)
        assert workspace.is_dir() and workspace.is_relative_to(tmp_path / 'runtime')
        assert not list(host_dir.iterdir())


class OutputBackend(FakeBackend):
    def __init__(self, stdout, stderr):
        super().__init__(LOGGER)
        self.stdout = stdout
        self.stderr = stderr

    async def exec(self, session, spec):
        result = await super().exec(session, spec)
        return result.model_copy(update={'stdout': self.stdout, 'stderr': self.stderr})


@pytest.mark.asyncio
@pytest.mark.parametrize('long_stream', ['stdout', 'stderr'])
async def test_truncation_preserves_both_ends_and_leaves_the_other_stream_intact(tmp_path, long_stream):
    short_stream = 'stderr' if long_stream == 'stdout' else 'stdout'
    limit = 100
    # A stream exactly at the limit must pass through without truncation.
    values = {long_stream: 'HEAD_START|' + 'x' * 500 + '|TAIL_END', short_stream: 'a' * limit}
    async with running_box(tmp_path, backend=OutputBackend(**values), output_limit_chars=limit) as (service, _):
        result = await service.execute_tool({'command': 'emit'}, make_query())
    output = result[long_stream]
    assert result[f'{long_stream}_truncated'] is True
    assert output.startswith('HEAD_START|') and output.endswith('|TAIL_END')
    assert 'characters truncated' in output and len(output) <= limit
    assert result[short_stream] == values[short_stream]
    assert result[f'{short_stream}_truncated'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'profile, network, cpus, memory, readonly',
    [
        ('default', BoxNetworkMode.ON, 1.0, 512, True),
        ('offline', BoxNetworkMode.OFF, 1.0, 512, True),
        ('network_basic', BoxNetworkMode.ON, 1.0, 512, True),
        ('network_extended', BoxNetworkMode.ON, 2.0, 1024, False),
    ],
)
async def test_profile_defaults_reach_backend(tmp_path, profile, network, cpus, memory, readonly):
    async with running_box(tmp_path, profile=profile) as (service, backend):
        result = await service.execute_tool({'command': 'echo hi'}, make_query())
        assert result['ok'] is True
        (spec,) = backend.start_specs
        assert spec.image == BUILTIN_PROFILES[profile].image
        assert spec.timeout_sec == BUILTIN_PROFILES[profile].timeout_sec
        assert (spec.network, spec.cpus, spec.memory_mb, spec.read_only_rootfs) == (network, cpus, memory, readonly)


@pytest.mark.asyncio
async def test_profile_unlocked_field_can_be_overridden(tmp_path):
    async with running_box(tmp_path) as (service, backend):
        result = await service.execute_spec_payload(
            {'cmd': 'echo hi', 'timeout_sec': 60, 'network': 'off', 'session_id': 'person_test_user'},
            make_query(),
        )
        assert result['ok'] is True
        (spec,) = backend.start_specs
        assert spec.timeout_sec == 60 and spec.network == BoxNetworkMode.OFF


@pytest.mark.asyncio
async def test_offline_readonly_enforces_all_locks(tmp_path):
    async with running_box(tmp_path, profile='offline_readonly') as (service, backend):
        result = await service.execute_spec_payload(
            {
                'cmd': 'echo hi',
                'network': 'on',
                'host_path_mode': 'rw',
                'read_only_rootfs': False,
                'session_id': 'person_test_user',
                'timeout_sec': 999,
            },
            make_query(),
        )
        assert result['ok'] is True
        (spec,) = backend.start_specs
        assert spec.network == BoxNetworkMode.OFF
        assert spec.host_path_mode == BoxHostMountMode.READ_ONLY
        assert spec.read_only_rootfs is True
        assert spec.timeout_sec == BUILTIN_PROFILES['offline_readonly'].max_timeout_sec <= 120


@pytest.mark.asyncio
@pytest.mark.parametrize('timeout', [999, '999', 999.0])
async def test_profile_timeout_clamped_to_max(tmp_path, timeout):
    async with running_box(tmp_path) as (service, backend):
        result = await service.execute_tool({'command': 'echo hi', 'timeout_sec': timeout}, make_query())
        assert result['ok'] is True
        assert backend.start_specs[0].timeout_sec == 120


def test_unknown_profile_raises_error():
    with pytest.raises(BoxValidationError, match='unknown box profile'):
        BoxService(make_app(LOGGER, profile='nonexistent'))


@pytest.mark.asyncio
async def test_profile_default_applies_resource_limits(tmp_path, monkeypatch):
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
    async with running_box(tmp_path) as (service, backend):
        await service.execute_tool({'command': 'echo hi'}, make_query())
        (spec,) = backend.start_specs
        assert spec.cpus == profile.cpus
        assert spec.memory_mb == profile.memory_mb
        assert spec.pids_limit == profile.pids_limit
        assert spec.read_only_rootfs == profile.read_only_rootfs
        assert spec.workspace_quota_mb == profile.workspace_quota_mb


@pytest.mark.asyncio
async def test_configured_workspace_quota_reaps_oversized_session(tmp_path):
    class WritingBackend(FakeBackend):
        async def exec(self, session, spec):
            pathlib.Path(session.host_path, 'output.bin').write_bytes(b'x' * (2 * 1024 * 1024))
            return await super().exec(session, spec)

    async with running_box(tmp_path, backend=WritingBackend(LOGGER), workspace_quota_mb=1) as (service, backend):
        with pytest.raises(BoxValidationError, match='workspace quota exceeded'):
            await service.execute_tool({'command': 'generate-output'}, make_query())
        assert backend.start_specs[0].workspace_quota_mb == 1
        assert backend.start_calls == backend.stop_calls == ['person_test_user']
        assert await service.get_sessions(_CONTEXT) == []


def test_box_spec_validates_resource_limits():
    for field, value in [('cpus', 0), ('memory_mb', 10), ('pids_limit', 0), ('workspace_quota_mb', -1)]:
        with pytest.raises(ValidationError) as error:
            BoxSpec.model_validate({'cmd': 'echo', 'session_id': 's1', field: value})
        assert field in str(error.value)


@pytest.mark.asyncio
async def test_workspace_selection_reuses_connected_runtime_backend_info(tmp_path):
    async with running_box(tmp_path) as (service, _):
        client = service.client
        with patch.object(client, 'get_backend_info', wraps=client.get_backend_info) as probe:
            first = await service.resolve_workspace_selection(_CONTEXT)
            second = await service.resolve_workspace_selection(_CONTEXT)
            assert first['backend'] == second['backend'] == 'fake'
            probe.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_executions_are_scoped_in_dashboard_and_anonymous_in_ops(tmp_path):
    async with running_box(tmp_path, backend=FakeBackend(LOGGER, available=False)) as (service, _):
        info = await service.client.get_backend_info()
        assert info['name'] is None and info['available'] is False
        for query_id in range(100, 151):
            with pytest.raises(BoxBackendUnavailableError):
                await service.execute_tool({'command': 'private command'}, make_query(query_id))

        errors = service.get_recent_errors(_CONTEXT)
        assert [row['query_id'] for row in errors] == [str(i) for i in range(101, 151)]
        assert all(row['type'] == 'BoxBackendUnavailableError' and row['timestamp'] for row in errors)
        assert (await service.get_status(_CONTEXT))['recent_error_count'] == 50
        assert service.get_recent_errors(replace(_CONTEXT, workspace_uuid='other')) == []
        assert service.get_recent_errors(replace(_CONTEXT, instance_uuid='other')) == []

        summary = service.runtime_ops_summary()
        assert summary['recent_errors'] == {'buffered': 50, 'by_type': {'BoxBackendUnavailableError': 50}}
        assert summary['usage_reporting']['acked_total'] == 0
        assert _CONTEXT.workspace_uuid not in repr(summary) and errors[0]['message'] not in repr(summary)
        assert service.runtime_readiness_url() is None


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


@pytest.fixture
async def rpc_box(tmp_path):
    """Send real Core requests through both SDK handlers, isolating only transport and execution."""
    from langbot_plugin.box.server import BoxServerHandler
    from langbot_plugin.runtime.io.handler import Handler

    backend = FakeBackend(LOGGER)
    runtime = BoxRuntime(logger=LOGGER, backends=[backend], session_ttl_sec=300, data_dir=tmp_path / 'box')
    await runtime.initialize()
    left, right = _make_queue_connection_pair()
    host = Handler(left)
    server = BoxServerHandler(
        right,
        runtime,
        host_control_authenticated=True,
        trusted_instance_uuid=_CONTEXT.instance_uuid,
    )
    client = ActionRPCBoxClient(logger=LOGGER)
    client.set_handler(host)
    service = BoxService(make_app(LOGGER), client=client)
    tasks = [asyncio.create_task(handler.run()) for handler in (host, server)]
    try:
        await service.initialize()
        assert service.available
        yield service, backend
    finally:
        await service.shutdown()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_rpc_session_lifecycle_is_visible_in_status_and_listing(rpc_box):
    service, backend = rpc_box
    client = service.client
    info = await client.get_backend_info()
    assert info['name'] == 'fake' and info['available'] is True
    status = await service.get_status(_CONTEXT)
    assert status['enabled'] and status['available'] and not status.get('connector_error')
    assert status['profile'] == 'default' and status['recent_error_count'] == 0
    assert status['backend']['name'] == 'fake' and status['backend']['available'] is True
    assert status['active_sessions'] == 0

    spec = BoxSpec(cmd='echo remote', session_id='created')
    created = await client.create_session(spec, action_context=_ACTION_CONTEXT)
    assert created['session_id'] == 'created' and created['backend_name'] == 'fake'
    result = await client.execute(spec, action_context=_ACTION_CONTEXT)
    assert result.session_id == 'created' and result.status == BoxExecutionStatus.COMPLETED
    assert result.exit_code == 0 and result.stdout == 'executed: echo remote'
    (physical,) = backend.start_calls
    (session,) = await service.get_sessions(_CONTEXT)
    assert session['session_id'] == 'created' and session['backend_name'] == 'fake'
    assert session['created_at'] and session['last_used_at']
    status = await service.get_status(_CONTEXT)
    assert status['active_sessions'] == 1 and status['managed_processes'] == 0
    assert status['session_ttl_sec'] == 300

    await client.delete_session('created', action_context=_ACTION_CONTEXT)
    assert backend.stop_calls == [physical]
    assert await service.get_sessions(_CONTEXT) == []
    assert (await service.get_status(_CONTEXT))['active_sessions'] == 0
    with pytest.raises(BoxSessionNotFoundError):
        await client.delete_session('created', action_context=_ACTION_CONTEXT)


@pytest.mark.asyncio
async def test_rpc_workspace_listing_and_storage_exclude_peer_data_and_reject_stale_placement(rpc_box):
    service, backend = rpc_box
    other = _ACTION_CONTEXT.model_copy(update={'workspace_uuid': 'workspace-b'})
    for ctx, key, content in [(_ACTION_CONTEXT, 'own', b'12345'), (other, 'peer', b'xyz')]:
        await service.client.execute(BoxSpec(cmd='write', session_id=key), action_context=ctx)
        pathlib.Path(backend.start_specs[-1].host_path, 'payload.bin').write_bytes(content)

    assert [row['session_id'] for row in await service.get_sessions(_CONTEXT)] == ['own']
    report = await service.get_storage_analysis(_CONTEXT)
    assert report['size_bytes'] == 5 and report['active_sessions'] == 1

    service.ap.workspace_service.get_execution_binding.return_value = replace(_CONTEXT, placement_generation=2)
    with pytest.raises(BoxValidationError, match='stale Workspace placement'):
        await service.get_sessions(_CONTEXT)
    with pytest.raises(BoxValidationError, match='stale Workspace placement'):
        await service.get_storage_analysis(_CONTEXT)


@pytest.mark.asyncio
async def test_rpc_generation_advance_retires_old_session_and_rejects_old_context(rpc_box):
    service, backend = rpc_box
    client = service.client
    second_context = _ACTION_CONTEXT.model_copy(update={'placement_generation': 2})
    spec = BoxSpec(cmd='echo generation', session_id='shared')
    await client.execute(spec, action_context=_ACTION_CONTEXT)
    await client.execute(spec, action_context=second_context)

    first, second = backend.start_calls
    assert first != second and backend.stop_calls == [first]
    assert [s['session_id'] for s in await client.get_sessions(action_context=second_context)] == ['shared']
    with pytest.raises(BoxError, match='Stale Box placement generation'):
        await client.execute(spec, action_context=_ACTION_CONTEXT)


@pytest.mark.asyncio
async def test_rpc_client_exec_raises_conflict_error(rpc_box):
    service, backend = rpc_box
    spec = BoxSpec(cmd='echo first', session_id='existing', network='off')
    await service.client.execute(spec, action_context=_ACTION_CONTEXT)
    with pytest.raises(BoxSessionConflictError):
        await service.client.execute(
            BoxSpec(cmd='echo second', session_id='existing', network='on'), action_context=_ACTION_CONTEXT
        )
    assert len(backend.exec_calls) == 1


@pytest.mark.parametrize('mode', [BoxHostMountMode.READ_WRITE, BoxHostMountMode.READ_ONLY])
def test_mounted_workdir_must_stay_inside_the_selected_mount(mode):
    args = dict(session_id='session', cmd='pwd', host_path='/home/user/data', host_path_mode=mode)
    with pytest.raises(ValidationError, match='workdir must stay under mount_path'):
        BoxSpec(**args, workdir='/opt/custom')
    spec = BoxSpec(**args, mount_path='/project', workdir='/project/src')
    assert spec.mount_path == '/project' and spec.workdir == '/project/src'
    with pytest.raises(ValidationError, match='workdir must stay under mount_path'):
        BoxSpec(**args, mount_path='/project', workdir='/workspace')


def test_unmounted_workspace_accepts_custom_workdir():
    spec = BoxSpec(
        session_id='test', cmd='pwd', host_path='/home/user/data', host_path_mode='none', workdir='/opt/custom'
    )
    assert spec.host_path_mode == BoxHostMountMode.NONE and spec.workdir == '/opt/custom'


@pytest.mark.asyncio
async def test_disabled_service_reports_reason_without_opening_connection():
    client = Mock(spec=BoxRuntimeClient)
    service = BoxService(make_app(LOGGER, enabled=False), client=client)
    await service.initialize()
    status = await service.get_status(_CONTEXT)
    assert status['enabled'] is service.enabled is False
    assert status['available'] is service.available is False
    assert 'disabled' in status['connector_error'].lower()
    assert await service.get_sessions(_CONTEXT) == []
    client.initialize.assert_not_awaited()
    client.get_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_connection_reports_unavailable_and_refuses_requests():
    client = Mock(spec=BoxRuntimeClient)
    client.initialize.side_effect = RuntimeError('docker daemon not running')
    service = BoxService(make_app(LOGGER), client=client)
    await service.initialize()
    status = await service.get_status(_CONTEXT)
    assert status['enabled'] is True and status['available'] is False
    assert 'docker daemon' in status['connector_error']
    with pytest.raises(BoxRuntimeUnavailableError):
        await service.get_sessions(_CONTEXT)
    client.get_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_connected_runtime_with_unusable_backend_reports_unavailable():
    client = Mock(spec=BoxRuntimeClient)
    client.get_status.return_value = {'backend': {'name': 'nsjail', 'available': False}, 'active_sessions': 0}
    service = BoxService(make_app(LOGGER), client=client)
    await service.initialize()
    try:
        status = await service.get_status(_CONTEXT)
        assert status['enabled'] is True and status['available'] is False
        assert status['backend'] == {'name': 'nsjail', 'available': False}
        assert 'nsjail' in status['connector_error']
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_disconnect_callback_is_no_op_when_disabled():
    service = BoxService(make_app(LOGGER, enabled=False), client=Mock(spec=BoxRuntimeClient))
    await service._on_runtime_disconnect(connector=Mock())
    assert service._reconnecting is False


@pytest.mark.asyncio
async def test_disconnect_callback_does_not_schedule_on_closing_event_loop(
    monkeypatch: pytest.MonkeyPatch,
):
    service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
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
    service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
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
    service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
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
        service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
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
        service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
        service._available = False
        query = make_query()
        assert await service.materialize_inbound_attachment(query, 'att-1', Mock()) is None


@pytest.mark.asyncio
async def test_execution_cannot_override_runner_bound_session(tmp_path):
    async with running_box(tmp_path) as (service, backend):
        with pytest.raises(BoxValidationError, match='session_id must match the bound Box'):
            await service.execute_spec_payload({'cmd': 'true', 'session_id': 'other-box'}, make_query())
        assert backend.start_calls == []


@pytest.mark.skipif('backend' not in BoxSpec.model_fields, reason='requires in-tree Box SDK')
def test_workspace_admin_caps_also_constrain_inherited_defaults_and_numeric_strings():
    app = make_app(LOGGER)
    app.instance_config.data['box']['workspace_limit_caps'] = {
        'memory_mb': 64,
        'cpus': 0.5,
        'pids_limit': 16,
        'timeout_sec': 5,
        'idle_ttl_sec': 60,
        'max_sessions': 2,
        'workspace_quota_mb': 10,
    }
    box = BoxService(app)
    for payload in ({}, {'memory_mb': '2048', 'cpus': '4', 'pids_limit': '512', 'timeout_sec': '90'}):
        spec = box.build_spec({'session_id': 'limits', 'backend': 'docker', **payload})
        assert spec.memory_mb == 64 and spec.cpus == 0.5 and spec.pids_limit == 16
        assert spec.timeout_sec == 5 and spec.idle_ttl_sec == 60 and spec.workspace_max_sessions == 2
        assert spec.workspace_quota_mb == 10


@pytest.mark.skipif('backend' not in BoxSpec.model_fields, reason='requires in-tree Box SDK')
def test_workspace_limit_defaults_and_optional_caps():
    app = make_app(LOGGER)
    box = BoxService(app)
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
    app = make_app(LOGGER)
    app.instance_config.data['box']['limits'] = {'max_sessions': 64, 'max_managed_processes': 64}
    client = Mock(spec=BoxRuntimeClient)
    box = BoxService(app, client=client)
    await box.initialize()

    await box._sync_runtime_max_sessions(32)
    client.init.assert_not_awaited()

    await box._sync_runtime_max_sessions(128)
    client.init.assert_awaited_once_with({'limits': {'max_sessions': 128, 'max_managed_processes': 64}})

    # Repeating with same or lower value does not re-send INIT.
    await box._sync_runtime_max_sessions(128)
    await box._sync_runtime_max_sessions(96)
    assert client.init.await_count == 1
    await box.shutdown()


def test_default_template_can_build_a_box_with_the_installed_sdk():
    import yaml

    template = pathlib.Path(__file__).resolve().parents[3] / 'src/langbot/templates/config.yaml'
    app = make_app(LOGGER)
    app.instance_config.data = yaml.safe_load(template.read_text())
    box = BoxService(app)
    spec = box.build_spec({'session_id': 'fresh-install'})
    assert spec.session_id == 'fresh-install' and spec.timeout_sec > 0


@pytest.mark.asyncio
async def test_timeout_recovery_reacquires_fresh_generation_while_external_delete_stays_fenced():
    from langbot.pkg.box.runner import RunnerBoxService
    from langbot_plugin.box.errors import BoxSessionNotFoundError

    class _TimeoutOnceBackend(FakeBackend):
        def __init__(self, logger: logging.Logger):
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

    backend = _TimeoutOnceBackend(LOGGER)
    runtime = BoxRuntime(logger=LOGGER, backends=[backend], session_ttl_sec=300)
    app = make_app(LOGGER)
    service = BoxService(app, client=InProcessBoxRuntimeClient(LOGGER, runtime))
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
    backend = FakeBackend(LOGGER)
    backend.name = 'docker'
    runtime = BoxRuntime(logger=LOGGER, backends=[backend])
    client = InProcessBoxRuntimeClient(LOGGER, runtime, namespace_sessions=True)
    client.create_session = AsyncMock(wraps=client.create_session)
    client.execute = AsyncMock(wraps=client.execute)
    service = BoxService(make_app(LOGGER), client=client)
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

    backend = TimeoutBackend(LOGGER)
    backend.name = 'docker'
    runtime = BoxRuntime(logger=LOGGER, backends=[backend], data_dir=tmp_path)
    client = InProcessBoxRuntimeClient(LOGGER, runtime, namespace_sessions=True)
    service = BoxService(make_app(LOGGER), client=client)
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
    service = BoxService(make_app(LOGGER), client=client)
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
    service = BoxService(make_app(LOGGER), client=client)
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
    service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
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
    service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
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
    service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
    query = make_query()
    binding = run_context(query).binding
    binding.handle = replace(binding.handle, generation='unrelated')
    binding.recovered_generations.update({'g1': 'g2', 'g2': 'g1'})
    with pytest.raises(BoxValidationError, match='does not match'):
        await service._recover_timed_out_binding(query, binding, retired_generation='g1')


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['binding', 'outputs', 'turn', 'generation', 'placement'])
async def test_timeout_recovery_rechecks_waiting_caller(change):
    service = BoxService(make_app(LOGGER), client=Mock(spec=BoxRuntimeClient))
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
        def __init__(self, logger: logging.Logger):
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

    backend = _ScriptedBackend(LOGGER)
    runtime = BoxRuntime(logger=LOGGER, backends=[backend], session_ttl_sec=300)
    app = make_app(LOGGER)
    service = BoxService(app, client=InProcessBoxRuntimeClient(LOGGER, runtime, namespace_sessions=True))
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

    app = make_app(LOGGER)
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
    client = Mock(spec=BoxRuntimeClient)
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
    service._require_validated_workspace_sandbox = AsyncMock()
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
    client = Mock(spec=BoxRuntimeClient)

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
    client.get_backend_info.return_value = {'name': 'docker', 'available': True}
    await service.initialize()

    # P1: execute raises BoxError, then caller cancels while delete_session is in flight.
    # Cleanup must still finish AND CancelledError must win (with BoxError chained as __context__).
    task = asyncio.create_task(service.execute_in_context(_CONTEXT, {'cmd': 'false'}, ephemeral=True))
    await asyncio.wait_for(entered_delete.wait(), timeout=5)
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
    await service.shutdown()


@pytest.mark.asyncio
async def test_explicit_node_limit_remains_fixed_on_workspace_change():
    app = make_app(LOGGER)
    config = app.instance_config.data['box']
    config.update(limits={'max_sessions': 8}, allow_workspace_capacity_expansion=False)
    client = Mock(spec=BoxRuntimeClient)
    box = BoxService(app, client=client)
    await box.initialize()
    await box._sync_runtime_max_sessions(128)
    client.init.assert_not_awaited()
    assert box.workspace_limit_caps()['max_sessions'] == 8
    assert box.build_spec({'session_id': 'fixed', 'workspace_max_sessions': 99}).workspace_max_sessions == 8
    config['workspace_limit_caps'] = {'max_sessions': 3}
    assert box.workspace_limit_caps()['max_sessions'] == 3
    await box.shutdown()
