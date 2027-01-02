"""Legacy upload handles retain their wire fields and share Artifact content."""
# ruff: noqa: F811

import asyncio
import io
import zipfile
from dataclasses import replace
import uuid

import pytest
import sqlalchemy as sa
from quart.datastructures import FileStorage

from langbot.pkg.api.context import PrincipalContext, PrincipalType
from langbot.pkg.entity.persistence.artifact import Artifact
from langbot.pkg.entity.persistence.content import ContentAlias, ContentObject
from langbot.pkg.storage.artifacts import ArtifactError
from tests.integration.storage.artifact_helpers import artifact_replicas, persistence_case, replicas  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    ('kind', 'field', 'name'), [('images', 'file_key', 'sample.png'), ('documents', 'file_id', 'sample.txt')]
)
async def test_legacy_upload_alias_and_principal_hold_independently(artifact_replicas, kind, field, name):
    case = artifact_replicas
    body = b'legacy upload bytes'
    response = await case.a.client.post(
        '/api/v1/files/' + kind,
        headers=case.headers,
        files={'file': FileStorage(io.BytesIO(body), filename=name)},
    )
    assert response.status_code == 200
    data = (await response.get_json())['data']
    key, artifact_id = data[field], data['artifact_id']
    service = case.a.app.artifact_service
    assert (await service.read(case.context, artifact_id))['content'] == body
    async with case.a.app.persistence_mgr.tenant_uow(case.context.workspace_uuid) as uow:
        ref = (await uow.execute(sa.select(Artifact.content_ref).where(Artifact.id == artifact_id))).scalar_one()
        assert (
            await uow.execute(sa.select(ContentAlias.content_ref).where(ContentAlias.key == key))
        ).scalar_one() == ref
        assert (
            await uow.execute(sa.select(sa.func.count()).select_from(ContentObject).where(ContentObject.ref == ref))
        ).scalar_one() == 1
    await service.retain(case.context, artifact_id)
    await case.a.app.storage_mgr.content_store.delete_alias(case.context, key)
    assert (await service.get(case.context, artifact_id))['lifecycle'] == 'persistent'
    assert (await case.b.app.artifact_service.read(case.context, artifact_id))['content'] == body
    with pytest.raises(ArtifactError, match='still in use'):
        await service.delete(case.context, artifact_id)
    await service.release(case.context, artifact_id)
    assert (await service.get(case.context, artifact_id))['lifecycle'] == 'temporary'
    await service.delete(case.context, artifact_id)
    with pytest.raises(FileNotFoundError):
        await service.read(case.context, artifact_id)


async def test_removing_last_legacy_alias_restores_artifact_expiration(artifact_replicas):
    case = artifact_replicas
    result = await case.a.app.artifact_service.create_legacy_upload(
        case.context,
        owner_type='upload_document',
        owner='account:' + case.context.principal.account_uuid,
        key='legacy.txt',
        value=b'legacy',
        filename='legacy.txt',
        mime_type='text/plain',
    )
    artifact_id = result['artifact']['id']
    assert result['artifact']['lifecycle'] == 'persistent'
    await case.a.app.storage_mgr.content_store.delete_alias(case.context, result['file_key'])
    assert (await case.a.app.artifact_service.get(case.context, artifact_id))['lifecycle'] == 'temporary'
    await case.a.app.artifact_service.delete(case.context, artifact_id)


async def test_legacy_alias_collision_rolls_back_new_artifact_and_bytes(artifact_replicas):
    case = artifact_replicas
    service = case.a.app.artifact_service
    kwargs = dict(
        owner_type='upload_document',
        owner='account:' + case.context.principal.account_uuid,
        key='same-key.txt',
        filename='same-key.txt',
        mime_type='text/plain',
    )
    first = await service.create_legacy_upload(case.context, value=b'original', **kwargs)
    with pytest.raises(sa.exc.IntegrityError):
        await service.create_legacy_upload(case.context, value=b'replacement must roll back', **kwargs)
    async with case.a.app.persistence_mgr.tenant_uow(case.context.workspace_uuid) as uow:
        for model in (Artifact, ContentAlias, ContentObject):
            assert (await uow.execute(sa.select(sa.func.count()).select_from(model))).scalar_one() == 1
    assert (await case.b.app.artifact_service.read(case.context, first['artifact']['id']))['content'] == b'original'


async def test_legacy_upload_cancel_rolls_back_bytes_and_metadata(artifact_replicas, monkeypatch):
    import asyncio

    case = artifact_replicas
    service = case.a.app.artifact_service
    original = service._create_owned
    written = asyncio.Event()
    wait = asyncio.Event()

    async def paused(*args, **kwargs):
        result = await original(*args, **kwargs)
        written.set()
        await wait.wait()
        return result

    monkeypatch.setattr(service, '_create_owned', paused)
    task = asyncio.create_task(
        service.create_legacy_upload(
            case.context,
            owner_type='upload_document',
            owner='account:' + case.context.principal.account_uuid,
            key='cancel.txt',
            value=b'uncommitted bytes',
            filename='cancel.txt',
            mime_type='text/plain',
        )
    )
    await asyncio.wait_for(written.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with case.a.app.persistence_mgr.tenant_uow(case.context.workspace_uuid) as uow:
        for model in (Artifact, ContentAlias, ContentObject):
            assert (await uow.execute(sa.select(sa.func.count()).select_from(model))).scalar_one() == 0


async def test_legacy_nonpersistent_fallback_does_not_claim_artifact(artifact_replicas, monkeypatch):
    from unittest.mock import AsyncMock

    case = artifact_replicas
    manager = case.a.app.storage_mgr
    monkeypatch.setattr(type(manager), 'persistent_content', property(lambda self: False))
    saved = AsyncMock(return_value='legacy-scoped-key')
    monkeypatch.setattr(manager, 'save_scoped', saved)
    result = await case.a.app.artifact_service.create_legacy_upload(
        case.context,
        owner_type='upload_document',
        owner='account:' + case.context.principal.account_uuid,
        key='legacy.txt',
        value=b'legacy bytes',
        filename='legacy.txt',
    )
    assert result == {'artifact': None, 'file_key': 'legacy-scoped-key'}
    saved.assert_any_await(
        case.context,
        owner_type='upload_document',
        owner='account:' + case.context.principal.account_uuid,
        key='legacy.txt',
        value=b'legacy bytes',
    )
    saved.assert_any_await(
        case.context,
        owner_type='upload_document',
        owner='account:' + case.context.principal.account_uuid,
        key='legacy-scoped-key.name',
        value=b'legacy.txt',
    )
    async with case.a.app.persistence_mgr.tenant_uow(case.context.workspace_uuid) as uow:
        assert not (await uow.execute(sa.select(Artifact.id))).first()


async def test_alias_delete_serializes_with_other_core_retain(artifact_replicas, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from dataclasses import replace
    from langbot.pkg.api.context import PrincipalContext, PrincipalType

    case = artifact_replicas
    result = await case.a.app.artifact_service.create_legacy_upload(
        case.context,
        owner_type='upload_document',
        owner='account:' + case.context.principal.account_uuid,
        key='racing.txt',
        value=b'shared alias and principal',
        filename='racing.txt',
    )
    artifact_id = result['artifact']['id']
    locked, release, retain_attempted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = case.a.app.persistence_mgr.tenant_uow

    @asynccontextmanager
    async def paused_uow(*args, **kwargs):
        async with original(*args, **kwargs) as uow:

            class Proxy:
                def __getattr__(self, name):
                    return getattr(uow, name)

                async def execute(self, statement, *params, **options):
                    result = await uow.execute(statement, *params, **options)
                    if str(statement).startswith('UPDATE artifacts ') and not locked.is_set():
                        locked.set()
                        await release.wait()
                    return result

            yield Proxy()

    def observe_retain(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE artifacts '):
            retain_attempted.set()

    monkeypatch.setattr(case.a.app.persistence_mgr, 'tenant_uow', paused_uow)
    sa.event.listen(case.b.engine.sync_engine, 'before_cursor_execute', observe_retain)
    deleting = asyncio.create_task(case.a.app.storage_mgr.content_store.delete_alias(case.context, result['file_key']))
    retaining = None
    try:
        await asyncio.wait_for(locked.wait(), 5)
        retaining = asyncio.create_task(case.b.app.artifact_service.retain(case.context, artifact_id))
        await asyncio.wait_for(retain_attempted.wait(), 5)
        release.set()
        await deleting
        assert (await retaining)['lifecycle'] == 'persistent'
    finally:
        release.set()
        for task in (deleting, retaining):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (deleting, retaining) if task is not None), return_exceptions=True)
        sa.event.remove(case.b.engine.sync_engine, 'before_cursor_execute', observe_retain)
    assert (await case.b.app.artifact_service.read(case.context, artifact_id))[
        'content'
    ] == b'shared alias and principal'
    system = replace(case.b.context, trigger_principal=PrincipalContext(PrincipalType.SYSTEM))
    assert await case.b.app.artifact_service.collect_expired(system) == 0


@pytest.mark.parametrize('physical', [False, True], ids=['persistent', 'legacy-fs'])
@pytest.mark.parametrize('archive', [False, True], ids=['plain', 'zip'])
async def test_admit_upload_retains_original_and_consumes_handle(
    artifact_replicas, tmp_path, monkeypatch, physical, archive
):
    from langbot.pkg.storage.providers import localstorage
    from langbot.pkg.workspace.errors import WorkspaceNotFoundError
    from tests.integration.storage.test_knowledge_artifacts import setup, rows

    case = artifact_replicas
    runtime, tasks, ctx = await setup(case)
    storage = runtime.ap.storage_mgr
    if physical:
        monkeypatch.setattr(type(storage), 'persistent_content', property(lambda self: False))
        monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path / 'uploads'))
        storage.storage_provider = localstorage.LocalStorageProvider(runtime.ap)
    name = '时刻表.md'
    body = '# 末班车\r\n\r\n**22:35** [说明](manual.md)\r\n\r\n'.encode()
    expected = {name: body}
    if archive:
        expected['分站/' + name] = b'alternate schedule'
        expected['airport.pdf'] = b'%PDF-1.7\r\n%\xff\x80\x00\n%%EOF'
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as files:
            for filename, content in expected.items():
                files.writestr('嵌套目录/' + filename, content)
        name, body = 'manuals.zip', buffer.getvalue()
    response = await case.a.client.post(
        '/api/v1/files/documents',
        headers=case.headers,
        files={'file': FileStorage(io.BytesIO(body), filename=name)},
    )
    assert response.status_code == 200
    data = (await response.get_json())['data']
    key = data['file_id']
    other = replace(case.context, principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=str(uuid.uuid4())))
    with pytest.raises(WorkspaceNotFoundError):
        await runtime.store_uploaded_file(other, key)
    assert await storage.exists_scoped_object_key(ctx, key, expected_owner_type='upload_document')
    assert not tasks
    await runtime.store_uploaded_file(case.context, key)
    await asyncio.gather(*tasks)
    assert not await storage.exists_scoped_object_key(ctx, key, expected_owner_type='upload_document')
    if physical:
        assert not any(p.is_file() for p in (tmp_path / 'uploads').rglob('*'))
    files = await rows(runtime)
    assert len({file.uuid for file in files}) == len(expected)
    originals = []
    for file in files:
        assert file.status == 'completed'
        if not physical and not archive:
            assert file.artifact_id == data['artifact_id']
        holder = dict(holder_type='knowledge_file', holder_id=file.uuid)
        value = await case.b.app.artifact_service.read_business(ctx, file.artifact_id, **holder)
        originals.append((file.file_name, value['content']))
        await runtime.delete_file(ctx, file.uuid)
        with pytest.raises(FileNotFoundError):
            await case.b.app.artifact_service.read_business(ctx, file.artifact_id, **holder)
    assert sorted(originals) == sorted((path.rsplit('/', 1)[-1], content) for path, content in expected.items())


async def test_rolled_back_admission_keeps_physical_upload_and_name(artifact_replicas, tmp_path, monkeypatch):
    from langbot.pkg.storage.providers import localstorage

    case = artifact_replicas
    service = case.a.app.artifact_service
    storage = case.a.app.storage_mgr
    monkeypatch.setattr(type(storage), 'persistent_content', property(lambda self: False))
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path / 'uploads'))
    storage.storage_provider = localstorage.LocalStorageProvider(case.a.app)
    owner = 'account:' + case.context.account_uuid
    upload = await service.create_legacy_upload(
        case.context,
        owner=owner,
        owner_type='upload_document',
        key='upload.md',
        value=b'bytes',
        filename='intro.md',
    )
    with pytest.raises(RuntimeError, match='rollback'):
        async with case.a.app.persistence_mgr.tenant_uow(case.context.workspace_uuid):
            await service.consume_document_upload(case.context, upload['file_key'], owner)
            raise RuntimeError('rollback')
    await asyncio.sleep(0)
    assert (
        await storage.load_scoped_object_key(case.context, upload['file_key'], expected_owner_type='upload_document')
        == b'bytes'
    )
    assert (
        await storage.load_scoped(
            case.context, owner_type='upload_document', owner=owner, key=upload['file_key'] + '.name'
        )
        == b'intro.md'
    )


async def test_failed_filename_write_removes_partial_physical_upload(artifact_replicas, tmp_path, monkeypatch):
    from langbot.pkg.storage.providers import localstorage

    case = artifact_replicas
    storage = case.a.app.storage_mgr
    monkeypatch.setattr(type(storage), 'persistent_content', property(lambda self: False))
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path / 'uploads'))
    storage.storage_provider = localstorage.LocalStorageProvider(case.a.app)
    write = storage.storage_provider.save

    async def fail_after_name_write(key, value):
        await write(key, value)
        if key.endswith('.name'):
            raise OSError('name write failed')

    monkeypatch.setattr(storage.storage_provider, 'save', fail_after_name_write)
    with pytest.raises(OSError, match='name write failed'):
        await case.a.app.artifact_service.create_legacy_upload(
            case.context,
            owner='account:' + case.context.account_uuid,
            owner_type='upload_document',
            key='temp.md',
            value=b'document',
            filename='manual.md',
        )
    assert not any(p.is_file() for p in (tmp_path / 'uploads').rglob('*'))


@pytest.mark.parametrize('physical', [False, True], ids=['persistent', 'legacy-fs'])
async def test_manage_only_api_key_imports_its_own_upload(artifact_replicas, tmp_path, monkeypatch, physical):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from langbot.pkg.api.http.controller.groups.knowledge.base import KnowledgeBaseRouterGroup
    from langbot.pkg.api.http.service.knowledge import KnowledgeService
    from langbot.pkg.storage.providers import localstorage
    from tests.integration.storage.test_knowledge_artifacts import setup, rows

    case = artifact_replicas
    runtime, tasks, ctx = await setup(case)
    ap = case.a.app
    ap.rag_mgr = SimpleNamespace(
        get_knowledge_base_by_uuid=AsyncMock(return_value=runtime),
        get_knowledge_base_details=AsyncMock(return_value={'knowledge_engine': {'capabilities': ['doc_ingestion']}}),
    )
    ap.knowledge_service = KnowledgeService(ap)
    await KnowledgeBaseRouterGroup(ap, case.a.client.app).initialize()
    if physical:
        monkeypatch.setattr(type(ap.storage_mgr), 'persistent_content', property(lambda self: False))
        monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path / 'uploads'))
        ap.storage_mgr.storage_provider = localstorage.LocalStorageProvider(ap)
    key = await ap.apikey_service.create_api_key(case.context, 'Writer', scopes=['resource.manage'])
    sibling = await ap.apikey_service.create_api_key(case.context, 'Other writer', scopes=['resource.manage'])
    headers = {'X-API-Key': key['key']}
    body = b'# Original\r\n'
    response = await case.a.client.post(
        '/api/v1/files/documents',
        headers=headers,
        files={'file': FileStorage(io.BytesIO(body), filename='manual.md')},
    )
    assert response.status_code == 200
    upload = (await response.get_json())['data']
    url = '/api/v1/knowledge/bases/' + runtime.get_uuid() + '/files'
    payload = {'file_id': upload['file_id']}
    for other_headers in (case.headers, {'X-API-Key': sibling['key']}):
        response = await case.a.client.post(url, headers=other_headers, json=payload)
        assert response.status_code == 404
    assert not tasks
    response = await case.a.client.post(url, headers=headers, json=payload)
    assert response.status_code == 200
    assert (await response.get_json())['data']['task_id'] == 1
    await asyncio.gather(*tasks)
    (file,) = await rows(runtime)
    assert file.file_name == 'manual.md'
    assert (await ap.artifact_service.read_business(ctx, file.artifact_id, holder_id=file.uuid))['content'] == body
    direct = await case.a.client.post(url + '/artifact', headers=headers, json={'artifact_id': file.artifact_id})
    assert direct.status_code == 403
    original = await case.a.client.get(url + '/' + file.uuid + '/original', headers=headers)
    assert original.status_code == 403


async def test_upload_handoff_checks_owner_and_exact_pairs_across_cores(artifact_replicas):
    from langbot.pkg.api.authz import PermissionDeniedError
    from tests.utils.artifact_store import named_key_context

    case = artifact_replicas
    service = case.a.app.artifact_service
    caller = await named_key_context(case.a.app, case.context)
    targets = {}
    for name in ('first.txt', 'second.txt'):
        item = await service.create_legacy_upload(
            caller,
            owner_type='upload_document',
            owner='api-key:' + caller.principal.api_key_uuid,
            key=name,
            value=name.encode(),
        )
        targets[item['file_key']] = item['artifact']['id']
    handoff = case.b.app.artifact_service.handoff_document_uploads
    lease = 'dashboard:' + uuid.uuid4().hex
    writer = replace(caller, workspace=replace(caller.workspace, permissions=frozenset({'resource.manage'})))
    with pytest.raises(PermissionDeniedError):
        await handoff(writer, lease, targets)
    with pytest.raises(FileNotFoundError):
        await handoff(case.context, lease, targets)
    with pytest.raises(FileNotFoundError):
        await handoff(caller, lease, dict(zip(targets, reversed(targets.values()), strict=True)))
    # A lost compare-and-set must leave every original alias eligible for retry.
    assert set(await service.document_uploads(caller, list(targets))) == set(targets)
    await handoff(caller, lease, targets)
    with pytest.raises(FileNotFoundError):
        await service.handoff_document_uploads(caller, lease, targets)
    for key in targets:
        assert await case.a.app.storage_mgr.content_store.alias_ref(caller, key) is None
