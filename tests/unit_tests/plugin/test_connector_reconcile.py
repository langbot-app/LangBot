from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import io
import json
import weakref
import zipfile
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.entities.io.context import InstallationBinding, PluginExecutionMode
from langbot_plugin.runtime.plugin.mgr import PluginInstallSource

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.application.plugin_capabilities import LEGACY_CAPABILITIES
from langbot.pkg.plugin.connector import (
    _PluginInstallationSnapshot,
    PluginInstallationFailedError,
    PluginInstallationDesiredState,
    PluginRuntimeConnector,
)
from langbot.pkg.workspace.service import WorkspaceService
from langbot.pkg.plugin.errors import PluginNotInstalledError, PluginRuntimeNotConnectedError, PluginTombstonedError


def connection_result_connector(execute_async: AsyncMock) -> PluginRuntimeConnector:
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        persistence_mgr=SimpleNamespace(
            tenant_uow=None,
            execute_async=execute_async,
        ),
        logger=Mock(),
    )
    return PluginRuntimeConnector(app, AsyncMock())


def execution_binding(workspace_uuid: str, generation: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        instance_uuid='instance-a',
        workspace_uuid=workspace_uuid,
        placement_generation=generation,
    )


def plugin_package(*, permissions: dict | None = None) -> bytes:
    manifest = {'metadata': {'author': 'author', 'name': 'plugin'}, 'spec': {}}
    if permissions is not None:
        manifest['spec']['permissions'] = permissions
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('manifest.yaml', json.dumps(manifest))
    return buffer.getvalue()


def mock_archive_admission(connector: PluginRuntimeConnector, digest: str) -> None:
    connector._admit_plugin_archive = Mock(
        side_effect=lambda _package, info: (
            {
                **info,
                '_certification': {
                    'artifact_digest': digest,
                    'normalized_digest': digest,
                    'verification': 'valid',
                    'certificate_runtime_profile': 'shared-runtime-v1',
                    'certificate_component_model': 'stateless-v1',
                    'certificate_id': 'ed25519:trusted-issuer',
                    'runtime_profile': 'shared-runtime-v1',
                    'admission_code': 'CERTIFIED_PLUGIN_SHARED_ELIGIBLE',
                },
            },
            SimpleNamespace(for_installation=lambda _uuid: SimpleNamespace(artifact_digest=digest)),
        )
    )


def plugin_setting(
    workspace_suffix: str,
    artifact_digest: str,
    *,
    durable: bool = True,
    certification: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        plugin_author='author',
        plugin_name=f'plugin-{workspace_suffix}',
        installation_uuid=f'00000000-0000-4000-8000-0000000000{workspace_suffix}',
        runtime_revision=1,
        artifact_digest=artifact_digest,
        enabled=True,
        permission_declaration=None,
        permission_grants=None,
        permission_snapshot={'workspace_operations': [], 'capabilities': sorted(LEGACY_CAPABILITIES)},
        priority=0,
        created_at=datetime.datetime(2026, 1, 1),
        install_source='local',
        install_info={
            **({'_artifact_storage': 'tenant_binary_storage_v1'} if durable else {}),
            **({'_certification': certification} if certification is not None else {}),
        },
    )


def runtime_handler(
    *,
    missing_artifacts: list[str] | None = None,
    failed_installations: list[dict[str, str]] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        register_installation_binding=Mock(),
        unregister_installation_binding=Mock(),
        reconcile_plugin_installations=AsyncMock(
            return_value={
                'applied': [],
                'removed': [],
                'missing_artifacts': missing_artifacts or [],
                'failed_installations': failed_installations or [],
            }
        ),
        apply_plugin_installation=AsyncMock(return_value={'state': 'starting'}),
        installation_scope=Mock(side_effect=lambda _binding: nullcontext()),
        list_plugins=AsyncMock(return_value=[]),
        ping=AsyncMock(return_value={'pong': 'pong'}),
    )


def shared_connector(
    projected_bindings: list[list[SimpleNamespace]],
    settings: dict[str, list[SimpleNamespace]],
) -> PluginRuntimeConnector:
    async def get_execution_binding(workspace_uuid: str, *, expected_generation: int | None = None):
        for binding_set in projected_bindings:
            for binding in binding_set:
                if binding.workspace_uuid == workspace_uuid:
                    assert expected_generation in (None, binding.placement_generation)
                    return binding
        raise AssertionError(f'unexpected Workspace {workspace_uuid}')

    projection = iter(projected_bindings)

    async def read_active_workspaces(read):
        return [await read(binding) for binding in next(projection)]

    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        workspace_service=SimpleNamespace(
            read_active_workspaces=read_active_workspaces,
            get_execution_binding=AsyncMock(side_effect=get_execution_binding),
        ),
        persistence_mgr=SimpleNamespace(tenant_uow=None),
        logger=Mock(),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector._load_workspace_settings = AsyncMock(side_effect=lambda context: settings[context.workspace_uuid])
    return connector


def durable_upgrade_setup():
    package = plugin_package(permissions={'workspace_operations': [], 'capabilities': ['models.invoke']})
    old_package = b'old-plugin-package'
    digest = hashlib.sha256(package).hexdigest()
    old_digest = hashlib.sha256(old_package).hexdigest()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=2,
        artifact_digest=digest,
    )
    previous_snapshot = _PluginInstallationSnapshot(
        installation_uuid=binding.installation_uuid,
        runtime_revision=1,
        artifact_digest=old_digest,
        install_source='local',
        install_info={'_artifact_storage': 'tenant_binary_storage_v1'},
        enabled=True,
        permission_declaration={'workspace_operations': [], 'capabilities': ['models.invoke']},
        permission_grants={'workspace_operations': [], 'capabilities': ['models.invoke']},
        permission_snapshot={'workspace_operations': [], 'capabilities': ['models.invoke']},
        previous_was_durable=True,
    )
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        logger=Mock(),
    )
    app.application_api = ApplicationAPI(app)
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.handler = runtime_handler()
    connector._current_execution_context = AsyncMock(return_value=execution_context)
    connector._inspect_plugin_package = Mock(return_value=('author', 'plugin'))
    connector._store_artifact_package = AsyncMock()
    connector._persist_installation_package = AsyncMock(return_value=(binding, previous_snapshot, True))
    connector._setting_for_plugin = AsyncMock(return_value=(execution_context, SimpleNamespace(enabled=True)))
    connector._load_artifact_package = AsyncMock(return_value=old_package)
    connector._restore_installation_snapshot = AsyncMock()
    connector._apply_desired_state = AsyncMock()
    connector._wait_for_installed_plugin_ready = AsyncMock()
    connector._delete_artifact_if_unreferenced = AsyncMock()
    connector._refresh_runner_registry = AsyncMock()
    mock_archive_admission(connector, digest)
    return connector, execution_context, binding, previous_snapshot, package, old_package, digest, old_digest


@pytest.mark.asyncio
async def test_shared_reconcile_uses_configured_cold_start_timeout():
    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', 'a' * 64)
    connector = shared_connector([[binding]], {'workspace-a': [setting]})
    connector.ap.instance_config.data['plugin']['connect_timeout_seconds'] = 900
    connector.handler = runtime_handler()

    await connector._prepare_connected_runtime()

    assert connector.handler.reconcile_plugin_installations.await_args.kwargs['timeout'] == 900


@pytest.mark.asyncio
async def test_shared_reconnect_replays_two_workspaces_and_removes_missing_projection():
    binding_a = execution_binding('workspace-a')
    binding_b = execution_binding('workspace-b')
    setting_a = plugin_setting('01', 'a' * 64)
    setting_b = plugin_setting('02', 'b' * 64)
    connector = shared_connector(
        [[binding_a, binding_b], [binding_a]],
        {'workspace-a': [setting_a], 'workspace-b': [setting_b]},
    )

    first_handler = runtime_handler()
    connector.handler = first_handler
    await connector._prepare_connected_runtime()

    first_desired = first_handler.reconcile_plugin_installations.await_args.args[0]
    assert {state.binding.workspace_uuid for state in first_desired} == {'workspace-a', 'workspace-b'}

    second_handler = runtime_handler()
    connector.handler = second_handler
    await connector._prepare_connected_runtime()

    second_desired = second_handler.reconcile_plugin_installations.await_args.args[0]
    assert [state.binding.workspace_uuid for state in second_desired] == ['workspace-a']
    second_handler.unregister_installation_binding.assert_called_once_with(first_desired[1].binding)
    assert set(connector._workspace_installations) == {'workspace-a'}
    assert set(connector._known_desired_states) == {setting_a.installation_uuid}


@pytest.mark.asyncio
async def test_reconcile_reload_projects_certified_exact_artifact_to_shared_execution():
    binding = execution_binding('workspace-a')
    digest = 'a' * 64
    setting = plugin_setting(
        '01',
        digest,
        certification={
            'artifact_digest': digest,
            'normalized_digest': 'b' * 64,
            'verification': 'valid',
            'certificate_runtime_profile': 'shared-runtime-v1',
            'certificate_component_model': 'stateless-v1',
            'certificate_id': 'ed25519:trusted-issuer',
            'runtime_profile': 'shared-runtime-v1',
            'admission_code': 'CERTIFIED_PLUGIN_SHARED_ELIGIBLE',
        },
    )
    connector = shared_connector([[binding]], {'workspace-a': [setting]})
    connector.handler = runtime_handler()

    await connector._prepare_connected_runtime()

    desired = connector.handler.reconcile_plugin_installations.await_args.args[0][0]
    assert desired.execution_mode is PluginExecutionMode.SHARED_CERTIFIED


@pytest.mark.asyncio
async def test_tombstoned_installation_is_not_registered_or_replayed():
    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', 'a' * 64)
    setting.tombstoned_at = datetime.datetime(2026, 12, 11)
    connector = shared_connector([[binding]], {'workspace-a': [setting]})
    connector.handler = runtime_handler()

    await connector._prepare_connected_runtime()

    connector.handler.register_installation_binding.assert_not_called()
    connector.handler.reconcile_plugin_installations.assert_awaited_once_with((), timeout=300.0)
    assert setting.enabled


@pytest.mark.asyncio
async def test_tombstoned_installation_target_raises_typed_error():
    # HTTP maps the typed error to 409; a bare ValueError surfaced as a 500.
    setting = plugin_setting('01', 'a' * 64)
    setting.tombstoned_at = datetime.datetime(2026, 12, 11)
    connector = shared_connector([], {'workspace-a': [setting]})
    context = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
    connector._current_execution_context = AsyncMock(return_value=context)

    with pytest.raises(PluginTombstonedError, match='unloaded due to inactivity'):
        await connector._target_binding('author', 'plugin-01')
    _, found = await connector._setting_for_plugin('author', 'plugin-01', require_enabled=False)
    assert found is setting


@pytest.mark.asyncio
async def test_reconcile_reload_defaults_legacy_installation_to_dedicated_execution():
    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', 'a' * 64)
    connector = shared_connector([[binding]], {'workspace-a': [setting]})
    connector.handler = runtime_handler()

    await connector._prepare_connected_runtime()

    desired = connector.handler.reconcile_plugin_installations.await_args.args[0][0]
    assert desired.execution_mode is PluginExecutionMode.DEDICATED


@pytest.mark.asyncio
async def test_empty_projected_workspaces_do_not_retain_installation_sets():
    binding_a = execution_binding('workspace-a')
    binding_b = execution_binding('workspace-b')
    connector = shared_connector(
        [[binding_a, binding_b]],
        {'workspace-a': [], 'workspace-b': []},
    )
    connector.handler = runtime_handler()

    await connector._prepare_connected_runtime()

    assert connector._workspace_installations == {}
    assert connector._known_desired_states == {}
    connector.handler.reconcile_plugin_installations.assert_awaited_once_with((), timeout=300.0)


@pytest.mark.asyncio
async def test_shared_reconcile_logs_workspace_installation_counts_and_elapsed_time():
    binding_a = execution_binding('workspace-a')
    binding_b = execution_binding('workspace-b')
    setting_a = plugin_setting('01', 'a' * 64)
    setting_b = plugin_setting('02', 'b' * 64)
    connector = shared_connector(
        [[binding_a, binding_b]],
        {'workspace-a': [setting_a], 'workspace-b': [setting_b]},
    )
    connector.handler = runtime_handler()
    await connector._prepare_connected_runtime()

    matching_calls = [
        call
        for call in connector.ap.logger.info.call_args_list
        if call.args
        and call.args[0]
        == (
            'Shared plugin runtime reconcile completed: workspaces=%d desired_installations=%d '
            'elapsed_seconds=%.3f core_load_seconds=%.3f runtime_apply_seconds=%.3f'
        )
    ]
    assert len(matching_calls) == 1
    assert matching_calls[0].args[1:3] == (2, 2)
    elapsed, core_load, runtime_apply = matching_calls[0].args[3:6]
    assert elapsed >= core_load >= 0
    assert runtime_apply >= 0


@pytest.mark.asyncio
async def test_shared_reconcile_reads_each_workspace_in_one_tenant_transaction_and_keeps_order():
    workspaces = [f'workspace-{index:02d}' for index in range(12)]
    bindings = [execution_binding(workspace) for workspace in workspaces]
    settings = {
        workspace: [plugin_setting(f'{index:02d}', f'{index:x}' * 64)] for index, workspace in enumerate(workspaces)
    }
    connector = shared_connector([bindings], settings)
    entered: list[str] = []
    active: set[str] = set()
    max_active = 0

    @contextlib.asynccontextmanager
    async def tenant_uow(workspace_uuid):
        nonlocal max_active
        entered.append(workspace_uuid)
        active.add(workspace_uuid)
        max_active = max(max_active, len(active))
        try:
            await asyncio.sleep(0)
            yield SimpleNamespace(session=workspace_uuid)
        finally:
            active.discard(workspace_uuid)

    async def validate(workspace, *, session):
        assert workspace == session and workspace in active
        return execution_binding(workspace)

    async def load(context):
        assert context.workspace_uuid in active
        return settings[context.workspace_uuid]

    connector.ap.persistence_mgr = SimpleNamespace(tenant_uow=tenant_uow)
    service = WorkspaceService(connector.ap)
    service._discover_active_workspace_uuids = AsyncMock(return_value=workspaces)
    service.get_execution_binding = validate
    connector.ap.workspace_service = service
    connector._load_workspace_settings = load
    handler = runtime_handler()
    connector.handler = handler
    await connector._prepare_connected_runtime()

    # Validation and the settings read share one transaction per Workspace.
    assert sorted(entered) == sorted(workspaces)
    assert 1 < max_active <= 4
    desired = handler.reconcile_plugin_installations.await_args.args[0]
    assert [state.binding.workspace_uuid for state in desired] == workspaces


@pytest.mark.asyncio
async def test_fresh_shared_runtime_cache_replays_persisted_local_package():
    package = b'local-lbpkg-bytes'
    digest = hashlib.sha256(package).hexdigest()
    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', digest)
    connector = shared_connector([[binding]], {'workspace-a': [setting]})
    connector.handler = runtime_handler(missing_artifacts=[setting.installation_uuid])
    connector._load_artifact_package = AsyncMock(return_value=package)

    await connector._prepare_connected_runtime()

    desired = connector.handler.reconcile_plugin_installations.await_args.args[0][0]
    connector._load_artifact_package.assert_awaited_once()
    connector.handler.apply_plugin_installation.assert_awaited_once_with(
        desired.binding,
        artifact_package=package,
        enabled=True,
        execution_mode=PluginExecutionMode.DEDICATED,
    )


@pytest.mark.asyncio
async def test_oss_upgrade_keeps_legacy_data_plugins_when_no_lbpkg_was_backfilled():
    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', hashlib.sha256(b'legacy-installation').hexdigest(), durable=False)
    legacy_plugin = {
        'debug': False,
        'manifest': {'manifest': {'metadata': {'author': 'author', 'name': 'plugin-01'}}},
        'components': [],
    }
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='oss'),
        workspace_service=SimpleNamespace(get_local_execution_binding=AsyncMock(return_value=binding)),
        persistence_mgr=SimpleNamespace(tenant_uow=None),
        logger=Mock(),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.handler = runtime_handler(missing_artifacts=[setting.installation_uuid])
    connector.handler.list_plugins = AsyncMock(return_value=[legacy_plugin])
    connector.handler.apply_plugin_installation = AsyncMock(return_value={'state': 'artifact_missing'})
    connector._load_workspace_settings = AsyncMock(return_value=[setting])
    connector._load_artifact_package = AsyncMock(return_value=None)

    await connector._prepare_connected_runtime()
    plugins = await connector.list_plugins()

    assert len(plugins) == 1
    assert plugins[0]['manifest'] == legacy_plugin['manifest']
    assert plugins[0]['permission_status'] == {'compatibility_mode': True, 'pending_confirmation': False}
    assert connector.handler.list_plugins.await_count >= 2
    connector._load_artifact_package.assert_awaited_once()
    assert not hasattr(connector.handler, 'delete_plugin')


@pytest.mark.asyncio
@pytest.mark.parametrize('permissions', [None, {'workspace_operations': [], 'capabilities': []}])
async def test_local_install_persists_verified_package_before_runtime_apply(permissions):
    package = plugin_package(permissions=permissions)
    digest = hashlib.sha256(package).hexdigest()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=1,
        artifact_digest=digest,
    )
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        logger=Mock(),
    )
    app.application_api = ApplicationAPI(app)
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.handler = runtime_handler()
    connector._current_execution_context = AsyncMock(return_value=execution_context)
    connector._inspect_plugin_package = Mock(return_value=('author', 'plugin'))
    connector._store_artifact_package = AsyncMock()
    connector._persist_installation_package = AsyncMock(return_value=(binding, None, False))
    connector._setting_for_plugin = AsyncMock(return_value=(execution_context, SimpleNamespace(enabled=False)))
    connector._admit_plugin_archive = Mock(
        return_value=(
            {'_certification': {'normalized_digest': digest}},
            SimpleNamespace(for_installation=lambda _installation_uuid: SimpleNamespace(artifact_digest=digest)),
        )
    )
    connector._wait_for_installed_plugin_ready = AsyncMock()

    await connector.install_plugin(
        PluginInstallSource.LOCAL,
        {'plugin_file': package},
    )

    connector._store_artifact_package.assert_awaited_once_with(execution_context, digest, package)
    connector.handler.apply_plugin_installation.assert_awaited_once_with(
        binding,
        artifact_package=package,
        enabled=False,
        execution_mode=PluginExecutionMode.DEDICATED,
    )
    connector._wait_for_installed_plugin_ready.assert_not_awaited()
    persisted_info = connector._persist_installation_package.await_args.kwargs['install_info']
    assert persisted_info['_manifest']['spec'] == ({} if permissions is None else {'permissions': permissions})
    assert connector._known_desired_states[binding.installation_uuid].enabled is False


@pytest.mark.asyncio
async def test_marketplace_upgrade_reports_multistep_progress():
    permissions = {'workspace_operations': [], 'capabilities': ['models.invoke']}
    package = plugin_package(permissions=permissions)
    digest = hashlib.sha256(package).hexdigest()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=2,
        artifact_digest=digest,
    )
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        logger=Mock(),
    )
    app.application_api = ApplicationAPI(app)
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.handler = runtime_handler()
    connector._current_execution_context = AsyncMock(return_value=execution_context)
    connector._setting_for_plugin = AsyncMock(
        return_value=(
            execution_context,
            SimpleNamespace(
                install_source=PluginInstallSource.MARKETPLACE.value,
                enabled=True,
                permission_declaration=permissions,
                permission_grants=permissions,
                permission_snapshot=permissions,
            ),
        )
    )
    observed_actions: list[str] = []
    task_context = SimpleNamespace(current_action='default', metadata={})

    def set_current_action(action: str):
        task_context.current_action = action

    task_context.set_current_action = set_current_action

    async def download(*_args, **_kwargs):
        observed_actions.append(task_context.current_action)
        return package, '2.0.0'

    def inspect(*_args, **_kwargs):
        observed_actions.append(task_context.current_action)
        return 'author', 'plugin'

    async def store(*_args, **_kwargs):
        observed_actions.append(task_context.current_action)

    async def persist(*_args, **_kwargs):
        return binding, None, False

    async def apply(*_args, **_kwargs):
        observed_actions.append(task_context.current_action)
        return {'state': 'starting'}

    async def wait_until_ready(*_args, **_kwargs):
        observed_actions.append(task_context.current_action)

    async def refresh_registry():
        observed_actions.append(task_context.current_action)

    connector._download_marketplace_package = AsyncMock(side_effect=download)
    mock_archive_admission(connector, digest)
    connector._inspect_plugin_package = Mock(side_effect=inspect)
    connector._store_artifact_package = AsyncMock(side_effect=store)
    connector._persist_installation_package = AsyncMock(side_effect=persist)
    connector.handler.apply_plugin_installation = AsyncMock(side_effect=apply)
    connector._wait_for_installed_plugin_ready = AsyncMock(side_effect=wait_until_ready)
    connector._refresh_runner_registry = AsyncMock(side_effect=refresh_registry)

    await connector.upgrade_plugin('author', 'plugin', task_context=task_context)

    assert observed_actions == [
        'downloading plugin package',
        'validating plugin package',
        'storing plugin package',
        'applying plugin update',
        'waiting for plugin initialization',
        'refreshing plugin components',
    ]
    assert task_context.current_action == 'plugin updated'
    assert task_context.metadata == {
        'plugin_name': 'author/plugin',
        'install_source': 'marketplace',
        'operation': 'upgrade',
        'progress_percent': 100,
        'download_total': 0,
        'download_current': 0,
        'download_speed': 0,
    }
    assert connector.handler.apply_plugin_installation.await_args.kwargs['execution_mode'] is (
        PluginExecutionMode.SHARED_CERTIFIED
    )
    assert connector.handler.apply_plugin_installation.await_args.kwargs['enabled'] is True


@pytest.mark.asyncio
async def test_workspace_reads_do_not_wait_for_an_installation_apply():
    package = plugin_package()
    digest = hashlib.sha256(package).hexdigest()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=1,
        artifact_digest=digest,
    )
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        logger=Mock(),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.handler = runtime_handler()
    connector._current_execution_context = AsyncMock(return_value=execution_context)
    connector._validate_execution_context = AsyncMock(return_value=execution_context)
    mock_archive_admission(connector, digest)
    connector._inspect_plugin_package = Mock(return_value=('author', 'plugin'))
    connector._store_artifact_package = AsyncMock()
    connector._persist_installation_package = AsyncMock(return_value=(binding, None, False))
    connector._setting_for_plugin = AsyncMock(return_value=(execution_context, SimpleNamespace(enabled=False)))
    connector._wait_for_installed_plugin_ready = AsyncMock()
    connector._load_workspace_settings = AsyncMock(return_value=[])
    connector._load_workspace_desired_states = AsyncMock(
        return_value=[
            PluginInstallationDesiredState(
                binding=binding,
                enabled=False,
                execution_mode=PluginExecutionMode.SHARED_CERTIFIED,
            )
        ]
    )
    apply_started = asyncio.Event()
    release_apply = asyncio.Event()

    async def slow_apply(*_args, **_kwargs):
        apply_started.set()
        await release_apply.wait()
        return {'state': 'starting'}

    connector.handler.apply_plugin_installation = AsyncMock(side_effect=slow_apply)
    install_task = asyncio.create_task(
        connector.install_plugin(
            PluginInstallSource.LOCAL,
            {'plugin_file': package},
        )
    )
    try:
        await asyncio.wait_for(apply_started.wait(), timeout=1)

        async def check_plugin_runtime_status():
            await connector.require_workspace_context(execution_context)
            return await connector.ping_plugin_runtime()

        assert await asyncio.wait_for(check_plugin_runtime_status(), timeout=0.1) == {'pong': 'pong'}

        assert connector.handler.apply_plugin_installation.await_count == 1
        assert connector._known_desired_states[binding.installation_uuid].binding == binding
    finally:
        release_apply.set()
        await install_task


@pytest.mark.asyncio
async def test_local_install_cleans_untracked_legacy_plugin_before_runtime_apply():
    package = plugin_package()
    digest = hashlib.sha256(package).hexdigest()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=1,
        artifact_digest=digest,
    )
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='oss'),
        logger=Mock(),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.handler = runtime_handler()
    connector._current_execution_context = AsyncMock(return_value=execution_context)
    connector._inspect_plugin_package = Mock(return_value=('author', 'plugin'))
    connector._store_artifact_package = AsyncMock()
    connector._persist_installation_package = AsyncMock(return_value=(binding, None, False))
    connector._setting_for_plugin = AsyncMock(return_value=(execution_context, SimpleNamespace(enabled=False)))
    connector._wait_for_installed_plugin_ready = AsyncMock()
    events: list[str] = []
    mock_archive_admission(connector, digest)

    async def delete_legacy_plugin(plugin_author: str, plugin_name: str):
        assert (plugin_author, plugin_name) == ('author', 'plugin')
        events.append('cleanup')
        yield {'current_action': 'plugin deleted'}

    async def apply_installation(*_args, **_kwargs):
        events.append('apply')
        return {'state': 'starting'}

    connector.handler.delete_plugin = delete_legacy_plugin
    connector.handler.apply_plugin_installation = AsyncMock(side_effect=apply_installation)

    await connector.install_plugin(
        PluginInstallSource.LOCAL,
        {'plugin_file': package},
    )

    assert events == ['cleanup', 'apply']
    assert connector.handler.apply_plugin_installation.await_args.kwargs['enabled'] is False
    connector._wait_for_installed_plugin_ready.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('remaining_references', [1, 0])
async def test_artifact_cleanup_is_reference_counted_within_workspace(
    remaining_references: int,
    plugin_db,
):
    import sqlalchemy
    from langbot.pkg.entity.persistence.plugin import PluginSetting
    from langbot.pkg.entity.persistence.bstorage import BinaryStorage

    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    digest = 'a' * 64
    settings = [('workspace-b', digest), ('workspace-a', 'b' * 64)]
    if remaining_references:
        settings.append(('workspace-a', digest))
    plugin_db.add_all(
        PluginSetting(workspace_uuid=workspace, plugin_author='author', plugin_name=artifact, artifact_digest=artifact)
        for workspace, artifact in settings
    )
    plugin_db.add_all(
        BinaryStorage(
            workspace_uuid=workspace, unique_key=key, key=key, owner_type=owner_type, owner=owner, value=b'pkg'
        )
        for workspace, key, owner_type, owner in [
            ('workspace-a', 'target', 'plugin_artifact', digest),
            ('workspace-b', 'other-workspace', 'plugin_artifact', digest),
            ('workspace-a', 'other-artifact', 'plugin_artifact', 'b' * 64),
            ('workspace-a', 'other-owner-type', 'plugin', digest),
        ]
    )
    await plugin_db.flush()

    await connector._delete_artifact_if_unreferenced(
        execution_context,
        digest,
        execute=plugin_db.execute,
    )

    remaining = (await plugin_db.execute(sqlalchemy.select(BinaryStorage.unique_key))).scalars().all()
    expected = {'other-workspace', 'other-artifact', 'other-owner-type'}
    if remaining_references:
        expected.add('target')
    assert set(remaining) == expected


@pytest.mark.asyncio
async def test_artifact_store_and_load_accept_connection_scalar_results():
    package = b'persisted-lbpkg'
    digest = hashlib.sha256(package).hexdigest()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    execute_async = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: package))
    connector = connection_result_connector(execute_async)

    await connector._store_artifact_package(execution_context, digest, package)
    loaded = await connector._load_artifact_package(execution_context, digest)

    assert loaded == package
    assert execute_async.await_count == 2


@pytest.mark.asyncio
async def test_workspace_settings_accept_connection_mapping_results():
    created_at = datetime.datetime(2026, 1, 1)
    row = {
        'workspace_uuid': 'workspace-a',
        'plugin_author': 'author',
        'plugin_name': 'plugin',
        'installation_uuid': '00000000-0000-4000-8000-000000000001',
        'artifact_digest': 'a' * 64,
        'runtime_revision': 2,
        'enabled': True,
        'priority': 3,
        'config': {'key': 'value'},
        'install_source': 'local',
        'install_info': {'_artifact_storage': 'tenant_binary_storage_v1'},
        'created_at': created_at,
        'updated_at': created_at,
    }
    mapped_result = SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: [row]))
    connector = connection_result_connector(AsyncMock(return_value=mapped_result))

    settings = await connector._load_workspace_settings(
        ExecutionContext(
            instance_uuid='instance-a',
            workspace_uuid='workspace-a',
            placement_generation=1,
        )
    )

    assert len(settings) == 1
    assert settings[0].installation_uuid == row['installation_uuid']
    assert settings[0].runtime_revision == 2
    assert settings[0].created_at == created_at


@pytest.mark.asyncio
@pytest.mark.parametrize('strict', [True, False])
async def test_installation_update_accepts_connection_row_result(strict):
    old_digest = 'a' * 64
    new_digest = 'b' * 64
    existing = SimpleNamespace(
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=4,
        artifact_digest=old_digest,
        install_info={'_artifact_storage': 'tenant_binary_storage_v1'},
        enabled=True,
        permission_grants={'workspace_operations': [], 'capabilities': ['models.invoke']},
        permission_snapshot={'workspace_operations': [], 'capabilities': ['models.invoke']},
        permission_declaration={'workspace_operations': [], 'capabilities': ['models.invoke']},
    )
    execute_async = AsyncMock(
        side_effect=[
            SimpleNamespace(first=lambda: existing),
            SimpleNamespace(rowcount=1),
        ]
    )
    connector = connection_result_connector(execute_async)
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=7,
    )

    binding, previous_digest, previous_was_durable = await connector._persist_installation_package(
        execution_context,
        plugin_author='author',
        plugin_name='plugin',
        install_source=PluginInstallSource.LOCAL,
        install_info={'_manifest': {'spec': {'permissions': existing.permission_snapshot}}} if strict else {},
        artifact_digest=new_digest,
    )

    assert binding.installation_uuid == existing.installation_uuid
    assert binding.runtime_revision == 5
    assert binding.artifact_digest == new_digest
    assert previous_digest == old_digest
    assert previous_was_durable is True
    updated = execute_async.await_args.args[0].compile().params
    assert updated['enabled'] is strict
    assert updated['permission_grants'] == existing.permission_grants
    assert updated['permission_snapshot'] == (existing.permission_snapshot if strict else None)


@pytest.mark.asyncio
async def test_failed_durable_upgrade_restores_setting_and_runtime_binding():
    old_package = b'old-plugin-package'
    old_digest = hashlib.sha256(old_package).hexdigest()
    new_digest = 'b' * 64
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=3,
    )
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        persistence_mgr=SimpleNamespace(
            tenant_uow=None, execute_async=AsyncMock(return_value=SimpleNamespace(rowcount=1))
        ),
        logger=Mock(),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.handler = runtime_handler()
    new_binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=3,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=2,
        artifact_digest=new_digest,
    )
    previous_snapshot = _PluginInstallationSnapshot(
        installation_uuid=new_binding.installation_uuid,
        runtime_revision=1,
        artifact_digest=old_digest,
        install_source='local',
        install_info={'_artifact_storage': 'tenant_binary_storage_v1'},
        enabled=True,
        permission_declaration={'capabilities': ['models.invoke']},
        permission_grants={'capabilities': ['models.invoke']},
        permission_snapshot={'capabilities': ['models.invoke']},
        previous_was_durable=True,
    )
    connector._known_desired_states[new_binding.installation_uuid] = PluginInstallationDesiredState(
        binding=new_binding,
        enabled=True,
    )
    connector._load_artifact_package = AsyncMock(return_value=old_package)
    connector._apply_desired_state = AsyncMock()
    connector._wait_for_installed_plugin_ready = AsyncMock()
    connector._delete_artifact_if_unreferenced = AsyncMock()
    connector._refresh_runner_registry = AsyncMock()

    await connector._rollback_failed_plugin_upgrade(
        execution_context,
        'author',
        'plugin',
        new_binding,
        previous_snapshot,
        new_digest,
        None,
    )

    connector._load_artifact_package.assert_awaited_once_with(execution_context, old_digest)
    rollback_desired = connector._apply_desired_state.await_args.args[0]
    assert rollback_desired.binding.artifact_digest == old_digest
    assert rollback_desired.binding.runtime_revision == 3
    assert connector._apply_desired_state.await_args.kwargs['artifact_package'] == old_package
    connector._wait_for_installed_plugin_ready.assert_awaited_once()
    connector._delete_artifact_if_unreferenced.assert_awaited_once_with(execution_context, new_digest)
    restored = app.persistence_mgr.execute_async.await_args.args[0].compile().params
    assert restored['artifact_digest'] == old_digest
    assert restored['runtime_revision'] == 3
    assert restored['install_source'] == 'local'
    assert restored['enabled'] is True
    assert connector._known_desired_states[new_binding.installation_uuid].binding.runtime_revision == 3


@pytest.mark.asyncio
async def test_install_upgrade_rolls_back_when_runtime_apply_fails():
    package = plugin_package(permissions={'workspace_operations': [], 'capabilities': ['models.invoke']})
    old_package = b'old-plugin-package'
    digest = hashlib.sha256(package).hexdigest()
    old_digest = hashlib.sha256(old_package).hexdigest()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=2,
        artifact_digest=digest,
    )
    previous_snapshot = _PluginInstallationSnapshot(
        installation_uuid=binding.installation_uuid,
        runtime_revision=1,
        artifact_digest=old_digest,
        install_source='local',
        install_info={'_artifact_storage': 'tenant_binary_storage_v1'},
        enabled=True,
        permission_declaration={'workspace_operations': [], 'capabilities': ['models.invoke']},
        permission_grants={'workspace_operations': [], 'capabilities': ['models.invoke']},
        permission_snapshot={'workspace_operations': [], 'capabilities': ['models.invoke']},
        previous_was_durable=True,
    )
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        logger=Mock(),
    )
    app.application_api = ApplicationAPI(app)
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.handler = runtime_handler()
    connector._current_execution_context = AsyncMock(return_value=execution_context)
    connector._inspect_plugin_package = Mock(return_value=('author', 'plugin'))
    connector._store_artifact_package = AsyncMock()
    connector._persist_installation_package = AsyncMock(return_value=(binding, previous_snapshot, True))
    connector._setting_for_plugin = AsyncMock(return_value=(execution_context, SimpleNamespace(enabled=True)))
    connector._load_artifact_package = AsyncMock(return_value=old_package)
    connector._restore_installation_snapshot = AsyncMock()
    connector._apply_desired_state = AsyncMock(side_effect=[RuntimeError('broken upgrade'), None])
    connector._wait_for_installed_plugin_ready = AsyncMock()
    connector._delete_artifact_if_unreferenced = AsyncMock()
    connector._refresh_runner_registry = AsyncMock()
    mock_archive_admission(connector, digest)

    with pytest.raises(RuntimeError, match='broken upgrade'):
        await connector._install_plugin(PluginInstallSource.LOCAL, {'plugin_file': package})

    assert connector._apply_desired_state.await_count == 2
    rollback_desired = connector._apply_desired_state.await_args_list[1].args[0]
    assert rollback_desired.binding.artifact_digest == old_digest
    assert rollback_desired.binding.runtime_revision == 3
    assert connector._apply_desired_state.await_args_list[1].kwargs['artifact_package'] == old_package
    connector._delete_artifact_if_unreferenced.assert_awaited_once_with(execution_context, digest)
    assert connector._known_desired_states[binding.installation_uuid].binding == rollback_desired.binding


@pytest.mark.asyncio
async def test_install_upgrade_rolls_back_when_plugin_ready_wait_fails():
    (
        connector,
        execution_context,
        binding,
        _previous_snapshot,
        package,
        _old_package,
        digest,
        old_digest,
    ) = durable_upgrade_setup()
    connector.worker_policy = SimpleNamespace(max_workers=2, max_concurrent_restarts=1, max_installations=3)
    connector._apply_desired_state = AsyncMock(side_effect=[None, None])
    connector._wait_for_installed_plugin_ready = AsyncMock(side_effect=[RuntimeError('not ready'), None])

    with pytest.raises(RuntimeError, match='not ready'):
        await connector._install_plugin(PluginInstallSource.LOCAL, {'plugin_file': package})

    connector._load_artifact_package.assert_awaited_once_with(execution_context, old_digest)
    connector._restore_installation_snapshot.assert_awaited_once()
    assert connector._wait_for_installed_plugin_ready.await_args_list[0].kwargs['timeout'] == 605.0
    assert connector._wait_for_installed_plugin_ready.await_args_list[1].kwargs['timeout'] == 30.0
    assert connector._apply_desired_state.await_args_list[0].args[0].binding.artifact_digest == digest
    assert connector._apply_desired_state.await_args_list[1].args[0].binding.artifact_digest == old_digest
    connector._delete_artifact_if_unreferenced.assert_awaited_once_with(execution_context, digest)
    assert connector._known_desired_states[binding.installation_uuid].binding.artifact_digest == old_digest


@pytest.mark.asyncio
@pytest.mark.parametrize('failure_stage', ['missing_artifact', 'load', 'restore', 'apply'])
async def test_failed_rollback_clears_state_and_allows_workspace_resync(failure_stage):
    (
        connector,
        execution_context,
        binding,
        previous_snapshot,
        _package,
        old_package,
        digest,
        _old_digest,
    ) = durable_upgrade_setup()
    connector._known_desired_states[binding.installation_uuid] = PluginInstallationDesiredState(
        binding=binding,
        enabled=True,
    )
    connector._workspace_installations[execution_context.workspace_uuid] = {binding.installation_uuid}
    connector._invalidate_workspace_caches = Mock()
    if failure_stage == 'missing_artifact':
        connector._load_artifact_package = AsyncMock(return_value=None)
    elif failure_stage == 'load':
        connector._load_artifact_package = AsyncMock(side_effect=OSError('artifact read failed'))
    else:
        connector._load_artifact_package = AsyncMock(return_value=old_package)
    if failure_stage == 'restore':
        connector._restore_installation_snapshot = AsyncMock(side_effect=OSError('database write failed'))
    if failure_stage == 'apply':
        connector._apply_desired_state = AsyncMock(side_effect=OSError('runtime rollback failed'))

    await connector._rollback_failed_plugin_upgrade(
        execution_context,
        'author',
        'plugin',
        binding,
        previous_snapshot,
        digest,
        None,
    )

    assert binding.installation_uuid not in connector._known_desired_states
    connector._invalidate_workspace_caches.assert_any_call(execution_context.workspace_uuid)

    restored_binding = InstallationBinding(
        instance_uuid=binding.instance_uuid,
        workspace_uuid=binding.workspace_uuid,
        placement_generation=binding.placement_generation,
        installation_uuid=binding.installation_uuid,
        runtime_revision=binding.runtime_revision + 1,
        artifact_digest=previous_snapshot.artifact_digest,
    )
    desired = PluginInstallationDesiredState(
        binding=restored_binding,
        enabled=True,
        execution_mode=PluginExecutionMode.DEDICATED,
    )
    connector._load_workspace_settings = AsyncMock(
        return_value=[
            SimpleNamespace(
                installation_uuid=binding.installation_uuid,
                plugin_author='author',
                plugin_name='plugin',
                permission_declaration={},
            )
        ]
    )
    connector._load_workspace_desired_states = AsyncMock(return_value=(desired,))
    connector._apply_desired_state = AsyncMock()
    connector._refresh_platform_commands = AsyncMock()
    await connector._synchronize_workspace(execution_context)
    connector._apply_desired_state.assert_awaited_once_with(desired)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure_stage', ['missing_artifact', 'load', 'restore', 'apply'])
async def test_upgrade_failure_preserves_original_error_when_rollback_fails(failure_stage):
    (
        connector,
        _execution_context,
        _binding,
        _snapshot,
        package,
        old_package,
        _digest,
        _old_digest,
    ) = durable_upgrade_setup()
    connector._apply_desired_state = AsyncMock(
        side_effect=[RuntimeError('upgrade failed')]
        if failure_stage != 'apply'
        else [RuntimeError('upgrade failed'), RuntimeError('rollback failed')]
    )
    if failure_stage == 'missing_artifact':
        connector._load_artifact_package = AsyncMock(return_value=None)
    elif failure_stage == 'load':
        connector._load_artifact_package = AsyncMock(side_effect=OSError('artifact read failed'))
    else:
        connector._load_artifact_package = AsyncMock(return_value=old_package)
    if failure_stage == 'restore':
        connector._restore_installation_snapshot = AsyncMock(side_effect=OSError('database write failed'))
    connector._delete_artifact_if_unreferenced = AsyncMock()

    with pytest.raises(RuntimeError, match='upgrade failed'):
        await connector._install_plugin(PluginInstallSource.LOCAL, {'plugin_file': package})
    assert connector._known_desired_states == {}


@pytest.mark.asyncio
async def test_failed_first_install_does_not_trigger_upgrade_rollback():
    connector, _execution_context, binding, _snapshot, package, _old_package, _digest, _old_digest = (
        durable_upgrade_setup()
    )
    connector._persist_installation_package = AsyncMock(return_value=(binding, None, False))
    connector._apply_desired_state = AsyncMock(side_effect=RuntimeError('first install failed'))

    with pytest.raises(RuntimeError, match='first install failed'):
        await connector._install_plugin(PluginInstallSource.LOCAL, {'plugin_file': package})

    connector._load_artifact_package.assert_not_awaited()
    connector._restore_installation_snapshot.assert_not_awaited()
    connector._delete_artifact_if_unreferenced.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_digest_upgrade_does_not_delete_shared_artifact():
    connector, _execution_context, binding, previous_snapshot, package, _old_package, digest, _old_digest = (
        durable_upgrade_setup()
    )
    same_digest_snapshot = replace(previous_snapshot, artifact_digest=digest)
    connector._persist_installation_package = AsyncMock(return_value=(binding, same_digest_snapshot, True))

    await connector._install_plugin(PluginInstallSource.LOCAL, {'plugin_file': package})

    connector._delete_artifact_if_unreferenced.assert_not_awaited()
    connector._apply_desired_state.assert_awaited_once()
    connector._wait_for_installed_plugin_ready.assert_awaited_once()


@pytest.mark.asyncio
async def test_persist_restore_roundtrip_preserves_priority_and_config(plugin_db):
    import sqlalchemy
    from langbot.pkg.entity.persistence.plugin import PluginSetting

    old_digest = 'a' * 64
    new_digest = 'b' * 64
    installation_uuid = '00000000-0000-4000-8000-000000000001'
    plugin_db.add(
        PluginSetting(
            workspace_uuid='workspace-a',
            plugin_author='author',
            plugin_name='plugin',
            installation_uuid=installation_uuid,
            artifact_digest=old_digest,
            runtime_revision=4,
            enabled=True,
            priority=7,
            config={'keep': 'this'},
            permission_declaration={'capabilities': ['models.invoke']},
            permission_grants={'capabilities': ['models.invoke']},
            permission_snapshot={'capabilities': ['models.invoke']},
            install_source='local',
            install_info={'_artifact_storage': 'tenant_binary_storage_v1', 'marker': 'old'},
        )
    )
    await plugin_db.flush()
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        persistence_mgr=SimpleNamespace(tenant_uow=None, execute_async=plugin_db.execute),
        logger=Mock(),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )

    binding, snapshot, previous_was_durable = await connector._persist_installation_package(
        execution_context,
        plugin_author='author',
        plugin_name='plugin',
        install_source=PluginInstallSource.LOCAL,
        install_info={'_manifest': {'spec': {'permissions': {'capabilities': ['models.invoke']}}}},
        artifact_digest=new_digest,
    )
    assert previous_was_durable is True
    await connector._restore_installation_snapshot(
        execution_context,
        'author',
        'plugin',
        snapshot,
        binding.runtime_revision + 1,
    )

    restored = (
        await plugin_db.execute(
            sqlalchemy.select(PluginSetting).where(
                PluginSetting.workspace_uuid == 'workspace-a',
                PluginSetting.plugin_author == 'author',
                PluginSetting.plugin_name == 'plugin',
            )
        )
    ).scalar_one()
    assert restored.artifact_digest == old_digest
    assert restored.runtime_revision == 6
    assert restored.install_info == {'_artifact_storage': 'tenant_binary_storage_v1', 'marker': 'old'}
    assert restored.priority == 7
    assert restored.config == {'keep': 'this'}
    with pytest.raises(RuntimeError, match='changed concurrently'):
        await connector._restore_installation_snapshot(execution_context, 'author', 'plugin', snapshot, 6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('enabled', 'snapshot', 'expected_enabled', 'expected_confirmed'),
    [
        (True, 'legacy', True, True),
        (False, 'legacy', False, True),
        (False, None, False, False),
    ],
)
async def test_compatibility_upgrade_keeps_confirmed_installation_with_all_legacy_grants(
    enabled, snapshot, expected_enabled, expected_confirmed
):
    legacy = {'workspace_operations': [], 'capabilities': sorted(LEGACY_CAPABILITIES)}
    existing = SimpleNamespace(
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=2,
        artifact_digest='a' * 64,
        install_info={'_artifact_storage': 'tenant_binary_storage_v1'},
        enabled=enabled,
        permission_grants={'workspace_operations': [], 'capabilities': ['models.invoke']},
        permission_snapshot=legacy if snapshot == 'legacy' else None,
        permission_declaration=None,
    )
    execute_async = AsyncMock(side_effect=[SimpleNamespace(first=lambda: existing), SimpleNamespace(rowcount=1)])
    connector = connection_result_connector(execute_async)
    context = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)

    await connector._persist_installation_package(
        context,
        plugin_author='author',
        plugin_name='plugin',
        install_source=PluginInstallSource.MARKETPLACE,
        install_info={'_manifest': {'spec': {}}},
        artifact_digest='b' * 64,
    )

    updated = execute_async.await_args.args[0].compile().params
    assert updated['enabled'] is expected_enabled
    assert updated['permission_declaration'] is None
    if expected_confirmed:
        assert updated['permission_grants'] == legacy
        assert updated['permission_snapshot'] == legacy
    else:
        assert updated['permission_grants'] == existing.permission_grants
        assert updated['permission_snapshot'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('permissions', [None, {'workspace_operations': [], 'capabilities': ['models.invoke']}])
async def test_new_installation_is_persisted_disabled_without_grants(permissions):
    execute_async = AsyncMock(side_effect=[SimpleNamespace(first=lambda: None), SimpleNamespace(rowcount=1)])
    connector = connection_result_connector(execute_async)
    context = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
    manifest = {'spec': {} if permissions is None else {'permissions': permissions}}

    binding, previous_digest, previous_was_durable = await connector._persist_installation_package(
        context,
        plugin_author='author',
        plugin_name='plugin',
        install_source=PluginInstallSource.LOCAL,
        install_info={'_manifest': manifest},
        artifact_digest='a' * 64,
    )

    inserted = execute_async.await_args.args[0].compile().params
    assert inserted['enabled'] is False
    assert inserted['permission_grants'] == {}
    assert inserted['permission_snapshot'] is None
    assert inserted['permission_declaration'] == permissions
    assert binding.runtime_revision == 1
    assert previous_digest is None
    assert previous_was_durable is False


@pytest.mark.asyncio
async def test_apply_dependency_failure_raises_stable_observable_error():
    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', 'a' * 64)
    connector = shared_connector([[binding]], {'workspace-a': [setting]})
    connector.handler = runtime_handler()
    desired = (
        await connector._load_workspace_desired_states(
            ExecutionContext(
                instance_uuid='instance-a',
                workspace_uuid='workspace-a',
                placement_generation=1,
            )
        )
    )[0]
    connector.handler.apply_plugin_installation.return_value = {
        'installation_uuid': setting.installation_uuid,
        'state': 'failed',
        'error_code': 'dependency_prepare_failed',
        'message': 'Plugin dependency installer exited with code 1',
    }

    with pytest.raises(PluginInstallationFailedError) as exc_info:
        await connector._apply_desired_state(desired)

    error = exc_info.value
    assert error.installation_uuid == setting.installation_uuid
    assert error.error_code == 'dependency_prepare_failed'
    assert '[dependency_prepare_failed]' in str(error)
    recorded = connector._installation_failures[setting.installation_uuid]
    assert {key: value for key, value in recorded.items() if key != 'failed_at'} == {
        'installation_uuid': setting.installation_uuid,
        'error_code': 'dependency_prepare_failed',
        'message': 'Plugin dependency installer exited with code 1',
    }
    assert str(recorded['failed_at']).endswith('Z')
    connector.ap.logger.error.assert_called_once()


@pytest.mark.asyncio
async def test_shared_reconcile_records_one_failure_without_blocking_other_state():
    binding_a = execution_binding('workspace-a')
    binding_b = execution_binding('workspace-b')
    setting_a = plugin_setting('01', 'a' * 64)
    setting_b = plugin_setting('02', 'b' * 64)
    failure = {
        'installation_uuid': setting_a.installation_uuid,
        'error_code': 'dependency_prepare_failed',
        'message': 'Plugin dependency installer exited with code 1',
    }
    connector = shared_connector(
        [[binding_a, binding_b]],
        {'workspace-a': [setting_a], 'workspace-b': [setting_b]},
    )
    connector.handler = runtime_handler(failed_installations=[failure])

    await connector._prepare_connected_runtime()

    desired = connector.handler.reconcile_plugin_installations.await_args.args[0]
    assert {item.binding.installation_uuid for item in desired} == {
        setting_a.installation_uuid,
        setting_b.installation_uuid,
    }
    recorded_failures = connector._installation_failures
    assert {
        uuid: {key: value for key, value in record.items() if key != 'failed_at'}
        for uuid, record in recorded_failures.items()
    } == {setting_a.installation_uuid: failure}
    assert str(recorded_failures[setting_a.installation_uuid]['failed_at']).endswith('Z')
    assert set(connector._known_desired_states) == {
        setting_a.installation_uuid,
        setting_b.installation_uuid,
    }
    connector.ap.logger.error.assert_called_once_with(
        'Plugin installation %s failed during reconcile [%s]: %s',
        setting_a.installation_uuid,
        'dependency_prepare_failed',
        'Plugin dependency installer exited with code 1',
    )


@pytest.mark.asyncio
async def test_missing_artifact_repair_adds_dependency_failure_and_continues():
    package_a = b'package-a'
    package_b = b'package-b'
    binding = execution_binding('workspace-a')
    setting_a = plugin_setting('01', hashlib.sha256(package_a).hexdigest())
    setting_b = plugin_setting('02', hashlib.sha256(package_b).hexdigest())
    connector = shared_connector(
        [[binding]],
        {'workspace-a': [setting_a, setting_b]},
    )
    connector.handler = runtime_handler(
        missing_artifacts=[
            setting_a.installation_uuid,
            setting_b.installation_uuid,
        ]
    )
    connector._load_artifact_package = AsyncMock(side_effect=[package_a, package_b])
    connector.handler.apply_plugin_installation.side_effect = [
        {
            'installation_uuid': setting_a.installation_uuid,
            'state': 'failed',
            'error_code': 'dependency_prepare_failed',
            'message': 'Plugin dependency installer exited with code 1',
        },
        {'installation_uuid': setting_b.installation_uuid, 'state': 'starting'},
    ]

    result = await connector.reconcile_projected_workspaces(
        [
            ExecutionContext(
                instance_uuid='instance-a',
                workspace_uuid='workspace-a',
                placement_generation=1,
            )
        ]
    )

    assert connector.handler.apply_plugin_installation.await_count == 2
    assert result['failed_installations'] == [
        {
            'installation_uuid': setting_a.installation_uuid,
            'error_code': 'dependency_prepare_failed',
            'message': 'Plugin dependency installer exited with code 1',
        }
    ]
    assert setting_a.installation_uuid in connector._installation_failures
    assert setting_b.installation_uuid not in connector._installation_failures


@pytest.mark.asyncio
async def test_marketplace_download_honors_migration_version_without_latest_lookup(monkeypatch):
    import langbot.pkg.plugin.connector as connector_module

    connector = connection_result_connector(AsyncMock())
    download = AsyncMock(return_value=(200, b'pinned-plugin-package'))
    monkeypatch.setattr(connector_module, '_marketplace_get', download)
    package, version = await connector._download_marketplace_package(
        SimpleNamespace(), 'langbot-team', 'LocalAgent', None, version='0.1.6'
    )
    assert package == b'pinned-plugin-package'
    assert version == '0.1.6'
    download.assert_awaited_once()
    assert download.call_args.args[1].endswith('/plugins/download/langbot-team/LocalAgent/0.1.6')
    for version in ('../latest', '1.0?token=x', '1.0/other'):
        with pytest.raises(ValueError, match='Invalid plugin version'):
            await connector._download_marketplace_package(
                SimpleNamespace(), 'langbot-team', 'LocalAgent', None, version=version
            )
    assert download.await_count == 1


@pytest.mark.asyncio
async def test_event_dispatch_reuses_reconciled_settings_and_refreshes_next_event():
    from langbot_plugin.api.entities.events import PersonMessageReceived
    from tests.factories import text_query

    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', 'a' * 64)
    settings = {'workspace-a': [setting]}
    connector = shared_connector([[binding]], settings)
    connector.handler = runtime_handler()
    connector.handler.remove_plugin_installation = AsyncMock()
    connector._apply_desired_state = AsyncMock()

    async def emit(event_context, include_plugins=None):
        return {'event_context': event_context, 'emitted_plugins': []}

    connector.handler.emit_event = AsyncMock(side_effect=emit)
    query = text_query('hello')
    object.__setattr__(
        query,
        '_execution_context',
        ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1),
    )
    event = PersonMessageReceived(
        query=query,
        launcher_type=query.launcher_type.value,
        launcher_id=query.launcher_id,
        sender_id=query.sender_id,
        message_event=query.message_event,
        message_chain=query.message_chain,
    )

    await connector.emit_event(event)
    connector._load_workspace_settings.assert_awaited_once()
    connector.handler.emit_event.assert_awaited_once()
    first_scope = connector.handler.installation_scope.call_args.args[0]
    assert first_scope.workspace_uuid == 'workspace-a'
    assert first_scope.installation_uuid == setting.installation_uuid

    setting.enabled = False
    await connector.emit_event(event)
    assert connector._load_workspace_settings.await_count == 2
    connector.handler.emit_event.assert_awaited_once()
    connector._apply_desired_state.assert_awaited()


@pytest.mark.asyncio
async def test_rag_dispatch_checks_workspace_then_reports_disabled_runtime_before_plugin_lookup():
    binding = execution_binding('workspace-a')
    connector = shared_connector([[binding]], {'workspace-a': []})
    connector.is_enable_plugin = False

    with pytest.raises(PluginRuntimeNotConnectedError):
        await connector.call_rag_retrieve('author/plugin-01', {}, context=ExecutionContext(**vars(binding)))

    connector.ap.workspace_service.get_execution_binding.assert_awaited_once_with('workspace-a', expected_generation=1)
    connector._load_workspace_settings.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('query_uuid', [None, 'query-a'])
async def test_rag_dispatch_reads_settings_once_and_rejects_subsequent_disable(query_uuid):
    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', 'a' * 64)
    settings = {'workspace-a': [setting]}
    connector = shared_connector([[binding]], settings)
    connector.handler = runtime_handler()
    connector.handler.retrieve_knowledge = AsyncMock(return_value={'results': []})
    context = ExecutionContext(**vars(binding), query_uuid=query_uuid)
    await connector.require_workspace_context(context)
    connector._load_workspace_settings.reset_mock()

    await connector.call_rag_retrieve('author/plugin-01', {}, context=context)
    connector._load_workspace_settings.assert_awaited_once()
    assert connector.handler.installation_scope.call_args.args[0].installation_uuid == setting.installation_uuid

    # A different Core disabled the plugin without invalidating this query's cache.
    disabled = plugin_setting('01', 'a' * 64)
    disabled.enabled = False
    settings['workspace-a'] = [disabled]
    with pytest.raises(ApplicationAPIException) as error:
        await connector.call_rag_retrieve('author/plugin-01', {}, context=context)
    assert error.value.error.code == 'permission_denied'
    connector.handler.retrieve_knowledge.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['disable', 'reconnect', 'interrupted_apply'])
async def test_ready_retrieval_confirms_live_state_without_publishing_stale_bindings(plugin_db, change):
    from langbot.pkg.entity.persistence.plugin import PluginSetting
    from langbot.pkg.persistence.mgr import PersistenceManager
    from langbot.pkg.plugin.handler import RuntimeConnectionHandler

    placement = execution_binding('workspace-a')
    context = ExecutionContext(**vars(placement))
    connector = shared_connector([[placement]], {})
    del connector._load_workspace_settings
    db = connector.ap.persistence_mgr = PersistenceManager(connector.ap)
    db.db = SimpleNamespace(get_engine=lambda: plugin_db.bind)
    setting = PluginSetting(
        workspace_uuid='workspace-a', plugin_author='author', plugin_name='engine', permission_declaration={}
    )
    plugin_db.add(setting)
    await plugin_db.commit()

    def new_handler():
        handler = RuntimeConnectionHandler(Mock(), AsyncMock(), connector.ap)
        handler.apply_plugin_installation = AsyncMock(return_value={'state': 'ready'})
        handler.retrieve_knowledge = AsyncMock(return_value={'results': []})
        return handler

    handler = connector.handler = new_handler()
    await connector.require_workspace_context(context)
    connector._synchronize_workspace = AsyncMock(wraps=connector._synchronize_workspace)
    await connector.call_rag_retrieve('author/engine', {}, context=context)
    connector._synchronize_workspace.assert_not_awaited()
    handler.retrieve_knowledge.assert_awaited_once()

    if change == 'interrupted_apply':
        binding = connector._binding_from_setting(context, setting)
        handler.register_installation_binding(
            binding.model_copy(update={'runtime_revision': 2}), plugin_author='author', plugin_name='engine'
        )
        with pytest.raises(ValueError, match='stale'):
            await connector.call_rag_retrieve('author/engine', {}, context=context)
    else:
        tenant_uow = db.tenant_uow
        read = asyncio.Event()
        resume = asyncio.Event()

        @contextlib.asynccontextmanager
        async def pause_after_read(workspace):
            async with tenant_uow(workspace) as uow:
                yield uow
            if not read.is_set():
                read.set()
                await resume.wait()

        db.tenant_uow = pause_after_read
        retrieval = asyncio.create_task(connector.call_rag_retrieve('author/engine', {}, context=context))
        await asyncio.wait_for(read.wait(), timeout=3)
        if change == 'reconnect':
            connector.handler = new_handler()
            resume.set()
            await retrieval
            connector.handler.retrieve_knowledge.assert_awaited_once()
        else:
            setting.enabled = False
            await plugin_db.commit()
            connector._invalidate_workspace_caches(context.workspace_uuid)
            resume.set()
            with pytest.raises(ApplicationAPIException) as denied:
                await retrieval
            assert denied.value.error.code == 'permission_denied'
    connector._synchronize_workspace.assert_awaited_once()
    handler.retrieve_knowledge.assert_awaited_once()


@pytest.mark.asyncio
async def test_rag_dispatch_rechecks_settings_after_runtime_update():
    binding = execution_binding('workspace-a')
    settings = {'workspace-a': [plugin_setting('01', 'a' * 64)]}
    connector = shared_connector([[binding]], settings)
    connector.handler = runtime_handler()
    connector.handler.retrieve_knowledge = AsyncMock()

    async def uninstall_during_apply(_desired):
        settings['workspace-a'] = []

    connector._apply_desired_state = uninstall_during_apply
    with pytest.raises(PluginNotInstalledError):
        await connector.call_rag_retrieve('author/plugin-01', {}, context=ExecutionContext(**vars(binding)))
    connector.handler.retrieve_knowledge.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['success', 'failure', 'cancel'])
async def test_finished_query_releases_settings_without_losing_task_history(outcome):
    from langbot.pkg.core.taskmgr import AsyncTaskManager
    from langbot.pkg.entity.persistence.plugin import PluginSetting

    connector = shared_connector([], {})
    connector.ap.event_loop = asyncio.get_running_loop()
    manager = AsyncTaskManager(connector.ap)
    context = ExecutionContext(
        instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1, query_uuid='query-a'
    )
    started = asyncio.Event()
    refs = []

    def cache_settings():
        setting = PluginSetting()
        refs.append(weakref.ref(setting))
        connector._cache_workspace_settings(context, [setting])

    async def query():
        cache_settings()
        connector._invalidate_workspace_caches('workspace-a')
        cache_settings()
        started.set()
        if outcome == 'cancel':
            await asyncio.Future()
        if outcome == 'failure':
            raise ValueError('query failed')
        return 'ok'

    wrapper = manager.create_task(query(), kind='query', workspace_uuid='workspace-a')
    wrapper.task_context.trace('saved progress')
    await asyncio.wait_for(started.wait(), timeout=2)
    if outcome == 'cancel':
        assert refs[-1]() is not None
        manager.cancel_task(wrapper.id)
        with pytest.raises(asyncio.CancelledError):
            await wrapper.task
    elif outcome == 'failure':
        with pytest.raises(ValueError, match='query failed'):
            await wrapper.task
    else:
        assert await wrapper.task == 'ok'
    await asyncio.sleep(0)  # Let completion callbacks run.
    assert manager.get_task_by_id(wrapper.id, workspace_uuid='workspace-a') is wrapper
    record = wrapper.to_dict()
    assert 'saved progress' in record['task_context']['log']
    runtime = record['runtime']
    assert runtime['done']
    if outcome == 'success':
        assert runtime['result'] == 'ok'
    elif outcome == 'failure':
        assert runtime['exception'] == 'query failed'
    else:
        assert wrapper.task.cancelled()
    assert all(ref() is None for ref in refs)


@pytest.mark.asyncio
async def test_workspace_sync_child_query_does_not_replace_parent_cache():
    from langbot.pkg.entity.persistence.plugin import PluginSetting

    connector = shared_connector([], {})
    parent = ExecutionContext(
        instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1, query_uuid='parent'
    )
    connector._cache_workspace_settings(parent, [])

    async def child():
        assert connector._cached_workspace_settings(parent) == []
        setting = PluginSetting()
        connector._cache_workspace_settings(replace(parent, query_uuid='child'), [setting])
        return weakref.ref(setting)

    task = asyncio.create_task(child())
    ref = await task
    await asyncio.sleep(0)
    assert ref() is None
    assert connector._cached_workspace_settings(parent) == []


@pytest.mark.asyncio
async def test_workspace_sync_cache_recovers_after_persisted_installation_publish_failure():
    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', 'a' * 64)
    connector = shared_connector([[binding]], {'workspace-a': [setting]})
    connector.handler = runtime_handler()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        query_uuid='query-a',
    )

    await connector._prepare_workspace_context(execution_context)
    assert connector._load_workspace_settings.await_count == 1
    await connector._prepare_workspace_context(execution_context)
    assert connector._load_workspace_settings.await_count == 1

    # Model a durable install whose in-memory publication did not complete.
    connector._known_desired_states.pop(setting.installation_uuid)
    connector._invalidate_workspace_caches('workspace-a')
    await connector._prepare_workspace_context(execution_context)

    assert connector._load_workspace_settings.await_count == 2
    assert connector.handler.apply_plugin_installation.await_count == 2


@pytest.mark.asyncio
async def test_workspace_sync_drops_snapshot_when_revision_changes_before_cache_write():
    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', 'a' * 64)
    connector = shared_connector([[binding]], {'workspace-a': [setting]})
    connector.handler = runtime_handler()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        query_uuid='query-a',
    )
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    async def refresh(_context):
        refresh_started.set()
        await release_refresh.wait()

    connector._refresh_platform_commands = refresh
    first = asyncio.create_task(connector._prepare_workspace_context(execution_context))
    await refresh_started.wait()
    connector._invalidate_workspace_caches('workspace-a')
    release_refresh.set()
    await first

    await connector._prepare_workspace_context(execution_context)
    assert connector._load_workspace_settings.await_count == 2


@pytest.mark.asyncio
async def test_local_install_interruption_is_recovered_by_next_workspace_sync():
    package = plugin_package()
    digest = hashlib.sha256(package).hexdigest()
    execution_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        query_uuid='query-a',
    )
    binding = InstallationBinding(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=1,
        artifact_digest=digest,
    )
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        logger=Mock(),
    )
    app.application_api = ApplicationAPI(app)
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.handler = runtime_handler()
    connector._current_execution_context = AsyncMock(return_value=execution_context)
    connector._validate_execution_context = AsyncMock(return_value=execution_context)
    connector._inspect_plugin_package = Mock(return_value=('author', 'plugin'))
    connector._store_artifact_package = AsyncMock()
    connector._persist_installation_package = AsyncMock(return_value=(binding, None, False))
    connector._setting_for_plugin = AsyncMock(return_value=(execution_context, SimpleNamespace(enabled=False)))
    connector._admit_plugin_archive = Mock(
        return_value=(
            {'_certification': {'normalized_digest': digest}},
            SimpleNamespace(for_installation=lambda _installation_uuid: SimpleNamespace(artifact_digest=digest)),
        )
    )
    setting = plugin_setting('01', digest)
    connector._load_workspace_settings = AsyncMock(return_value=[setting])
    connector._apply_desired_state = AsyncMock(side_effect=[asyncio.CancelledError(), {'state': 'starting'}])

    with pytest.raises(asyncio.CancelledError):
        await connector.install_plugin(PluginInstallSource.LOCAL, {'plugin_file': package})

    assert binding.installation_uuid not in connector._known_desired_states
    await connector._prepare_workspace_context(execution_context)

    assert connector._load_workspace_settings.await_count == 1
    assert connector._apply_desired_state.await_count == 2
    assert binding.installation_uuid in connector._known_desired_states


@pytest.mark.asyncio
@pytest.mark.parametrize('known_before', [True, False])
async def test_failed_installation_is_not_applied_again_on_every_request(known_before):
    """A retry may install dependencies for minutes while holding the instance-wide state lock."""

    binding = execution_binding('workspace-a')
    setting = plugin_setting('01', 'a' * 64)
    failure = {
        'installation_uuid': setting.installation_uuid,
        'state': 'failed',
        'error_code': 'dependency_prepare_failed',
        'message': 'Plugin dependency installer exited with code 1',
    }
    connector = shared_connector([[binding]], {'workspace-a': [setting]})
    connector.handler = runtime_handler(failed_installations=[failure] if known_before else None)
    connector.handler.apply_plugin_installation = AsyncMock(return_value=failure)
    if known_before:
        await connector.reconcile_projected_workspaces(
            [ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)]
        )

    for index in range(3):
        await connector._prepare_workspace_context(
            ExecutionContext(
                instance_uuid='instance-a',
                workspace_uuid='workspace-a',
                placement_generation=1,
                query_uuid=f'query-{index}',
            )
        )

    assert connector.handler.apply_plugin_installation.await_count == (0 if known_before else 1)
    assert setting.installation_uuid in connector._installation_failures


@pytest.mark.asyncio
async def test_upgrade_leaves_general_parsers_on_disk_and_replays_other_plugins(monkeypatch):
    binding = execution_binding('workspace-a')
    old = plugin_setting('01', 'a' * 64)
    old.plugin_author, old.plugin_name = 'langbot-team', 'GeneralParsers'
    old.config = {'enable_vision': True, 'vision_llm_model_uuid': 'model'}
    other = plugin_setting('02', 'b' * 64)
    other.plugin_name = old.plugin_name
    engine = plugin_setting('03', 'c' * 64)
    engine.plugin_author, engine.plugin_name = 'langbot-team', 'LangRAG'
    connector = shared_connector([[binding]], {})
    del connector._load_workspace_settings
    monkeypatch.setattr('langbot.pkg.plugin.connector.workspace_settings', AsyncMock(return_value=[old, other, engine]))
    connector.handler = runtime_handler()
    await connector._prepare_connected_runtime()
    desired = connector.handler.reconcile_plugin_installations.await_args.args[0]
    assert [d.binding.installation_uuid for d in desired] == [other.installation_uuid, engine.installation_uuid]
    assert old.enabled and old.config['vision_llm_model_uuid'] == 'model'
    await connector.activate_permission_installation(binding, old)
    assert connector.handler.register_installation_binding.call_count == 2
