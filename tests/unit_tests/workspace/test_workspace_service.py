from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.mcp import MCPServer
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.rag import KnowledgeBase
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import (
    Workspace,
    WorkspaceExecutionSource,
    WorkspaceExecutionState,
    WorkspaceMembership,
    WorkspaceSource,
)
from langbot.pkg.persistence.databases.sqlite import SQLiteDatabaseManager
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import CrossScopeTransactionError, PersistenceScope
from langbot.pkg.workspace import (
    WorkspaceExecutionUnavailableError,
    WorkspaceGenerationMismatchError,
    WorkspaceInvariantError,
    WorkspaceLimitExceededError,
    WorkspaceNotFoundError,
    WorkspaceOwnerAlreadyExistsError,
    WorkspaceService,
)
from langbot.pkg.workspace.identity import workspace_uuid_from_instance_id
from langbot.pkg.workspace.policy import CloudWorkspacePolicy
from langbot.pkg.workspace.startup import load_cloud_rows


pytestmark = pytest.mark.asyncio


@pytest.fixture
async def workspace_test_context(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "workspace-service.db"}')
    async with engine.begin() as conn:
        entities = (User, Workspace, WorkspaceMembership, WorkspaceExecutionState, WorkspaceMetadata)
        await conn.run_sync(Base.metadata.create_all, tables=[entity.__table__ for entity in entities])

    persistence_mgr = SimpleNamespace(get_db_engine=lambda: engine)
    application = SimpleNamespace(persistence_mgr=persistence_mgr)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    service = WorkspaceService(application, instance_uuid='instance_service_test')
    yield service, session_factory
    await engine.dispose()


async def _insert_account(session, email: str) -> str:
    account_uuid = str(uuid.uuid4())
    session.add(
        User(
            uuid=account_uuid,
            user=email,
            normalized_email=email.strip().casefold(),
            password='hashed-password',
            account_type='local',
        )
    )
    await session.flush()
    return account_uuid


async def test_account_uuid_default_supports_existing_core_insert_path(workspace_test_context):
    _service, session_factory = workspace_test_context

    async with session_factory.begin() as session:
        await session.execute(
            sqlalchemy.insert(User).values(
                user='core-insert@example.com',
                normalized_email='core-insert@example.com',
                password='hashed-password',
                account_type='local',
            )
        )

    async with session_factory() as session:
        account = await session.scalar(sqlalchemy.select(User))
        assert account is not None
        uuid.UUID(account.uuid)
        assert account.status == 'active'
        assert account.source == 'local'


async def test_bootstrap_local_account_uses_callers_transaction(workspace_test_context):
    service, session_factory = workspace_test_context

    async with session_factory() as session:
        async with session.begin():
            account_uuid = await _insert_account(session, 'owner@example.com')
            workspace, membership = await service.bootstrap_local_account(account_uuid, session=session)
            assert session.in_transaction()
            assert workspace.created_by_account_uuid == account_uuid
            assert membership.account_uuid == account_uuid
            assert membership.role == 'owner'

    async with session_factory() as session:
        persisted_workspace = await session.scalar(sqlalchemy.select(Workspace))
        persisted_membership = await session.scalar(sqlalchemy.select(WorkspaceMembership))
        execution_state = await session.scalar(sqlalchemy.select(WorkspaceExecutionState))
        assert persisted_workspace is not None
        assert persisted_membership is not None
        assert execution_state is not None
        assert execution_state.workspace_uuid == persisted_workspace.uuid
        assert execution_state.instance_uuid == 'instance_service_test'
        assert execution_state.active_generation == 1
        assert execution_state.write_fenced is False


async def test_ensure_singleton_workspace_is_idempotent(workspace_test_context):
    service, session_factory = workspace_test_context

    first = await service.ensure_singleton_workspace()
    second = await service.ensure_singleton_workspace()

    assert first.uuid == workspace_uuid_from_instance_id('instance_service_test')
    assert second.uuid == first.uuid
    async with session_factory() as session:
        assert await session.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(Workspace)) == 1
        assert (
            await session.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(WorkspaceExecutionState)) == 1
        )


async def test_create_local_workspace_rejects_second_workspace(workspace_test_context):
    service, session_factory = workspace_test_context

    await service.create_local_workspace(name='First', slug='first')
    with pytest.raises(WorkspaceLimitExceededError) as exc_info:
        await service.create_local_workspace(name='Second', slug='second')

    assert exc_info.value.code == 'edition_limit'
    async with session_factory() as session:
        assert await session.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(Workspace)) == 1


async def test_initial_owner_cannot_be_claimed_by_another_account(workspace_test_context):
    service, session_factory = workspace_test_context

    async with session_factory() as session:
        async with session.begin():
            first_account_uuid = await _insert_account(session, 'first@example.com')
            second_account_uuid = await _insert_account(session, 'second@example.com')
            await service.bootstrap_local_account(first_account_uuid, session=session)

    with pytest.raises(WorkspaceOwnerAlreadyExistsError):
        await service.claim_initial_owner(second_account_uuid)

    async with session_factory() as session:
        owners = (
            await session.scalars(sqlalchemy.select(WorkspaceMembership).where(WorkspaceMembership.role == 'owner'))
        ).all()
        assert len(owners) == 1
        assert owners[0].account_uuid == first_account_uuid
        assert owners[0].source == 'local'


async def test_claim_initial_owner_reclassifies_existing_membership_as_local(workspace_test_context):
    service, session_factory = workspace_test_context

    async with session_factory() as session:
        async with session.begin():
            account_uuid = await _insert_account(session, 'reclaimed@example.com')
            workspace = await service.ensure_singleton_workspace(session=session)
            session.add(
                WorkspaceMembership(
                    uuid='44444444-4444-4444-8444-444444444444',
                    workspace_uuid=workspace.uuid,
                    account_uuid=account_uuid,
                    role='viewer',
                    status='removed',
                    source='cloud_projection',
                    projection_revision=4,
                )
            )

    membership = await service.claim_initial_owner(account_uuid)

    assert membership.role == 'owner'
    assert membership.status == 'active'
    assert membership.source == 'local'


@pytest.fixture
async def local_projection(workspace_test_context):
    service, writer = workspace_test_context
    key = (await service.ensure_singleton_workspace()).uuid
    # The original engine remains an independent writer on the same SQLite file.
    path = service.ap.persistence_mgr.get_db_engine().url.database
    service.ap.instance_config = SimpleNamespace(data={'database': {'sqlite': {'path': path}}})
    service.ap.persistence_mgr = manager = PersistenceManager(service.ap)
    manager.db = SQLiteDatabaseManager(service.ap)
    await manager.db.initialize()
    engine = manager.get_db_engine()
    scoped_reads = []

    @sqlalchemy.event.listens_for(engine.sync_engine, 'before_cursor_execute')
    def observe(conn, cursor, statement, parameters, context, many):
        if statement.startswith('SELECT') and 'workspace_execution_states' in statement and 'workspaces' in statement:
            scoped_reads.append(manager.current_session() is not None)

    try:
        yield service, manager, key, writer, scoped_reads
    finally:
        await engine.dispose()


async def test_local_projection_reads_live_generation_and_fence(local_projection):
    service, manager, key, writer, reads = local_projection
    async with manager.tenant_scope(key):
        assert (await service.get_local_execution_binding(key)).placement_generation == 1
        async with writer.begin() as session:
            (await session.get(WorkspaceExecutionState, key)).active_generation = 2
        with pytest.raises(WorkspaceGenerationMismatchError):
            await service.get_execution_binding(key, expected_generation=1)
    assert (await service.get_execution_binding(key)).placement_generation == 2
    async with writer.begin() as session:
        (await session.get(WorkspaceExecutionState, key)).write_fenced = True
    with pytest.raises(WorkspaceExecutionUnavailableError):
        await service.get_execution_binding(key)
    assert reads == [False] * 4


async def test_local_metadata_reads_observe_writes_and_the_callers_transaction(local_projection):
    _, manager, key, writer, _ = local_projection
    sessions = []

    @sqlalchemy.event.listens_for(manager.get_db_engine().sync_engine, 'before_cursor_execute')
    def observe(conn, cursor, statement, parameters, context, many):
        if statement.startswith('SELECT') and 'workspace_metadata' in statement:
            sessions.append(manager.current_session() is not None)

    async with manager.tenant_scope(key):
        assert await manager.read_workspace_metadata(key, 'setting') is None
        async with writer.begin() as session:
            session.add(WorkspaceMetadata(workspace_uuid=key, key='setting', value='before'))
        assert await manager.read_workspace_metadata(key, 'setting') == 'before'
        async with manager.tenant_uow(key) as uow:
            await uow.session.execute(
                sqlalchemy.update(WorkspaceMetadata)
                .where(WorkspaceMetadata.workspace_uuid == key, WorkspaceMetadata.key == 'setting')
                .values(value='after')
            )
            assert await manager.read_workspace_metadata(key, 'setting') == 'after'
        assert await manager.read_workspace_metadata(key, 'setting') == 'after'

    assert sessions == [False, False, True, False]


async def test_local_projection_preserves_transaction_and_scope_boundaries(local_projection):
    service, manager, key, _, reads = local_projection
    with pytest.raises(WorkspaceExecutionUnavailableError):
        async with manager.tenant_uow(key) as uow:
            (await uow.session.get(WorkspaceExecutionState, key)).write_fenced = True
            await service.get_execution_binding(key)
    async with manager.tenant_scope('another-workspace'):
        with pytest.raises(CrossScopeTransactionError):
            await service.get_execution_binding(key)
    async with manager.tenant_scope(key):
        await asyncio.create_task(service.get_execution_binding(key))
    manager.mode = PersistenceMode.CLOUD_RUNTIME
    await service.get_execution_binding(key)
    assert reads == [True] * 3


async def test_local_projection_never_retries_a_miss_or_database_error(local_projection):
    service, manager, key, _, reads = local_projection
    with pytest.raises(WorkspaceNotFoundError):
        await service.get_execution_binding('unknown-workspace')

    @sqlalchemy.event.listens_for(manager.get_db_engine().sync_engine, 'before_cursor_execute')
    def fail_query(conn, cursor, statement, parameters, context, many):
        raise RuntimeError('failed to read workspace')

    with pytest.raises(RuntimeError, match='failed to read workspace'):
        await service.get_execution_binding(key)
    assert reads == [False, False]


async def test_local_projection_rechecks_admission_after_checkout(local_projection):
    service, manager, key, _, reads = local_projection

    def require_active():
        if reads:
            assert manager.get_db_engine().pool.checkedout() == 0
            raise RuntimeError('expired during lookup')

    service.ap.deployment_admission = SimpleNamespace(require_active=require_active)
    with pytest.raises(RuntimeError, match='expired during lookup'):
        await service.get_execution_binding(key)
    assert reads == [False]


async def test_cancel_local_projection_releases_the_reader(local_projection):
    service, manager, key, writer, reads = local_projection
    engine = manager.get_db_engine()
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def block_query():
        if not release.is_set():
            loop.call_soon_threadsafe(entered.set)
            release.wait(10)
        return 0

    async with engine.connect() as conn:
        driver = (await conn.get_raw_connection()).driver_connection
        await driver.set_progress_handler(block_query, 1)
    task = asyncio.create_task(service.get_execution_binding(key))
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert engine.pool.checkedout() == 0
    async with writer.begin() as session:
        (await session.get(WorkspaceExecutionState, key)).active_generation = 2
    assert (await service.get_execution_binding(key)).placement_generation == 2
    assert reads == [False, False]


@pytest.fixture
async def pending_read(workspace_test_context):
    service, sessions = workspace_test_context
    workspace = await service.ensure_singleton_workspace()
    entering, allow_read = asyncio.Event(), asyncio.Event()
    finishing, allow_exit = asyncio.Event(), asyncio.Event()

    class Manager(PersistenceManager):
        reads = 0
        exit_error = None

        @contextlib.asynccontextmanager
        async def _oss_read_transaction(self):
            self.reads += 1
            first = self.reads == 1
            if first:
                entering.set()
                await allow_read.wait()
            async with sessions.begin() as session:
                yield session
            if first:
                finishing.set()
                await allow_exit.wait()
                if self.exit_error is not None:
                    raise self.exit_error

        @contextlib.asynccontextmanager
        async def tenant_uow(self, workspace_uuid):
            async with self._oss_read_transaction() as session:
                yield SimpleNamespace(session=session)

    service.ap.persistence_mgr = manager = Manager(service.ap)
    engine = Mock()
    engine.sync_engine.dialect.default_isolation_level = 'READ COMMITTED'
    engine.sync_engine.get_execution_options.return_value = {}
    manager.db = SimpleNamespace(name='postgresql', get_engine=lambda: engine)
    manager._oss_scope_engine = engine
    manager._oss_workspace_uuid = workspace.uuid
    tasks = []

    def read(generation=1):
        task = asyncio.create_task(service.get_execution_binding(workspace.uuid, expected_generation=generation))
        tasks.append(task)
        return task

    leader = read()
    try:
        await asyncio.wait_for(entering.wait(), 5)
        yield SimpleNamespace(
            manager=manager,
            sessions=sessions,
            workspace=workspace,
            read=read,
            leader=leader,
            allow_read=allow_read,
            finishing=finishing,
            allow_exit=allow_exit,
        )
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert not manager._pending_workspace_reads


async def test_binding_shares_only_before_the_select(pending_read):
    p = pending_read
    follower = p.read()
    # A shared snapshot can serve different generations, but each caller
    # must still validate its own generation after the transaction exits.
    stale = p.read(2)
    await asyncio.sleep(0)
    assert p.manager.reads == 1
    p.allow_read.set()
    await asyncio.wait_for(p.finishing.wait(), 5)
    async with p.sessions.begin() as session:
        state = await session.get(WorkspaceExecutionState, p.workspace.uuid)
        state.write_fenced = True
    with pytest.raises(WorkspaceExecutionUnavailableError):
        await p.read()
    assert not follower.done() and not stale.done()
    p.allow_exit.set()
    assert await follower == await p.leader
    with pytest.raises(WorkspaceGenerationMismatchError):
        await stale
    assert p.manager.reads == 2


@pytest.mark.parametrize('cancel_leader', [False, True])
async def test_binding_waiters_survive_cancellation(pending_read, cancel_leader):
    p = pending_read
    cancelled, survivor = p.read(), p.read()
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert not p.leader.done()
    if cancel_leader:
        p.leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await p.leader
    else:
        p.allow_read.set()
        p.allow_exit.set()
        await p.leader
    assert (await asyncio.wait_for(survivor, 5)).placement_generation == 1
    assert p.manager.reads == (2 if cancel_leader else 1)


async def test_binding_failed_exit_does_not_publish_a_stale_result(pending_read):
    p = pending_read
    follower = p.read()
    await asyncio.sleep(0)
    p.allow_read.set()
    await asyncio.wait_for(p.finishing.wait(), 5)
    async with p.sessions.begin() as session:
        state = await session.get(WorkspaceExecutionState, p.workspace.uuid)
        state.write_fenced = True
    p.manager.exit_error = RuntimeError('failed checkout cleanup')
    p.allow_exit.set()
    with pytest.raises(RuntimeError, match='failed checkout cleanup'):
        await p.leader
    with pytest.raises(WorkspaceExecutionUnavailableError):
        await asyncio.wait_for(follower, 5)
    assert p.manager.reads == 2


async def test_execution_binding_returns_persisted_generation(workspace_test_context):
    service, session_factory = workspace_test_context
    workspace = await service.ensure_singleton_workspace()

    async with session_factory.begin() as session:
        execution_state = await session.get(WorkspaceExecutionState, workspace.uuid)
        execution_state.active_generation = 7

    binding = await service.get_local_execution_binding(
        workspace.uuid,
        expected_generation=7,
    )

    assert binding.instance_uuid == 'instance_service_test'
    assert binding.workspace_uuid == workspace.uuid
    assert binding.placement_generation == 7
    assert binding.state == 'active'
    assert binding.write_fenced is False

    with pytest.raises(WorkspaceGenerationMismatchError):
        await service.get_local_execution_binding(workspace.uuid, expected_generation=6)


async def test_execution_binding_fails_closed_when_fenced(workspace_test_context):
    service, session_factory = workspace_test_context
    workspace = await service.ensure_singleton_workspace()

    async with session_factory.begin() as session:
        execution_state = await session.get(WorkspaceExecutionState, workspace.uuid)
        execution_state.write_fenced = True

    with pytest.raises(WorkspaceExecutionUnavailableError):
        await service.get_local_execution_context(workspace.uuid)


@pytest.mark.parametrize(
    ('model', 'changes', 'error'),
    [
        (Workspace, {'status': 'suspended'}, WorkspaceExecutionUnavailableError),
        (Workspace, {'instance_uuid': 'another-instance'}, WorkspaceInvariantError),
        (WorkspaceExecutionState, {'write_fenced': True}, WorkspaceExecutionUnavailableError),
        (WorkspaceExecutionState, {'active_generation': 2}, WorkspaceGenerationMismatchError),
        (WorkspaceExecutionState, {'instance_uuid': 'another-instance'}, WorkspaceInvariantError),
        (WorkspaceExecutionState, {'source': 'cloud'}, WorkspaceInvariantError),
        (WorkspaceExecutionState, None, WorkspaceExecutionUnavailableError),
    ],
)
async def test_execution_binding_observes_projection_changes(workspace_test_context, model, changes, error):
    service, session_factory = workspace_test_context
    workspace = await service.ensure_singleton_workspace()
    assert (await service.get_execution_binding(workspace.uuid, expected_generation=1)).placement_generation == 1

    key = Workspace.uuid if model is Workspace else WorkspaceExecutionState.workspace_uuid
    statement = sqlalchemy.delete(model) if changes is None else sqlalchemy.update(model).values(**changes)
    async with session_factory.begin() as session:
        await session.execute(statement.where(key == workspace.uuid))

    with pytest.raises(error):
        await service.get_execution_binding(workspace.uuid, expected_generation=1)


@pytest.mark.parametrize(
    ('changes', 'error'),
    [
        ({'write_fenced': True}, WorkspaceExecutionUnavailableError),
        ({'active_generation': 2}, WorkspaceGenerationMismatchError),
    ],
)
async def test_execution_binding_observes_unflushed_projection_changes(workspace_test_context, changes, error):
    service, session_factory = workspace_test_context
    workspace = await service.ensure_singleton_workspace()
    async with session_factory.begin() as session:
        state = await session.get(WorkspaceExecutionState, workspace.uuid)
        for name, value in changes.items():
            setattr(state, name, value)
        with pytest.raises(error):
            await service.get_execution_binding(workspace.uuid, expected_generation=1, session=session)


async def test_execution_binding_does_not_lock_unrelated_pending_writes(workspace_test_context):
    service, session_factory = workspace_test_context
    workspace = await service.ensure_singleton_workspace()
    engine = service.ap.persistence_mgr.get_db_engine()
    async with engine.begin() as connection:
        await connection.exec_driver_sql('PRAGMA journal_mode=WAL')
    writer_engine = create_async_engine(engine.url, connect_args={'timeout': 0.05})
    writer_factory = async_sessionmaker(writer_engine, expire_on_commit=False)
    try:
        async with session_factory.begin() as session:
            directory = [
                await session.get(Workspace, workspace.uuid),
                await session.get(WorkspaceExecutionState, workspace.uuid),
            ]
            pending_account = User(
                uuid=str(uuid.uuid4()),
                user='pending@example.com',
                normalized_email='pending@example.com',
                password='hashed-password',
                account_type='local',
            )
            session.add(pending_account)
            binding = await service.get_execution_binding(workspace.uuid, expected_generation=1, session=session)
            assert binding.placement_generation == 1
            assert pending_account in session.new
            async with writer_factory.begin() as writer:
                await _insert_account(writer, 'independent@example.com')
            assert all(directory)
    finally:
        await writer_engine.dispose()


@pytest.mark.parametrize(
    ('changes', 'error'),
    [
        ({'write_fenced': True}, WorkspaceExecutionUnavailableError),
        ({'active_generation': 2}, WorkspaceGenerationMismatchError),
    ],
)
async def test_execution_binding_keeps_external_updates_over_stale_orm_values(workspace_test_context, changes, error):
    service, session_factory = workspace_test_context
    workspace = await service.ensure_singleton_workspace()
    async with session_factory() as session:
        state = await session.get(WorkspaceExecutionState, workspace.uuid)
        state.desired_state_revision = 1
        async with session_factory.begin() as writer:
            await writer.execute(
                sqlalchemy.update(WorkspaceExecutionState)
                .where(WorkspaceExecutionState.workspace_uuid == workspace.uuid)
                .values(**changes)
            )
        with pytest.raises(error):
            await service.get_execution_binding(workspace.uuid, expected_generation=1, session=session)
        assert state in session.dirty
        assert state.write_fenced is False
        assert state.active_generation == 1


@pytest.mark.parametrize('model', [Workspace, WorkspaceExecutionState])
async def test_execution_binding_rejects_unflushed_directory_deletion(workspace_test_context, model):
    service, session_factory = workspace_test_context
    workspace = await service.ensure_singleton_workspace()
    async with session_factory() as session:
        entity = await session.get(model, workspace.uuid)
        await session.delete(entity)
        error = WorkspaceNotFoundError if model is Workspace else WorkspaceExecutionUnavailableError
        with pytest.raises(error):
            await service.get_execution_binding(workspace.uuid, expected_generation=1, session=session)
        assert entity in session.deleted


async def test_execution_binding_does_not_publish_new_execution_state(workspace_test_context):
    service, session_factory = workspace_test_context
    workspace = await service.ensure_singleton_workspace()
    async with session_factory.begin() as session:
        await session.execute(
            sqlalchemy.delete(WorkspaceExecutionState).where(WorkspaceExecutionState.workspace_uuid == workspace.uuid)
        )
    async with session_factory() as session:
        state = WorkspaceExecutionState(
            workspace_uuid=workspace.uuid,
            instance_uuid=service.instance_uuid,
            active_generation=1,
            state='active',
            write_fenced=False,
            source='local',
            desired_state_revision=0,
        )
        session.add(state)
        with pytest.raises(WorkspaceExecutionUnavailableError):
            await service.get_execution_binding(workspace.uuid, expected_generation=1, session=session)
        assert state in session.new


async def test_execution_binding_does_not_publish_new_workspace(workspace_test_context):
    service, session_factory = workspace_test_context
    workspace = service._new_local_workspace(name='Pending', slug='pending')
    async with session_factory() as session:
        session.add(workspace)
        with pytest.raises(WorkspaceNotFoundError):
            await service.get_execution_binding(workspace.uuid, expected_generation=1, session=session)
        assert workspace in session.new


async def test_cloud_projection_requires_explicit_general_binding(workspace_test_context):
    service, session_factory = workspace_test_context
    await service.ensure_singleton_workspace()
    cloud_workspace_uuid = str(uuid.uuid4())

    async with session_factory.begin() as session:
        session.add(
            Workspace(
                uuid=cloud_workspace_uuid,
                instance_uuid='instance_service_test',
                name='Cloud Workspace',
                slug='cloud-workspace',
                source=WorkspaceSource.CLOUD_PROJECTION.value,
            )
        )
        session.add(
            WorkspaceExecutionState(
                workspace_uuid=cloud_workspace_uuid,
                instance_uuid='instance_service_test',
                active_generation=9,
                state='active',
                write_fenced=False,
                source=WorkspaceExecutionSource.CLOUD.value,
            )
        )

    binding = await service.get_execution_binding(
        cloud_workspace_uuid,
        expected_generation=9,
    )
    assert binding.workspace_uuid == cloud_workspace_uuid
    assert binding.placement_generation == 9

    with pytest.raises(WorkspaceInvariantError):
        await service.get_local_execution_binding(cloud_workspace_uuid)


async def test_cloud_policy_never_creates_or_guesses_a_workspace(workspace_test_context):
    service, _session_factory = workspace_test_context
    cloud_service = WorkspaceService(
        service.ap,
        policy=CloudWorkspacePolicy(),
        instance_uuid='instance_service_test',
    )

    with pytest.raises(WorkspaceLimitExceededError):
        await cloud_service.create_local_workspace(name='Forbidden', slug='forbidden')

    assert cloud_service.policy.multi_workspace_enabled is True


@pytest.fixture
async def cloud_directory(workspace_test_context):
    original, sessions = workspace_test_context
    engine = original.ap.persistence_mgr.get_db_engine()
    async with engine.begin() as conn:
        for entity in (Bot, MCPServer, LegacyPipeline, KnowledgeBase, PluginSetting):
            await conn.run_sync(entity.__table__.create)

    async with sessions.begin() as session:
        # Discovery should skip foreign, inactive and fenced execution states. A suspended
        # directory entry is rejected only after a tenant reader validates its binding.
        for index, name in enumerate(
            ['west', 'east', 'north', 'south', 'fenced', 'inactive', 'foreign', 'suspended'], 1
        ):
            instance = 'peer' if name == 'foreign' else 'host'
            session.add(
                Workspace(
                    uuid=name,
                    instance_uuid=instance,
                    name=name,
                    slug=name,
                    source=WorkspaceSource.CLOUD_PROJECTION.value,
                    status='suspended' if name == 'suspended' else 'active',
                )
            )
            session.add(
                WorkspaceExecutionState(
                    workspace_uuid=name,
                    instance_uuid=instance,
                    active_generation=index,
                    source=WorkspaceExecutionSource.CLOUD.value,
                    state='inactive' if name == 'inactive' else 'active',
                    write_fenced=name == 'fenced',
                )
            )
            session.add(WorkspaceMetadata(workspace_uuid=name, key='level', value=f'level-{name}'))
            session.add(WorkspaceMetadata(workspace_uuid=name, key='unused', value='ignored'))
        for key, workspace, enabled in [('alpha', 'west', True), ('beta', 'east', True), ('paused', 'east', False)]:
            session.add(
                Bot(
                    uuid=key,
                    workspace_uuid=workspace,
                    name=key,
                    description='',
                    adapter='local',
                    adapter_config={},
                    enable=enabled,
                )
            )
        session.add(MCPServer(uuid='search', workspace_uuid='west', name='search', mode='remote', enable=True))

    class Directory:
        ready = True

        def require_ready(self):
            if not self.ready:
                raise RuntimeError('Cloud directory projection is stale')

    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={}),
        deployment=SimpleNamespace(multi_workspace_enabled=True),
        directory_projection_service=Directory(),
        logger=logging.getLogger(__name__),
    )
    manager = app.persistence_mgr = PersistenceManager(app)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    manager.mode = PersistenceMode.CLOUD_RUNTIME
    service = app.workspace_service = WorkspaceService(app, policy=CloudWorkspacePolicy(), instance_uuid='host')
    return service, sessions


async def test_startup_reads_each_eligible_workspace_once_with_bounded_concurrency(cloud_directory, monkeypatch):
    service, _ = cloud_directory
    manager = service.ap.persistence_mgr
    tenant = manager.tenant_uow
    opened = []
    active = set()
    peak = 0

    @contextlib.asynccontextmanager
    async def observe(workspace):
        nonlocal peak
        assert manager.current_scope() is None
        async with tenant(workspace) as uow:
            opened.append(workspace)
            active.add(workspace)
            peak = max(peak, len(active))
            try:
                await asyncio.sleep(0)
                yield uow
            finally:
                active.remove(workspace)

    monkeypatch.setattr(manager, 'tenant_uow', observe)
    expected = ['east', 'north', 'south', 'suspended', 'west']
    assert await service.list_active_execution_workspace_uuids() == expected
    assert not opened
    data = await service.prime_startup_execution_bindings(metadata_keys=('level',))
    assert [(b.workspace_uuid, b.placement_generation) for b in data.bindings] == [
        ('east', 2),
        ('north', 3),
        ('south', 4),
        ('west', 1),
    ]
    assert data.metadata == {name: {'level': f'level-{name}'} for name in ('west', 'east', 'north', 'south')}
    assert await service.list_active_execution_bindings() == data.bindings
    assert sorted(opened) == expected
    assert not active and 1 < peak <= 4


async def test_startup_consumers_switch_to_fresh_rows_after_release(cloud_directory):
    service, sessions = cloud_directory
    await service.prime_startup_execution_bindings(metadata_keys=())
    seen = []

    async def consume(binding, rows):
        assert service.ap.persistence_mgr.current_scope() == PersistenceScope.workspace(binding.workspace_uuid)
        seen.extend((binding.workspace_uuid, row.uuid) for row in rows)

    async with sessions.begin() as session:
        (await session.get(WorkspaceExecutionState, 'west')).write_fenced = True
        (await session.get(Bot, 'paused')).enable = True
    await load_cloud_rows(service.ap, Bot, consume)
    assert sorted(seen) == [('east', 'beta'), ('west', 'alpha')]
    seen.clear()
    await load_cloud_rows(service.ap, MCPServer, consume)
    assert seen == [('west', 'search')]
    service.release_startup_execution_bindings()
    seen.clear()
    await load_cloud_rows(service.ap, Bot, consume)
    assert sorted(seen) == [('east', 'beta'), ('east', 'paused')]
    assert [b.workspace_uuid for b in await service.list_active_execution_bindings()] == ['east', 'north', 'south']


async def test_startup_snapshot_is_not_published_when_directory_goes_stale(cloud_directory, monkeypatch):
    service, sessions = cloud_directory
    # With no remaining reader, only the final readiness check can reject an expired snapshot.
    async with sessions.begin() as session:
        await session.execute(sqlalchemy.update(WorkspaceExecutionState).values(state='inactive'))
    manager = service.ap.persistence_mgr
    directory = service.ap.directory_projection_service
    discover = manager.instance_discovery_uow

    @contextlib.asynccontextmanager
    async def expire(instance):
        async with discover(instance) as uow:
            yield uow
        directory.ready = False

    monkeypatch.setattr(manager, 'instance_discovery_uow', expire)
    with pytest.raises(WorkspaceExecutionUnavailableError, match='projection is stale'):
        await service.prime_startup_execution_bindings(metadata_keys=())
    assert service.startup_data is None
