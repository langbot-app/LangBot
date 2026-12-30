"""Authorized assets over ContentStore, independent of execution caches."""

from __future__ import annotations

import datetime as dt
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, replace
import hashlib
import json
import mimetypes
import posixpath
import re
import secrets
import uuid

import sqlalchemy as sa

from ..api.application.contracts import ApplicationAPIException
from ..api.authz import Permission, PermissionDeniedError, permissions_for_role, require_permission
from ..api.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from ..entity.persistence.artifact import Artifact, ArtifactReference
from ..entity.persistence.content import ContentAlias, ContentObject
from ..entity.persistence.skill import SkillVersion
from ..entity.persistence.plugin import PluginSetting
from ..entity.persistence.agent_run import AgentRun
from ..entity.persistence.apikey import ApiKey
from ..persistence.dialect import lock_rows_for_write, resolve_dialect_name
from ..persistence.sqlite_artifact_blob import SQLITE_LARGE_UPLOAD_BYTES
from ..utils.bounded_executor import run_blocking_atomic
from .artifact_references import (
    DEFAULT_TTL_SECONDS,
    InputHold,
    KNOWLEDGE_IMAGE,
    RETIRED_IMAGE,
    MAX_INPUT_FILES,
    READ_LEASE_SECONDS,
    consume_aliases,
    durable_references,
    expire_unheld,
    lock_referenced_artifacts,
    utc_now as _now,
)
from .artifacts_upload import PreparedArtifactUpload
from .scope import read_scoped_metadata

MAX_ARTIFACT_BYTES = 10 * 1024 * 1024
MAX_PLUGIN_ARTIFACT_BYTES = 256 * 1024
# Leave transport envelope and authenticated routing metadata room below the 1 MiB frame limit.
MAX_PLUGIN_CONTENT_RESPONSE_BYTES = 768 * 1024
MAX_TTL_SECONDS = 7 * DEFAULT_TTL_SECONDS
READ_TIMEOUT_SECONDS = 60
_LOCK_BATCH_SIZE = 500
_TASK_FILE_GRANTS = frozenset(('artifact.read', 'artifact.retain'))
_DELEGATION_FILE_GRANTS = _TASK_FILE_GRANTS | {
    'agent.delegation.submit',
    'agent.delegation.receipt',
    'artifact.get',
    'artifact.release',
}


@dataclass(frozen=True, slots=True)
class DelegationPublication:
    """A private Run may publish selected files only to its delegating installation."""

    run_id: str
    sender: RequestContext


class ArtifactError(Exception):
    def __init__(self, error_code: str, message: str, status_code: int):
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


class InputBindingDenied(PermissionError):
    """An explicit task input was refused during selection or binding."""


@contextmanager
def input_binding():
    """Classify known input denials locally. Preserve unrelated storage failures."""
    try:
        yield
    except (PermissionError, FileNotFoundError, PermissionDeniedError, ArtifactError, ApplicationAPIException) as exc:
        if isinstance(exc, OSError) and exc.errno is not None:
            raise
        if isinstance(exc, ArtifactError) and exc.error_code not in {
            'artifact_expired',
            'artifact_principal_not_supported',
            'artifact_publish_not_authorized',
            'artifact_run_not_active',
        }:
            raise
        if isinstance(exc, ApplicationAPIException) and exc.error.code not in {'permission_denied', 'not_found'}:
            raise
        raise InputBindingDenied('Task input unavailable') from exc


def _asset_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'art_[a-f0-9]{32}', value):
        raise FileNotFoundError('Resource not found')
    return value


def _validate_input_ids(ids):
    if (
        not isinstance(ids, list)
        or len(ids) > MAX_INPUT_FILES
        or any(not isinstance(key, str) or not key for key in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError(f'artifact_ids must contain at most {MAX_INPUT_FILES} unique Artifact IDs')
    return tuple(ids)


class ArtifactService:
    def __init__(self, ap):
        self.ap = ap

    @property
    def content(self):
        return self.ap.storage_mgr.content_store

    async def _principal(self, context, *, write=False, operation=None):
        if not isinstance(context, RequestContext):
            raise ArtifactError(
                'artifact_principal_not_supported', 'Artifact operations require an account or API key', 403
            )
        principal = context.principal
        owner_id = None
        if principal.principal_type == PrincipalType.ACCOUNT:
            owner_id = principal.account_uuid
        elif principal.principal_type == PrincipalType.API_KEY:
            owner_id = principal.api_key_uuid
        elif principal.principal_type == PrincipalType.PLUGIN:
            from ..api.application.plugin_permissions import load_installation, effective_grants

            owner_id = principal.installation_uuid
            required = {operation} if isinstance(operation, str) else operation
            if not owner_id or not required or not required.issubset(context.allowed_operation_ids or ()):
                raise PermissionDeniedError('Permission denied')
            installation = await load_installation(self.ap, context.workspace_uuid, owner_id)
            if (
                not installation.enabled
                or installation.tombstoned_at
                or not required.issubset(effective_grants(self.ap, installation)['workspace_operations'])
            ):
                raise PermissionDeniedError('Permission denied')
        if not owner_id:
            raise ArtifactError(
                'artifact_principal_not_supported', 'Artifact operations require an account or API key', 403
            )
        require_permission(context, Permission.RESOURCE_MANAGE if write else Permission.RESOURCE_VIEW)
        if principal.principal_type == PrincipalType.PLUGIN and principal.run_id:
            async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
                await self._require_run_lease(uow, context, principal.run_id)
        return principal.principal_type.value, owner_id

    async def _authorize(self, context, *, write=False, operation=None):
        owner = await self._principal(context, write=write, operation=operation)
        await self.content._validate(context)
        return owner

    async def resolve_owner(self, execution, kind, identity):
        """Rebuild only the identity. Current membership or API key scopes supply permissions."""
        principal = PrincipalContext(
            PrincipalType(kind),
            account_uuid=identity if kind == 'account' else None,
            api_key_uuid=identity if kind == 'api_key' else None,
        )
        request = RequestContext(
            instance_uuid=execution.instance_uuid,
            placement_generation=execution.placement_generation,
            request_id=str(uuid.uuid4()),
            auth_type='artifact_owner',
            principal=principal,
            workspace=WorkspaceContext(execution.workspace_uuid, None, None, frozenset()),
        )
        return await self.resolve_manager_context(execution, request)

    async def resolve_manager_context(self, execution_context, manager_context: RequestContext) -> RequestContext:
        if (
            not isinstance(execution_context, (ExecutionContext, RequestContext))
            or not isinstance(manager_context, RequestContext)
            or (manager_context.instance_uuid, manager_context.workspace_uuid, manager_context.placement_generation)
            != (
                execution_context.instance_uuid,
                execution_context.workspace_uuid,
                execution_context.placement_generation,
            )
        ):
            raise ArtifactError('artifact_publish_not_authorized', 'Artifact publication is not authorized', 403)
        await self.content._validate(execution_context)
        principal = manager_context.principal
        if principal.principal_type == PrincipalType.ACCOUNT and principal.account_uuid:
            account = await self.ap.user_service.get_user_by_uuid(principal.account_uuid)
            if account is None or account.status != 'active':
                raise ArtifactError('artifact_publish_not_authorized', 'Artifact publication is not authorized', 403)
            access = await self.ap.workspace_collaboration_service.resolve_account_workspace(
                principal.account_uuid,
                manager_context.workspace_uuid,
            )
            workspace = replace(
                manager_context.workspace,
                membership_uuid=access.membership.uuid,
                role=access.membership.role,
                membership_revision=access.membership.projection_revision,
                permissions=permissions_for_role(access.membership.role),
            )
        elif principal.principal_type == PrincipalType.API_KEY and principal.api_key_uuid:
            try:
                if str(uuid.UUID(principal.api_key_uuid)) != principal.api_key_uuid:
                    raise ValueError('Not a named API key')
            except (ValueError, AttributeError):
                raise ArtifactError('artifact_publish_not_authorized', 'Artifact publication is not authorized', 403)
            async with self.ap.persistence_mgr.tenant_uow(manager_context.workspace_uuid) as uow:
                key = (
                    (
                        await uow.execute(
                            sa.select(ApiKey.__table__).where(
                                ApiKey.workspace_uuid == manager_context.workspace_uuid,
                                ApiKey.uuid == principal.api_key_uuid,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
            if (
                key is None
                or key['status'] != 'active'
                or (key['expires_at'] is not None and key['expires_at'] <= _now())
            ):
                raise ArtifactError('artifact_publish_not_authorized', 'Artifact publication is not authorized', 403)
            workspace = replace(
                manager_context.workspace, permissions=frozenset(key['scopes']), role=None, membership_uuid=None
            )
        else:
            raise ArtifactError('artifact_publish_not_authorized', 'Artifact publication is not authorized', 403)
        resolved = replace(manager_context, workspace=workspace)
        require_permission(resolved, Permission.RESOURCE_VIEW)
        require_permission(resolved, Permission.RESOURCE_MANAGE)
        return resolved

    @staticmethod
    def _scope(context, artifact_id):
        return Artifact.workspace_uuid == context.workspace_uuid, Artifact.id == _asset_id(artifact_id)

    @staticmethod
    def _live_run(workspace, run_id):
        # Connection checkout may outlast a short lease. Bind the timestamp
        # at execution, once for both host and claimed-runtime grants.
        now = sa.bindparam(None, callable_=_now, type_=sa.DateTime())
        return sa.exists(
            sa.select(AgentRun.run_id).where(
                AgentRun.workspace_id == workspace,
                AgentRun.run_id == run_id,
                sa.or_(
                    sa.and_(
                        AgentRun.status == 'running',
                        AgentRun.execution_owner_id.is_not(None),
                        AgentRun.execution_lease_expires_at > now,
                    ),
                    sa.and_(
                        AgentRun.status.in_(['running', 'claimed']),
                        AgentRun.claimed_by_runtime_id.is_not(None),
                        AgentRun.claim_token.is_not(None),
                        AgentRun.claim_lease_expires_at > now,
                    ),
                ),
            )
        )

    async def _origin_is_active(self, uow, row):
        return row['owner_type'] in {'run_output', 'run_skill'} and bool(
            await uow.session.scalar(
                sa.select(self._live_run(row['workspace_uuid'], row['owner_id'])),
            )
        )

    @staticmethod
    def _owner_condition(owner, public):
        owned = sa.and_(Artifact.owner_type == owner[0], Artifact.owner_id == owner[1])
        if not public:
            return owned
        return sa.or_(
            owned,
            sa.and_(
                Artifact.owner_type == 'run_output', Artifact.manager_type == owner[0], Artifact.manager_id == owner[1]
            ),
        )

    @staticmethod
    def _input_pin(workspace, run_id):
        return sa.exists(
            sa.select(ArtifactReference.artifact_id).where(
                ArtifactReference.workspace_uuid == workspace,
                ArtifactReference.artifact_id == Artifact.id,
                ArtifactReference.holder_type == 'run_input',
                ArtifactReference.holder_id == run_id,
            )
        )

    async def _row(
        self,
        uow,
        context,
        artifact_id,
        owner=None,
        *,
        lock=False,
        live=True,
        public=False,
        run_read=False,
        business_holder=None,
    ):
        conditions = self._scope(context, artifact_id)
        if owner is not None:
            conditions += (self._owner_condition(owner, public),)
        if business_holder is not None:
            holder_type, holder_id = business_holder
            conditions += (
                sa.exists(
                    sa.select(ArtifactReference.artifact_id).where(
                        ArtifactReference.workspace_uuid == context.workspace_uuid,
                        ArtifactReference.artifact_id == artifact_id,
                        ArtifactReference.holder_type == holder_type,
                        ArtifactReference.holder_id == holder_id,
                        ArtifactReference.expires_at.is_(None),
                    )
                ),
            )
        if lock:
            await lock_rows_for_write(uow, Artifact, *conditions)
        statement = sa.select(Artifact.__table__).where(*conditions)
        row = (await uow.execute(statement)).mappings().first()
        if row is None:
            raise FileNotFoundError('Resource not found')
        if live:
            await self._check_live(uow, context, row, run_read)
        if business_holder is not None:
            await self._require_business_file(uow, context, artifact_id, *business_holder)
        return row

    async def _check_live(self, uow, context, row, run_read, *, bound=False, origin_active=None):
        """Apply the same lifecycle checks to single and batch authorization."""
        if row['deleted_at'] is not None:
            raise FileNotFoundError('Resource not found')
        if row['owner_type'] == 'run_skill':
            version = (
                await uow.execute(
                    sa.select(SkillVersion.name).where(
                        SkillVersion.uuid == row['source_version_id'],
                        SkillVersion.workspace_uuid == context.workspace_uuid,
                    )
                )
            ).first()
            if version is None:
                raise FileNotFoundError('Resource not found')
            await self._require_skill_run(uow, context, version.name, row['source_revision'])
        if run_read:
            if origin_active is None:
                origin_active = await self._origin_is_active(uow, row)
            if not origin_active:
                raise ArtifactError('artifact_run_not_active', 'Artifact access requires an active run lease', 403)
        if not (bound or run_read) and row['expires_at'] is not None and row['expires_at'] <= _now():
            raise ArtifactError('artifact_expired', 'Artifact has expired', 410)

    async def _lock_artifacts(self, uow, *conditions):
        """Acquire deterministic write locks across SQLite and PostgreSQL.

        PostgreSQL ``UPDATE ... WHERE id IN (...)`` has no guaranteed row lock
        order; ``SELECT ... ORDER BY id FOR UPDATE`` locks every matching row
        in canonical ``Artifact.id`` order in one round trip. SQLite acquires a
        database-wide write reservation via ``lock_rows_for_write``.
        """
        try:
            is_postgresql = resolve_dialect_name(getattr(self.ap, 'persistence_mgr', uow)) == 'postgresql'
        except ValueError:
            is_postgresql = False
        if is_postgresql:
            await uow.execute(sa.select(Artifact.id).where(*conditions).order_by(Artifact.id).with_for_update())
            return
        await lock_rows_for_write(uow, Artifact, *conditions)

    async def _rows(self, uow, context, artifact_ids, owner, *, lock=False, binding_run=None):
        """Load the whole selection before checking liveness in request order.

        Binding admits account-owned and explicitly published assets. An output
        can only be accessed through the exact run that created it.
        """
        artifact_ids = [_asset_id(key) for key in artifact_ids]
        if not artifact_ids:
            return {}
        workspace = context.workspace_uuid
        conditions = (
            Artifact.workspace_uuid == workspace,
            Artifact.id.in_(artifact_ids),
            self._owner_condition(owner, public=owner[0] != 'run_output'),
        )
        if lock or binding_run is not None:
            await self._lock_artifacts(uow, *conditions)
        statement = sa.select(Artifact.__table__).where(*conditions)
        if binding_run is not None:
            statement = statement.add_columns(
                self._live_run(workspace, binding_run).label('run_live'),
                self._input_pin(workspace, binding_run).label('already_bound'),
            )
        rows = {row['id']: row for row in (await uow.execute(statement)).mappings().all()}
        if len(rows) != len(artifact_ids):
            raise FileNotFoundError('Resource not found')
        output = owner[0] == 'run_output'
        active = None
        if output:
            active = bool(await uow.session.scalar(sa.select(self._live_run(workspace, owner[1]))))
        for key in artifact_ids:
            if rows[key]['source_version_id'] is not None:
                raise PermissionDeniedError('Permission denied')
            await self._check_live(uow, context, rows[key], output, origin_active=active)
        return rows

    @staticmethod
    def _public(row):
        def timestamp(value):
            return value.replace(tzinfo=dt.timezone.utc).isoformat() if value is not None else None

        return {
            'id': row['id'],
            'name': row['name'],
            'mime_type': row['mime_type'],
            'size': row['size'],
            'digest': row['digest'],
            'source': (
                'skill_resource'
                if row['source_version_id']
                else {'run': 'input_attachment', 'run_output': 'tool_output'}.get(row['owner_type'], 'upload')
            ),
            'lifecycle': 'persistent' if row['expires_at'] is None else 'temporary',
            'created_at': timestamp(row['created_at']),
            'expires_at': timestamp(row['expires_at']),
        }

    async def prepare_upload(self, stream) -> bytes | PreparedArtifactUpload | None:
        """Measure the completed multipart spool before opening any write transaction."""
        if self.content.supports_streamed_artifacts():
            return await run_blocking_atomic(PreparedArtifactUpload.from_stream, stream, MAX_ARTIFACT_BYTES)
        return await asyncio.to_thread(stream.read, MAX_ARTIFACT_BYTES + 1)

    async def create(
        self,
        context,
        filename: str,
        content: bytes | PreparedArtifactUpload,
        mime_type: str = 'application/octet-stream',
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        *,
        knowledge_image: bool = False,
    ) -> dict:
        # As with legacy uploads, ContentStore.put checks placement inside the write transaction.
        owner = await self._principal(context, write=True, operation='artifact.create')
        if (
            owner[0] == 'plugin'
            and isinstance(content, (bytes, PreparedArtifactUpload))
            and len(content) > MAX_PLUGIN_ARTIFACT_BYTES
        ):
            raise ArtifactError('artifact_too_large', 'Artifact exceeds the size limit.', 413)
        return await self._create_owned(
            context, owner, filename, content, mime_type, ttl_seconds, knowledge_image=knowledge_image
        )

    async def create_legacy_upload(
        self,
        context,
        *,
        owner_type,
        owner,
        key,
        value,
        filename=None,
        mime_type='application/octet-stream',
    ):
        """Keep legacy scoped handles while persistent uploads share the Artifact byte owner."""
        # Both save_scoped and ContentStore.put validate placement at the write.
        principal = await self._principal(context, write=True)
        expected_owner = ('account:' if principal[0] == 'account' else 'api-key:') + principal[1]
        if owner_type not in {'upload_image', 'upload_document'} or owner != expected_owner:
            raise PermissionDeniedError('Permission denied')
        storage = self.ap.storage_mgr
        metadata_name = filename or key
        if isinstance(metadata_name, str) and len(metadata_name) > 255:
            # Legacy routes stored UUID keys and did not constrain display-name length.
            # Preserve valid extensions/MIME without weakening ordinary Artifact validation.
            if any(c in metadata_name for c in '/\\') or any(ord(c) < 32 or ord(c) == 127 for c in metadata_name):
                raise ValueError('Invalid artifact filename')
            # Routes already supply an opaque UUID key with the original extension.
            metadata_name = key
            if isinstance(metadata_name, str) and len(metadata_name) > 255:
                # Legacy document extensions were unbounded too; MIME is stored separately.
                metadata_name = 'upload-' + hashlib.sha256(metadata_name.encode('utf-8')).hexdigest()
        if not storage.persistent_content:
            file_key = await storage.save_scoped(
                context,
                owner_type=owner_type,
                owner=owner,
                key=key,
                value=value,
            )
            if owner_type == 'upload_document' and not key.lower().endswith('.zip'):
                # The opaque legacy key does not contain the uploaded name.
                metadata_key = storage.scoped_object_key(
                    context, owner_type=owner_type, owner=owner, key=file_key + '.name'
                )
                try:
                    await storage.save_scoped(
                        context,
                        owner_type=owner_type,
                        owner=owner,
                        key=file_key + '.name',
                        value=metadata_name.encode(),
                    )
                except BaseException:
                    for object_key in (file_key, metadata_key):
                        await storage.delete_scoped_object_key(context, object_key, expected_owner_type=owner_type)
                    raise
            return {'artifact': None, 'file_key': file_key}
        # Legacy aliases are still read through StorageMgr's configured bound. Never persist
        # a successful upload that its compatibility handle cannot subsequently read.
        if isinstance(value, bytes) and len(value) > min(storage._object_read_limit(), MAX_ARTIFACT_BYTES):
            raise ArtifactError('artifact_too_large', 'Artifact exceeds the size limit.', 413)
        file_key = storage.scoped_object_key(context, owner_type=owner_type, owner=owner, key=key)
        if len(file_key) > 255:
            raise ValueError('Invalid artifact reference')
        # Keep the upload uncommitted until the alias and its response are ready.
        # Cancellation at the inner return must still roll back the whole upload.
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid):
            metadata = await self._create_owned(
                context,
                principal,
                metadata_name,
                value,
                mime_type,
                DEFAULT_TTL_SECONDS,
                legacy_alias=file_key,
            )
            return {'artifact': metadata, 'file_key': file_key}

    async def document_uploads(self, context: RequestContext, keys: list[str]) -> dict[str, dict]:
        """Resolve scoped document handles for dashboard and knowledge admission.

        Only an old document object without an asset pin may fall back to a
        direct byte read. Reject dangling, replaced or unauthorized targets.
        """
        if not keys:
            return {}
        if len(keys) > MAX_INPUT_FILES:
            raise ValueError(f'Input binding requires at most {MAX_INPUT_FILES} unique uploads')
        workspace = context.workspace_uuid
        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            owner = await self._authorize(context, write=True)
            statement = (
                sa.select(
                    ContentAlias.key,
                    ContentObject.owner_type.label('kind'),
                    ArtifactReference.artifact_id,
                    Artifact.__table__,
                )
                .select_from(ContentAlias)
                .join(
                    ContentObject,
                    sa.and_(ContentObject.workspace_uuid == workspace, ContentObject.ref == ContentAlias.content_ref),
                )
                .outerjoin(
                    ArtifactReference,
                    sa.and_(
                        ArtifactReference.workspace_uuid == workspace,
                        ArtifactReference.holder_type == 'legacy_alias',
                        ArtifactReference.holder_id == ContentAlias.key,
                    ),
                )
                .outerjoin(
                    Artifact,
                    sa.and_(
                        Artifact.workspace_uuid == workspace,
                        Artifact.id == ArtifactReference.artifact_id,
                        Artifact.content_ref == ContentAlias.content_ref,
                        self._owner_condition(owner, public=False),
                        Artifact.source_version_id.is_(None),
                        Artifact.deleted_at.is_(None),
                        Artifact.expires_at.is_(None),
                        ArtifactReference.expires_at.is_(None),
                    ),
                )
                .where(ContentAlias.workspace_uuid == workspace, ContentAlias.key.in_(keys))
            )
            rows = (await uow.execute(statement)).mappings().all()
        if len(rows) != len(keys) or {r['key'] for r in rows} != set(keys):
            raise FileNotFoundError('Resource not found')
        result = {}
        for row in rows:
            if row['artifact_id'] is None and row['kind'] == 'upload_document':
                continue
            if not row['id'] or row['kind'] != 'artifact':
                raise FileNotFoundError('Resource not found')
            result[row['key']] = self._public(row)
        return result

    async def handoff_document_uploads(self, context: RequestContext, lease_id: str, targets: dict[str, str]):
        """Admit a dispatch only while the exact aliases from document_uploads are still held."""
        if not targets or not isinstance(lease_id, str) or not lease_id.startswith('dashboard:'):
            raise ValueError('Expected an upload handoff lease and document selection')
        targets = dict(targets)
        owner = await self._authorize(context, write=True)
        require_permission(context, Permission.RESOURCE_VIEW)
        await consume_aliases(self.ap.persistence_mgr, context.workspace_uuid, targets, lease=(lease_id, owner))

    async def artifact_for_document_upload(self, context: RequestContext, file_key: str, owner: str) -> dict:
        """Knowledge admission needs manage permission without a dashboard read grant."""
        storage = self.ap.storage_mgr
        if storage.persistent_content:
            uploads = await self.document_uploads(context, [file_key])
            if file_key in uploads:
                return uploads[file_key]
        filename = posixpath.basename(file_key)
        if not storage.persistent_content:
            name_key = storage.scoped_object_key(
                context, owner_type='upload_document', owner=owner, key=file_key + '.name'
            )
            if await storage.exists_scoped_object_key(context, name_key, expected_owner_type='upload_document'):
                filename = (
                    await storage.load_scoped_object_key(context, name_key, expected_owner_type='upload_document')
                ).decode()
        content = await storage.load_scoped_object_key(context, file_key, expected_owner_type='upload_document')
        return await self.create(
            context, filename, content, mimetypes.guess_type(filename)[0] or 'application/octet-stream'
        )

    async def consume_document_upload(self, context: RequestContext, file_key: str, owner: str) -> None:
        storage = self.ap.storage_mgr
        if storage.persistent_content:
            await storage.delete_scoped_object_key(context, file_key, expected_owner_type='upload_document')
            return
        keys = [file_key]
        if not file_key.lower().endswith('.zip'):
            keys.append(
                storage.scoped_object_key(context, owner_type='upload_document', owner=owner, key=file_key + '.name')
            )
        # Raw storage has no rollback. Wait for the document and its holder to commit.
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid):
            for key in keys:
                if await storage.exists_scoped_object_key(context, key, expected_owner_type='upload_document'):
                    self.content.delete_after_transaction(storage.storage_provider, key, committed=True)

    async def create_skill_resource(
        self,
        context,
        skill_name: str,
        revision: str,
        path: str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> dict:
        """Register a caller-private reference, never upload or copy package bytes."""
        owner = await self._authorize(context, write=True)
        require_permission(context, Permission.RESOURCE_VIEW)
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_TTL_SECONDS:
            raise ValueError('Artifact TTL must be between 1 and 604800 seconds')
        source = await self.ap.skill_repository.resolve_artifact_resource(
            context,
            skill_name,
            path,
            expected_revision=revision,
        )
        return await self._create_skill_resource_owned(context, owner, source, ttl_seconds)

    @staticmethod
    def _skill_source(row):
        return {
            'version_id': row['source_version_id'],
            'revision': row['source_revision'],
            'path': row['source_path'],
            'content_ref': row['content_ref'],
            'digest': row['digest'],
            'size': row['size'],
            'mime_type': row['mime_type'],
            'name': row['name'],
        }

    async def _create_skill_resource_owned(self, context, owner, source, ttl_seconds=DEFAULT_TTL_SECONDS):
        identity = '\0'.join((context.workspace_uuid, *owner, source['version_id'], source['path']))
        artifact_id = 'art_' + hashlib.sha256(identity.encode()).hexdigest()[:32]
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            # Serialize registration against version deletion before creating the FK pin.
            scope = (
                SkillVersion.uuid == source['version_id'],
                SkillVersion.workspace_uuid == context.workspace_uuid,
                SkillVersion.instance_uuid == context.instance_uuid,
                SkillVersion.content_ref == source['content_ref'],
                SkillVersion.revision == source['revision'],
            )
            changed = await uow.execute(sa.update(SkillVersion).where(*scope).values(uuid=SkillVersion.uuid))
            if not changed.rowcount:
                raise FileNotFoundError('Resource not found')
            if owner[0] == 'run_skill':
                await self._require_skill_run(uow, context, source['name'], source['revision'])
            existing = (await uow.execute(sa.select(Artifact.id).where(*self._scope(context, artifact_id)))).first()
            if existing is None:
                await uow.execute(
                    sa.insert(Artifact).values(
                        id=artifact_id,
                        workspace_uuid=context.workspace_uuid,
                        owner_type=owner[0],
                        owner_id=owner[1],
                        name=posixpath.basename(source['path']),
                        mime_type=source['mime_type'],
                        size=source['size'],
                        digest=source['digest'],
                        content_ref=source['content_ref'],
                        source_version_id=source['version_id'],
                        source_revision=source['revision'],
                        source_path=source['path'],
                        expires_at=_now() + dt.timedelta(seconds=ttl_seconds),
                    )
                )
            return self._public(await self._row(uow, context, artifact_id, owner))

    async def _require_skill_run(self, uow, context, skill_name, revision):
        run_id = self._run_owner(context)[1]
        await self._require_run_lease(uow, context, run_id)
        raw = (
            await uow.execute(
                sa.select(AgentRun.metadata_json).where(
                    AgentRun.workspace_id == context.workspace_uuid,
                    AgentRun.run_id == run_id,
                )
            )
        ).scalar_one()
        try:
            pinned = json.loads(raw or '{}').get('activated_skills', {}).get(skill_name)
        except (ValueError, AttributeError, TypeError):
            pinned = None
        if not revision or pinned != revision:
            raise PermissionDeniedError('Permission denied')
        return run_id

    async def create_run_skill_resource(
        self,
        context,
        skill_name: str,
        revision: str,
        path: str,
        *,
        max_bytes=1024 * 1024,
    ):
        run_id = await self._authorize_run(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await self._require_skill_run(uow, context, skill_name, revision)
        source = await self.ap.skill_repository.resolve_artifact_resource(
            context,
            skill_name,
            path,
            expected_revision=revision,
            max_bytes=max_bytes,
        )
        return await self._create_skill_resource_owned(context, ('run_skill', run_id), source)

    async def read_run_skill_resource(self, context, artifact_id, *, max_bytes=MAX_ARTIFACT_BYTES):
        run_id = await self._authorize_run(context)
        return await self._read_owned(context, ('run_skill', run_id), artifact_id, max_bytes, run_read=True)

    @staticmethod
    def _run_owner(context):
        principal = context.trigger_principal if isinstance(context, ExecutionContext) else None
        if principal is None or principal.principal_type != PrincipalType.PROCESSOR or not principal.run_id:
            raise PermissionError('Run assets require a trusted active run context')
        return 'run', principal.run_id

    async def create_run_input(self, context, filename, content, mime_type):
        owner = self._run_owner(context)
        return await self._create_owned(context, owner, filename, content, mime_type, DEFAULT_TTL_SECONDS)

    async def read_run_input(self, context, artifact_id, *, max_bytes=MAX_ARTIFACT_BYTES, cached_content=None):
        owner = self._run_owner(context)
        await self.content._validate(context)
        return await self._read_owned(context, owner, artifact_id, max_bytes, cached_content=cached_content)

    async def authorize_delegation_files(self, sender):
        return await self._authorize(sender, write=True, operation=_DELEGATION_FILE_GRANTS)

    async def replace_input_holds(self, uow, context, hold: InputHold, ids: list[str]):
        """Replace the holds in the transaction that owns the task or queue record."""
        ids = _validate_input_ids(ids)
        workspace = context.workspace_uuid
        pins = hold.predicates(workspace)
        previous = set((await uow.execute(sa.select(ArtifactReference.artifact_id).where(*pins))).scalars())
        selected = set(ids)
        if not (selected or previous):
            return
        await self._lock_artifacts(uow, Artifact.workspace_uuid == workspace, Artifact.id.in_(previous | selected))
        if ids:
            if hold.kind == 'queued_input' and context.principal.principal_type == PrincipalType.PLUGIN:
                owner = await self.authorize_delegation_files(context)
            elif hold.kind == 'queued_input':
                owner = await self._principal(await self.resolve_manager_context(context, context))
            else:
                owner = await self._authorize(context, write=True, operation=_TASK_FILE_GRANTS)
                require_permission(context, Permission.RESOURCE_VIEW)
            await self._rows(uow, context, ids, owner)
        added = sorted(selected - previous)
        if added:
            await uow.execute(
                sa.insert(ArtifactReference).values(
                    [
                        dict(workspace_uuid=workspace, artifact_id=key, holder_type=hold.kind, holder_id=hold.holder_id)
                        for key in added
                    ]
                )
            )
            await uow.execute(
                sa.update(Artifact)
                .where(Artifact.workspace_uuid == workspace, Artifact.id.in_(added))
                .values(expires_at=None)
            )
        removed = previous - selected
        if removed:
            await uow.execute(sa.delete(ArtifactReference).where(*pins, ArtifactReference.artifact_id.in_(removed)))
            await expire_unheld(uow, workspace, removed)

    async def _input_rows(self, uow, context, ids, hold, required, *, binding_run=None, operation=None):
        """Verify the selection twice, before rendering and again under the binding locks."""
        if hold:
            grants = _DELEGATION_FILE_GRANTS if hold.kind == 'queued_input' else _TASK_FILE_GRANTS
            operation = grants | required
        owner = await self._authorize(context, operation=operation)
        rows = await self._rows(uow, context, ids, owner, binding_run=binding_run)
        if hold:
            held = await uow.execute(
                sa.select(ArtifactReference.artifact_id).where(*hold.predicates(context.workspace_uuid))
            )
            if set(held.scalars()) != set(ids):
                raise PermissionDeniedError('Task input selection changed')
        return rows

    async def input_metadata(self, context, ids, *, hold: InputHold | None = None, required=frozenset()):
        """Order verified descriptors by the caller's selection, without loading content."""
        ids = _validate_input_ids(ids)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            rows = await self._input_rows(uow, context, ids, hold, required, operation='artifact.get')
            return [self._public(rows[key]) for key in ids]

    async def published_outputs(self, context, run_ids):
        """List only live outputs explicitly published to the requesting manager."""
        if not isinstance(context, RequestContext) or context.principal.principal_type not in (
            PrincipalType.ACCOUNT,
            PrincipalType.API_KEY,
            PrincipalType.PLUGIN,
        ):
            return {}
        kind, identity = await self._authorize(context, operation={'artifact.get', 'artifact.read'})
        result = {}
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            rows = await uow.execute(
                sa.select(Artifact.owner_id, Artifact.id)
                .where(
                    Artifact.workspace_uuid == context.workspace_uuid,
                    Artifact.owner_type == 'run_output',
                    Artifact.owner_id.in_(run_ids),
                    Artifact.manager_type == kind,
                    Artifact.manager_id == identity,
                    Artifact.deleted_at.is_(None),
                    sa.or_(Artifact.expires_at.is_(None), Artifact.expires_at > _now()),
                )
                .order_by(Artifact.created_at, Artifact.id)
            )
            for run_id, key in rows:
                result.setdefault(run_id, []).append(key)
        return result

    @asynccontextmanager
    async def _binding_transaction(self, context, run_id, hold):
        """Only a running queue owner may release its selection after a rejected bind."""
        workspace = context.workspace_uuid
        queued = hold is not None and hold.kind == 'queued_input'
        if queued and hold.holder_id != run_id:
            raise InputBindingDenied('Queue ownership does not match this run')
        try:
            with input_binding() if hold else nullcontext():
                async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
                    yield uow, queued
        except InputBindingDenied:
            if queued:
                # The failed transaction rolled back. Do not touch a pending or replaced claim.
                async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
                    await self.content._validate(context)
                    live = self._live_run(workspace, run_id).where(AgentRun.status == 'running')
                    if await uow.session.scalar(sa.select(live)):
                        await self.replace_input_holds(uow, context, hold, [])
            raise

    async def bind_run_inputs(
        self,
        request_context: RequestContext,
        run_context: ExecutionContext,
        artifact_ids,
        *,
        handoffs=(),
        hold: InputHold | None = None,
        required_permission=None,
        required=frozenset(),
    ):
        run_id = self._run_owner(run_context)[1]
        if (request_context.instance_uuid, request_context.workspace_uuid, request_context.placement_generation) != (
            run_context.instance_uuid,
            run_context.workspace_uuid,
            run_context.placement_generation,
        ):
            raise PermissionError('Input binding requires the same execution scope')
        artifact_ids = sorted(_validate_input_ids(artifact_ids))
        async with self._binding_transaction(run_context, run_id, hold) as (uow, queued):
            if hold and request_context.principal.principal_type != PrincipalType.PLUGIN:
                request_context = await self.resolve_manager_context(run_context, request_context)
            if required_permission is not None:
                require_permission(request_context, required_permission)
            rows_by_id = await self._input_rows(uow, request_context, artifact_ids, hold, required, binding_run=run_id)
            if not artifact_ids:
                if not (await uow.execute(sa.select(self._live_run(run_context.workspace_uuid, run_id)))).scalar_one():
                    raise PermissionError('Input binding requires an active run lease')
                return
            if not all(row['run_live'] for row in rows_by_id.values()):
                raise PermissionError('Input binding requires an active run lease')
            pins = [
                dict(
                    workspace_uuid=run_context.workspace_uuid,
                    artifact_id=asset_id,
                    holder_type='run_input',
                    holder_id=run_id,
                )
                for asset_id in artifact_ids
                if not rows_by_id[asset_id]['already_bound']
            ]
            if pins:
                await uow.execute(sa.insert(ArtifactReference).values(pins))
            if queued:
                # Transfer the queue hold only after creating its live run lease.
                live = self._live_run(run_context.workspace_uuid, run_id).where(
                    AgentRun.status == 'running', AgentRun.cancel_requested_at.is_(None)
                )
                moved = await uow.execute(
                    sa.delete(ArtifactReference).where(*hold.predicates(run_context.workspace_uuid), live)
                )
                if moved.rowcount != len(artifact_ids):
                    raise PermissionError('Queue input handoff requires an active run')
                await expire_unheld(uow, run_context.workspace_uuid, artifact_ids)
            if handoffs:
                # Only drop this dispatch's temporary pins after binding. Other
                # dispatches and in-flight object reads own independent leases.
                await uow.execute(
                    sa.delete(ArtifactReference).where(
                        ArtifactReference.workspace_uuid == run_context.workspace_uuid,
                        ArtifactReference.artifact_id.in_(artifact_ids),
                        ArtifactReference.holder_type == 'read_lease',
                        ArtifactReference.holder_id.in_([key for key in handoffs if key.startswith('dashboard:')]),
                    )
                )

    async def read_bound_run_inputs(self, context, ids, *, max_bytes=MAX_ARTIFACT_BYTES, cached=None):
        return await self._read_inputs(context, ids, max_bytes, cached or {}, run_id=self._run_owner(context)[1])

    async def read_dashboard_uploads(self, context, ids, *, cached):
        return await self._read_inputs(context, ids, MAX_ARTIFACT_BYTES, cached)

    async def release_run_inputs(self, context):
        run_id = self._run_owner(context)[1]
        workspace = context.workspace_uuid
        pins = (
            ArtifactReference.workspace_uuid == workspace,
            ArtifactReference.holder_type == 'run_input',
            ArtifactReference.holder_id == run_id,
        )
        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            await self.content._validate(context)
            ids = await lock_referenced_artifacts(uow, self.ap.persistence_mgr, workspace, pins)
            for offset in range(0, len(ids), _LOCK_BATCH_SIZE):
                batch = ids[offset : offset + _LOCK_BATCH_SIZE]
                await uow.execute(sa.delete(ArtifactReference).where(*pins, ArtifactReference.artifact_id.in_(batch)))

    async def create_run_output(self, context, filename, content, mime_type):
        owner = 'run_output', await self._authorize_run(context, output=True)
        return await self._create_owned(context, owner, filename, content, mime_type, DEFAULT_TTL_SECONDS)

    async def authorize_output_delivery(self, context):
        await self._authorize_run(context, output=True)

    async def authorize_run_outputs(self, context, artifact_ids: list[str]) -> None:
        """Revalidate a whole retry under one lease without fetching file bodies."""
        owner = 'run_output', await self._authorize_run(context, output=True)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await self._rows(uow, context, artifact_ids, owner)

    async def read_run_output(self, context, artifact_id, *, max_bytes=MAX_ARTIFACT_BYTES):
        owner = 'run_output', await self._authorize_run(context, output=True)
        return await self._read_owned(context, owner, artifact_id, max_bytes, run_read=True)

    async def commit_run_outputs(
        self, context, artifact_ids, *, manager_context: RequestContext | None = None, publication=None
    ):
        if (
            not isinstance(artifact_ids, list)
            or not 1 <= len(artifact_ids) <= 100
            or any(not isinstance(artifact_id, str) for artifact_id in artifact_ids)
            or len(set(artifact_ids)) != len(artifact_ids)
        ):
            raise ValueError('Commit requires 1 to 100 unique output asset IDs')
        async with self.ap.persistence_mgr.tenant_write_uow(context.workspace_uuid) as uow:
            # Keep policy revocation and output publication in the same transaction.
            owner = 'run_output', await self._authorize_run(context, output=True)
            if isinstance(publication, DelegationPublication):
                sender = publication.sender
                if (
                    publication.run_id != owner[1]
                    or sender.principal.principal_type != PrincipalType.PLUGIN
                    or sender.principal.run_id
                    or (sender.instance_uuid, sender.workspace_uuid, sender.placement_generation)
                    != (context.instance_uuid, context.workspace_uuid, context.placement_generation)
                ):
                    raise PermissionDeniedError('agent.delegation.receipt')
                manager = await self.authorize_delegation_files(sender)
            else:
                if manager_context is None:
                    manager_context = await self.ap.artifact_publication_service.manager_for_commit(
                        context, publication
                    )
                else:
                    manager_context = await self.resolve_manager_context(context, manager_context)
                manager = await self._authorize(manager_context, write=True)
            # Authorize the whole batch before pinning; lock order prevents reversed-batch deadlocks.
            rows = await self._rows(uow, context, sorted(artifact_ids), owner, lock=True)
            await self._require_run_lease(uow, context, owner[1], output=True)
            for artifact_id, row in rows.items():
                if row['manager_type'] is not None and (row['manager_type'], row['manager_id']) != manager:
                    raise ArtifactError('artifact_manager_conflict', 'Artifact has a different manager', 409)
            pending = [key for key, row in rows.items() if row['manager_type'] is None]
            if pending:
                reference = ArtifactReference
                holder_id = ':'.join(manager)
                existing = (
                    await uow.execute(
                        sa.select(reference.artifact_id, reference.holder_type).where(
                            reference.workspace_uuid == context.workspace_uuid,
                            reference.artifact_id.in_(pending),
                            sa.or_(
                                reference.holder_type == 'run_output_commit',
                                sa.and_(reference.holder_type == 'principal', reference.holder_id == holder_id),
                            ),
                        )
                    )
                ).all()
                if any(kind == 'run_output_commit' for _, kind in existing):
                    raise ArtifactError(
                        'artifact_legacy_commit_unmanaged', 'Legacy output requires explicit manager assignment', 409
                    )
                pinned = {key for key, _ in existing}
                pins = [
                    dict(
                        workspace_uuid=context.workspace_uuid,
                        artifact_id=key,
                        holder_type='principal',
                        holder_id=holder_id,
                    )
                    for key in pending
                    if key not in pinned
                ]
                if pins:
                    await uow.execute(sa.insert(reference).values(pins))
                await uow.execute(
                    sa.update(Artifact)
                    .where(Artifact.workspace_uuid == context.workspace_uuid, Artifact.id.in_(pending))
                    .values(manager_type=manager[0], manager_id=manager[1], expires_at=None)
                )
            # The locked rows supply the response; a released publication must not be pinned again.
            await self._require_run_lease(uow, context, owner[1], output=True)
            return [
                self._public(dict(rows[key], expires_at=None) if rows[key]['manager_type'] is None else rows[key])
                for key in artifact_ids
            ]

    async def _authorize_run(self, context, *, output=False):
        run_id = self._run_owner(context)[1]
        await self.content._validate(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await self._require_run_lease(uow, context, run_id, output=output)
        return run_id

    async def _require_run_lease(self, uow, context, run_id, *, output=False):
        lease = self._live_run(context.workspace_uuid, run_id)
        if output:
            lease = lease.where(AgentRun.cancel_requested_at.is_(None))
        if not (await uow.execute(sa.select(lease))).scalar_one():
            raise ArtifactError('artifact_run_not_active', 'Artifact access requires an active run lease', 403)

    async def expire_run_outputs(self, context):
        owner = 'run_output', self._run_owner(context)[1]
        await self.content._validate(context)
        now = _now()
        candidates = (
            Artifact.workspace_uuid == context.workspace_uuid,
            self._owner_condition(owner, public=False),
            Artifact.manager_type.is_(None),
            Artifact.deleted_at.is_(None),
            Artifact.expires_at.is_not(None),
            Artifact.expires_at > now,
        )
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            statement = sa.select(Artifact.id).where(*candidates).order_by(Artifact.id)
            ids = (await uow.execute(statement)).scalars().all()
        # Recheck the same predicates under ordered locks, in a separate transaction.
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            expired = 0
            for offset in range(0, len(ids), _LOCK_BATCH_SIZE):
                batch = ids[offset : offset + _LOCK_BATCH_SIZE]
                conditions = (*candidates, Artifact.id.in_(batch))
                await self._lock_artifacts(uow, *conditions)
                result = await uow.execute(sa.update(Artifact).where(*conditions).values(expires_at=now))
                expired += int(result.rowcount or 0)
            return expired

    async def _create_owned(
        self, context, owner, filename, content, mime_type, ttl_seconds, *, legacy_alias=None, knowledge_image=False
    ):
        if (
            not isinstance(filename, str)
            or not filename
            or len(filename) > 255
            or filename in {'.', '..'}
            or any(c in filename for c in '/\\')
            or any(ord(c) < 32 or ord(c) == 127 for c in filename)
        ):
            raise ValueError('Invalid artifact filename')
        if (
            not isinstance(mime_type, str)
            or len(mime_type) > 255
            or not re.fullmatch(r'[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+', mime_type)
        ):
            raise ValueError('Invalid artifact MIME type')
        if not isinstance(content, (bytes, PreparedArtifactUpload)):
            raise ValueError('Artifact content must be bytes')
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ArtifactError('artifact_too_large', 'Artifact exceeds the size limit.', 413)
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_TTL_SECONDS:
            raise ValueError('Artifact TTL must be between 1 and 604800 seconds')
        artifact_id = 'art_' + uuid.uuid4().hex
        manager = self.ap.persistence_mgr
        if isinstance(content, PreparedArtifactUpload) and len(content) > SQLITE_LARGE_UPLOAD_BYTES:
            transaction = manager.tenant_write_uow(context.workspace_uuid, operation='artifact.upload')
        else:
            transaction = manager.tenant_uow(context.workspace_uuid)
        async with transaction as uow:
            # ContentStore includes the workspace and digest in the immutable reference.
            # Every paste still gets an independent ID, principal, lifetime and read grants.
            if knowledge_image:
                content_ref = await self.content.put(
                    context, owner_type=KNOWLEDGE_IMAGE, owner=context.workspace_uuid, key='image', value=content
                )
            else:
                content_ref = await self.content.put(
                    context, owner_type='artifact', owner=artifact_id, key=artifact_id, value=content
                )
            if owner[0] == 'run_output':
                await self._require_run_lease(uow, context, owner[1], output=True)
            digest = (
                content.digest if isinstance(content, PreparedArtifactUpload) else hashlib.sha256(content).hexdigest()
            )
            inserted = await uow.execute(
                sa.insert(Artifact)
                .values(
                    id=artifact_id,
                    workspace_uuid=context.workspace_uuid,
                    owner_type=owner[0],
                    owner_id=owner[1],
                    name=filename,
                    mime_type=mime_type,
                    size=len(content),
                    digest=digest,
                    content_ref=content_ref,
                    expires_at=None if legacy_alias is not None else _now() + dt.timedelta(seconds=ttl_seconds),
                )
                .returning(*Artifact.__table__.c)
            )
            if legacy_alias is not None:
                # The new asset and its first durable holder are invisible until the same commit.
                await uow.execute(
                    sa.insert(ContentAlias).values(
                        workspace_uuid=context.workspace_uuid, key=legacy_alias, content_ref=content_ref
                    )
                )
                await uow.execute(
                    sa.insert(ArtifactReference).values(
                        workspace_uuid=context.workspace_uuid,
                        artifact_id=artifact_id,
                        holder_type='legacy_alias',
                        holder_id=legacy_alias,
                    )
                )
            return self._public(inserted.mappings().one())

    async def get(self, context, artifact_id: str) -> dict:
        owner = await self._authorize(context, operation='artifact.get')
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            return self._public(await self._row(uow, context, artifact_id, owner, public=True))

    async def read(self, context, artifact_id: str, max_bytes: int = MAX_ARTIFACT_BYTES) -> dict:
        owner = await self._authorize(context, operation='artifact.read')
        if owner[0] == 'plugin' and type(max_bytes) is int:
            max_bytes = min(max_bytes, MAX_PLUGIN_ARTIFACT_BYTES)
        result = await self._read_owned(context, owner, artifact_id, max_bytes, public=True)
        if owner[0] == 'plugin':
            await self._authorize(context, operation='artifact.read')
        return result

    def _read_deadline(self, max_bytes):
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_ARTIFACT_BYTES:
            raise ValueError('Artifact read limit must be between 1 and 10485760 bytes')
        if self.ap.persistence_mgr.current_session() is not None:
            raise RuntimeError('Artifact reads must not run inside a transaction')
        return asyncio.get_running_loop().time() + READ_TIMEOUT_SECONDS

    async def _read_owned(
        self,
        context,
        owner,
        artifact_id,
        max_bytes,
        *,
        public=False,
        run_read=False,
        business_holder=None,
        cached_content=None,
    ):
        deadline = self._read_deadline(max_bytes)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            row = await self._row(
                uow,
                context,
                artifact_id,
                owner,
                lock=cached_content is None,
                public=public,
                run_read=run_read,
                business_holder=business_holder,
            )
            if row['size'] > max_bytes:
                raise ArtifactError('artifact_too_large', 'Artifact exceeds the read size limit', 413)
            if cached_content is not None:
                return self._verified_read(row, cached_content)
            content = await self.content._row(uow, context.workspace_uuid, row['content_ref'])
            lease = await self._lease_reads(uow, context, [artifact_id], deadline)
        async with lease:
            if row['source_version_id'] is not None:
                value = await self.ap.skill_repository.read_artifact_resource(
                    context, self._skill_source(row), max_bytes=max_bytes
                )
            else:
                value = await self.content._read(content, max_bytes)
            return self._verified_read(row, value)

    async def _read_inputs(self, context, ids, max_bytes, cached, *, run_id=None):
        """Authorize every position first. Load only distinct, uncached bytes."""
        deadline = self._read_deadline(max_bytes)
        if not 1 <= len(ids) <= MAX_INPUT_FILES:
            raise ValueError(f'Expected 1 to {MAX_INPUT_FILES} inputs')
        keys = {_asset_id(key) for key in ids}
        missing = keys.difference(cached)
        workspace = context.workspace_uuid
        conditions = [Artifact.workspace_uuid == workspace, Artifact.id.in_(keys)]
        if run_id is None:
            conditions.append(self._owner_condition(await self._principal(context), False))
        else:
            conditions.extend((self._input_pin(workspace, run_id), self._live_run(workspace, run_id)))

        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            statement = sa.select(Artifact.__table__).where(*conditions)
            if missing:
                await self.content._validate(context)
                records = await self._input_records(uow, statement, missing, max_bytes if len(ids) == 1 else None)
            else:
                records = await read_scoped_metadata(self.ap, context, statement)
            rows = {row['id']: row for row in records}
            if rows.keys() != keys:
                raise FileNotFoundError('Resource not found')
            for row in records:
                await self._check_live(uow, context, row, False, bound=run_id is not None)
            if sum(rows[key]['size'] for key in ids) > max_bytes:
                raise ArtifactError('artifact_too_large', 'Artifact exceeds the read size limit', 413)

            results = {key: self._verified_read(rows[key], cached[key]) for key in keys - missing}
            if not missing:
                return results
            external = {key: row for key, row in rows.items() if key in missing and row['backend'] != 'database'}
            database = [rows[key] for key in missing.difference(external)]
            if database:
                results.update(await self._input_blobs(uow, workspace, database))
            if not external:
                return results
            lease = await self._lease_reads(uow, context, external, deadline)
        async with lease:
            for key, row in external.items():
                results[key] = self._verified_read(row, await self.content._read(row, max_bytes))
        return results

    async def _input_records(self, uow, statement, missing, single_limit):
        """Lock assets in ID order. Only a single position can project a byte-limited BLOB up front."""
        statement = statement.join(
            ContentObject,
            sa.and_(
                ContentObject.workspace_uuid == Artifact.workspace_uuid,
                ContentObject.ref == Artifact.content_ref,
                ContentObject.digest == Artifact.digest,
                ContentObject.size == Artifact.size,
            ),
        ).add_columns(ContentObject.backend, ContentObject.locator)
        if single_limit is not None:
            allowed = sa.and_(
                Artifact.size <= single_limit,
                Artifact.deleted_at.is_(None),
                Artifact.source_version_id.is_(None),
                ContentObject.backend == 'database',
            )
            statement = statement.add_columns(sa.case((allowed, ContentObject.value)).label('value'))
        statement = statement.order_by(Artifact.id).with_for_update(of=Artifact)
        records = (await uow.execute(statement)).mappings().all()
        if resolve_dialect_name(self.ap.persistence_mgr) == 'sqlite' and any(
            row['id'] in missing and row['backend'] != 'database' for row in records
        ):
            # SQLite ignores FOR UPDATE. Recheck the grant under writer serialization.
            await self._lock_artifacts(uow, statement.whereclause)
            records = (await uow.execute(statement)).mappings().all()
        return records

    async def _input_blobs(self, uow, workspace, rows):
        """Project only missing database content after the entire batch passes its byte budget."""
        if 'value' in rows[0]:
            (row,) = rows
            return {row['id']: self._verified_read(row, row['value'])}
        payloads = sa.select(ContentObject.ref, ContentObject.value).where(
            ContentObject.workspace_uuid == workspace,
            ContentObject.ref.in_({row['content_ref'] for row in rows}),
            ContentObject.backend == 'database',
        )
        blobs = dict((await uow.execute(payloads)).all())
        return {row['id']: self._verified_read(row, blobs.get(row['content_ref'])) for row in rows}

    async def _lease_reads(self, uow, context, ids, deadline):
        """Pin now, enter the bounded I/O window only after the caller commits."""
        lease = uuid.uuid4().hex
        expires = _now() + dt.timedelta(seconds=READ_LEASE_SECONDS)
        pin = dict(workspace_uuid=context.workspace_uuid, holder_type='read_lease', holder_id=lease, expires_at=expires)
        await uow.execute(sa.insert(ArtifactReference).values([dict(pin, artifact_id=key) for key in ids]))
        return self._leased_reads(context, ids, lease, deadline)

    @asynccontextmanager
    async def _leased_reads(self, context, ids, lease, deadline):
        """Release only this read's committed pins, even after a timeout or cancellation."""
        from .content import ContentIntegrityError

        try:
            async with asyncio.timeout_at(deadline):
                yield
        except TimeoutError as exc:
            raise ArtifactError('artifact_read_timeout', 'Artifact read timed out', 504) from exc
        except ContentIntegrityError as exc:
            raise ArtifactError(
                'artifact_integrity_failed', 'Artifact content failed integrity verification', 422
            ) from exc
        finally:
            try:
                async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
                    await uow.execute(
                        sa.delete(ArtifactReference).where(
                            ArtifactReference.workspace_uuid == context.workspace_uuid,
                            ArtifactReference.artifact_id.in_(ids),
                            ArtifactReference.holder_type == 'read_lease',
                            ArtifactReference.holder_id == lease,
                        )
                    )
            except Exception:
                self.ap.logger.exception('Artifact read lease cleanup failed; the lease will expire')

    def _verified_read(self, row, value):
        if (
            not isinstance(value, bytes)
            or len(value) != row['size']
            or hashlib.sha256(value).hexdigest() != row['digest']
        ):
            raise ArtifactError('artifact_integrity_failed', 'Artifact content failed integrity verification', 422)
        return {'metadata': self._public(row), 'content': value}

    async def read_content(self, context, artifact_id, **options):
        from .artifact_reader import read_artifact_content

        owner = await self._authorize(context, operation='artifact.read_content')
        limit = MAX_PLUGIN_ARTIFACT_BYTES if owner[0] == 'plugin' else MAX_ARTIFACT_BYTES
        result = await self._read_owned(context, owner, artifact_id, limit, public=True)
        blocks = await read_artifact_content(result['content'], result['metadata'], **options)
        if owner[0] == 'plugin' and len(json.dumps(blocks).encode('utf-8')) > MAX_PLUGIN_CONTENT_RESPONSE_BYTES:
            raise ArtifactError('artifact_too_large', 'Artifact exceeds the read size limit', 413)
        if owner[0] == 'plugin':
            await self._authorize(context, operation='artifact.read_content')
        return blocks

    @staticmethod
    def _business_holder(holder_type, holder_id):
        # Internal KB adapter only; arbitrary caller-selected reference kinds are never accepted.
        if (
            holder_type not in {'knowledge_file', 'knowledge_image'}
            or not isinstance(holder_id, str)
            or not 1 <= len(holder_id) <= 255
        ):
            raise ValueError('Invalid artifact reference')
        return holder_type, holder_id

    async def _require_business_file(self, uow, context, artifact_id, holder_type, holder_id):
        from ..entity.persistence.rag import File, KnowledgeBase

        row = (
            await uow.execute(
                sa.select(File.uuid)
                .join(
                    KnowledgeBase,
                    sa.and_(KnowledgeBase.uuid == File.kb_id, KnowledgeBase.workspace_uuid == File.workspace_uuid),
                )
                .where(
                    File.workspace_uuid == context.workspace_uuid,
                    File.uuid == holder_id,
                    # Only the original is a column on File. An image is authorized
                    # by its own exact (artifact, file) pin checked by _row on read.
                    File.artifact_id == artifact_id
                    if holder_type == 'knowledge_file'
                    else KnowledgeBase.deleting.is_(False),
                )
            )
        ).first()
        if row is None:
            raise FileNotFoundError('Resource not found')

    async def bind_business(self, context, artifact_id, *, holder_type='knowledge_file', holder_id, upload_key=None):
        """Pin an explicitly authorized source inside the KB file-creation transaction.

        The KB service authorizes the destination before calling this internal seam.
        A pin protects lifetime; only the KB read adapter can delegate access to its consumers.
        """
        holder = self._business_holder(holder_type, holder_id)
        owner = await self._authorize(context, write=True)
        if upload_key is None:
            require_permission(context, Permission.RESOURCE_VIEW)
        else:
            # Legacy upload admission only takes the caller's own scoped file_id. The KB
            # constructs the Artifact from that upload (or its ZIP member) server-side.
            self.ap.storage_mgr.require_scoped_object_key(
                context,
                upload_key,
                expected_owner_type='upload_document',
                expected_owner=('account:' if owner[0] == 'account' else 'api-key:') + owner[1],
            )
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            row = await self._row(uow, context, artifact_id, owner, lock=True, public=True)
            if row['source_version_id'] is not None or row['owner_type'] not in {'account', 'api_key'}:
                raise PermissionDeniedError('Permission denied')
            await self._require_business_file(uow, context, artifact_id, *holder)
            return await self._retain_pin(uow, context, artifact_id, owner, holder)

    async def release_document_images(self, context, file_id, ids, *, binding):
        """Release obsolete image pins inside an authorized document publication."""
        holder_type, holder_id = self._business_holder(KNOWLEDGE_IMAGE, file_id)
        workspace = context.workspace_uuid
        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            await self.content._validate(context)
            # Two edits can exchange images across files. Acquire both sets of
            # locks in a single order before removing old or binding new pins.
            locks = sorted(ids | binding)
            for offset in range(0, len(locks), _LOCK_BATCH_SIZE):
                batch = locks[offset : offset + _LOCK_BATCH_SIZE]
                await self._lock_artifacts(uow, Artifact.workspace_uuid == workspace, Artifact.id.in_(batch))
                removed = await uow.execute(
                    sa.delete(ArtifactReference)
                    .where(
                        ArtifactReference.workspace_uuid == workspace,
                        ArtifactReference.holder_type == holder_type,
                        ArtifactReference.holder_id == holder_id,
                        ArtifactReference.artifact_id.in_(ids.intersection(batch)),
                    )
                    .returning(ArtifactReference.artifact_id)
                )
                await expire_unheld(uow, workspace, removed.scalars().all())

    async def release_business(
        self, context, artifact_id, *, holder_type='knowledge_file', holder_id, expire_upload=False
    ):
        """Detach exactly one authorized KB holder in the caller's transaction.

        Only the trusted KB service may call this after destination authorization. File deletion
        may already have happened in the same UoW, so the former File row is not required here.
        """
        holder = self._business_holder(holder_type, holder_id)
        await self.content._validate(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await self._row(uow, context, artifact_id, lock=True, live=False)
            await self._release_pin(uow, context, artifact_id, holder, expire_upload=expire_upload)

    async def read_business(
        self, context, artifact_id, *, holder_type='knowledge_file', holder_id, max_bytes=MAX_ARTIFACT_BYTES
    ):
        """Read after the KB service verifies its caller/engine ACL, not from an external ID alone."""
        holder = self._business_holder(holder_type, holder_id)
        await self.content._validate(context)
        result = await self._read_owned(context, None, artifact_id, max_bytes, business_holder=holder)
        # Deleting a KB membership while object-store IO is in flight revokes delivery too.
        await self.content._validate(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await self._row(uow, context, artifact_id, business_holder=holder)
        return result

    def _references(self, context, artifact_id):
        return sa.select(ArtifactReference.artifact_id).where(
            ArtifactReference.workspace_uuid == context.workspace_uuid,
            ArtifactReference.artifact_id == artifact_id,
            sa.or_(ArtifactReference.expires_at.is_(None), ArtifactReference.expires_at > _now()),
            sa.or_(
                ArtifactReference.holder_type != 'run_input',
                self._live_run(context.workspace_uuid, ArtifactReference.holder_id),
            ),
        )

    async def _has_references(self, uow, context, artifact_id):
        return (await uow.execute(self._references(context, artifact_id).limit(1))).first() is not None

    async def _prune_references(self, uow, context, ids):
        await uow.execute(
            sa.delete(ArtifactReference).where(
                ArtifactReference.workspace_uuid == context.workspace_uuid,
                ArtifactReference.artifact_id.in_(ids),
                sa.or_(
                    sa.and_(ArtifactReference.holder_type == 'read_lease', ArtifactReference.expires_at <= _now()),
                    sa.and_(
                        ArtifactReference.holder_type == 'run_input',
                        sa.not_(self._live_run(context.workspace_uuid, ArtifactReference.holder_id)),
                    ),
                ),
            )
        )

    async def _retain_pin(self, uow, context, artifact_id, owner, holder):
        """The caller has authorized and locked the asset and verified the holder."""
        kind, key = holder
        pin = dict(workspace_uuid=context.workspace_uuid, artifact_id=artifact_id, holder_type=kind, holder_id=key)
        if (await uow.execute(sa.select(ArtifactReference.artifact_id).filter_by(**pin))).first() is None:
            await uow.execute(sa.insert(ArtifactReference).values(**pin))
        await uow.execute(sa.update(Artifact).where(*self._scope(context, artifact_id)).values(expires_at=None))
        return self._public(await self._row(uow, context, artifact_id, owner, public=True))

    async def _release_pin(self, uow, context, artifact_id, holder, *, expire_upload=False):
        """Release exactly one holder. A retry cannot extend the deadline."""
        kind, key = holder
        workspace = context.workspace_uuid
        removed = await uow.execute(
            sa.delete(ArtifactReference).filter_by(
                workspace_uuid=workspace, artifact_id=artifact_id, holder_type=kind, holder_id=key
            )
        )
        if not removed.rowcount or (await uow.execute(durable_references(workspace, artifact_id).limit(1))).first():
            return
        # Only consumed uploads without a live reader or run may expire immediately.
        immediate = expire_upload and not await self._has_references(uow, context, artifact_id)
        expiry = _now() + dt.timedelta(seconds=0 if immediate else DEFAULT_TTL_SECONDS)
        await uow.execute(sa.update(Artifact).where(*self._scope(context, artifact_id)).values(expires_at=expiry))

    async def retain(self, context, artifact_id: str) -> dict:
        owner = await self._authorize(context, write=True, operation='artifact.retain')
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await self._row(uow, context, artifact_id, owner, lock=True, public=True)
            return await self._retain_pin(uow, context, artifact_id, owner, ('principal', ':'.join(owner)))

    async def release(self, context, artifact_id: str) -> dict:
        owner = await self._authorize(context, write=True, operation='artifact.release')
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await self._row(uow, context, artifact_id, owner, lock=True, public=True)
            await self._release_pin(uow, context, artifact_id, ('principal', ':'.join(owner)))
            return self._public(await self._row(uow, context, artifact_id, owner, public=True))

    async def delete(self, context, artifact_id: str) -> dict:
        owner = await self._authorize(context, write=True, operation='artifact.delete')
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            row = await self._row(uow, context, artifact_id, owner, lock=True, public=True)
            if await self._origin_is_active(uow, row) or await self._has_references(uow, context, artifact_id):
                raise ArtifactError('artifact_in_use', 'Artifact is still in use', 409)
            await uow.execute(sa.update(Artifact).where(*self._scope(context, artifact_id)).values(deleted_at=_now()))
        return {'id': artifact_id, 'deleted': True}

    async def _release_orphan_pins(self, uow, context, limit):
        """Reap uninstalled plugins' own pins and terminal queue holds under the artifact lock."""
        workspace = context.workspace_uuid
        ref = ArtifactReference
        orphan = sa.or_(
            sa.and_(
                Artifact.owner_type == 'run_output',
                Artifact.manager_type == 'plugin',
                ref.holder_type == 'principal',
                ref.holder_id == sa.literal('plugin:') + Artifact.manager_id,
                ~sa.exists()
                .where(
                    PluginSetting.workspace_uuid == workspace, PluginSetting.installation_uuid == Artifact.manager_id
                )
                .correlate(Artifact),
            ),
            sa.and_(
                Artifact.owner_type == 'plugin',
                sa.or_(
                    ref.holder_type == 'task_input',
                    sa.and_(ref.holder_type == 'principal', ref.holder_id == sa.literal('plugin:') + Artifact.owner_id),
                ),
                ~sa.exists()
                .where(PluginSetting.workspace_uuid == workspace, PluginSetting.installation_uuid == Artifact.owner_id)
                .correlate(Artifact),
            ),
            sa.and_(
                ref.holder_type == 'queued_input',
                sa.exists()
                .where(
                    AgentRun.workspace_id == workspace,
                    AgentRun.run_id == ref.holder_id,
                    AgentRun.status.in_(('completed', 'failed', 'cancelled', 'timeout')),
                )
                .correlate(ref),
            ),
        )
        stale = sa.and_(ref.workspace_uuid == workspace, ref.artifact_id == Artifact.id, orphan)
        candidates = (
            sa.select(Artifact.id)
            .where(Artifact.workspace_uuid == workspace, sa.exists().where(stale))
            .order_by(Artifact.id)
        )
        ids = (await uow.execute(candidates.limit(limit))).scalars().all()
        if not ids:
            return
        await self._lock_artifacts(uow, Artifact.workspace_uuid == workspace, Artifact.id.in_(ids))
        # Recheck the exact reference after waiting for the same locks as retain.
        remove = (
            sa.delete(ArtifactReference)
            .where(
                ArtifactReference.workspace_uuid == workspace,
                ArtifactReference.artifact_id.in_(ids),
                sa.exists().where(Artifact.workspace_uuid == workspace, stale).correlate(ArtifactReference),
            )
            .returning(ArtifactReference.artifact_id)
        )
        removed = (await uow.execute(remove)).scalars().all()
        await expire_unheld(uow, workspace, removed)

    def _collectible(self, context):
        """Use the same eligibility rule for discovery and the locked recheck."""
        return sa.and_(
            Artifact.workspace_uuid == context.workspace_uuid,
            sa.or_(Artifact.deleted_at.is_not(None), Artifact.expires_at <= _now()),
            sa.not_(
                sa.and_(
                    Artifact.owner_type.in_(['run_output', 'run_skill']),
                    self._live_run(Artifact.workspace_uuid, Artifact.owner_id),
                )
            ),
            sa.not_(self._references(context, Artifact.id).exists()),
        )

    async def collect_expired(self, context: ExecutionContext, *, limit: int = 100) -> int:
        if (
            not isinstance(context, ExecutionContext)
            or context.trigger_principal is None
            or context.trigger_principal.principal_type != PrincipalType.SYSTEM
        ):
            raise PermissionError('Artifact collection requires the maintenance system context')
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('Artifact collection limit must be between 1 and 1000')
        if self.ap.persistence_mgr.current_session() is not None:
            raise RuntimeError('Artifact collection must not run inside a transaction')
        workspace = context.workspace_uuid
        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            await self.content._validate(context)
            await self._release_orphan_pins(uow, context, limit)
            orphans = sa.select(ContentObject.ref).where(self._orphaned_external_content(workspace))
            retries = (await uow.execute(orphans.order_by(ContentObject.ref).limit(limit))).scalars().all()
            candidates = sa.select(Artifact.id).where(self._collectible(context)).order_by(Artifact.id)
            ids = (await uow.execute(candidates.limit(limit))).scalars().all()

        collected = await self._sweep_external(workspace, retries)
        # An unavailable backend must not starve unrelated eligible assets.
        ids = ids[: limit - collected]
        for start in range(0, len(ids), _LOCK_BATCH_SIZE):
            collected += await self._collect_batch(context, ids[start : start + _LOCK_BATCH_SIZE])
        return collected

    @staticmethod
    def _orphaned_external_content(workspace_uuid: str):
        # Aliases and Skill versions can retain the bytes independently of an Artifact.
        return sa.and_(
            ContentObject.workspace_uuid == workspace_uuid,
            ContentObject.owner_type.in_(('artifact', RETIRED_IMAGE)),
            ContentObject.backend != 'database',
            *(
                ~sa.exists().where(
                    holder.workspace_uuid == ContentObject.workspace_uuid,
                    holder.content_ref == ContentObject.ref,
                )
                for holder in (Artifact, ContentAlias, SkillVersion)
            ),
        )

    async def _sweep_external(self, workspace, refs):
        """Confirm each success before the next object I/O, including on a slow backend."""
        orphan = self._orphaned_external_content(workspace)
        lookup = sa.select(ContentObject.backend, ContentObject.locator).where(orphan)
        confirm = sa.delete(ContentObject).where(orphan)
        completed = 0
        pending = None
        # The final step flushes the last success. A second sweeper must not
        # see an entire completed batch while one remaining DELETE stalls.
        for ref in (*refs, None):
            if ref is None and pending is None:
                break
            previous, pending = pending, None
            try:
                async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
                    removed = 0
                    if previous is not None:
                        removed = (await uow.execute(confirm.where(ContentObject.ref == previous))).rowcount
                    row = None
                    if ref is not None:
                        row = (await uow.execute(lookup.where(ContentObject.ref == ref))).one_or_none()
                completed += removed
                if row is not None:
                    provider, _ = await self.content._s3(row.backend, row.locator)
                    await provider.delete(row.locator['key'])
                    pending = ref
            except Exception:
                self.ap.logger.exception('External content collection failed; unconfirmed locators retained for retry')
        return completed

    async def _collect_batch(self, context, ids):
        """Only split a rolled-back constraint failure. Never replay object I/O."""
        try:
            count, refs = await self._remove_expired(context, ids)
        except sa.exc.IntegrityError:
            # A legacy FK can protect one asset without a matching ArtifactReference.
            if len(ids) == 1:
                self.ap.logger.exception('Artifact is still referenced; retained for retry')
                return 0
            mid = len(ids) // 2
            return await self._collect_batch(context, ids[:mid]) + await self._collect_batch(context, ids[mid:])
        except Exception:
            self.ap.logger.exception('Artifact collection failed; remaining metadata retained for retry')
            return 0
        return count + await self._sweep_external(context.workspace_uuid, refs)

    async def _remove_expired(self, context, ids):
        """Return completed DB/Skill counts and external locators only after commit."""
        workspace = context.workspace_uuid
        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            await self._lock_artifacts(uow, Artifact.workspace_uuid == workspace, Artifact.id.in_(ids))
            # A grant or lease can commit while GC waits. Recheck after acquiring all locks.
            statement = (
                sa.select(
                    Artifact.id,
                    Artifact.content_ref,
                    Artifact.source_version_id,
                    ContentObject.owner_type,
                    ContentObject.owner,
                    ContentObject.backend,
                )
                .outerjoin(
                    ContentObject,
                    sa.and_(
                        ContentObject.workspace_uuid == Artifact.workspace_uuid,
                        ContentObject.ref == Artifact.content_ref,
                    ),
                )
                .where(Artifact.id.in_(ids), self._collectible(context))
                .order_by(Artifact.id)
            )
            eligible, database, external = [], [], []
            shared = set()
            for row in (await uow.execute(statement)).all():
                try:
                    _asset_id(row.id)
                    self.content._validate_ref(row.content_ref)
                    image = row.owner_type == KNOWLEDGE_IMAGE and row.owner == workspace
                    if row.backend is None or (
                        row.source_version_id is None
                        and not image
                        and (row.owner_type != 'artifact' or row.owner != row.id)
                    ):
                        raise ValueError('Artifact does not own the stored content')
                except (FileNotFoundError, ValueError):
                    self.ap.logger.exception('Invalid Artifact ownership; retained for inspection')
                    continue
                eligible.append(row.id)
                if image:
                    shared.add(row.content_ref)
                elif row.source_version_id is None:
                    # A SkillVersion owns its package independently of this reference.
                    (database if row.backend == 'database' else external).append(row.content_ref)
            if not eligible:
                return 0, []
            if shared:
                # Lock in the same order across collectors. A publisher can only reuse
                # an existing image while holding its row lock until the Artifact commits.
                await uow.execute(
                    sa.select(ContentObject.ref)
                    .where(ContentObject.workspace_uuid == workspace, ContentObject.ref.in_(shared))
                    .order_by(ContentObject.ref)
                    .with_for_update()
                )
            await self._prune_references(uow, context, eligible)
            await uow.execute(
                sa.delete(Artifact).where(Artifact.workspace_uuid == workspace, Artifact.id.in_(eligible))
            )
            if shared:
                external.extend(await self._collect_image_content(uow, workspace, shared))
            if database:
                await uow.execute(
                    sa.delete(ContentObject).where(
                        ContentObject.workspace_uuid == workspace, ContentObject.ref.in_(database)
                    )
                )
            return len(eligible) - len(external), external

    @staticmethod
    async def _collect_image_content(uow, workspace, refs):
        # Check after taking the content locks and removing this batch's Artifact rows.
        unused = (
            ContentObject.workspace_uuid == workspace,
            ContentObject.owner_type == KNOWLEDGE_IMAGE,
            ContentObject.ref.in_(refs),
            ~sa.exists().where(Artifact.workspace_uuid == workspace, Artifact.content_ref == ContentObject.ref),
        )
        await uow.execute(sa.delete(ContentObject).where(*unused, ContentObject.backend == 'database'))
        pending = []
        external = await uow.execute(sa.select(ContentObject.ref).where(*unused, ContentObject.backend != 'database'))
        for ref in external.scalars():
            # Retire the unreferenced locator under a unique retry key before any object I/O.
            # A new upload of identical bytes must never revive a key the sweeper is deleting.
            retired = 'ct1_' + secrets.token_hex(32)
            await uow.execute(
                sa.update(ContentObject)
                .where(ContentObject.workspace_uuid == workspace, ContentObject.ref == ref)
                .values(ref=retired, owner_type=RETIRED_IMAGE)
            )
            pending.append(retired)
        return pending
