"""Artifact pins, retention windows and maintenance collection boundaries."""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import (
    ExecutionContext,
    PrincipalContext,
    PrincipalType,
    RequestContext,
    WorkspaceContext,
)
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.content import ContentAlias, ContentObject
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.skill import SkillVersion
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.storage.artifacts import ArtifactError, ArtifactService, input_binding
from langbot.pkg.storage.content import ContentStore


pytestmark = pytest.mark.asyncio

WORKSPACE = '00000000-0000-0000-0000-0000000000aa'
ACCOUNT = '10000000-0000-0000-0000-0000000000aa'


def _now():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _context(principal_type=PrincipalType.ACCOUNT, **principal_kwargs) -> RequestContext:
    kwargs = {'account_uuid': ACCOUNT} if principal_type == PrincipalType.ACCOUNT else principal_kwargs
    return RequestContext(
        instance_uuid='instance',
        placement_generation=1,
        request_id='request',
        auth_type='session',
        principal=PrincipalContext(principal_type=principal_type, **kwargs),
        workspace=WorkspaceContext(
            workspace_uuid=WORKSPACE,
            membership_uuid='membership',
            role='owner',
            permissions=permissions_for_role('owner'),
        ),
    )


def _artifact_row(artifact_id: str, *, expires_at=None, owner_type='account', owner_id=ACCOUNT) -> dict:
    return {
        'id': artifact_id,
        'workspace_uuid': WORKSPACE,
        'owner_type': owner_type,
        'owner_id': owner_id,
        'manager_type': None,
        'manager_id': None,
        'name': 'payload.bin',
        'mime_type': 'application/octet-stream',
        'size': 3,
        'digest': 'a' * 64,
        'content_ref': _content(artifact_id)['ref'],
        'created_at': _now(),
        'expires_at': expires_at,
    }


@pytest.fixture
async def service(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "artifacts.db"}')
    tables = [
        Workspace.__table__,
        ContentObject.__table__,
        ContentAlias.__table__,
        SkillVersion.__table__,
        Artifact.__table__,
        ArtifactReference.__table__,
        AgentRun.__table__,
        PluginSetting.__table__,
    ]
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all, tables=tables)
        await connection.execute(
            sa.insert(Workspace).values(uuid=WORKSPACE, instance_uuid='instance', name='W', slug='w')
        )
    manager = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    application = SimpleNamespace(
        persistence_mgr=manager,
        storage_mgr=SimpleNamespace(),
        logger=logging.getLogger(__name__),
    )
    store = ContentStore(application)
    store._validate = AsyncMock()
    application.storage_mgr.content_store = store
    try:
        yield ArtifactService(application), engine, application
    finally:
        await engine.dispose()


async def _seed(engine, rows, *, references=(), contents=()) -> None:
    async with engine.begin() as connection:
        if contents:
            await connection.execute(sa.insert(ContentObject), list(contents))
        await connection.execute(sa.insert(Artifact), list(rows))
        if references:
            await connection.execute(sa.insert(ArtifactReference), list(references))


def _content(artifact_id: str) -> dict:
    return {
        'ref': 'ct1_' + hashlib.sha256(artifact_id.encode()).hexdigest(),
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


async def _reference_state(engine, artifact_id):
    async with engine.connect() as connection:
        pins = (
            await connection.execute(
                sa.select(ArtifactReference.holder_type, ArtifactReference.holder_id).where(
                    ArtifactReference.artifact_id == artifact_id
                )
            )
        ).all()
        expires_at = await connection.scalar(sa.select(Artifact.expires_at).where(Artifact.id == artifact_id))
    return {(row[0], row[1]) for row in pins}, expires_at


async def test_referenced_external_content_does_not_consume_the_sweep_limit(service):
    artifacts, engine, _ = service
    delete = AsyncMock()
    artifacts.content._s3 = AsyncMock(return_value=(SimpleNamespace(delete=delete), {}))
    protected, free = ('ct1_' + digit * 64 for digit in '12')
    async with engine.begin() as connection:
        await connection.execute(
            sa.insert(ContentObject),
            [dict(_content(ref), ref=ref, backend='s3', value=None, locator={'key': ref}) for ref in (protected, free)],
        )
        await connection.execute(
            sa.insert(ContentAlias).values(workspace_uuid=WORKSPACE, key='keep', content_ref=protected)
        )

    context = await _system_context()
    assert await artifacts.collect_expired(context, limit=1) == 1
    delete.assert_awaited_once_with(free)
    async with engine.begin() as connection:
        await connection.execute(sa.delete(ContentAlias).where(ContentAlias.content_ref == protected))
    assert await artifacts.collect_expired(context, limit=1) == 1
    delete.assert_awaited_with(protected)


async def test_retain_pin_keeps_artifact_persistent_and_release_rearms_expiry(service) -> None:
    artifacts, engine, _ = service
    artifact_id = 'art_' + uuid.uuid4().hex
    await _seed(
        engine,
        [_artifact_row(artifact_id, expires_at=_now() + dt.timedelta(seconds=60))],
        contents=[_content(artifact_id)],
    )
    context = _context()

    retained = await artifacts.retain(context, artifact_id)
    assert retained['lifecycle'] == 'persistent'
    pins, expires_at = await _reference_state(engine, artifact_id)
    assert ('principal', f'account:{ACCOUNT}') in pins
    assert expires_at is None

    released = await artifacts.release(context, artifact_id)
    assert released['lifecycle'] == 'temporary'
    pins, expires_at = await _reference_state(engine, artifact_id)
    assert pins == set()
    assert expires_at is not None and expires_at > _now()


async def test_release_keeps_artifact_persistent_while_another_pin_remains(service) -> None:
    artifacts, engine, _ = service
    artifact_id = 'art_' + uuid.uuid4().hex
    await _seed(
        engine,
        [_artifact_row(artifact_id)],
        references=[
            {
                'workspace_uuid': WORKSPACE,
                'artifact_id': artifact_id,
                'holder_type': 'principal',
                'holder_id': f'account:{ACCOUNT}',
                'expires_at': None,
            },
            {
                'workspace_uuid': WORKSPACE,
                'artifact_id': artifact_id,
                'holder_type': 'principal',
                'holder_id': 'account:another-account',
                'expires_at': None,
            },
        ],
        contents=[_content(artifact_id)],
    )
    context = _context()

    await artifacts.retain(context, artifact_id)
    released = await artifacts.release(context, artifact_id)

    assert released['lifecycle'] == 'persistent'
    pins, expires_at = await _reference_state(engine, artifact_id)
    assert pins == {('principal', 'account:another-account')}
    assert expires_at is None


async def _system_context() -> ExecutionContext:
    return ExecutionContext(
        instance_uuid='instance',
        workspace_uuid=WORKSPACE,
        placement_generation=1,
        trigger_principal=PrincipalContext(principal_type=PrincipalType.SYSTEM),
    )


async def test_artifact_collection_requires_the_maintenance_system_context(service) -> None:
    artifacts, _, _ = service
    request_context = _context()
    execution_context = ExecutionContext(
        instance_uuid='instance',
        workspace_uuid=WORKSPACE,
        placement_generation=1,
        trigger_principal=request_context.principal,
    )
    with pytest.raises(PermissionError, match='maintenance system context'):
        await artifacts.collect_expired(execution_context)


async def test_artifact_collection_validates_the_limit_range(service) -> None:
    artifacts, _, _ = service
    context = await _system_context()
    for limit in (0, -1, 1001):
        with pytest.raises(ValueError, match='between 1 and 1000'):
            await artifacts.collect_expired(context, limit=limit)
    assert await artifacts.collect_expired(context, limit=1) == 0
    assert await artifacts.collect_expired(context, limit=1000) == 0


async def test_artifact_collection_removes_an_explicitly_deleted_persistent_artifact(service) -> None:
    artifacts, engine, _ = service
    artifact_id = 'art_' + uuid.uuid4().hex
    row = _artifact_row(artifact_id)
    row['deleted_at'] = _now() - dt.timedelta(seconds=1)
    await _seed(engine, [row], contents=[_content(artifact_id)])

    assert await artifacts.collect_expired(await _system_context()) == 1

    async with engine.connect() as connection:
        assert await connection.scalar(sa.select(sa.func.count()).select_from(Artifact)) == 0
        assert await connection.scalar(sa.select(sa.func.count()).select_from(ContentObject)) == 0


@pytest.mark.parametrize(
    'failure',
    [
        FileNotFoundError(2, 'disk'),
        PermissionError(13, 'disk'),
        TimeoutError(),
        ArtifactError('artifact_integrity_failed', 'integrity', 422),
        ApplicationAPIException('unexpected'),
    ],
)
async def test_binding_does_not_mask_storage_failures(failure):
    with pytest.raises(type(failure)) as caught, input_binding():
        raise failure
    assert caught.value is failure
