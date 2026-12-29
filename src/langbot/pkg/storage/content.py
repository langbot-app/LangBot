"""Tenant-scoped immutable bytes with durable database or named S3 locators."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from types import SimpleNamespace

import sqlalchemy as sa

from ..entity.persistence.content import ContentAlias, ContentObject
from ..persistence.dialect import reserve_write_lock, upsert_insert
from ..persistence.sqlite_artifact_blob import supports_incremental_blob
from ..persistence.tenant_uow import PersistenceScopeKind, TenantScopeRequiredError
from .artifact_references import KNOWLEDGE_IMAGE, consume_aliases
from .artifacts_upload import PreparedArtifactUpload
from .scope import require_active_scope
from .provider import HARD_MAX_STORAGE_OBJECT_BYTES, normalize_read_limit


_IMAGE_PUBLISH_ATTEMPTS = 3


class ContentIntegrityError(ValueError):
    """Persisted bytes no longer match their immutable metadata."""


class ContentStore:
    def __init__(self, ap):
        self.ap = ap
        self._providers = {}
        self._provider_lock = asyncio.Lock()
        self._cleanup_tasks = set()

    def delete_after_transaction(self, provider, key, *, committed):
        gate = self.ap.persistence_mgr.create_after_commit_gate()
        if gate is None:
            raise RuntimeError('Content cleanup requires an active transaction')

        def completed(future):
            if (not future.cancelled()) != committed:
                return

            async def cleanup():
                try:
                    await provider.delete(key)
                except Exception:
                    self.ap.logger.exception('Failed to remove unreferenced content object')

            task = asyncio.create_task(cleanup())
            self._cleanup_tasks.add(task)
            task.add_done_callback(self._cleanup_tasks.discard)

        gate.add_done_callback(completed)

    def _config(self):
        return self.ap.instance_config.data.get('storage', {}).get('content', {}) or {}

    def supports_streamed_artifacts(self) -> bool:
        return self._config().get('backend', 'database') == 'database' and supports_incremental_blob(
            self.ap.persistence_mgr.get_db_engine()
        )

    @staticmethod
    async def _save_complete(provider, key, value):
        operation = asyncio.create_task(provider.save(key, value))
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError:
            # A boto thread may still be writing; rollback deletion must run after it ends.
            while not operation.done():
                try:
                    await asyncio.shield(operation)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not operation.cancelled():
                operation.exception()
            raise

    async def _validate(self, context):
        await require_active_scope(self.ap, context)

    async def _s3(self, name, locator=None):
        config = (self._config().get('backends') or {}).get(name)
        if not isinstance(config, dict) or config.get('type', 's3') != 's3':
            raise ValueError(f'Content backend {name!r} is not configured')
        identity = {
            'endpoint_url': config.get('endpoint_url', '').rstrip('/'),
            'bucket': config.get('bucket', 'langbot-storage'),
            'region': config.get('region', 'us-east-1'),
        }
        if locator is not None and any(locator.get(key) != value for key, value in identity.items()):
            raise ValueError('Historical content backend location has changed')
        async with self._provider_lock:
            if name not in self._providers:
                from .providers.s3storage import S3StorageProvider

                proxy = SimpleNamespace(
                    instance_config=SimpleNamespace(data={'storage': {'s3': config}}), logger=self.ap.logger
                )
                provider = S3StorageProvider(proxy)
                await provider.initialize()
                self._providers[name] = (provider, identity)
            provider, initialized_identity = self._providers[name]
            if identity != initialized_identity:
                raise ValueError('A named content backend cannot change location while running')
            return provider, identity

    async def put(self, context, *, owner_type, owner, key, value):
        await self._validate(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            return await self._put(uow, context.workspace_uuid, owner_type, owner, key, value)

    async def _put(self, uow, workspace, owner_type, owner, key, value, *, public_key=None):
        if not isinstance(value, (bytes, PreparedArtifactUpload)) or len(value) > HARD_MAX_STORAGE_OBJECT_BYTES:
            raise ValueError('Content must be bytes within the storage size limit')
        if not isinstance(owner_type, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', owner_type):
            raise ValueError('Invalid content owner type')
        if not isinstance(owner, str) or not owner or len(owner) > 255 or not isinstance(key, str) or not key:
            raise ValueError('Content owner and key are required')
        digest = value.digest if isinstance(value, PreparedArtifactUpload) else hashlib.sha256(value).hexdigest()
        identity = json.dumps([workspace, owner_type, owner, key, digest, public_key], separators=(',', ':'))
        ref = 'ct1_' + hashlib.sha256(identity.encode()).hexdigest()
        if isinstance(value, PreparedArtifactUpload):
            if (
                owner_type != 'artifact'
                or key != owner
                or public_key is not None
                or not self.supports_streamed_artifacts()
            ):
                raise ValueError('A prepared upload requires private SQLite Artifact storage')
            await uow.insert_sqlite_artifact_content(
                ref=ref, artifact_id=owner, stream=value.stream, size=value.size, digest=digest
            )
            return ref
        # Artifact IDs are minted per creation. An existence probe cannot
        # save a write for a new asset. The upsert remains the final arbiter.
        if owner_type != 'artifact':
            lookup = sa.select(ContentObject.ref).where(
                ContentObject.workspace_uuid == workspace, ContentObject.ref == ref
            )
            if owner_type == KNOWLEDGE_IMAGE:
                # Protect the key against GC's FOR UPDATE, deletion and retirement while
                # allowing other publishers and foreign key checks to share the row.
                await reserve_write_lock(uow, self.ap.persistence_mgr, ContentObject, ContentObject.ref == '')
                lookup = lookup.with_for_update(read=True, key_share=True)
            if (await uow.execute(lookup)).scalar_one_or_none() is not None:
                return ref
        backend = self._config().get('backend', 'database')
        locator = None
        if backend != 'database':
            provider, location = await self._s3(backend)
            # Unique publication keys cannot overwrite objects referenced by a committed version.
            import uuid

            # shortcut: process crashes can leave UUID uploads; reclaim only aged keys absent from committed locators.
            object_key = f'content/{workspace}/{uuid.uuid4().hex}'
            self.delete_after_transaction(provider, object_key, committed=False)
            await self._save_complete(provider, object_key, value)
            locator = {**location, 'key': object_key}
        values = dict(
            ref=ref,
            workspace_uuid=workspace,
            public_media=public_key is not None,
            public_key=public_key,
            owner_type=owner_type,
            owner=owner,
            key=key,
            digest=digest,
            size=len(value),
            backend=backend,
            locator=locator,
            value=value if backend == 'database' else None,
        )
        # Concurrent publishers can collide on either ref or (workspace_uuid, ref).
        # Both identify the same immutable content, so let either constraint arbitrate.
        insert = upsert_insert(self.ap.persistence_mgr, ContentObject).values(**values).on_conflict_do_nothing()
        for _ in range(_IMAGE_PUBLISH_ATTEMPTS):
            if (await uow.execute(insert)).rowcount != 0:
                return ref
            # DO NOTHING did not lock the winning row. Hold it through the Artifact insert,
            # or publish our own bytes again if GC already removed or retired that row.
            if owner_type == KNOWLEDGE_IMAGE and (await uow.execute(lookup)).scalar_one_or_none() is None:
                continue
            if locator is not None:
                self.delete_after_transaction(provider, object_key, committed=True)
            return ref
        raise RuntimeError('Knowledge image content disappeared repeatedly during publication')

    @staticmethod
    def _validate_ref(ref):
        if not isinstance(ref, str) or not re.fullmatch(r'ct1_[0-9a-f]{64}', ref):
            raise FileNotFoundError('Unknown content reference')

    async def _row(self, uow, workspace, ref, *, metadata_only=False):
        self._validate_ref(ref)
        columns = (ContentObject.size, ContentObject.digest) if metadata_only else (ContentObject.__table__,)
        row = (
            (
                await uow.execute(
                    sa.select(*columns).where(ContentObject.workspace_uuid == workspace, ContentObject.ref == ref)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise FileNotFoundError('Unknown content reference')
        return row

    async def _read(self, row, max_bytes):
        limit = normalize_read_limit(max_bytes)
        if row['size'] > limit:
            raise ValueError('Content exceeds the read size limit')
        if row['backend'] == 'database':
            value = bytes(row['value'])
        else:
            provider, _ = await self._s3(row['backend'], row['locator'])
            value = await provider.load_bounded(row['locator']['key'], max_bytes=limit)
        return self._validated_value(value, row, limit)

    @staticmethod
    def _validated_value(value, metadata, max_bytes):
        if metadata['size'] > normalize_read_limit(max_bytes):
            raise ValueError('Content exceeds the read size limit')
        if len(value) != metadata['size'] or hashlib.sha256(value).hexdigest() != metadata['digest']:
            raise ContentIntegrityError('Persisted content failed digest verification')
        return value

    async def get(self, context, ref, *, max_bytes=HARD_MAX_STORAGE_OBJECT_BYTES):
        await self._validate(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            row = await self._row(uow, context.workspace_uuid, ref)
            return await self._read(row, max_bytes)

    async def metadata(self, context, ref):
        """Read immutable size and digest without loading the content body."""
        await self._validate(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            return dict(await self._row(uow, context.workspace_uuid, ref, metadata_only=True))

    async def size(self, context, ref):
        return (await self.metadata(context, ref))['size']

    async def delete(self, context, ref):
        """Remove an unreferenced object; callers must release their business references first."""
        await self._validate(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            row = await self._row(uow, context.workspace_uuid, ref)
            await uow.execute(
                sa.delete(ContentObject).where(
                    ContentObject.workspace_uuid == context.workspace_uuid, ContentObject.ref == ref
                )
            )
            if row['backend'] != 'database':
                provider, _ = await self._s3(row['backend'], row['locator'])
                self.delete_after_transaction(provider, row['locator']['key'], committed=True)

    async def save_alias(self, context, object_key, *, owner_type, owner, value):
        await self._validate(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            ref = await self._put(uow, context.workspace_uuid, owner_type, owner, object_key, value)
            await uow.execute(
                upsert_insert(self.ap.persistence_mgr, ContentAlias)
                .values(workspace_uuid=context.workspace_uuid, key=object_key, content_ref=ref)
                .on_conflict_do_update(index_elements=['workspace_uuid', 'key'], set_={'content_ref': ref})
            )

    async def alias_ref(self, context, object_key):
        await self._validate(context)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            return (
                await uow.execute(
                    sa.select(ContentAlias.content_ref).where(
                        ContentAlias.workspace_uuid == context.workspace_uuid, ContentAlias.key == object_key
                    )
                )
            ).scalar_one_or_none()

    async def delete_alias(self, context, object_key):
        await self.delete_aliases(context, [object_key])

    async def delete_aliases(self, context, object_keys):
        """Remove caller-authorized handles, leaving all other holders intact."""
        if isinstance(object_keys, str):
            raise ValueError('Expected a collection of storage keys')
        targets = dict.fromkeys(object_keys)
        if targets:
            await self._validate(context)
            await consume_aliases(self.ap.persistence_mgr, context.workspace_uuid, targets)

    async def save_public_media(self, key, value):
        self._media_key(key)
        scope = self.ap.persistence_mgr.current_scope()
        if scope is None or scope.kind != PersistenceScopeKind.WORKSPACE:
            raise TenantScopeRequiredError('Publishing media requires a trusted Workspace scope')
        workspace = dict(scope.settings)['langbot.workspace_uuid']
        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            return await self._put(uow, workspace, 'public_media', key, key, value, public_key=key)

    @staticmethod
    def _media_key(key):
        if not isinstance(key, str) or not re.fullmatch(r'media_cache/[a-f0-9]{32,64}(?:\.[a-zA-Z0-9]{1,10})?', key):
            raise ValueError('Invalid public media key')

    async def get_public_media(self, key, *, max_bytes=HARD_MAX_STORAGE_OBJECT_BYTES):
        self._media_key(key)
        async with self.ap.persistence_mgr.public_media_uow(key) as uow:
            row = (
                (
                    await uow.execute(
                        sa.select(ContentObject.__table__)
                        .where(ContentObject.public_media.is_(True), ContentObject.public_key == key)
                        .limit(1)
                    )
                )
                .mappings()
                .first()
            )
            return None if row is None else await self._read(row, max_bytes)

    async def shutdown(self):
        # Let transaction completion callbacks enqueue cleanup before closing their clients.
        await asyncio.sleep(0)
        if self._cleanup_tasks:
            await asyncio.gather(*self._cleanup_tasks)
        for provider, _ in self._providers.values():
            await provider.shutdown()
        self._providers.clear()
