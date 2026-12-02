from __future__ import annotations

import datetime as dt
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.cloud.directory import (
    DirectoryMember,
    DirectoryProjectionLimits,
    DirectoryProjectionUnavailableError,
    DirectoryWorkspace,
)
from langbot.pkg.cloud.directory_projection import DirectoryProjectionService
from langbot.pkg.entity.persistence.agent_run import AgentRun  # noqa: F401
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference  # noqa: F401
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.storage.artifacts import ArtifactError, ArtifactService, MAX_ARTIFACT_BYTES
from langbot.pkg.storage.content import ContentStore


WORKSPACE = '00000000-0000-0000-0000-0000000000aa'
INSTANCE = 'instance-hardening'
ACCOUNT = '10000000-0000-0000-0000-0000000000aa'


class _DirectoryProvider:
    async def fetch_snapshot(self, instance_uuid):
        del instance_uuid
        raise AssertionError('invalid input must be rejected before provider access')

    async def fetch_events(self, instance_uuid, after_cursor, limit):
        del instance_uuid, after_cursor, limit
        raise AssertionError('invalid input must be rejected before provider access')

    async def fetch_workspaces(self, instance_uuid, workspace_uuids):
        del instance_uuid, workspace_uuids
        raise AssertionError('invalid input must be rejected before provider access')


def _context() -> RequestContext:
    return RequestContext(
        instance_uuid=INSTANCE,
        placement_generation=1,
        request_id='hardening-request',
        auth_type='session',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=ACCOUNT),
        workspace=WorkspaceContext(
            workspace_uuid=WORKSPACE,
            membership_uuid='membership-hardening',
            role='owner',
            permissions=permissions_for_role('owner'),
        ),
    )


def _execution_context() -> ExecutionContext:
    return ExecutionContext(
        instance_uuid=INSTANCE,
        workspace_uuid=WORKSPACE,
        placement_generation=1,
        trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
    )


def _member() -> DirectoryMember:
    return DirectoryMember(
        membership_uuid='30000000-0000-0000-0000-000000000001',
        account_uuid='20000000-0000-0000-0000-000000000001',
        normalized_email='owner@example.com',
        display_name='Owner',
        account_status='active',
        role='owner',
        membership_status='active',
        projection_revision=1,
    )


def _workspace(*, status='active', members=(_member(),)) -> DirectoryWorkspace:
    return DirectoryWorkspace(
        uuid='40000000-0000-0000-0000-000000000001',
        name='Workspace',
        slug='workspace',
        type='personal',
        status=status,
        created_by_account_uuid=members[0].account_uuid,
        projection_revision=1,
        execution_generation=1,
        members=members,
    )


@pytest.mark.parametrize('artifact_id', ['', 'art_../escape', 'art_' + 'A' * 32, 'ct1_' + 'a' * 64])
def test_artifact_scope_rejects_non_artifact_ids(artifact_id):
    with pytest.raises(FileNotFoundError, match='Resource not found'):
        ArtifactService._scope(_context(), artifact_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('filename', ['../escape', r'..\escape', '.', '..', 'line\nfeed', ''])
async def test_artifact_creation_rejects_path_and_control_character_names(filename):
    service = ArtifactService(SimpleNamespace())

    with pytest.raises(ValueError, match='Invalid artifact filename'):
        await service._create_owned(_context(), ('account', ACCOUNT), filename, b'payload', 'text/plain', 60)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('mime_type', 'content', 'ttl_seconds', 'message'),
    [
        ('text/plain\n', b'payload', 60, 'Invalid artifact MIME type'),
        ('text/plain', 'payload', 60, 'Artifact content must be bytes'),
        ('text/plain', b'payload', 0, 'Artifact TTL must be between'),
    ],
)
async def test_artifact_creation_rejects_malformed_metadata_before_storage_access(
    mime_type, content, ttl_seconds, message
):
    content_store = SimpleNamespace(put=AsyncMock())
    service = ArtifactService(SimpleNamespace(storage_mgr=SimpleNamespace(content_store=content_store)))

    with pytest.raises((ValueError, ArtifactError), match=message):
        await service._create_owned(_context(), ('account', ACCOUNT), 'payload.txt', content, mime_type, ttl_seconds)
    content_store.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_artifact_creation_rejects_unbounded_bytes_before_storage_access():
    content_store = SimpleNamespace(put=AsyncMock())
    service = ArtifactService(SimpleNamespace(storage_mgr=SimpleNamespace(content_store=content_store)))

    with pytest.raises(ArtifactError, match='exceeds the size limit'):
        await service._create_owned(
            _context(),
            ('account', ACCOUNT),
            'payload.bin',
            b'x' * (MAX_ARTIFACT_BYTES + 1),
            'application/octet-stream',
            60,
        )
    content_store.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_artifact_read_and_business_reference_limits_are_strict():
    service = ArtifactService(SimpleNamespace())

    with pytest.raises(ValueError, match='read limit'):
        await service._read_owned(_context(), ('account', ACCOUNT), 'art_' + 'a' * 32, 0)
    with pytest.raises(ValueError, match='Invalid artifact reference'):
        service._business_holder('knowledge_file', 'x' * 256)


def test_directory_reconciliation_rejects_non_string_and_oversized_workspace_ids():
    service = DirectoryProjectionService(SimpleNamespace(), _DirectoryProvider(), INSTANCE)

    with pytest.raises(DirectoryProjectionUnavailableError, match='string Workspaces'):
        _run(service.reconcile_workspaces((WORKSPACE, 1)))
    with pytest.raises(DirectoryProjectionUnavailableError, match='Workspace IDs'):
        _run(service.reconcile_workspaces(None))
    with pytest.raises(DirectoryProjectionUnavailableError, match='invalid Workspace'):
        _run(service.reconcile_workspaces(('x' * 37,)))


def test_directory_capacity_rejects_membership_overflow_without_truncation():
    service = DirectoryProjectionService(
        SimpleNamespace(),
        _DirectoryProvider(),
        INSTANCE,
        limits=DirectoryProjectionLimits(
            max_active_workspaces=1,
            max_snapshot_workspaces=1,
            max_snapshot_memberships=1,
        ),
    )
    service._validate_batch_capacity((_workspace(),), full_snapshot=True)
    second_member = _member().model_copy(
        update={
            'membership_uuid': '30000000-0000-0000-0000-000000000002',
            'account_uuid': '20000000-0000-0000-0000-000000000002',
            'normalized_email': 'second@example.com',
        }
    )
    with pytest.raises(DirectoryProjectionUnavailableError, match='membership capacity exceeded'):
        service._validate_batch_capacity(
            (_workspace(members=(_member(), second_member)),),
            full_snapshot=True,
        )


def test_directory_projection_models_reject_duplicate_membership_identity():
    with pytest.raises(ValueError, match='duplicate membership UUIDs'):
        _workspace(
            members=(
                _member(),
                _member().model_copy(update={'account_uuid': '20000000-0000-0000-0000-000000000002'}),
            )
        )


@pytest.fixture
async def external_artifact_service(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "artifact-cleanup.db"}')

    @sa.event.listens_for(engine.sync_engine, 'connect')
    def _enable_sqlite_fk(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        cursor.close()

    from langbot.pkg.entity.persistence import plugin as _plugin_entities  # noqa: F401
    from langbot.pkg.entity.persistence import rag as _rag_entities  # noqa: F401
    from langbot.pkg.entity.persistence import skill as _skill_entities  # noqa: F401
    from langbot.pkg.entity.persistence import user as _user_entities  # noqa: F401

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            sa.insert(Workspace).values(uuid=WORKSPACE, instance_uuid=INSTANCE, name='Workspace', slug='workspace')
        )
    manager = PersistenceManager(object(), mode=PersistenceMode.OSS_COMPAT)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    application = SimpleNamespace(
        persistence_mgr=manager,
        logger=logging.getLogger('artifact-hardening'),
        instance_config=SimpleNamespace(data={'storage': {'content': {'backend': 'database'}}}),
    )
    content = ContentStore(application)
    service = ArtifactService(
        SimpleNamespace(
            persistence_mgr=manager,
            storage_mgr=SimpleNamespace(content_store=content),
            logger=logging.getLogger('artifact-hardening'),
        )
    )
    try:
        yield service, content, engine
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_external_artifact_cleanup_is_commit_deferred(external_artifact_service):
    service, content, engine = external_artifact_service
    artifact_id = 'art_' + 'a' * 32
    content_ref = 'ct1_' + 'b' * 64
    observed_transaction_state = []

    async def delete(_key):
        observed_transaction_state.append(service.ap.persistence_mgr.current_session() is not None)

    provider = SimpleNamespace(delete=delete)
    content._s3 = AsyncMock(return_value=(provider, {}))
    content._validate = AsyncMock()
    async with engine.begin() as connection:
        await connection.execute(
            sa.insert(ContentObject).values(
                ref=content_ref,
                workspace_uuid=WORKSPACE,
                owner_type='artifact',
                owner=artifact_id,
                key=artifact_id,
                digest='a' * 64,
                size=3,
                backend='s3',
                locator={'key': 'content/test'},
                value=None,
            )
        )
        await connection.execute(
            sa.insert(Artifact).values(
                id=artifact_id,
                workspace_uuid=WORKSPACE,
                owner_type='account',
                owner_id=ACCOUNT,
                name='payload.bin',
                mime_type='application/octet-stream',
                size=3,
                digest='a' * 64,
                content_ref=content_ref,
                expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1),
            )
        )

    assert await service._collect_one(_execution_context(), artifact_id) is True
    assert observed_transaction_state == [False]
    async with engine.connect() as connection:
        assert await connection.scalar(sa.select(Artifact.id).where(Artifact.id == artifact_id)) is None
        assert await connection.scalar(sa.select(ContentObject.ref).where(ContentObject.ref == content_ref)) is None


@pytest.mark.asyncio
async def test_external_artifact_fk_restrict_preserves_s3_object(external_artifact_service):
    from langbot.pkg.entity.persistence.rag import File as RagFile
    from langbot.pkg.entity.persistence.rag import KnowledgeBase

    service, content, engine = external_artifact_service
    artifact_id = 'art_' + 'c' * 32
    content_ref = 'ct1_' + 'd' * 64
    deleted_keys = []

    async def delete(key):
        deleted_keys.append(key)

    provider = SimpleNamespace(delete=delete)
    content._s3 = AsyncMock(return_value=(provider, {}))
    content._validate = AsyncMock()

    async with engine.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all,
            tables=[KnowledgeBase.__table__, RagFile.__table__],
        )
        await connection.execute(
            sa.insert(ContentObject).values(
                ref=content_ref,
                workspace_uuid=WORKSPACE,
                owner_type='artifact',
                owner=artifact_id,
                key=artifact_id,
                digest='c' * 64,
                size=3,
                backend='s3',
                locator={'key': 'content/fk-protected'},
                value=None,
            )
        )
        await connection.execute(
            sa.insert(Artifact).values(
                id=artifact_id,
                workspace_uuid=WORKSPACE,
                owner_type='account',
                owner_id=ACCOUNT,
                name='kb.pdf',
                mime_type='application/pdf',
                size=3,
                digest='c' * 64,
                content_ref=content_ref,
                expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1),
            )
        )
        await connection.execute(
            sa.insert(KnowledgeBase).values(
                uuid='kb-1',
                workspace_uuid=WORKSPACE,
                name='KB',
                description='',
            )
        )
        await connection.execute(
            sa.insert(RagFile).values(
                uuid='file-1',
                workspace_uuid=WORKSPACE,
                kb_id='kb-1',
                file_name='kb.pdf',
                extension='.pdf',
                artifact_id=artifact_id,
                status='completed',
            )
        )

    assert await service.collect_expired(_execution_context(), limit=10) == 0
    assert deleted_keys == []
    async with engine.connect() as connection:
        assert await connection.scalar(sa.select(Artifact.id).where(Artifact.id == artifact_id)) == artifact_id
        assert (
            await connection.scalar(sa.select(ContentObject.ref).where(ContentObject.ref == content_ref)) == content_ref
        )


@pytest.mark.asyncio
async def test_external_artifact_delete_failure_retries_on_next_sweep(external_artifact_service):
    service, content, engine = external_artifact_service
    artifact_id = 'art_' + 'e' * 32
    content_ref = 'ct1_' + 'f' * 64
    attempts = []

    async def flaky_delete(key):
        attempts.append(key)
        if len(attempts) == 1:
            raise RuntimeError('transient s3 outage')

    provider = SimpleNamespace(delete=flaky_delete)
    content._s3 = AsyncMock(return_value=(provider, {}))
    content._validate = AsyncMock()
    async with engine.begin() as connection:
        await connection.execute(
            sa.insert(ContentObject).values(
                ref=content_ref,
                workspace_uuid=WORKSPACE,
                owner_type='artifact',
                owner=artifact_id,
                key=artifact_id,
                digest='e' * 64,
                size=3,
                backend='s3',
                locator={'key': 'content/retry-me'},
                value=None,
            )
        )
        await connection.execute(
            sa.insert(Artifact).values(
                id=artifact_id,
                workspace_uuid=WORKSPACE,
                owner_type='account',
                owner_id=ACCOUNT,
                name='retry.bin',
                mime_type='application/octet-stream',
                size=3,
                digest='e' * 64,
                content_ref=content_ref,
                expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1),
            )
        )

    # First sweep removes Artifact, tries S3 (fails), and retains ContentObject.
    assert await service.collect_expired(_execution_context(), limit=10) == 0
    assert attempts == ['content/retry-me']
    async with engine.connect() as connection:
        assert await connection.scalar(sa.select(Artifact.id).where(Artifact.id == artifact_id)) is None
        assert (
            await connection.scalar(sa.select(ContentObject.ref).where(ContentObject.ref == content_ref)) == content_ref
        )

    # Next sweep retries S3 delete from orphaned ContentObject and removes it.
    assert await service.collect_expired(_execution_context(), limit=10) == 1
    assert attempts == ['content/retry-me', 'content/retry-me']
    async with engine.connect() as connection:
        assert await connection.scalar(sa.select(ContentObject.ref).where(ContentObject.ref == content_ref)) is None


@pytest.mark.asyncio
async def test_orphaned_external_backend_error_does_not_block_other_collections(external_artifact_service):
    service, content, engine = external_artifact_service
    bad_ref = 'ct1_' + '1' * 64
    good_orphan_ref = 'ct1_' + '2' * 64
    live_artifact_id = 'art_' + '3' * 32
    live_content_ref = 'ct1_' + '3' * 64
    deleted_keys = []

    async def delete(key):
        deleted_keys.append(key)

    good_provider = SimpleNamespace(delete=delete)

    async def resolve_s3(backend, locator=None):
        if backend == 'removed-s3':
            raise RuntimeError('S3 backend removed')
        return good_provider, {}

    content._s3 = AsyncMock(side_effect=resolve_s3)
    content._validate = AsyncMock()
    async with engine.begin() as connection:
        await connection.execute(
            sa.insert(ContentObject).values(
                [
                    {
                        'ref': bad_ref,
                        'workspace_uuid': WORKSPACE,
                        'owner_type': 'artifact',
                        'owner': 'art_' + '1' * 32,
                        'key': 'art_' + '1' * 32,
                        'digest': '1' * 64,
                        'size': 3,
                        'backend': 'removed-s3',
                        'locator': {'key': 'content/legacy-missing'},
                        'value': None,
                    },
                    {
                        'ref': good_orphan_ref,
                        'workspace_uuid': WORKSPACE,
                        'owner_type': 'artifact',
                        'owner': 'art_' + '2' * 32,
                        'key': 'art_' + '2' * 32,
                        'digest': '2' * 64,
                        'size': 3,
                        'backend': 's3',
                        'locator': {'key': 'content/good-orphan'},
                        'value': None,
                    },
                    {
                        'ref': live_content_ref,
                        'workspace_uuid': WORKSPACE,
                        'owner_type': 'artifact',
                        'owner': live_artifact_id,
                        'key': live_artifact_id,
                        'digest': '3' * 64,
                        'size': 3,
                        'backend': 's3',
                        'locator': {'key': 'content/expired-after-orphan'},
                        'value': None,
                    },
                ]
            )
        )
        await connection.execute(
            sa.insert(Artifact).values(
                id=live_artifact_id,
                workspace_uuid=WORKSPACE,
                owner_type='account',
                owner_id=ACCOUNT,
                name='expired.bin',
                mime_type='application/octet-stream',
                size=3,
                digest='3' * 64,
                content_ref=live_content_ref,
                expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1),
            )
        )

    assert await service.collect_expired(_execution_context(), limit=10) == 2
    assert deleted_keys == ['content/good-orphan', 'content/expired-after-orphan']
    async with engine.connect() as connection:
        assert await connection.scalar(sa.select(ContentObject.ref).where(ContentObject.ref == bad_ref)) == bad_ref
        assert await connection.scalar(sa.select(ContentObject.ref).where(ContentObject.ref == good_orphan_ref)) is None
        assert await connection.scalar(sa.select(Artifact.id).where(Artifact.id == live_artifact_id)) is None
        assert (
            await connection.scalar(sa.select(ContentObject.ref).where(ContentObject.ref == live_content_ref)) is None
        )


def _run(awaitable):
    import asyncio

    return asyncio.run(awaitable)
