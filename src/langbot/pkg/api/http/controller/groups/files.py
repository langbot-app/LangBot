from __future__ import annotations

from contextlib import asynccontextmanager

import quart
import mimetypes
import uuid
import asyncio

import quart.datastructures

from .....platform.adapters.websocket.media import inline_upload
from .....storage.artifacts import ArtifactError, MAX_ARTIFACT_BYTES
from ...authz import Permission, require_permission
from ...context import RequestContext
from .. import group


# Media URLs can contain user-supplied bytes. Only render passive media inline;
# active or unrecognized types remain downloadable without executing on this origin.
_INLINE_MEDIA_TYPES = frozenset(
    {
        'image/jpeg',
        'image/png',
        'image/gif',
        'image/webp',
        'image/avif',
        'audio/mpeg',
        'audio/wav',
        'audio/x-wav',
        'audio/ogg',
        'audio/webm',
        'audio/mp4',
        'video/mp4',
        'video/webm',
        'video/ogg',
    }
)


def _storage_owner(context: RequestContext) -> str:
    if context.principal.account_uuid:
        return f'account:{context.principal.account_uuid}'
    if context.principal.api_key_uuid:
        return f'api-key:{context.principal.api_key_uuid}'
    return f'principal:{context.principal.principal_type.value}'


class DashboardDocuments:
    """Every consumed upload needs acceptance, even when all bytes are inline."""

    def __init__(self):
        self.uploads = {}
        self.accepted = asyncio.get_running_loop().create_future()


@asynccontextmanager
async def dashboard_document_uploads(ap, context: RequestContext, chain: list[dict]):
    """Resolve dashboard File and Voice uploads under the revalidated sender.

    Leave images and legacy upload_image components to the WebSocket transport.
    The adapter copies the chain into browser history without inline bytes.
    """
    documents = {}
    for index, part in enumerate(chain):
        key = part.get('path')
        if (
            part.get('type') in ('File', 'Voice')
            and key
            and ap.storage_mgr.is_scoped_object_key(key, expected_owner_type='upload_document')
        ):
            documents.setdefault(key, []).append((index, part))

    if not documents:
        yield None
        return

    require_permission(context, Permission.RESOURCE_MANAGE)
    owner = _storage_owner(context)
    storage = ap.storage_mgr
    for key in documents:
        storage.require_scoped_object_key(context, key, expected_owner_type='upload_document', expected_owner=owner)

    # Keep the trusted links out of the wire format, including browser history.
    admission = DashboardDocuments()
    assets = {}
    keys = [key for key, parts in documents.items() if any(part['type'] == 'File' for _, part in parts)]
    if keys and storage.persistent_content:
        from .....agent.runner.dashboard_inputs import DashboardUpload

        require_permission(context, Permission.RESOURCE_VIEW)
        handoff = 'dashboard:' + uuid.uuid4().hex
        for key, item in (await ap.artifact_service.document_uploads(context, keys)).items():
            if item['size'] > min(storage._object_read_limit(), MAX_ARTIFACT_BYTES):
                raise ArtifactError('artifact_too_large', 'Artifact exceeds the size limit.', 413)
            upload = DashboardUpload(
                context, item['id'], item['name'], item['mime_type'], item['size'], item['digest'], handoff
            )
            assets[key] = upload.artifact_id
            for index, part in documents[key]:
                if part['type'] == 'File':
                    admission.uploads[index] = upload
                    part.clear()
                    part.update(type='File', name=upload.name, size=upload.size, path='')

    for key, parts in documents.items():
        inline = [part for index, part in parts if index not in admission.uploads]
        if inline:
            await inline_upload(storage, context, key, inline, owner_type='upload_document')

    # Dispatch must reserve a listener first. Only a successful commit may wake it.
    accepted = False
    try:
        yield admission
        async with ap.persistence_mgr.tenant_uow(context.workspace_uuid):
            if assets:
                await ap.artifact_service.handoff_document_uploads(context, handoff, assets)
            for key in documents.keys() - assets.keys():
                await ap.artifact_service.consume_document_upload(context, key, owner)
        accepted = True
    finally:
        admission.accepted.set_result(accepted)


@group.group_class('files', '/api/v1/files')
class FilesRouterGroup(group.RouterGroup):
    async def initialize(self) -> None:
        @self.route(
            '/image/<path:image_key>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(image_key: str, request_context: RequestContext) -> quart.Response:
            image_bytes = await self.ap.storage_mgr.resolve_public_object(
                image_key,
                expected_owner_type='upload_image',
            )
            if image_bytes is None:
                image_bytes = await self.ap.storage_mgr.resolve_public_object(
                    image_key,
                    expected_owner_type='bot_log',
                )
            if image_bytes is None:
                return quart.Response(status=404)
            mime_type = mimetypes.guess_type(image_key)[0]
            if mime_type is None:
                mime_type = 'image/jpeg'

            return quart.Response(image_bytes, mimetype=mime_type)

        @self.route(
            '/media/<filename>',
            methods=['GET'],
            auth_type=group.AuthType.NONE,
        )
        async def get_media_file(filename: str) -> quart.Response:
            media = await self.ap.storage_mgr.media_cache.get_media(filename)
            if media is None:
                return quart.Response('Media not found or expired', status=404)
            media_bytes, mime_type = media
            headers = {
                'Cache-Control': 'public, max-age=2592000, immutable',
                'X-Content-Type-Options': 'nosniff',
                'Content-Security-Policy': 'sandbox',
            }
            if mime_type not in _INLINE_MEDIA_TYPES:
                mime_type = 'application/octet-stream'
                headers['Content-Disposition'] = 'attachment'
            return quart.Response(media_bytes, mimetype=mime_type, headers=headers)

        @self.route(
            '/images',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def upload_image(request_context: RequestContext) -> quart.Response:
            request = quart.request

            # Check file size limit before reading the file
            content_length = request.content_length
            if content_length and content_length > group.MAX_FILE_SIZE:
                return self.fail(400, 'Image size exceeds 10MB limit.')

            # get file bytes from 'file'
            files = await request.files
            if 'file' not in files:
                return self.fail(400, 'No image file provided')

            file = files['file']
            assert isinstance(file, quart.datastructures.FileStorage)

            file_bytes = await asyncio.to_thread(file.stream.read)

            # Double-check actual file size after reading
            if len(file_bytes) > group.MAX_FILE_SIZE:
                return self.fail(400, 'Image size exceeds 10MB limit.')

            # Validate image file extension
            allowed_extensions = {'jpg', 'jpeg', 'png', 'gif', 'webp'}
            if '.' in file.filename:
                file_name, extension = file.filename.rsplit('.', 1)
                extension = extension.lower()
            else:
                return self.fail(400, 'Invalid image file: no file extension')

            if extension not in allowed_extensions:
                return self.fail(400, f'Invalid image format. Allowed formats: {", ".join(allowed_extensions)}')

            # check if file name contains '/' or '\'
            if '/' in file_name or '\\' in file_name:
                return self.fail(400, 'File name contains invalid characters')

            logical_key = f'{uuid.uuid4()}.{extension}'

            # save file to storage
            try:
                uploaded = await self.ap.artifact_service.create_legacy_upload(
                    request_context,
                    owner_type='upload_image',
                    owner=_storage_owner(request_context),
                    key=logical_key,
                    value=file_bytes,
                    filename=file.filename,
                    mime_type=mimetypes.guess_type(file.filename)[0] or 'application/octet-stream',
                )
            except ArtifactError as exc:
                return self.http_status(exc.status_code, exc.error_code, str(exc))
            return self.success(
                data={
                    'file_key': uploaded['file_key'],
                    **({'artifact_id': uploaded['artifact']['id']} if uploaded['artifact'] is not None else {}),
                }
            )

        @self.route(
            '/documents',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def upload_document(request_context: RequestContext) -> quart.Response:
            request = quart.request

            # Check file size limit before reading the file
            content_length = request.content_length
            if content_length and content_length > group.MAX_FILE_SIZE:
                return self.http_status(
                    400, 400, 'File size exceeds 10MB limit. Please split large files into smaller parts.'
                )

            # get file bytes from 'file'
            files = await request.files
            if 'file' not in files:
                return self.http_status(400, 400, 'No file provided in request')

            file = files['file']
            assert isinstance(file, quart.datastructures.FileStorage)

            file_bytes = await asyncio.to_thread(file.stream.read)

            # Double-check actual file size after reading
            if len(file_bytes) > group.MAX_FILE_SIZE:
                return self.http_status(
                    400, 400, 'File size exceeds 10MB limit. Please split large files into smaller parts.'
                )

            # Split filename and extension properly
            if '.' in file.filename:
                file_name, extension = file.filename.rsplit('.', 1)
            else:
                file_name = file.filename
                extension = ''

            # check if file name contains '/' or '\'
            if '/' in file_name or '\\' in file_name:
                return self.http_status(400, 400, 'File name contains invalid characters')

            logical_key = str(uuid.uuid4())
            if extension:
                logical_key += '.' + extension

            # save file to storage
            try:
                uploaded = await self.ap.artifact_service.create_legacy_upload(
                    request_context,
                    owner_type='upload_document',
                    owner=_storage_owner(request_context),
                    key=logical_key,
                    value=file_bytes,
                    filename=file.filename,
                    mime_type=mimetypes.guess_type(file.filename)[0] or 'application/octet-stream',
                )
            except ArtifactError as exc:
                return self.http_status(exc.status_code, exc.error_code, str(exc))
            return self.success(
                data={
                    'file_id': uploaded['file_key'],
                    **({'artifact_id': uploaded['artifact']['id']} if uploaded['artifact'] is not None else {}),
                }
            )
