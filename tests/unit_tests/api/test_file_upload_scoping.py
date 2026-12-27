from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import quart
from quart.datastructures import FileStorage

from langbot.pkg.api.http.controller import group
from langbot.pkg.api.http.controller.groups.files import FilesRouterGroup
from langbot.pkg.api.http.context import RequestContext
from langbot.pkg.storage.artifacts import ArtifactError


pytestmark = pytest.mark.asyncio
_HEADERS = {'Authorization': 'Bearer test-token'}


@pytest.fixture
async def upload_client():
    quart_app = quart.Quart(__name__)
    account = SimpleNamespace(uuid='account-test', user='test@example.com')
    access = SimpleNamespace(
        execution=SimpleNamespace(
            instance_uuid='instance-test',
            placement_generation=3,
        ),
        workspace=SimpleNamespace(uuid='00000000-0000-0000-0000-00000000000a'),
        membership=SimpleNamespace(
            uuid='membership-test',
            role='developer',
            projection_revision=1,
        ),
    )
    artifact_service = SimpleNamespace(
        create_legacy_upload=AsyncMock(return_value={'file_key': 'scoped-key', 'artifact': {'id': 'art_test'}})
    )
    application = SimpleNamespace(
        user_service=SimpleNamespace(get_authenticated_account=AsyncMock(return_value=account)),
        workspace_collaboration_service=SimpleNamespace(resolve_account_workspace=AsyncMock(return_value=access)),
        artifact_service=artifact_service,
    )
    router = FilesRouterGroup(application, quart_app)
    await router.initialize()
    return quart_app.test_client(), artifact_service


@pytest.mark.parametrize(
    'route,filename,status,message',
    [
        ('images', None, 200, 'No image file provided'),
        ('images', 'invalid/name.png', 200, 'File name contains invalid characters'),
        ('images', 'noext', 200, 'Invalid image file: no file extension'),
        ('images', 'file.txt', 200, 'Invalid image format.'),
        ('documents', None, 400, 'No file provided in request'),
        ('documents', 'invalid/name.pdf', 400, 'File name contains invalid characters'),
        ('documents', 'invalid/name', 400, 'File name contains invalid characters'),
    ],
)
async def test_invalid_upload_rejected_before_import(upload_client, route, filename, status, message):
    client, service = upload_client
    files = {'file': FileStorage(io.BytesIO(b'x'), filename=filename)} if filename else None
    response = await client.post('/api/v1/files/' + route, headers=_HEADERS, files=files)
    payload = await response.get_json()
    assert response.status_code == status and payload['code'] == 400
    assert payload['msg'].startswith(message)
    service.create_legacy_upload.assert_not_awaited()


@pytest.mark.parametrize('declared', [True, False])
@pytest.mark.parametrize('route,status', [('images', 200), ('documents', 400)])
async def test_oversized_upload_rejected_even_without_content_length(
    upload_client, monkeypatch, route, status, declared
):
    client, service = upload_client
    monkeypatch.setattr(group, 'MAX_FILE_SIZE', 4)
    if not declared:
        monkeypatch.setattr(quart.Request, 'content_length', property(lambda _: None))
    response = await client.post(
        '/api/v1/files/' + route,
        headers=_HEADERS,
        files={'file': FileStorage(io.BytesIO(b'12345'), filename='receipt.jpg')},
    )
    payload = await response.get_json()
    assert response.status_code == status and payload['code'] == 400
    assert 'size exceeds 10MB limit' in payload['msg']
    service.create_legacy_upload.assert_not_awaited()


@pytest.mark.parametrize('route', ['images', 'documents'])
async def test_storage_status_survives_upload_boundary(upload_client, route):
    client, service = upload_client
    service.create_legacy_upload.side_effect = ArtifactError('artifact_too_large', 'Artifact exceeds limit.', 413)
    response = await client.post(
        '/api/v1/files/' + route, headers=_HEADERS, files={'file': FileStorage(io.BytesIO(b'x'), filename='a.png')}
    )
    assert response.status_code == 413
    assert (await response.get_json())['code'] == 'artifact_too_large'
    service.create_legacy_upload.assert_awaited_once()


@pytest.mark.parametrize('persistent', [True, False])
@pytest.mark.parametrize(
    'route,filename,field,owner_type,suffix,mime',
    [
        ('images', 'photo.JpG', 'file_key', 'upload_image', '.jpg', 'image/jpeg'),
        ('documents', 'report.PDF', 'file_id', 'upload_document', '.PDF', 'application/pdf'),
        ('documents', 'noext', 'file_id', 'upload_document', '', 'application/octet-stream'),
    ],
)
async def test_scoped_upload_uses_route_contract(
    upload_client, persistent, route, filename, field, owner_type, suffix, mime
):
    client, service = upload_client
    expected = {field: 'scoped-key'}
    if persistent:
        expected['artifact_id'] = 'art_test'
    else:
        service.create_legacy_upload.return_value = {'file_key': 'scoped-key', 'artifact': None}
    response = await client.post(
        '/api/v1/files/' + route,
        headers=_HEADERS,
        files={'file': FileStorage(stream=io.BytesIO(b'document bytes'), filename=filename)},
    )
    assert response.status_code == 200
    assert (await response.get_json())['data'] == expected
    service.create_legacy_upload.assert_awaited_once()
    context = service.create_legacy_upload.await_args.args[0]
    assert isinstance(context, RequestContext)
    assert context.instance_uuid == 'instance-test'
    assert context.workspace_uuid == '00000000-0000-0000-0000-00000000000a'
    assert context.placement_generation == 3
    assert context.account_uuid == 'account-test'
    kwargs = service.create_legacy_upload.await_args.kwargs
    assert kwargs['owner_type'] == owner_type
    assert kwargs['owner'] == 'account:account-test'
    assert kwargs['key'][36:] == suffix
    assert kwargs['filename'] == filename and kwargs['mime_type'] == mime
    assert kwargs['value'] == b'document bytes'
