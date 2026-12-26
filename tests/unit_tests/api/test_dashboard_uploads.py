"""Dashboard attachment admission uses the same scoped keys as real uploads."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.authz import PermissionDeniedError, WorkspaceRequiredError, permissions_for_role
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.controller.groups.files import dashboard_document_uploads
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.skill import SkillVersion
from langbot.pkg.storage.artifacts import ArtifactService
from langbot.pkg.storage.providers import localstorage
from tests.unit_tests.storage.test_content_store import WORKSPACE, storage as content_storage

storage = content_storage
pytestmark = pytest.mark.asyncio
OWNER = 'account:sender'
CONTEXT = RequestContext(
    instance_uuid='instance',
    placement_generation=1,
    request_id='chat',
    auth_type='user_token',
    principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='sender'),
    workspace=WorkspaceContext(WORKSPACE, 'member', 'owner', permissions_for_role('owner')),
)


@pytest.fixture
async def app(storage, tmp_path, monkeypatch):
    ap = storage.ap
    ap.storage_mgr = storage
    ap.artifact_service = ArtifactService(ap)
    ap.instance_config.data['storage']['use'] = 'local'
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path / 'objects'))
    storage.storage_provider = localstorage.LocalStorageProvider(ap)
    return ap


async def upload(ap, key, body):
    result = await ap.artifact_service.create_legacy_upload(
        CONTEXT, owner_type='upload_document', owner=OWNER, key=key, value=body, filename=key
    )
    return result['file_key']


@pytest.mark.parametrize('persistent', [False, True], ids=['local', 'alias'])
async def test_mixed_batch_consumes_distinct_uploads_only_after_acceptance(app, persistent, monkeypatch):
    storage = app.storage_mgr
    if persistent:
        app.instance_config.data['storage']['use'] = 'persistent'
        async with app.persistence_mgr.get_db_engine().begin() as conn:
            for table in (SkillVersion.__table__, Artifact.__table__, ArtifactReference.__table__):
                await conn.run_sync(table.create)

    document = await upload(app, 'brief.txt', b'hello')
    voice = await upload(app, 'recording', b'\x00\xff')
    image = storage.scoped_object_key(CONTEXT, owner_type='upload_image', owner=OWNER, key='keep.png')
    untouched = [{'type': 'Image', 'path': image}, {'type': 'File', 'path': image}, {'type': 'Plain', 'text': 'ok'}]
    chain = [
        {'type': 'File', 'path': document, 'name': 'brief.txt'},
        {'type': 'Voice', 'path': voice},
        {'type': 'File', 'path': document, 'name': 'copy.txt'},
        *[dict(part) for part in untouched],
    ]
    consume = AsyncMock(wraps=app.artifact_service.consume_document_upload)
    monkeypatch.setattr(app.artifact_service, 'consume_document_upload', consume)
    keys = [document, voice]
    if not persistent:
        keys += [
            storage.scoped_object_key(CONTEXT, owner_type='upload_document', owner=OWNER, key=k + '.name')
            for k in (document, voice)
        ]

    async def exists(key):
        return await storage.exists_scoped_object_key(CONTEXT, key, expected_owner_type='upload_document')

    async with dashboard_document_uploads(app, CONTEXT, chain) as documents:
        if persistent:
            assert documents[0] is documents[2]
            assert not chain[0].get('base64') and not chain[2].get('base64')
            assert chain[2]['name'] == 'brief.txt'
        else:
            assert chain[0]['base64'] == chain[2]['base64'] == 'data:text/plain;base64,aGVsbG8='
            assert chain[2]['name'] == 'copy.txt'
        assert chain[1]['base64'] == 'data:audio/wav;base64,AP8='
        assert [part['path'] for part in chain[:3]] == ['', '', '']
        assert chain[3:] == untouched
        consume.assert_not_awaited()
        for key in keys:
            assert await exists(key)
    assert consume.await_count == (1 if persistent else 2)
    await storage.content_store.shutdown()  # Drain raw storage's after-commit deletions.
    for key in keys:
        assert not await exists(key)


@pytest.mark.parametrize('fault', ['owner', 'placement', 'permission', 'missing', 'cancel'])
async def test_rejected_batch_preserves_upload_for_retry(app, fault):
    storage = app.storage_mgr
    key = await upload(app, 'notes.txt', b'keep')
    chain = [{'type': 'File', 'path': key}]
    context = CONTEXT
    if fault == 'permission':
        # An operator can open debug chat but cannot manage document uploads.
        context = replace(
            CONTEXT, workspace=replace(CONTEXT.workspace, role='operator', permissions=permissions_for_role('operator'))
        )
    elif fault != 'cancel':
        scope = replace(CONTEXT, placement_generation=2) if fault == 'placement' else CONTEXT
        owner = 'account:other' if fault == 'owner' else OWNER
        other = storage.scoped_object_key(scope, owner_type='upload_document', owner=owner, key='second.wav')
        chain.append({'type': 'Voice', 'path': other})
    error = {
        'owner': WorkspaceRequiredError,
        'placement': WorkspaceRequiredError,
        'permission': PermissionDeniedError,
        'missing': FileNotFoundError,
        'cancel': asyncio.CancelledError,
    }[fault]
    with pytest.raises(error):
        async with dashboard_document_uploads(app, context, chain):
            assert fault == 'cancel'
            raise asyncio.CancelledError
    await storage.content_store.shutdown()
    assert await storage.load_scoped_object_key(CONTEXT, key, expected_owner_type='upload_document') == b'keep'
