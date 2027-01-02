"""Image bytes are private to one workspace, with independent Artifact lifetimes."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from langbot.pkg.api.context import PrincipalContext, PrincipalType
from langbot.pkg.entity.persistence.artifact import Artifact
from langbot.pkg.entity.persistence.content import ContentObject
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork
from langbot.pkg.rag.knowledge.document_images import create_image
from tests.integration.storage.artifact_helpers import (
    _content_ref,
    _expire,
    _select_backend,
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_knowledge_versions import _png

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _assert_image_objects(case, count):
    if not case.minio:
        return
    for replica in (case.a, case.b):
        store = replica.app.storage_mgr.content_store
        if store._cleanup_tasks:
            await asyncio.gather(*store._cleanup_tasks)
    provider, _ = await case.a.app.storage_mgr.content_store._s3('archive')
    objects = await asyncio.to_thread(
        provider.s3_client.list_objects_v2,
        Bucket=provider.bucket_name,
        Prefix=f'content/{case.context.workspace_uuid}/',
    )
    assert objects['KeyCount'] == count


async def test_shared_image_lifetime_and_access(artifact_replicas, monkeypatch):  # noqa: F811
    case = artifact_replicas
    a, b, owner = case.a, case.b, case.context
    other = replace(owner, principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=str(uuid4())))
    png = _png()
    with monkeypatch.context() as patch:
        if a.engine.dialect.name == 'postgresql':
            # Both replicas must miss the initial lookup before either publishes the image.
            barrier = asyncio.Barrier(2)
            execute = TenantUnitOfWork.execute

            async def racing_insert(uow, statement, *args, **kwargs):
                if isinstance(statement, sa.Insert) and statement.table.name == ContentObject.__tablename__:
                    await asyncio.wait_for(barrier.wait(), timeout=10)
                return await execute(uow, statement, *args, **kwargs)

            patch.setattr(TenantUnitOfWork, 'execute', racing_insert)
        first, second = await asyncio.gather(create_image(a.app, owner, png), create_image(b.app, other, png))
    assert first['id'] != second['id']
    shared = await _content_ref(a, owner, first['id'])
    assert shared == await _content_ref(b, other, second['id'])
    await _assert_image_objects(case, 1)
    with pytest.raises(FileNotFoundError):
        await b.app.artifact_service.read(other, first['id'])

    # Generic uploads and other workspaces must not participate in this image pool.
    normal = await a.app.artifact_service.create(owner, 'image.png', png, 'image/png')
    assert await _content_ref(a, owner, normal['id']) != shared
    workspace = str(uuid4())
    async with a.engine.begin() as conn:
        await conn.execute(
            sa.insert(Workspace).values(
                uuid=workspace, instance_uuid=owner.instance_uuid, name='Other', slug='other', source='cloud_projection'
            )
        )
        await conn.execute(
            sa.insert(WorkspaceExecutionState).values(
                workspace_uuid=workspace, instance_uuid=owner.instance_uuid, source='cloud'
            )
        )
    foreign = replace(owner, workspace=replace(owner.workspace, workspace_uuid=workspace))
    separate = await create_image(a.app, foreign, png)
    assert await _content_ref(a, foreign, separate['id']) != shared

    system = replace(a.context, trigger_principal=PrincipalContext(PrincipalType.SYSTEM))
    await _expire(a, owner, first['id'])
    assert await b.app.artifact_service.collect_expired(system) == 1
    assert (await b.app.artifact_service.read(other, second['id']))['content'] == png
    await _expire(b, other, second['id'])
    assert await a.app.artifact_service.collect_expired(system) == 1
    with pytest.raises(FileNotFoundError):
        await a.app.storage_mgr.content_store.get(system, shared)
    assert (await a.app.artifact_service.read(owner, normal['id']))['content'] == png
    assert (await a.app.artifact_service.read(foreign, separate['id']))['content'] == png


@pytest.mark.parametrize('persistence_case', ['postgres-database', 'postgres-minio'], indirect=True)
@pytest.mark.parametrize('gc_first', [True, False], ids=['gc-first', 'publisher-first'])
async def test_duplicate_image_publication_during_collection(artifact_replicas, monkeypatch, gc_first):  # noqa: F811
    """Force a real insert conflict, then let either GC or the publisher lock the image first."""
    case = artifact_replicas
    a, b, owner = case.a, case.b, case.context
    other = replace(owner, principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=str(uuid4())))
    system = replace(a.context, trigger_principal=PrincipalContext(PrincipalType.SYSTEM))
    png = _png()
    publisher = asyncio.current_task()
    execute = TenantUnitOfWork.execute
    first = None

    async def remove_first():
        ref = await _content_ref(a, owner, first['id'])
        await a.app.artifact_service.delete(owner, first['id'])
        if gc_first:
            assert await a.app.artifact_service.collect_expired(system) == 1
            return
        # GC must wait, but invalidating the old Artifact must not wait on a foreign key check.
        lookup = sa.select(ContentObject.ref).where(
            ContentObject.workspace_uuid == owner.workspace_uuid, ContentObject.ref == ref
        )
        async with a.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
            assert (await uow.execute(lookup)).scalar_one() == ref
            assert (await uow.execute(lookup.with_for_update(skip_locked=True))).scalar_one_or_none() is None

    async def interleave(uow, statement, *args, **kwargs):
        nonlocal first
        if asyncio.current_task() is publisher and isinstance(statement, sa.Insert):
            if statement.table.name == ContentObject.__tablename__ and first is None:
                # B already missed the lookup. Commit A before B attempts the same insert.
                first = await asyncio.create_task(create_image(a.app, owner, png))
                result = await execute(uow, statement, *args, **kwargs)
                assert result.rowcount == 0
                if gc_first:
                    await asyncio.create_task(remove_first())
                return result
            if statement.table.name == Artifact.__tablename__ and not gc_first:
                # Check before the FK itself can acquire a lock on the parent row.
                await asyncio.create_task(remove_first())
        return await execute(uow, statement, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(TenantUnitOfWork, 'execute', interleave)
        async with asyncio.timeout(30):
            second = await create_image(b.app, other, png)
    assert first['id'] != second['id']
    if not gc_first:
        assert await a.app.artifact_service.collect_expired(system) == 1
    assert (await b.app.artifact_service.read(other, second['id']))['content'] == png
    await _assert_image_objects(case, 1)
    await b.app.artifact_service.delete(other, second['id'])
    assert await a.app.artifact_service.collect_expired(system) == 1
    await _assert_image_objects(case, 0)


async def test_reupload_during_external_image_collection(artifact_replicas, monkeypatch):  # noqa: F811
    """Fail the object deletion and upload again before maintenance retries."""
    case = artifact_replicas
    a, b, owner = case.a, case.b, case.context
    objects = {}
    fail = True

    async def save(key, value):
        objects[key] = value

    async def delete(key):
        if fail:
            raise OSError('temporary object store outage')
        objects.pop(key)

    async def load(key, **kwargs):
        return objects[key]

    async def backend(*args, **kwargs):
        return SimpleNamespace(save=save, delete=delete, load_bounded=load), {}

    for replica in (a, b):
        _select_backend(replica, 'archive')
        monkeypatch.setattr(replica.app.storage_mgr.content_store, '_s3', backend)
    system = replace(a.context, trigger_principal=PrincipalContext(PrincipalType.SYSTEM))
    one = await create_image(a.app, owner, _png())
    two = await create_image(b.app, owner, _png())
    assert len(objects) == 1
    for image in (one, two):
        await _expire(a, owner, image['id'])
    assert await a.app.artifact_service.collect_expired(system) == 1
    assert len(objects) == 1
    fresh = await create_image(b.app, owner, _png())
    assert len(objects) == 2
    fail = False
    assert await b.app.artifact_service.collect_expired(system) == 1
    assert len(objects) == 1
    assert (await a.app.artifact_service.read(owner, fresh['id']))['content'] == _png()
    await _expire(a, owner, fresh['id'])
    assert await a.app.artifact_service.collect_expired(system) == 1
    assert not objects
    async with a.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
        assert not (
            await uow.execute(
                sa.select(ContentObject.ref).where(
                    ContentObject.workspace_uuid == owner.workspace_uuid,
                    ContentObject.owner_type.in_(['knowledge_image', 'retired_knowledge_image']),
                )
            )
        ).all()
