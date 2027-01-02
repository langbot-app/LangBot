from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import io
import json
import logging
import weakref
import zipfile
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from langbot_plugin.entities.io.actions.enums import LangBotToRuntimeAction as Action
from langbot_plugin.entities.io.context import (
    ApplyPluginInstallationRequest,
    InstallationBinding,
    PluginExecutionMode,
    ReconcilePluginInstallationsRequest,
)
from langbot_plugin.runtime.plugin.mgr import PluginInstallSource

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.application.plugin_capabilities import LEGACY_CAPABILITIES
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.bstorage import BinaryStorage
from langbot.pkg.entity.persistence.mcp import MCPServer
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.rag import KnowledgeBase
from langbot.pkg.entity.persistence.workspace import WorkspaceExecutionState
from langbot.pkg.plugin.handler import RuntimeConnectionHandler
from langbot.pkg.plugin.connector import (
    PluginInstallationFailedError,
    PluginInstallationDesiredState,
    PluginRuntimeConnector,
)
from langbot.pkg.workspace import WorkspaceExecutionUnavailableError, WorkspaceService
from langbot.pkg.plugin.errors import PluginNotInstalledError, PluginRuntimeNotConnectedError, PluginTombstonedError


def connection_result_connector(execute_async) -> PluginRuntimeConnector:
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

    async def read_plugin_workspaces(read):
        return [await read(binding, None) for binding in next(projection)]

    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'plugin': {'enable': True}}),
        deployment=SimpleNamespace(mode='cloud'),
        workspace_service=SimpleNamespace(
            read_plugin_workspaces=read_plugin_workspaces,
            require_active_projection=Mock(),
            get_execution_binding=AsyncMock(side_effect=get_execution_binding),
        ),
        persistence_mgr=SimpleNamespace(tenant_uow=None),
        logger=Mock(),
    )
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector._load_workspace_settings = AsyncMock(side_effect=lambda context: settings[context.workspace_uuid])
    return connector


PERMISSIONS = {'workspace_operations': [], 'capabilities': ['models.invoke']}
OLD_PACKAGE = b'old-plugin-package'
OLD_DIGEST = hashlib.sha256(OLD_PACKAGE).hexdigest()


@pytest.fixture
async def installation(plugin_db):
    # Use the connection API used by the tenant unit of work, including Row and scalar results.
    db = await plugin_db.connection()
    connector = connection_result_connector(db.execute)
    connector.ap.application_api = ApplicationAPI(connector.ap)
    context = ExecutionContext(
        instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=3, query_uuid='install'
    )
    connector.ap.workspace_service = SimpleNamespace(get_execution_binding=AsyncMock(return_value=context))
    connector.handler = runtime_handler()
    connector._wait_for_installed_plugin_ready = AsyncMock()
    await connector.require_workspace_context(context)
    return connector, context, db


async def installed_setting(db):
    return (await db.execute(sa.select(PluginSetting).where(PluginSetting.workspace_uuid == 'workspace-a'))).one()


async def packages(db):
    result = await db.execute(
        sa.select(BinaryStorage.owner, BinaryStorage.value).where(BinaryStorage.workspace_uuid == 'workspace-a')
    )
    return {row.owner: row.value for row in result}


async def seed_installation(installation, *, package=OLD_PACKAGE, **overrides):
    connector, context, db = installation
    digest = hashlib.sha256(package).hexdigest()
    await connector._store_artifact_package(context, digest, package)
    row = {
        'workspace_uuid': context.workspace_uuid,
        'plugin_author': 'author',
        'plugin_name': 'plugin',
        'artifact_digest': digest,
        'runtime_revision': 1,
        'enabled': True,
        'priority': 7,
        'config': {'keep': 'this'},
        'permission_declaration': PERMISSIONS,
        'permission_grants': PERMISSIONS,
        'permission_snapshot': PERMISSIONS,
        'install_source': 'local',
        'install_info': {'_artifact_storage': 'tenant_binary_storage_v1', 'marker': 'old'},
        **overrides,
    }
    await db.execute(sa.insert(PluginSetting).values(**row))
    return await installed_setting(db)


async def install_certified(connector, package):
    mock_archive_admission(connector, hashlib.sha256(package).hexdigest())
    await connector.install_plugin(PluginInstallSource.LOCAL, {'plugin_file': package})


class ProjectionRuntime(RuntimeConnectionHandler):
    """Exercise real binding registration and SDK encoding with an offline transport."""

    def __init__(self, app):
        super().__init__(object(), disconnected, app)
        self.desired = ()
        self.timeout = None
        self.missing = []
        self.failure = None
        self.files = {}
        self.delivered = {}

    async def send_file(self, content, suffix):
        key = f'package-{len(self.files)}.{suffix}'
        self.files[key] = content
        return key

    async def call_action(self, action, data, **kwargs):
        if action == Action.RECONCILE_PLUGIN_INSTALLATIONS:
            self.timeout = kwargs['timeout']
            self.desired = ReconcilePluginInstallationsRequest.model_validate(data).installations
            return {
                'failed_installations': [self.failure] if self.failure and not self.missing else [],
                'missing_artifacts': list(self.missing),
            }
        assert action == Action.APPLY_PLUGIN_INSTALLATION
        binding = self.require_outbound_installation_context()
        request = ApplyPluginInstallationRequest.model_validate(data)
        self.delivered[binding.installation_uuid] = (
            self.files[request.artifact_file_key],
            request.enabled,
            request.execution_mode,
        )
        if self.failure and self.failure['installation_uuid'] == binding.installation_uuid:
            return {'state': 'failed', **self.failure}
        return {'state': 'running'}


async def disconnected(*_):
    return False


@pytest.fixture
async def projected(projected_app, plugin_db):
    core = PluginRuntimeConnector(projected_app, disconnected)
    projected_app.plugin_connector = core
    core.handler = ProjectionRuntime(projected_app)
    rows = []
    for index, suffix in enumerate(('a', 'b'), 1):
        package = f'package-{suffix}'.encode()
        digest = hashlib.sha256(package).hexdigest()
        context = ExecutionContext(**vars(execution_binding(f'workspace-{suffix}')))
        info = {'_artifact_storage': 'tenant_binary_storage_v1'}
        if index == 1:
            info['_certification'] = {
                'artifact_digest': digest,
                'normalized_digest': 'b' * 64,
                'verification': 'valid',
                'certificate_runtime_profile': 'shared-runtime-v1',
                'certificate_component_model': 'stateless-v1',
                'certificate_id': 'ed25519:trusted-issuer',
                'runtime_profile': 'shared-runtime-v1',
                'admission_code': 'CERTIFIED_PLUGIN_SHARED_ELIGIBLE',
            }
        row = PluginSetting(
            workspace_uuid=context.workspace_uuid,
            plugin_author='author',
            plugin_name='engine',
            artifact_digest=digest,
            install_source='local',
            install_info=info,
            permission_declaration={},
        )
        plugin_db.add(row)
        rows.append(row)
    await plugin_db.commit()
    for row, package in zip(rows, (b'package-a', b'package-b'), strict=True):
        context = ExecutionContext(**vars(execution_binding(row.workspace_uuid)))
        await core._store_artifact_package(context, row.artifact_digest, package)
    return core, rows


@pytest.fixture
async def boot(projected, plugin_db):
    core, _ = projected
    async with plugin_db.bind.begin() as conn:
        for model in (Bot, MCPServer, LegacyPipeline, KnowledgeBase):
            await conn.run_sync(model.__table__.create)

    async def build():
        await core.ap.workspace_service.prime_startup_execution_bindings(metadata_keys=())
        core.ap.workspace_service.release_startup_execution_bindings()

    return build


def observe_tenant_reads(monkeypatch, manager):
    opened = []
    tenant = manager.tenant_uow

    @contextlib.asynccontextmanager
    async def observe(workspace):
        if manager.current_session() is None:
            assert manager.current_scope() is None
            opened.append(workspace)
        async with tenant(workspace) as uow:
            yield uow

    monkeypatch.setattr(manager, 'tenant_uow', observe)
    return opened


@pytest.mark.parametrize('change', ['install', 'upgrade', 'disable', 'enable', 'config', 'uninstall', 'restore'])
async def test_first_replay_sees_writes_after_build(projected, boot, plugin_db, monkeypatch, change):
    core, (a, b) = projected
    workspace = a.workspace_uuid
    if change == 'install':
        await plugin_db.delete(a)
    elif change == 'enable':
        a.enabled = False
    elif change == 'restore':
        a.tombstoned_at = datetime.datetime(2026, 12, 11)
    await plugin_db.commit()
    await boot()

    manager = core.ap.persistence_mgr
    scope = PluginSetting.workspace_uuid == workspace
    async with manager.tenant_uow(workspace) as uow:
        if change == 'install':
            await uow.execute(
                sa.insert(PluginSetting).values(
                    workspace_uuid=workspace, plugin_author='new', plugin_name='first', artifact_digest=OLD_DIGEST
                )
            )
        elif change == 'uninstall':
            await uow.execute(sa.delete(PluginSetting).where(scope))
        elif change == 'restore':
            row = await uow.session.scalar(sa.select(PluginSetting).where(scope))
            row.tombstoned_at = None
            row.runtime_revision += 1
        else:
            values = {
                'upgrade': dict(runtime_revision=2, artifact_digest=OLD_DIGEST, install_info={}),
                'config': dict(runtime_revision=2, config={'limit': 3}),
                'disable': dict(enabled=False),
                'enable': dict(enabled=True),
            }[change]
            await manager.execute_async(sa.update(PluginSetting).where(scope).values(**values))

    opened = observe_tenant_reads(monkeypatch, manager)
    await core._prepare_connected_runtime()
    assert opened == [workspace]
    *changed, unchanged = core.handler.desired
    assert unchanged.binding.installation_uuid == b.installation_uuid
    if change == 'uninstall':
        assert changed == []
    else:
        (desired,) = changed
        assert desired.binding.workspace_uuid == workspace
        assert desired.binding.artifact_digest == (
            OLD_DIGEST if change in ('install', 'upgrade') else a.artifact_digest
        )
        assert desired.binding.runtime_revision == (2 if change in ('upgrade', 'config', 'restore') else 1)
        assert desired.enabled == (change != 'disable')
        if change == 'install':
            assert desired.binding.installation_uuid != a.installation_uuid


async def test_first_replay_checks_new_and_changed_placements(projected, boot, plugin_db, monkeypatch):
    core, (a, b) = projected
    placement_a = await plugin_db.get(WorkspaceExecutionState, a.workspace_uuid)
    placement_b = await plugin_db.get(WorkspaceExecutionState, b.workspace_uuid)
    placement_b.state = 'inactive'
    await plugin_db.commit()
    await boot()
    placement_a.active_generation += 1
    placement_b.state = 'active'
    await plugin_db.commit()
    opened = observe_tenant_reads(monkeypatch, core.ap.persistence_mgr)
    await core.reconcile_projected_workspaces()
    assert sorted(opened) == [a.workspace_uuid, b.workspace_uuid]
    assert [(s.binding.workspace_uuid, s.binding.placement_generation) for s in core.handler.desired] == [
        (a.workspace_uuid, 2),
        (b.workspace_uuid, 1),
    ]


async def test_first_replay_filters_retired_and_tombstoned_plugins_without_rereading(
    projected, boot, plugin_db, monkeypatch
):
    core, (a, b) = projected
    plugin_db.add(
        PluginSetting(workspace_uuid=a.workspace_uuid, plugin_author='langbot-team', plugin_name='GeneralParsers')
    )
    plugin_db.add(
        PluginSetting(
            workspace_uuid=a.workspace_uuid,
            plugin_author='local',
            plugin_name='idle',
            tombstoned_at=datetime.datetime(2026, 12, 11),
        )
    )
    await plugin_db.commit()
    await boot()
    (await plugin_db.get(WorkspaceExecutionState, b.workspace_uuid)).write_fenced = True
    await plugin_db.commit()
    opened = observe_tenant_reads(monkeypatch, core.ap.persistence_mgr)
    await core.reconcile_projected_workspaces()
    assert not opened
    (only,) = core.handler.desired
    assert only.binding.installation_uuid == a.installation_uuid
    assert only.execution_mode is PluginExecutionMode.SHARED_CERTIFIED
    await core.reconcile_projected_workspaces()
    assert opened == [a.workspace_uuid]
    assert core.handler.desired == (only,)


async def test_expired_empty_discovery_never_removes_plugins_and_retry_reads_live(
    projected, boot, plugin_db, monkeypatch
):
    core, (a, b) = projected
    await boot()
    await plugin_db.execute(sa.update(WorkspaceExecutionState).values(write_fenced=True))
    await plugin_db.commit()
    manager = core.ap.persistence_mgr
    discover = manager.instance_discovery_uow
    core.ap.deployment.multi_workspace_enabled = True
    directory = core.ap.directory_projection_service = Mock()

    @contextlib.asynccontextmanager
    async def expire(instance):
        async with discover(instance) as uow:
            yield uow
        directory.require_ready.side_effect = RuntimeError('Cloud directory projection is stale')

    with monkeypatch.context() as patch:
        patch.setattr(manager, 'instance_discovery_uow', expire)
        with pytest.raises(WorkspaceExecutionUnavailableError, match='projection is stale'):
            await core.reconcile_projected_workspaces()
    assert core.handler.timeout is None
    directory.require_ready.side_effect = None
    await plugin_db.execute(sa.update(WorkspaceExecutionState).values(write_fenced=False))
    a.runtime_revision += 1
    await plugin_db.commit()
    opened = observe_tenant_reads(monkeypatch, manager)
    await core.reconcile_projected_workspaces()
    assert sorted(opened) == [a.workspace_uuid, b.workspace_uuid]
    assert core.handler.desired[0].binding.runtime_revision == 2


async def test_expiry_during_tenant_reread_never_sends_partial_replay(projected, boot, plugin_db, monkeypatch):
    core, (_, b) = projected
    await boot()
    (await plugin_db.get(WorkspaceExecutionState, b.workspace_uuid)).active_generation += 1
    await plugin_db.commit()
    core.ap.deployment.multi_workspace_enabled = True
    directory = core.ap.directory_projection_service = Mock()
    read = core._load_workspace_settings

    async def expire(context):
        assert context.workspace_uuid == b.workspace_uuid
        rows = await read(context)
        directory.require_ready.side_effect = RuntimeError('Cloud directory projection is stale')
        return rows

    monkeypatch.setattr(core, '_load_workspace_settings', expire)
    with pytest.raises(WorkspaceExecutionUnavailableError, match='projection is stale'):
        await core.reconcile_projected_workspaces()
    assert core.handler.timeout is None


async def test_connection_failure_before_replay_discards_snapshot(projected, boot, monkeypatch):
    from langbot.pkg.plugin import connector

    core, (a, b) = projected
    await boot()

    def offline(*, make_connection_failed_callback, **kwargs):
        async def run(callback):
            await make_connection_failed_callback(None, ConnectionError('offline'))

        return SimpleNamespace(run=run)

    monkeypatch.setattr(connector.constants, 'instance_id', 'instance-a')
    monkeypatch.setattr(connector.ws_client_controller, 'WebSocketClientController', offline)
    monkeypatch.setattr(core, 'select_runtime_transport', lambda **kwargs: 'websocket')
    monkeypatch.setattr(core, '_load_worker_policy', Mock())
    monkeypatch.setattr(core, '_control_headers', lambda: {})
    with pytest.raises(PluginRuntimeNotConnectedError, match='offline'):
        await core.initialize()
    core.handler = ProjectionRuntime(core.ap)
    opened = observe_tenant_reads(monkeypatch, core.ap.persistence_mgr)
    await core._prepare_connected_runtime()
    assert sorted(opened) == [a.workspace_uuid, b.workspace_uuid]


async def test_first_replay_rejects_duplicate_installations_before_sending(projected, boot, monkeypatch):
    from langbot.pkg.workspace import startup

    core, (a, _) = projected
    # The database normally enforces uniqueness. Simulate conflicting input to the replay.
    monkeypatch.setattr(startup, 'startup_settings', AsyncMock(side_effect=[[a, a], []]))
    await boot()
    with pytest.raises(ValueError, match='Duplicate plugin installation UUID'):
        await core.reconcile_projected_workspaces()
    assert core.handler.timeout is None


@pytest.mark.asyncio
async def test_projection_replay_tracks_current_workspaces_and_installed_revisions(projected, plugin_db, caplog):
    core, (a, b) = projected
    core.ap.instance_config.data['plugin']['connect_timeout_seconds'] = 900
    b.enabled = False
    await plugin_db.commit()
    runtime = core.handler
    with caplog.at_level(logging.INFO, logger=core.ap.logger.name):
        await core._prepare_connected_runtime()  # Actual reconnect entry point.
    assert runtime.timeout == 900
    first, second = runtime.desired
    assert first.binding.installation_uuid == a.installation_uuid
    assert first.enabled and first.execution_mode is PluginExecutionMode.SHARED_CERTIFIED
    assert second.binding.installation_uuid == b.installation_uuid
    assert not second.enabled and second.execution_mode is PluginExecutionMode.DEDICATED
    assert 'workspaces=2' in caplog.text and 'desired_installations=2' in caplog.text
    for state, row in zip(runtime.desired, (a, b), strict=True):
        assert state.binding.workspace_uuid == row.workspace_uuid
        assert runtime.has_installation_binding(state.binding, plugin_author='author', plugin_name='engine')
        assert core.installation_count(row.workspace_uuid) == 1
    summary = core.runtime_ops_reporter.build_payload({})['core']['reconcile']
    assert summary['last_ok'] and summary['last_duration_ms'] >= 0

    placement = await plugin_db.get(WorkspaceExecutionState, b.workspace_uuid)
    placement.write_fenced = True
    a.runtime_revision += 1
    await plugin_db.commit()
    await core.reconcile_projected_workspaces()
    (current,) = runtime.desired
    assert current.binding == first.binding.model_copy(update={'runtime_revision': 2})
    assert await core.get_installation_binding(a.workspace_uuid, a.installation_uuid) == current.binding
    assert core.installation_count(b.workspace_uuid) == 0
    assert not runtime.has_installation_binding(second.binding, plugin_author='author', plugin_name='engine')

    a.tombstoned_at = datetime.datetime(2026, 12, 11)
    await plugin_db.commit()
    await core.reconcile_projected_workspaces()
    assert runtime.desired == ()
    assert not runtime.has_installation_binding(current.binding, plugin_author='author', plugin_name='engine')
    assert core.runtime_ops_reporter.build_payload({})['core']['desired_states']['total'] == 0
    # No per-workspace allocation for the many empty accounts on a shared runtime.
    assert not core._workspace_installations
    await core.require_workspace_context(ExecutionContext(**vars(execution_binding(a.workspace_uuid))))
    with pytest.raises(PluginTombstonedError, match='unloaded due to inactivity'):
        await core.get_plugin_icon('author', 'engine')
    await plugin_db.refresh(a)
    assert a.enabled


@pytest.mark.asyncio
@pytest.mark.parametrize('repair', [False, True], ids=['reported', 'missing-packages'])
async def test_projection_repair_is_scoped_and_health_recovers_after_failure(projected, repair, caplog):
    core, (a, b) = projected
    runtime = core.handler
    failure = {
        'installation_uuid': a.installation_uuid,
        'error_code': 'dependency_prepare_failed',
        'message': 'Plugin dependency installer exited with code 1',
    }
    runtime.failure = failure
    if repair:
        runtime.missing = [a.installation_uuid, b.installation_uuid]
    result = await core.reconcile_projected_workspaces()
    assert result['failed_installations'] == [failure]
    if repair:
        assert runtime.delivered == {
            a.installation_uuid: (b'package-a', True, PluginExecutionMode.SHARED_CERTIFIED),
            b.installation_uuid: (b'package-b', True, PluginExecutionMode.DEDICATED),
        }
    report = core.runtime_ops_reporter.build_payload({})
    assert report['core']['desired_states']['total'] == 2
    assert not report['core']['reconcile']['last_ok']
    assert report['core']['reconcile']['failed_installations'] == 1
    (problem,) = report['failures']
    assert problem['workspace_uuid'] == a.workspace_uuid
    assert {key: problem[key] for key in failure} == failure
    assert problem['observed_at'].endswith('Z')
    assert 'dependency_prepare_failed' in caplog.text

    runtime.failure = None
    runtime.missing.clear()
    await core.reconcile_projected_workspaces()
    report = core.runtime_ops_reporter.build_payload({})
    assert report['core']['reconcile']['last_ok']
    assert not report['failures']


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
    handler = ProjectionRuntime(connector.ap)
    connector.handler = handler
    await connector.reconcile_projected_workspaces()

    # Validation and the settings read share one transaction per Workspace.
    assert sorted(entered) == sorted(workspaces)
    assert 1 < max_active <= 4
    assert [state.binding.workspace_uuid for state in handler.desired] == workspaces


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
@pytest.mark.parametrize('permissions', [None, {'workspace_operations': [], 'capabilities': []}, PERMISSIONS])
async def test_local_install_persists_disabled_package_without_grants_before_apply(installation, permissions):
    connector, context, db = installation
    package = plugin_package(permissions=permissions)
    digest = hashlib.sha256(package).hexdigest()
    connector._admit_plugin_archive = Mock(
        return_value=(
            {'_certification': {'normalized_digest': digest}},
            SimpleNamespace(for_installation=lambda _installation_uuid: SimpleNamespace(artifact_digest=digest)),
        )
    )

    async def apply(binding, *, artifact_package, enabled, execution_mode):
        row = await installed_setting(db)
        assert row.install_info['_manifest']['spec'] == ({} if permissions is None else {'permissions': permissions})
        assert row.permission_declaration == permissions
        assert row.permission_grants == {} and row.permission_snapshot is None
        assert row.enabled is enabled is False
        assert (row.runtime_revision, row.artifact_digest) == (1, digest)
        assert binding.installation_uuid == row.installation_uuid
        assert binding.instance_uuid == context.instance_uuid
        assert binding.placement_generation == context.placement_generation
        assert (binding.workspace_uuid, binding.runtime_revision, binding.artifact_digest) == ('workspace-a', 1, digest)
        assert execution_mode == PluginExecutionMode.DEDICATED
        assert artifact_package == package
        assert await packages(db) == {digest: package}
        return {'state': 'starting'}

    connector.handler.apply_plugin_installation.side_effect = apply
    await connector.install_plugin(PluginInstallSource.LOCAL, {'plugin_file': package})
    await connector.require_workspace_context(context)
    connector.handler.apply_plugin_installation.assert_awaited_once()
    connector._wait_for_installed_plugin_ready.assert_not_awaited()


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

    remaining = (await plugin_db.execute(sa.select(BinaryStorage.unique_key))).scalars().all()
    expected = {'other-workspace', 'other-artifact', 'other-owner-type'}
    if remaining_references:
        expected.add('target')
    assert set(remaining) == expected


@pytest.mark.asyncio
async def test_artifact_store_is_repeatable_and_scoped_on_a_connection(installation):
    connector, context, db = installation
    await connector._store_artifact_package(context, OLD_DIGEST, OLD_PACKAGE)
    await connector._store_artifact_package(context, OLD_DIGEST, OLD_PACKAGE)
    assert await packages(db) == {OLD_DIGEST: OLD_PACKAGE}
    assert await connector._load_artifact_package(context, OLD_DIGEST) == OLD_PACKAGE
    other = replace(context, workspace_uuid='workspace-b')
    assert await connector._load_artifact_package(other, OLD_DIGEST) is None


@pytest.mark.asyncio
async def test_workspace_settings_accept_connection_mapping_results(installation):
    connector, context, db = installation
    created_at = datetime.datetime(2026, 1, 1)
    row = await seed_installation(installation, runtime_revision=2, created_at=created_at)
    await db.execute(
        sa.insert(PluginSetting).values(workspace_uuid='workspace-b', plugin_author='author', plugin_name='plugin')
    )
    (setting,) = await connector._load_workspace_settings(context)
    assert setting.installation_uuid == row.installation_uuid
    assert setting.runtime_revision == 2
    assert setting.created_at == created_at


@pytest.mark.asyncio
@pytest.mark.parametrize('strict', [True, False])
async def test_installation_update_accepts_connection_row_result(installation, strict):
    connector, context, db = installation
    existing = await seed_installation(installation, runtime_revision=4)
    binding, previous, was_durable = await connector._persist_installation_package(
        context,
        plugin_author='author',
        plugin_name='plugin',
        install_source=PluginInstallSource.LOCAL,
        install_info={'_manifest': {'spec': {'permissions': PERMISSIONS}}} if strict else {},
        artifact_digest='b' * 64,
    )
    assert binding.installation_uuid == existing.installation_uuid
    assert (binding.runtime_revision, binding.artifact_digest) == (5, 'b' * 64)
    assert was_durable and previous.artifact_digest == OLD_DIGEST
    updated = await installed_setting(db)
    assert updated.enabled is strict
    assert updated.permission_grants == PERMISSIONS
    assert updated.permission_snapshot == (PERMISSIONS if strict else None)
    assert updated.artifact_digest == binding.artifact_digest
    assert updated.runtime_revision == binding.runtime_revision


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['apply', 'ready'])
async def test_durable_upgrade_failure_restores_setting_and_runtime_binding(installation, failure):
    connector, context, db = installation
    previous = await seed_installation(installation)
    package = plugin_package(permissions=PERMISSIONS)
    digest = hashlib.sha256(package).hexdigest()
    connector.worker_policy = SimpleNamespace(max_workers=2, max_concurrent_restarts=1, max_installations=3)
    runtime = connector.handler
    actions = []

    async def apply(binding, *, artifact_package, enabled, execution_mode):
        row = await installed_setting(db)
        assert (row.runtime_revision, row.artifact_digest) == (binding.runtime_revision, binding.artifact_digest)
        assert row.installation_uuid == binding.installation_uuid == previous.installation_uuid
        assert binding.placement_generation == context.placement_generation
        assert binding.workspace_uuid == context.workspace_uuid
        assert enabled
        actions.append(('apply', binding.runtime_revision, artifact_package, execution_mode))
        if failure == 'apply' and binding.runtime_revision == 2:
            raise RuntimeError('upgrade failed')
        return {'state': 'starting'}

    async def wait(author, name, task_context, *, timeout):
        actions.append(('ready', timeout))
        if len(actions) == 2:
            raise RuntimeError('not ready')

    runtime.apply_plugin_installation.side_effect = apply
    connector._wait_for_installed_plugin_ready.side_effect = wait
    with pytest.raises(RuntimeError, match='upgrade failed' if failure == 'apply' else 'not ready'):
        await install_certified(connector, package)

    restored = await installed_setting(db)
    assert restored.artifact_digest == OLD_DIGEST and restored.runtime_revision == 3
    assert restored.enabled and restored.install_source == previous.install_source
    assert restored.install_info == previous.install_info
    assert restored.permission_declaration == restored.permission_grants == restored.permission_snapshot == PERMISSIONS
    assert restored.priority == 7 and restored.config == {'keep': 'this'}
    assert await packages(db) == {OLD_DIGEST: OLD_PACKAGE}
    assert actions == [
        ('apply', 2, package, PluginExecutionMode.SHARED_CERTIFIED),
        *([('ready', 605.0)] if failure == 'ready' else []),
        ('apply', 3, OLD_PACKAGE, PluginExecutionMode.DEDICATED),
        ('ready', 30.0),
    ]
    failed_binding, recovered_binding = [call.args[0] for call in runtime.apply_plugin_installation.await_args_list]
    assert (failed_binding.artifact_digest, recovered_binding.artifact_digest) == (digest, OLD_DIGEST)
    runtime.unregister_installation_binding.assert_called_once_with(failed_binding)
    runtime.register_installation_binding.assert_called_with(
        recovered_binding, plugin_author='author', plugin_name='plugin'
    )
    # Reconciliation must recognize the restored revision and avoid restarting it.
    await connector.require_workspace_context(context)
    assert runtime.apply_plugin_installation.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('failure_stage', ['missing_artifact', 'load', 'restore', 'apply'])
async def test_failed_rollback_preserves_original_error_and_replays_durable_state(installation, failure_stage):
    connector, context, db = installation
    previous = await seed_installation(installation)
    package = plugin_package(permissions=PERMISSIONS)
    digest = hashlib.sha256(package).hexdigest()
    runtime = connector.handler
    errors = [RuntimeError('upgrade failed')]
    if failure_stage == 'missing_artifact':
        await db.execute(sa.delete(BinaryStorage).where(BinaryStorage.owner == OLD_DIGEST))
    elif failure_stage == 'load':
        connector._load_artifact_package = AsyncMock(side_effect=OSError('artifact read failed'))
    elif failure_stage == 'restore':
        connector._restore_installation_snapshot = AsyncMock(side_effect=OSError('database write failed'))
    else:
        errors.append(RuntimeError('runtime rollback failed'))

    runtime.apply_plugin_installation.side_effect = errors
    with pytest.raises(RuntimeError, match='upgrade failed'):
        await install_certified(connector, package)

    # A failed Runtime rollback follows durable restoration. Earlier failures leave the upgrade on disk.
    expected = (3, OLD_DIGEST) if failure_stage == 'apply' else (2, digest)
    row = await installed_setting(db)
    assert (row.runtime_revision, row.artifact_digest) == expected
    assert runtime.apply_plugin_installation.await_count == len(errors)
    runtime.apply_plugin_installation.reset_mock(side_effect=True)
    await connector.require_workspace_context(context)
    await connector.require_workspace_context(context)
    runtime.apply_plugin_installation.assert_awaited_once()
    replay = runtime.apply_plugin_installation.await_args.args[0]
    assert replay.installation_uuid == previous.installation_uuid
    assert (replay.runtime_revision, replay.artifact_digest) == expected


@pytest.mark.asyncio
async def test_failed_first_install_keeps_the_only_package_for_resync(installation):
    connector, context, db = installation
    package = plugin_package(permissions=PERMISSIONS)
    apply = connector.handler.apply_plugin_installation
    apply.side_effect = [RuntimeError('first install failed'), {'state': 'starting'}]
    with pytest.raises(RuntimeError, match='first install failed'):
        await install_certified(connector, package)

    assert await packages(db) == {hashlib.sha256(package).hexdigest(): package}
    assert (await installed_setting(db)).runtime_revision == 1
    assert apply.await_count == 1
    await connector.require_workspace_context(context)
    assert [call.args[0].runtime_revision for call in apply.await_args_list] == [1, 1]


@pytest.mark.asyncio
async def test_same_digest_upgrade_does_not_delete_shared_artifact(installation):
    connector, context, db = installation
    package = plugin_package(permissions=PERMISSIONS)
    previous = await seed_installation(installation, package=package)
    await install_certified(connector, package)
    assert await packages(db) == {previous.artifact_digest: package}
    assert (await installed_setting(db)).runtime_revision == 2
    await connector.require_workspace_context(context)
    connector.handler.apply_plugin_installation.assert_awaited_once()
    connector._wait_for_installed_plugin_ready.assert_awaited_once()


@pytest.mark.asyncio
async def test_persist_restore_roundtrip_rejects_stale_restores(installation):
    connector, context, db = installation
    previous = await seed_installation(installation, runtime_revision=4)
    binding, snapshot, was_durable = await connector._persist_installation_package(
        context,
        plugin_author='author',
        plugin_name='plugin',
        install_source=PluginInstallSource.LOCAL,
        install_info={'_manifest': {'spec': {'permissions': PERMISSIONS}}},
        artifact_digest='b' * 64,
    )
    assert was_durable
    revision = binding.runtime_revision + 1
    await connector._restore_installation_snapshot(context, 'author', 'plugin', snapshot, revision)
    with pytest.raises(RuntimeError, match='changed concurrently'):
        await connector._restore_installation_snapshot(context, 'author', 'plugin', snapshot, revision)
    restored = await installed_setting(db)
    assert restored.runtime_revision == 6
    assert restored.install_info == previous.install_info
    assert restored.artifact_digest == previous.artifact_digest
    assert restored.priority == 7 and restored.config == {'keep': 'this'}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('enabled', 'confirmed', 'expected_enabled'),
    [(True, True, True), (False, True, False), (False, False, False)],
)
async def test_compatibility_upgrade_keeps_confirmed_installation_with_all_legacy_grants(
    installation, enabled, confirmed, expected_enabled
):
    connector, context, db = installation
    legacy = {'workspace_operations': [], 'capabilities': sorted(LEGACY_CAPABILITIES)}
    await seed_installation(
        installation,
        enabled=enabled,
        permission_snapshot=legacy if confirmed else None,
        permission_declaration=None,
    )
    await connector._persist_installation_package(
        context,
        plugin_author='author',
        plugin_name='plugin',
        install_source=PluginInstallSource.MARKETPLACE,
        install_info={'_manifest': {'spec': {}}},
        artifact_digest='b' * 64,
    )
    updated = await installed_setting(db)
    assert updated.enabled is expected_enabled
    assert updated.permission_declaration is None
    assert updated.permission_grants == (legacy if confirmed else PERMISSIONS)
    assert updated.permission_snapshot == (legacy if confirmed else None)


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
    from langbot.pkg.persistence.mgr import PersistenceManager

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
