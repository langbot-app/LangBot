"""MCP registry changes follow the final outcome of the workspace transaction."""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.mcp import MCPService
from langbot.pkg.entity.persistence.mcp import MCPServer
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.provider.tools.loaders.mcp import MCPLoader, MCPSessionStatus, RuntimeMCPSession

pytestmark = pytest.mark.asyncio
CTX = ExecutionContext('instance', 'workspace', 1)


class Loader(MCPLoader):
    def __init__(self, app):
        super().__init__(app)
        self.pending = []

    def track_hosted_task(self, task, context):
        self.pending.append(task)
        return super().track_hosted_task(task, context)

    def _track_host_dispatch_task(self, task):
        self.pending.append(task)
        return super()._track_host_dispatch_task(task)

    async def settle(self):
        while self.pending:
            tasks, self.pending = self.pending, []
            await asyncio.gather(*tasks, return_exceptions=True)
            for task in tasks:
                if not task.cancelled():
                    task.result()


@pytest.fixture
async def runtime(monkeypatch, tmp_path):
    async def binding(workspace_uuid, *, expected_generation=1):
        return ExecutionContext(CTX.instance_uuid, workspace_uuid, expected_generation)

    async def connect(session):
        if session.enable:
            starts.append(session.server_name)
            session.status = MCPSessionStatus.CONNECTED

    starts = []
    monkeypatch.setattr(RuntimeMCPSession, 'start', connect)
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "mcp.db"}')
    app = SimpleNamespace(
        logger=logging.getLogger(__name__),
        instance_config=SimpleNamespace(data={'mcp': {'lifecycle_concurrency': 1}}),
        workspace_service=SimpleNamespace(get_execution_binding=binding),
    )
    db = app.persistence_mgr = PersistenceManager(app)
    db.db = SimpleNamespace(get_engine=lambda: engine)
    loader = Loader(app)
    app.tool_mgr = SimpleNamespace(mcp_tool_loader=loader)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(MCPServer.__table__.create)
        yield MCPService(app), loader, starts
    finally:
        await loader.shutdown()
        await engine.dispose()


async def create(service, name, enabled=True):
    return await service.create_mcp_server(CTX, {'name': name, 'mode': 'remote', 'enable': enabled})


async def change(service, key, operation):
    if operation == 'delete':
        await service.delete_mcp_server(CTX, key)
    else:
        await service.update_mcp_server(CTX, key, {'name': 'final'} if operation == 'rename' else {'enable': False})


async def test_renaming_then_deleting_a_disabled_server_leaves_no_old_registration(runtime):
    service, loader, starts = runtime
    key = await create(service, 'initial', enabled=False)
    await loader.settle()
    await change(service, key, 'rename')
    await change(service, key, 'delete')
    await loader.settle()
    assert await service.get_mcp_servers(CTX) == []
    assert loader.get_all_server_names(CTX) == []
    assert not starts


@pytest.mark.parametrize('operation', ['rename', 'disable', 'delete'])
@pytest.mark.parametrize('rollback', [True, False])
async def test_old_session_stays_live_until_the_change_commits(runtime, operation, rollback):
    service, loader, starts = runtime
    key = await create(service, 'initial')
    await loader.settle()

    class Abort(Exception):
        pass

    try:
        async with service.ap.persistence_mgr.tenant_uow(CTX.workspace_uuid):
            await change(service, key, operation)
            before_commit = await service.get_runtime_info(CTX, 'initial')
            if rollback:
                raise Abort
    except Abort:
        pass
    await loader.settle()
    row = await service.get_mcp_server_by_uuid(CTX, key)
    if rollback:
        assert row['name'] == 'initial' and row['enable']
        assert loader.get_all_server_names(CTX) == ['initial']
        assert starts == ['initial']
    elif operation == 'rename':
        assert row['name'] == 'final'
        assert loader.get_all_server_names(CTX) == ['final']
        assert starts == ['initial', 'final']
    else:
        if operation == 'delete':
            assert row is None
        else:
            assert not row['enable']
        assert not loader.get_all_server_names(CTX)
        assert starts == ['initial']
    assert before_commit and before_commit['status'] == 'connected'


@pytest.mark.parametrize('operation', ['rename', 'disable', 'delete'])
async def test_only_the_final_state_of_a_new_server_is_hosted(runtime, operation):
    service, loader, starts = runtime
    async with service.ap.persistence_mgr.tenant_uow(CTX.workspace_uuid):
        key = await create(service, 'draft')
        await service.update_mcp_server(CTX, key, {'name': 'intermediate'})
        await change(service, key, operation)
    await loader.settle()
    expected = ['final'] if operation == 'rename' else []
    assert loader.get_all_server_names(CTX) == expected
    assert starts == expected


async def test_rolled_back_creation_does_not_open_a_connection(runtime):
    service, loader, starts = runtime
    with pytest.raises(RuntimeError, match='abort'):
        async with service.ap.persistence_mgr.tenant_uow(CTX.workspace_uuid):
            await create(service, 'draft')
            raise RuntimeError('abort')
    await loader.settle()
    assert await service.get_mcp_servers(CTX) == []
    assert loader.get_all_server_names(CTX) == []
    assert not starts


async def test_committed_rename_can_reuse_a_name_in_a_cloud_workspace(runtime):
    service, loader, starts = runtime
    db = service.ap.persistence_mgr
    db.mode = PersistenceMode.CLOUD_RUNTIME
    async with db.tenant_uow(CTX.workspace_uuid):
        first = await create(service, 'first')
        second = await create(service, 'second')
    await loader.settle()
    starts.clear()
    async with db.tenant_uow(CTX.workspace_uuid):
        await service.update_mcp_server(CTX, first, {'name': 'temporary'})
        await service.update_mcp_server(CTX, second, {'name': 'first'})
        await service.update_mcp_server(CTX, first, {'name': 'second'})
    await loader.settle()
    assert sorted(starts) == ['first', 'second']
    assert loader.get_session(CTX, 'first').server_uuid == second
    assert loader.get_session(CTX, 'second').server_uuid == first


@pytest.mark.parametrize('operation', ['rename', 'disable', 'delete'])
async def test_old_start_cannot_publish_after_an_edit(runtime, monkeypatch, operation):
    service, loader, starts = runtime
    loading = asyncio.Event()
    release = asyncio.Event()
    load = loader.load_mcp_server

    async def delayed_load(context, config):
        session = await load(context, config)
        if config['name'] == 'initial':
            loading.set()
            await release.wait()
        return session

    monkeypatch.setattr(loader, 'load_mcp_server', delayed_load)
    key = await create(service, 'initial')
    try:
        await asyncio.wait_for(loading.wait(), 5)
        await asyncio.wait_for(change(service, key, operation), 5)
    finally:
        release.set()
    await loader.settle()
    expected = ['final'] if operation == 'rename' else []
    assert loader.get_all_server_names(CTX) == expected
    assert starts == expected


@pytest.mark.parametrize('transactional', [False, True])
async def test_delete_during_shutdown_wins_over_an_earlier_rename(runtime, monkeypatch, transactional):
    service, loader, starts = runtime
    key = await create(service, 'initial')
    await loader.settle()
    closing, release = asyncio.Event(), asyncio.Event()
    old = loader.get_session(CTX, 'initial')
    shutdown = old.shutdown
    closing_in_write = []

    async def wait_to_close():
        closing_in_write.append(service.ap.persistence_mgr.current_session() is not None)
        closing.set()
        await release.wait()
        await shutdown()

    monkeypatch.setattr(old, 'shutdown', wait_to_close)

    async def rename():
        if transactional:
            async with service.ap.persistence_mgr.tenant_uow(CTX.workspace_uuid):
                await change(service, key, 'rename')
        else:
            await change(service, key, 'rename')

    task = asyncio.create_task(rename())
    try:
        await asyncio.wait_for(closing.wait(), 5)
        assert closing_in_write == [False]
        await asyncio.wait_for(change(service, key, 'delete'), 5)
    finally:
        release.set()
        await task
    await loader.settle()
    assert await service.get_mcp_servers(CTX) == []
    assert not loader.get_all_server_names(CTX)
    assert starts == ['initial']


async def test_removal_cannot_drop_another_server_that_reuses_the_name(runtime, monkeypatch):
    service, loader, starts = runtime
    key = await create(service, 'same')
    await loader.settle()
    removing, release = asyncio.Event(), asyncio.Event()
    active = loader._assert_execution_active

    async def delayed(context):
        if asyncio.current_task() is task:
            removing.set()
            await release.wait()
        return await active(context)

    monkeypatch.setattr(loader, '_assert_execution_active', delayed)
    task = asyncio.create_task(change(service, key, 'delete'))
    try:
        await asyncio.wait_for(removing.wait(), 5)
        new = await create(service, 'same')
        await loader.settle()
    finally:
        release.set()
        await task
    current = loader.get_session(CTX, 'same')
    assert current is not None and current.server_uuid == new


async def test_queued_startup_cannot_restart_a_deleted_server(runtime, monkeypatch):
    service, loader, starts = runtime
    first = await create(service, 'one')
    second = await create(service, 'two')
    await loader.settle()
    starts.clear()
    loading, release = asyncio.Event(), asyncio.Event()
    load = loader.load_mcp_server
    paused = []

    async def delay_first(context, config):
        if not paused:
            paused.append(config['uuid'])
            loading.set()
            await release.wait()
        return await load(context, config)

    monkeypatch.setattr(loader, 'load_mcp_server', delay_first)
    await loader.load_mcp_servers_from_db()
    try:
        await asyncio.wait_for(loading.wait(), 5)
        keep, remove = ('one', second) if paused == [first] else ('two', first)
        await change(service, remove, 'delete')
    finally:
        release.set()
    await loader.settle()
    assert loader.get_all_server_names(CTX) == [keep]
    assert starts == [keep]


async def test_delete_while_rename_reads_back_the_write_retires_the_original_session(runtime, monkeypatch):
    service, loader, starts = runtime
    key = await create(service, 'initial')
    await loader.settle()
    renamed, release = asyncio.Event(), asyncio.Event()
    read = service._get_mcp_server_by_uuid_raw

    async def pause_after_rename(context, server_uuid):
        row = await read(context, server_uuid)
        if asyncio.current_task() is task and row and row['name'] == 'final':
            renamed.set()
            await release.wait()
        return row

    monkeypatch.setattr(service, '_get_mcp_server_by_uuid_raw', pause_after_rename)
    task = asyncio.create_task(change(service, key, 'rename'))
    try:
        await asyncio.wait_for(renamed.wait(), 5)
        await change(service, key, 'delete')
    finally:
        release.set()
        await task
    await loader.settle()
    assert await service.get_mcp_servers(CTX) == []
    assert not loader.get_all_server_names(CTX)
    assert starts == ['initial']
