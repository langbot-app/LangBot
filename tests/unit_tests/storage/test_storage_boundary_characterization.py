from __future__ import annotations

import datetime as dt
import logging
import uuid
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.authz import PermissionDeniedError, permissions_for_role
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.artifact_publication import ArtifactPublication
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.storage.artifact_publication import ArtifactPublicationService
from langbot.pkg.storage.artifacts import ArtifactError, ArtifactService
from langbot.pkg.storage.providers import localstorage
from langbot.pkg.storage.provider import HARD_MAX_STORAGE_OBJECT_BYTES, StorageProvider, normalize_read_limit

assert localstorage.provider.StorageProvider is StorageProvider

WORKSPACE = '00000000-0000-0000-0000-0000000000aa'
ACCOUNT = '10000000-0000-0000-0000-0000000000aa'
INSTANCE = 'instance-a'


class _ContentStore:
    async def _validate(self, context):
        del context


def _now():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


class _FallbackProvider(StorageProvider):
    def __init__(self, *, size: int, value: bytes):
        super().__init__(SimpleNamespace())
        self.object_size = size
        self.value = value
        self.load_called = False

    async def save(self, key: str, value: bytes):
        del key, value

    async def load(self, key: str) -> bytes:
        del key
        self.load_called = True
        return self.value

    async def exists(self, key: str) -> bool:
        del key
        return True

    async def delete(self, key: str):
        del key

    async def size(self, key: str) -> int:
        del key
        return self.object_size

    async def delete_dir_recursive(self, dir_path: str):
        del dir_path


@pytest.mark.asyncio
async def test_storage_provider_bounded_fallback_accepts_object_within_limit():
    provider = _FallbackProvider(size=3, value=b'abc')

    assert await provider.load_bounded('payload', max_bytes=3) == b'abc'


@pytest.mark.asyncio
async def test_storage_provider_bounded_fallback_rejects_known_oversize_before_load():
    provider = _FallbackProvider(size=4, value=b'abc')

    with pytest.raises(ValueError, match='3-byte read limit'):
        await provider.load_bounded('payload', max_bytes=3)
    assert provider.load_called is False


@pytest.mark.asyncio
async def test_storage_provider_bounded_fallback_rejects_loaded_oversize():
    provider = _FallbackProvider(size=3, value=b'abcd')

    with pytest.raises(ValueError, match='3-byte read limit'):
        await provider.load_bounded('payload', max_bytes=3)


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        (None, HARD_MAX_STORAGE_OBJECT_BYTES),
        (0, 1),
        (-1, 1),
        (HARD_MAX_STORAGE_OBJECT_BYTES + 1, HARD_MAX_STORAGE_OBJECT_BYTES),
    ],
)
def test_normalize_read_limit_keeps_provider_limit_in_range(value, expected):
    assert normalize_read_limit(value) == expected


def _request_context(principal_type=PrincipalType.ACCOUNT, **principal_kwargs):
    if principal_type is PrincipalType.ACCOUNT and not principal_kwargs:
        principal_kwargs = {'account_uuid': '00000000-0000-0000-0000-000000000001'}
    return RequestContext(
        instance_uuid='instance-a',
        placement_generation=1,
        request_id='request-a',
        auth_type='session',
        principal=PrincipalContext(principal_type, **principal_kwargs),
        workspace=WorkspaceContext(
            workspace_uuid='workspace-a',
            membership_uuid='membership-a',
            role='owner',
            permissions=permissions_for_role('owner'),
        ),
    )


def _real_context(*, permissions=None, principal_type=PrincipalType.ACCOUNT, **principal_kwargs):
    if principal_type is PrincipalType.ACCOUNT and not principal_kwargs:
        principal_kwargs = {'account_uuid': ACCOUNT}
    return RequestContext(
        instance_uuid=INSTANCE,
        placement_generation=1,
        request_id='request-real',
        auth_type='session',
        principal=PrincipalContext(principal_type, **principal_kwargs),
        workspace=WorkspaceContext(
            workspace_uuid=WORKSPACE,
            membership_uuid='membership-real',
            role='owner',
            permissions=permissions if permissions is not None else permissions_for_role('owner'),
        ),
    )


@pytest.fixture
async def real_services(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "boundaries.db"}')
    tables = [
        Workspace.__table__,
        ContentObject.__table__,
        Artifact.__table__,
        ArtifactReference.__table__,
        KnowledgeBase.__table__,
        File.__table__,
        Agent.__table__,
        ArtifactPublication.__table__,
    ]
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all, tables=tables)
        await connection.execute(
            sa.insert(Workspace).values(uuid=WORKSPACE, instance_uuid=INSTANCE, name='W', slug='w')
        )
    manager = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    application = SimpleNamespace(
        persistence_mgr=manager,
        storage_mgr=SimpleNamespace(content_store=_ContentStore()),
        logger=logging.getLogger(__name__),
    )
    artifacts = ArtifactService(application)
    publications = ArtifactPublicationService(application)
    try:
        yield artifacts, publications, engine
    finally:
        await engine.dispose()


def _artifact_row(artifact_id, *, owner_type='account', owner_id=ACCOUNT, expires_at=None, **extra):
    return {
        'id': artifact_id,
        'workspace_uuid': WORKSPACE,
        'owner_type': owner_type,
        'owner_id': owner_id,
        'manager_type': extra.pop('manager_type', None),
        'manager_id': extra.pop('manager_id', None),
        'name': extra.pop('name', 'payload.txt'),
        'mime_type': 'text/plain',
        'size': 3,
        'digest': 'a' * 64,
        'content_ref': artifact_id,
        'source_version_id': extra.pop('source_version_id', None),
        'source_revision': extra.pop('source_revision', None),
        'source_path': extra.pop('source_path', None),
        'created_at': _now(),
        'expires_at': expires_at,
        **extra,
    }


def _content_row(artifact_id):
    return {
        'ref': artifact_id,
        'workspace_uuid': WORKSPACE,
        'public_media': False,
        'owner_type': 'artifact',
        'owner': artifact_id,
        'key': artifact_id,
        'digest': 'a' * 64,
        'size': 3,
        'backend': 'database',
        'value': b'abc',
    }


async def _insert(connection, model, rows):
    await connection.execute(sa.insert(model), rows if isinstance(rows, list) else [rows])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('context', 'error_code'),
    [
        (SimpleNamespace(), 'artifact_principal_not_supported'),
        (_request_context(PrincipalType.ACCOUNT, account_uuid=None), 'artifact_principal_not_supported'),
        (_request_context(PrincipalType.SYSTEM), 'artifact_principal_not_supported'),
    ],
)
async def test_artifact_authorize_rejects_unsupported_principals(context, error_code):
    service = ArtifactService(
        SimpleNamespace(
            storage_mgr=SimpleNamespace(content_store=SimpleNamespace()),
            persistence_mgr=SimpleNamespace(),
        )
    )

    with pytest.raises(ArtifactError, match='account or API key') as exc_info:
        await service._authorize(context)

    assert exc_info.value.error_code == error_code


@pytest.mark.asyncio
async def test_artifact_authorize_rejects_plugin_without_allowed_operation():
    service = ArtifactService(SimpleNamespace())
    context = replace(
        _real_context(principal_type=PrincipalType.PLUGIN, installation_uuid='installation-a'),
        allowed_operation_ids=frozenset(),
    )

    with pytest.raises(PermissionDeniedError, match='Permission denied'):
        await service._authorize(context, operation='artifact.get')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('installation', 'operations'),
    [
        pytest.param(PluginSetting(enabled=False), ['artifact.get'], id='disabled'),
        pytest.param(PluginSetting(enabled=True), [], id='ungranted'),
        pytest.param(
            PluginSetting(enabled=True, tombstoned_at=dt.datetime(2026, 1, 1)), ['artifact.get'], id='tombstoned'
        ),
    ],
)
async def test_artifact_authorize_rejects_disabled_or_unauthorized_plugin(installation, operations):
    service = ArtifactService(SimpleNamespace())
    context = replace(
        _real_context(principal_type=PrincipalType.PLUGIN, installation_uuid='installation-a'),
        allowed_operation_ids=frozenset({'artifact.get'}),
    )
    with (
        patch(
            'langbot.pkg.api.application.plugin_permissions.load_installation',
            new=AsyncMock(return_value=installation),
        ),
        patch(
            'langbot.pkg.api.application.plugin_permissions.effective_grants',
            return_value={'workspace_operations': operations},
        ),
        pytest.raises(PermissionDeniedError, match='Permission denied'),
    ):
        await service._authorize(context, operation='artifact.get')


@pytest.mark.asyncio
async def test_artifact_authorize_requires_resource_view_permission():
    content_store = SimpleNamespace(_validate=AsyncMock())
    service = ArtifactService(SimpleNamespace(storage_mgr=SimpleNamespace(content_store=content_store)))
    context = _real_context(permissions=frozenset())

    with pytest.raises(PermissionDeniedError, match='resource.view'):
        await service._authorize(context)

    content_store._validate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('holder_type', 'holder_id'),
    [
        ('other', 'file-a'),
        ('knowledge_file', ''),
        ('knowledge_file', 'x' * 256),
    ],
)
async def test_bind_business_rejects_invalid_business_reference(holder_type, holder_id):
    service = ArtifactService(SimpleNamespace())

    with pytest.raises(ValueError, match='Invalid artifact reference'):
        await service.bind_business(
            SimpleNamespace(),
            'art_' + 'a' * 32,
            holder_type=holder_type,
            holder_id=holder_id,
        )


@pytest.mark.asyncio
async def test_bind_business_requires_request_context_after_reference_validation():
    service = ArtifactService(SimpleNamespace())

    with pytest.raises(ArtifactError, match='account or API key'):
        await service.bind_business(
            SimpleNamespace(),
            'art_' + 'a' * 32,
            holder_id='file-a',
        )


@pytest.mark.asyncio
async def test_bind_business_pins_file_and_is_idempotent(real_services):
    artifacts, _, engine = real_services
    artifact_id = 'art_' + uuid.uuid4().hex
    kb_id = 'kb-' + uuid.uuid4().hex
    file_id = 'file-' + uuid.uuid4().hex
    async with engine.begin() as connection:
        await _insert(connection, ContentObject, _content_row(artifact_id))
        await _insert(
            connection,
            Artifact,
            _artifact_row(artifact_id, expires_at=_now() + dt.timedelta(seconds=60)),
        )
        await _insert(connection, KnowledgeBase, {'uuid': kb_id, 'workspace_uuid': WORKSPACE, 'name': 'KB'})
        await _insert(
            connection,
            File,
            {
                'uuid': file_id,
                'workspace_uuid': WORKSPACE,
                'kb_id': kb_id,
                'file_name': 'payload.txt',
                'artifact_id': artifact_id,
            },
        )

    context = _real_context()
    first = await artifacts.bind_business(context, artifact_id, holder_id=file_id)
    second = await artifacts.bind_business(context, artifact_id, holder_id=file_id)

    assert first['lifecycle'] == second['lifecycle'] == 'persistent'
    async with engine.connect() as connection:
        references = (
            await connection.execute(sa.select(ArtifactReference).where(ArtifactReference.artifact_id == artifact_id))
        ).all()
        expires_at = await connection.scalar(sa.select(Artifact.expires_at).where(Artifact.id == artifact_id))
    assert len(references) == 1
    assert (references[0].holder_type, references[0].holder_id) == ('knowledge_file', file_id)
    assert expires_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'artifact_kwargs',
    [
        {'source_version_id': 'version-a', 'source_revision': 'revision-a', 'source_path': 'payload.txt'},
        {'owner_type': 'run_output', 'manager_type': 'account', 'manager_id': ACCOUNT},
    ],
)
async def test_bind_business_rejects_non_upload_artifacts(real_services, artifact_kwargs):
    artifacts, _, engine = real_services
    artifact_id = 'art_' + uuid.uuid4().hex
    file_id = 'file-' + uuid.uuid4().hex
    kb_id = 'kb-' + uuid.uuid4().hex
    async with engine.begin() as connection:
        await _insert(connection, ContentObject, _content_row(artifact_id))
        await _insert(connection, Artifact, _artifact_row(artifact_id, **artifact_kwargs))
        await _insert(connection, KnowledgeBase, {'uuid': kb_id, 'workspace_uuid': WORKSPACE, 'name': 'KB'})
        await _insert(
            connection,
            File,
            {'uuid': file_id, 'workspace_uuid': WORKSPACE, 'kb_id': kb_id, 'artifact_id': artifact_id},
        )

    with pytest.raises(PermissionDeniedError, match='Permission denied'):
        await artifacts.bind_business(_real_context(), artifact_id, holder_id=file_id)


@pytest.mark.asyncio
async def test_bind_business_rejects_missing_or_mismatched_file(real_services):
    artifacts, _, engine = real_services
    artifact_id = 'art_' + uuid.uuid4().hex
    other_artifact_id = 'art_' + uuid.uuid4().hex
    kb_id = 'kb-' + uuid.uuid4().hex
    file_id = 'file-' + uuid.uuid4().hex
    async with engine.begin() as connection:
        await _insert(connection, ContentObject, [_content_row(artifact_id), _content_row(other_artifact_id)])
        await _insert(connection, Artifact, [_artifact_row(artifact_id), _artifact_row(other_artifact_id)])
        await _insert(connection, KnowledgeBase, {'uuid': kb_id, 'workspace_uuid': WORKSPACE, 'name': 'KB'})
        await _insert(
            connection,
            File,
            {'uuid': file_id, 'workspace_uuid': WORKSPACE, 'kb_id': kb_id, 'artifact_id': other_artifact_id},
        )

    with pytest.raises(FileNotFoundError, match='Resource not found'):
        await artifacts.bind_business(_real_context(), artifact_id, holder_id=file_id)

    with pytest.raises(FileNotFoundError, match='Resource not found'):
        await artifacts.bind_business(_real_context(), artifact_id, holder_id='missing-file')


@pytest.mark.asyncio
async def test_artifact_publication_get_returns_disabled_when_no_publication_exists(real_services):
    _, publications, engine = real_services
    producer_id = 'agent-' + uuid.uuid4().hex
    async with engine.begin() as connection:
        await _insert(
            connection,
            Agent,
            {'uuid': producer_id, 'workspace_uuid': WORKSPACE, 'name': 'Agent', 'config': {}},
        )

    result = await publications.get(_real_context(), 'agent', producer_id)

    assert result == {
        'producer_type': 'agent',
        'producer_id': producer_id,
        'enabled': False,
        'revision': None,
    }


@pytest.mark.asyncio
async def test_artifact_publication_get_returns_existing_publication(real_services):
    _, publications, engine = real_services
    producer_id = 'agent-' + uuid.uuid4().hex
    revision = str(uuid.uuid4())
    async with engine.begin() as connection:
        await _insert(
            connection,
            Agent,
            {'uuid': producer_id, 'workspace_uuid': WORKSPACE, 'name': 'Agent', 'config': {}},
        )
        await _insert(
            connection,
            ArtifactPublication,
            {
                'workspace_uuid': WORKSPACE,
                'producer_type': 'agent',
                'producer_id': producer_id,
                'manager_type': 'account',
                'manager_id': ACCOUNT,
                'revision': revision,
                'enabled': True,
            },
        )

    result = await publications.get(_real_context(), 'agent', producer_id)

    assert result == {
        'producer_type': 'agent',
        'producer_id': producer_id,
        'manager_type': 'account',
        'manager_id': ACCOUNT,
        'revision': revision,
        'enabled': True,
    }


@pytest.mark.asyncio
async def test_artifact_publication_get_rejects_missing_producer(real_services):
    _, publications, _ = real_services

    with pytest.raises(FileNotFoundError, match='Resource not found'):
        await publications.get(_real_context(), 'agent', 'missing-agent')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('producer_type', 'producer_id'),
    [('unknown', 'producer-a'), ('agent', ''), ('agent', 'x' * 256)],
)
async def test_artifact_publication_get_rejects_invalid_producer_scope(real_services, producer_type, producer_id):
    _, publications, _ = real_services

    with pytest.raises(ValueError, match='Invalid output publication producer'):
        await publications.get(_real_context(), producer_type, producer_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'context',
    [
        _real_context(principal_type=PrincipalType.SYSTEM),
        _real_context(principal_type=PrincipalType.ACCOUNT, account_uuid='not-a-uuid'),
        _real_context(permissions=frozenset()),
    ],
)
async def test_artifact_publication_get_rejects_invalid_principal_or_permission(real_services, context):
    _, publications, _ = real_services

    with pytest.raises(PermissionDeniedError, match='Permission denied|resource.view'):
        await publications.get(context, 'agent', 'producer-a')
