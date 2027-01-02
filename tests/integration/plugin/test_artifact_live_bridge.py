"""Real SQLite Artifact ownership and read leases through the secured SDK bridge."""

# ruff: noqa: F811
import asyncio
import base64
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
import uuid

import pytest
import sqlalchemy as sa

from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.api.application import ApplicationAPIException
from langbot.pkg.api.application.execution import ExecutionAPIContext
from langbot.pkg.api.application.plugin_permissions import change_permissions, load_installation
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot.pkg.plugin.handler import RuntimeConnectionHandler
from langbot.pkg.utils.execution_lease import host_execution_lease
from langbot_plugin.api.proxies.langbot_api import LangBotAPIProxy
from langbot_plugin.api.proxies.artifacts import ArtifactOperationError
from langbot_plugin.entities.io.context import InstallationBinding
from langbot_plugin.entities.io.errors import ActionCallError
from tests.integration.storage.test_plugin_artifacts import plugin_context, OPERATIONS
from tests.integration.storage.artifact_helpers import artifact_replicas, replicas  # noqa: F401
from tests.integration.skill import test_persistent_skill_replicas as storage_tests

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.sdk_core,
    pytest.mark.contract('artifact_workspace_live'),
]

# sdk_core is account-free. PG/S3 remain covered by the opt-in Artifact storage matrix.
persistence_case = pytest.fixture(params=['sqlite-database'])(storage_tests.persistence_case.__wrapped__)


async def test_live_sdk_bridge_revocation_and_cancel_release_read_lease(artifact_replicas, monkeypatch):
    case = artifact_replicas
    context = await plugin_context(case)
    async with case.a.app.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        await uow.execute(sa.update(PluginSetting).values(runtime_revision=1, artifact_digest='a' * 64))
    binding = InstallationBinding(
        instance_uuid=context.instance_uuid,
        workspace_uuid=context.workspace_uuid,
        placement_generation=context.placement_generation,
        installation_uuid=context.principal.installation_uuid,
        runtime_revision=1,
        artifact_digest='a' * 64,
    )
    handler = RuntimeConnectionHandler(Mock(), AsyncMock(return_value=True), case.a.app)
    handler.register_installation_binding(binding, plugin_author='artifact-test', plugin_name='one')
    handler._current_action_context.set(binding)

    class Bridge:
        async def call_action(self, action, data, timeout=180, **kwargs):
            response = await handler.actions[action.value](data)
            if response.code:
                raise ActionCallError(response.message, response.data)
            return response.data

    proxy = LangBotAPIProxy(Bridge()).artifacts
    item = await proxy.create('bytes.bin', b'\x00\xff')
    assert (await proxy.read(item.id)).content == b'\x00\xff'
    entered, release = asyncio.Event(), asyncio.Event()
    store = case.a.app.storage_mgr.content_store
    original = store._read

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(store, '_read', slow)
    reading = asyncio.create_task(proxy.read(item.id))
    await asyncio.wait_for(entered.wait(), 10)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    async with case.a.app.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        assert not (await uow.execute(sa.select(ArtifactReference.artifact_id))).first()
    entered.clear()
    reading = asyncio.create_task(proxy.read(item.id))
    await asyncio.wait_for(entered.wait(), 10)
    async with case.a.app.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        await uow.execute(
            sa.update(PluginSetting).values(
                permission_grants={'workspace_operations': sorted(OPERATIONS - {'artifact.read'}), 'capabilities': []}
            )
        )
    release.set()
    with pytest.raises(ArtifactOperationError) as error:
        await reading
    assert error.value.code == 'permission_denied'


async def _install_writer(handler, workspace, name):
    projection = await handler.ap.workspace_service.get_execution_binding(workspace)
    binding = InstallationBinding(
        instance_uuid=projection.instance_uuid,
        workspace_uuid=workspace,
        placement_generation=projection.placement_generation,
        installation_uuid=str(uuid.uuid4()),
        runtime_revision=1,
        artifact_digest='a' * 64,
    )
    grants = {'workspace_operations': ['artifact.create'], 'capabilities': []}
    async with handler.ap.persistence_mgr.tenant_uow(workspace) as uow:
        await uow.execute(
            sa.insert(PluginSetting).values(
                workspace_uuid=workspace,
                plugin_author='artifact-test',
                plugin_name=name,
                installation_uuid=binding.installation_uuid,
                runtime_revision=binding.runtime_revision,
                artifact_digest=binding.artifact_digest,
                permission_declaration=grants,
                permission_snapshot=grants,
                permission_grants=grants,
            )
        )
    handler.register_installation_binding(binding, plugin_author='artifact-test', plugin_name=name)
    return binding


@asynccontextmanager
async def _writer_run(manager, binding, name='writer'):
    registry = get_session_registry()
    run_id = str(uuid.uuid4())
    identity = f'artifact-test/{name}'
    runner_id = f'plugin:{identity}/default'
    async with manager.tenant_uow(binding.workspace_uuid) as uow:
        await uow.execute(
            sa.insert(AgentRun).values(
                workspace_id=binding.workspace_uuid,
                run_id=run_id,
                runner_id=runner_id,
                status='running',
                **host_execution_lease(),
            )
        )
    await registry.register(
        run_id=run_id,
        runner_id=runner_id,
        query_id=None,
        plugin_identity=identity,
        workspace_id=binding.workspace_uuid,
        resources={'workspace_operations': [{'id': 'artifact.create'}]},
    )
    try:
        yield ExecutionAPIContext(binding=binding, run_id=run_id)
    finally:
        await registry.unregister(run_id)
        async with manager.tenant_uow(binding.workspace_uuid) as uow:
            await uow.execute(
                sa.update(AgentRun)
                .where(AgentRun.workspace_id == binding.workspace_uuid, AgentRun.run_id == run_id)
                .values(status='completed', execution_owner_id=None, execution_lease_expires_at=None)
            )


async def test_concurrent_revocation_stops_admitted_artifact_writes(artifact_replicas, monkeypatch):
    case = artifact_replicas
    manager = case.a.app.persistence_mgr
    workspace, other = case.context.workspace_uuid, str(uuid.uuid4())
    instance = case.context.instance_uuid
    async with case.a.engine.begin() as conn:
        await conn.execute(
            sa.insert(Workspace).values(
                uuid=other, instance_uuid=instance, name='Other', slug='other', source='cloud_projection'
            )
        )
        await conn.execute(
            sa.insert(WorkspaceExecutionState).values(workspace_uuid=other, instance_uuid=instance, source='cloud')
        )

    handler = RuntimeConnectionHandler(AsyncMock(), None, case.a.app)

    async def write(ctx, filename):
        payload = {'filename': filename, 'content_base64': base64.b64encode(filename.encode()).decode()}
        return await handler.execution_api.invoke(
            'execution.call_application_operation',
            ctx,
            {'operation_id': 'artifact.create', 'arguments': payload, 'model_selected': True},
        )

    async with AsyncExitStack() as stack:
        stack.push_async_callback(handler.close)
        target = await _install_writer(handler, workspace, 'writer')
        adjacent = await _install_writer(handler, workspace, 'neighbour')
        foreign = await _install_writer(handler, other, 'writer')
        pending = [await stack.enter_async_context(_writer_run(manager, target)) for _ in range(4)]
        neighbour = await stack.enter_async_context(_writer_run(manager, adjacent, 'neighbour'))
        outsider = await stack.enter_async_context(_writer_run(manager, foreign))
        assert (await write(pending[0], 'before'))['ok']

        # The same plugin is installed in both Workspaces. Only the run's tenant differs.
        for mismatched in (replace(outsider, binding=target), replace(pending[0], binding=foreign)):
            with pytest.raises(ApplicationAPIException) as denied:
                await write(mismatched, 'cross-tenant')
            assert denied.value.error.code == 'permission_denied'

        service = case.a.app.artifact_service
        create = service.create
        arrived, release = asyncio.Queue(), asyncio.Event()

        async def hold_after_admission(context, **kwargs):
            if context.principal.installation_uuid == target.installation_uuid:
                arrived.put_nowait(context)
                await release.wait()
            return await create(context, **kwargs)

        monkeypatch.setattr(service, 'create', hold_after_admission)
        tasks = [asyncio.create_task(write(ctx, f'blocked-{i}')) for i, ctx in enumerate(pending)]
        try:
            snapshots = [await asyncio.wait_for(arrived.get(), 10) for _ in tasks]
            assert {ctx.principal.run_id for ctx in snapshots} == {ctx.run_id for ctx in pending}
            assert all(ctx.allowed_operation_ids == {'artifact.create'} for ctx in snapshots)
            assert case.a.engine.pool.checkedout() == 0

            # Commit through a different Core replica before allowing any write to proceed.
            admin = case.b.app
            async with admin.persistence_mgr.tenant_scope(workspace):
                setting = await load_installation(admin, workspace, target.installation_uuid)
                state = await change_permissions(
                    admin, case.context, setting, workspace_operations=[], capabilities=[], confirm=False
                )
                assert state['grants']['workspace_operations'] == []
            assert (await write(neighbour, 'neighbour'))['ok']
            assert (await write(outsider, 'other'))['ok']
            release.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks), 10)
            for result in results:
                assert result['ok'] is False and result['error']['code'] == 'permission_denied', result
            with pytest.raises(ApplicationAPIException) as denied:
                await write(pending[0], 'after')
            assert denied.value.error.code == 'permission_denied'
        finally:
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # Verify both the public records and the backing bytes, including any orphan writes.
    async with case.b.engine.connect() as conn:
        records = await conn.execute(sa.select(Artifact.name, Artifact.workspace_uuid, Artifact.owner_id))
        assert sorted(records) == [
            ('before', workspace, target.installation_uuid),
            ('neighbour', workspace, adjacent.installation_uuid),
            ('other', other, foreign.installation_uuid),
        ]
        blobs = await conn.execute(sa.select(ContentObject.value).where(ContentObject.owner_type == 'artifact'))
        assert sorted(blobs.scalars()) == [b'before', b'neighbour', b'other']
        assert not (await conn.execute(sa.select(ArtifactReference.artifact_id))).first()
    for ctx in [*pending, neighbour, outsider]:
        assert await get_session_registry().get(ctx.run_id) is None
    for replica in (case.a, case.b):
        assert replica.engine.pool.checkedout() == 0
