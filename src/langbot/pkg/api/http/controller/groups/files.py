from __future__ import annotations

from contextlib import asynccontextmanager

import quart
import mimetypes
import uuid
import asyncio

from .....platform.adapters.websocket.media import DashboardDocuments, inline_upload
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
    commit = None
    try:
        yield admission
        admission.require_listener()
        async with ap.persistence_mgr.tenant_uow(context.workspace_uuid):
            if assets:
                await ap.artifact_service.handoff_document_uploads(context, handoff, assets)
            for key in documents.keys() - assets.keys():
                await ap.artifact_service.consume_document_upload(context, key, owner)
            # Cancellation during storage I/O must roll the whole batch back.
            admission.require_listener()
            commit = ap.persistence_mgr.create_after_commit_gate()
    finally:
        admission.finish(commit)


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
        async def upload_image(request_context: RequestContext):
            return await self._upload(request_context, image=True)

        @self.route(
            '/documents',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def upload_document(request_context: RequestContext):
            return await self._upload(request_context, image=False)

    async def _upload(self, context: RequestContext, *, image: bool) -> quart.Response | tuple[quart.Response, int]:
        # Image validation historically returns code 400 inside HTTP 200.
        if image:
            status, field, owner_type = 200, 'file_key', 'upload_image'
            missing = 'No image file provided'
            too_large = 'Image size exceeds 10MB limit.'
        else:
            status, field, owner_type = 400, 'file_id', 'upload_document'
            missing = 'No file provided in request'
            too_large = 'File size exceeds 10MB limit. Please split large files into smaller parts.'

        limit = group.MAX_FILE_SIZE
        if (quart.request.content_length or 0) > limit:
            return self.http_status(status, 400, too_large)
        file = (await quart.request.files).get('file')
        if file is None:
            return self.http_status(status, 400, missing)

        # Multipart bodies may have no declared length. Read at most one byte past the limit.
        content = await asyncio.to_thread(file.stream.read, limit + 1)
        if len(content) > limit:
            return self.http_status(status, 400, too_large)

        name, dot, extension = file.filename.rpartition('.')
        if image:
            if not dot:
                return self.fail(400, 'Invalid image file: no file extension')
            extension = extension.lower()
            allowed = {'jpg', 'jpeg', 'png', 'gif', 'webp'}
            if extension not in allowed:
                return self.fail(400, f'Invalid image format. Allowed formats: {", ".join(allowed)}')

        stem = name if dot else file.filename
        if '/' in stem or '\\' in stem:
            return self.http_status(status, 400, 'File name contains invalid characters')
        key = str(uuid.uuid4())
        if dot and extension:
            key += '.' + extension
        try:
            uploaded = await self.ap.artifact_service.create_legacy_upload(
                context,
                owner_type=owner_type,
                owner=_storage_owner(context),
                key=key,
                value=content,
                filename=file.filename,
                mime_type=mimetypes.guess_type(file.filename)[0] or 'application/octet-stream',
            )
        except ArtifactError as exc:
            return self.http_status(exc.status_code, exc.error_code, str(exc))

        data = {field: uploaded['file_key']}
        if uploaded['artifact'] is not None:
            data['artifact_id'] = uploaded['artifact']['id']
        return self.success(data=data)
