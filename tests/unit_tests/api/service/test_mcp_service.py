"""Exercise the workspace MCP catalog, runtime registry and task results with an offline peer."""

import asyncio
import logging
from types import SimpleNamespace
from uuid import UUID

from mcp import types
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.authz import Permission
from langbot.pkg.api.http.context import (
    ExecutionContext,
    PrincipalContext,
    PrincipalType,
    RequestContext,
    WorkspaceContext,
)
from langbot.pkg.api.http.service.mcp import MCPService
from langbot.pkg.core.taskmgr import AsyncTaskManager, TaskCapacityError
from langbot.pkg.entity.persistence.mcp import MCPServer
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.provider.tools.loaders import mcp
from langbot.pkg.provider.tools.loaders.mcp_policy import MCPStdioDisabledError
from langbot.pkg.workspace.errors import ExtensionLimitReachedError, WorkspaceNotFoundError

pytestmark = pytest.mark.asyncio
A = ExecutionContext('instance', 'workspace-a', 1)
B = ExecutionContext('instance', 'workspace-b', 1)
VIEWER = RequestContext(
    instance_uuid=A.instance_uuid,
    placement_generation=A.placement_generation,
    request_id='request-a',
    auth_type='user_token',
    principal=PrincipalContext(principal_type=PrincipalType.ACCOUNT, account_uuid='account-a'),
    workspace=WorkspaceContext(
        workspace_uuid=A.workspace_uuid,
        membership_uuid='membership-a',
        role='viewer',
        permissions=frozenset({Permission.RESOURCE_VIEW.value}),
    ),
)


class Peer:
    """A local MCP peer with one template and a binary document."""

    fail = False
    attempts = 0

    async def list_tools(self, cursor):
        if self.fail:
            raise RuntimeError('refresh unavailable')
        return types.ListToolsResult(tools=[])

    async def list_resources(self, cursor):
        return types.ListResourcesResult(resources=[])

    async def list_resource_templates(self, cursor):
        return types.ListResourceTemplatesResult(
            resourceTemplates=[types.ResourceTemplate(uriTemplate='file:///{path}', name='files')]
        )

    async def read_resource(self, uri):
        return types.ReadResourceResult(contents=[types.BlobResourceContents(uri=uri, blob='YWJj')])


class OfflineSession(mcp.RuntimeMCPSession):
    async def start(self):
        if not self.enable:
            return
        self.ap.peer.attempts += 1
        if self.ap.peer.fail:
            self.status = mcp.MCPSessionStatus.ERROR
            self.error_message = 'peer unavailable'
            self.error_phase = mcp.MCPSessionErrorPhase.OAUTH_REQUIRED
            raise RuntimeError(self.error_message)
        self.session = self.ap.peer
        await self.refresh()
        self.status = mcp.MCPSessionStatus.CONNECTED

    async def shutdown(self):
        await super().shutdown()
        self.ap.closed.append(self.server_name)


class Loader(mcp.MCPLoader):
    """Join only work spawned by the service under test."""

    def __init__(self, app):
        super().__init__(app)
        self.pending = []

    def track_hosted_task(self, task, context):
        self.pending.append(task)
        return super().track_hosted_task(task, context)

    async def settle(self):
        tasks, self.pending = self.pending, []
        await asyncio.gather(*tasks)


@pytest.fixture
async def service(monkeypatch):
    async def binding(workspace_uuid, *, expected_generation):
        return ExecutionContext('instance', workspace_uuid, expected_generation)

    monkeypatch.setattr(mcp, 'RuntimeMCPSession', OfflineSession)
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'system': {}}),
        logger=logging.getLogger(__name__),
        workspace_service=SimpleNamespace(get_execution_binding=binding),
        event_loop=asyncio.get_running_loop(),
        peer=Peer(),
        closed=[],
    )
    engine = create_async_engine('sqlite+aiosqlite://')
    db = app.persistence_mgr = PersistenceManager(app)
    db.db = SimpleNamespace(get_engine=lambda: engine)
    loader = Loader(app)
    app.tool_mgr = SimpleNamespace(mcp_tool_loader=loader)
    app.task_mgr = AsyncTaskManager(app)
    try:
        async with engine.begin() as conn:
            for entity in (MCPServer, PluginSetting):
                await conn.run_sync(entity.__table__.create)
        yield MCPService(app)
    finally:
        await app.task_mgr.wait_all()
        await loader.shutdown()
        await engine.dispose()


async def add(service, context=A, name='docs', **fields):
    data = {'mode': 'remote', 'enable': True, 'name': name, **fields}
    key = await service.create_mcp_server(context, data)
    await service.ap.tool_mgr.mcp_tool_loader.settle()
    return key


async def test_workspace_names_and_registration_follow_the_persisted_server(service):
    assert await service.get_mcp_servers(A) == []
    other = await add(service, B)
    key = await add(service, name=' docs ', workspace_uuid=B.workspace_uuid, uuid=other)
    assert UUID(key).version == 4 and key != other
    with pytest.raises(ValueError, match='MCP server already exists'):
        await add(service)
    assert await service.get_mcp_server_by_uuid(B, key) is None
    assert (await service.get_mcp_server_by_name(A, 'docs'))['uuid'] == key
    (listed,) = await service.get_mcp_servers(A, contain_runtime_info=True)
    assert listed['workspace_uuid'] == A.workspace_uuid
    assert listed['runtime_info']['status'] == 'connected'

    await service.update_mcp_server(A, key, {'name': 'edited', 'uuid': other, 'workspace_uuid': B.workspace_uuid})
    await service.ap.tool_mgr.mcp_tool_loader.settle()
    assert await service.get_runtime_info(A, 'docs') is None
    assert await service.get_mcp_server_by_name(A, 'docs') is None
    assert (await service.get_mcp_server_by_name(A, 'edited'))['uuid'] == key
    assert (await service.get_runtime_info(A, 'edited'))['status'] == 'connected'
    assert (await service.get_mcp_server_by_name(B, 'docs'))['uuid'] == other
    assert (await service.get_runtime_info(B, 'docs'))['status'] == 'connected'


async def test_deletion_removes_only_the_selected_row_and_session(service):
    key = await add(service)
    neighbor = await add(service, name='neighbor')
    with pytest.raises(WorkspaceNotFoundError):
        await service.delete_mcp_server(B, key)
    assert (await service.get_runtime_info(A, 'docs'))['status'] == 'connected'
    await service.delete_mcp_server(A, key)
    assert await service.get_runtime_info(A, 'docs') is None
    (remaining,) = await service.get_mcp_servers(A, contain_runtime_info=True)
    assert remaining['uuid'] == neighbor and remaining['runtime_info']['status'] == 'connected'
    with pytest.raises(WorkspaceNotFoundError):
        await service.delete_mcp_server(A, key)


async def test_disabled_server_can_be_reenabled_and_deleted_without_an_active_session(service):
    key = await add(service, enable=False)
    assert (await service.get_mcp_server_by_uuid(A, key))['enable'] is False
    assert (await service.get_runtime_info(A, 'docs') or {}).get('status') != 'connected'
    await service.update_mcp_server(A, key, {'enable': True})
    await service.ap.tool_mgr.mcp_tool_loader.settle()
    assert (await service.get_runtime_info(A, 'docs'))['status'] == 'connected'
    await service.update_mcp_server(A, key, {'enable': False})
    assert await service.get_runtime_info(A, 'docs') is None
    await service.delete_mcp_server(A, key)
    assert await service.get_mcp_servers(A) == []


async def test_new_session_is_not_visible_until_its_transaction_commits(service):
    async with service.ap.persistence_mgr.tenant_uow(A.workspace_uuid):
        await service.create_mcp_server(A, {'name': 'docs', 'mode': 'remote', 'enable': True})
        await asyncio.sleep(0)
        assert await service.get_runtime_info(A, 'docs') is None
    await service.ap.tool_mgr.mcp_tool_loader.settle()
    assert (await service.get_runtime_info(A, 'docs'))['status'] == 'connected'


async def test_extension_limit_combines_plugins_and_servers_only_in_the_same_workspace(service):
    service.ap.instance_config.data['system']['limitation'] = {'max_extensions': 2}
    await add(service, B, name='unrelated')
    await service.ap.persistence_mgr.execute_async(
        sa.insert(PluginSetting).values(workspace_uuid=A.workspace_uuid, plugin_author='author', plugin_name='demo')
    )
    key = await add(service)
    with pytest.raises(ExtensionLimitReachedError, match='Maximum number of extensions'):
        await add(service, name='over-limit')
    (stored,) = await service.get_mcp_servers(A)
    assert stored['uuid'] == key
    assert await service.get_runtime_info(A, 'over-limit') is None


@pytest.mark.parametrize('mode, edited', [('stdio', 'remote'), ('remote', 'sse'), ('sse', 'http'), ('http', 'stdio')])
async def test_supported_transport_edits_are_persisted_without_a_loader(service, mode, edited):
    service.ap.tool_mgr.mcp_tool_loader = None
    key = await service.create_mcp_server(A, {'name': 'docs', 'mode': mode, 'enable': False})
    assert (await service.get_mcp_server_by_uuid(A, key))['mode'] == mode
    await service.update_mcp_server(A, key, {'mode': edited})
    assert (await service.get_mcp_server_by_uuid(A, key))['mode'] == edited


@pytest.mark.parametrize('mode,enabled', [(None, True), ('', False), ('other', True), ([], False), ({}, True)])
async def test_invalid_transport_never_inserts_or_changes_a_row(service, mode, enabled):
    invalid = {'mode': mode, 'enable': enabled}
    with pytest.raises(ValueError, match='MCP server mode'):
        await service.create_mcp_server(A, {'name': 'invalid', **invalid})
    key = await add(service)
    with pytest.raises(ValueError, match='MCP server mode'):
        await service.update_mcp_server(A, key, invalid)
    (row,) = await service.get_mcp_servers(A)
    assert (row['uuid'], row['mode'], row['enable']) == (key, 'remote', True)


async def test_stdio_gate_covers_creation_edit_and_transient_tests(service):
    key = await add(service)
    service.ap.instance_config.data['mcp'] = {'stdio': {'enabled': False}}
    data = {'mode': 'stdio', 'name': 'local', 'enable': True}
    with pytest.raises(MCPStdioDisabledError):
        await service.create_mcp_server(A, data)
    with pytest.raises(MCPStdioDisabledError):
        await service.update_mcp_server(A, key, data)
    with pytest.raises(MCPStdioDisabledError):
        await service.test_mcp_server(A, '_', data)
    assert (await service.get_mcp_server_by_uuid(A, key))['mode'] == 'remote'
    assert await service.get_mcp_server_by_name(A, 'local') is None
    assert not service.ap.task_mgr.get_all_tasks()


async def test_viewer_masks_secrets_and_editing_restores_only_unchanged_values(service):
    args = {
        'url': 'https://user:pass@mcp.invalid/docs?token=abc&transport=http&sig=test',
        'headers': {'Authorization': 'Bearer sample', 'X-API-Key': 'first', 'Cookie': 'old'},
        'env': {'ACCESS_TOKEN': 'sample', 'TOKENIZER': 'public'},
        'credentials': {'username': 'user', 'password': 'pass'},
        'public_key': 'public-value',
    }
    key = await add(service, extra_args=args)
    (listed,) = await service.get_mcp_servers(VIEWER)
    detail = await service.get_mcp_server_by_name(VIEWER, 'docs')
    masked = {
        'url': 'https://***@mcp.invalid/docs?token=***&transport=http&sig=***',
        'headers': {'Authorization': '***', 'X-API-Key': '***', 'Cookie': '***'},
        'env': {'ACCESS_TOKEN': '***', 'TOKENIZER': 'public'},
        'credentials': {'username': '***', 'password': '***'},
        'public_key': 'public-value',
    }
    assert listed['extra_args'] == detail['extra_args'] == masked
    masked['headers'].update({'X-API-Key': 'replacement', 'Cookie': ''})
    await service.update_mcp_server(A, key, {'extra_args': masked})
    await service.ap.tool_mgr.mcp_tool_loader.settle()
    with pytest.raises(ValueError, match='Masked MCP secret has no existing value'):
        await service.update_mcp_server(A, key, {'extra_args': {'env': {'NEW_TOKEN': '***'}}})
    expected = {**args, 'headers': {'Authorization': 'Bearer sample', 'X-API-Key': 'replacement', 'Cookie': ''}}
    stored = await service.ap.persistence_mgr.execute_async(sa.select(MCPServer.extra_args))
    assert stored.scalar_one() == expected
    runtime = service.ap.tool_mgr.mcp_tool_loader.get_session(A, 'docs')
    assert {name: runtime.server_config[name] for name in args} == expected


async def test_resource_preview_resolves_the_server_and_applies_the_ui_byte_budget(service):
    key = await add(service)
    uri = 'file:///README.md'
    with pytest.raises(WorkspaceNotFoundError):
        await service.read_mcp_server_resource_envelope(B, 'docs', uri)
    (template,) = await service.get_mcp_server_resource_templates(A, 'docs')
    assert template['uri_template'] == 'file:///{path}'
    preview = await service.read_mcp_server_resource_envelope(A, 'docs', uri, max_bytes=3, include_blob=True)
    assert (preview['source'], preview['server_uuid'], preview['contents'][0]['blob']) == ('ui_preview', key, 'YWJj')
    clipped = await service.read_mcp_server_resource_envelope(A, 'docs', uri, max_bytes=2, include_blob=True)
    assert clipped['truncated'] and clipped['contents'][0]['blob'] is None


async def task_result(service, name, data):
    task_id = await service.test_mcp_server(A, name, data)
    manager = service.ap.task_mgr
    task = manager.get_task_by_id(
        task_id,
        instance_uuid=A.instance_uuid,
        workspace_uuid=A.workspace_uuid,
        placement_generation=A.placement_generation,
    )
    assert task is not None
    assert manager.get_task_by_id(task_id, workspace_uuid=B.workspace_uuid) is None
    await manager.wait_all()
    return task.to_dict()


@pytest.mark.parametrize('failed', [False, True])
async def test_transient_connection_reports_the_terminal_state_and_releases_the_session(service, failed):
    service.ap.peer.fail = failed
    result = await task_result(service, '_', {'name': 'preview', 'mode': 'remote', 'enable': True})
    info = result['task_context']['metadata']['runtime_info']
    if failed:
        assert result['runtime']['exception'] == 'peer unavailable'
        assert info['status'] == 'error' and info['error_phase'] == mcp.MCPSessionErrorPhase.OAUTH_REQUIRED.value
    else:
        assert result['runtime']['exception'] is None
        assert info['status'] == 'connected' and info['resource_template_count'] == 1
    assert service.ap.closed == ['preview']
    assert await service.get_mcp_servers(A) == []


async def test_persisted_probe_reconnects_after_refresh_failure_and_can_recover(service):
    await add(service)
    with pytest.raises(WorkspaceNotFoundError):
        await service.test_mcp_server(A, 'missing', {})
    refreshed = await task_result(service, 'docs', {})
    assert refreshed['task_context']['metadata']['runtime_info']['status'] == 'connected'
    assert service.ap.peer.attempts == 1
    service.ap.peer.fail = True
    failed = await task_result(service, 'docs', {})
    assert failed['runtime']['exception'] == 'peer unavailable'
    info = failed['task_context']['metadata']['runtime_info']
    assert info['status'] == 'error' and info['error_phase'] == mcp.MCPSessionErrorPhase.OAUTH_REQUIRED.value
    service.ap.peer.fail = False
    recovered = await task_result(service, 'docs', {})
    assert recovered['runtime']['exception'] is None
    assert recovered['task_context']['metadata']['runtime_info']['status'] == 'connected'
    assert service.ap.closed == []


async def test_task_capacity_rejection_still_closes_the_preview_session(service):
    service.ap.instance_config.data['system']['task_retention'] = {'max_active_user_tasks_per_workspace': 1}
    occupied = asyncio.Event()
    service.ap.task_mgr.create_user_task(occupied.wait(), workspace_uuid=A.workspace_uuid)
    try:
        with pytest.raises(TaskCapacityError):
            await service.test_mcp_server(A, '_', {'name': 'preview', 'mode': 'remote', 'enable': True})
    finally:
        occupied.set()
    assert service.ap.closed == ['preview']
