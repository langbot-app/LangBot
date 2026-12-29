"""Publish quiescent assistant workspaces to the tenant's private ContentStore."""

import asyncio
import datetime
import hashlib
import json
import uuid

import sqlalchemy as sa
from langbot_plugin.box.errors import BoxSessionConflictError, BoxValidationError

from ..entity.persistence.metadata import WorkspaceMetadata
from ..entity.persistence.workspace import WorkspaceExecutionState
from ..persistence.dialect import lock_rows_for_write
from ..persistence.dialect import upsert_insert
from ..persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata
from .checkpoint_history import CheckpointHistory, merge_unloaded, require_settled, visible_entries

LAST_USED_KEY = 'assistant_sandbox_last_used'
_HEAD_KEY = 'assistant_sandbox_checkpoint'


class WorkspaceCheckpoints:
    def __init__(self, ap):
        self.ap = ap
        self.store = ap.storage_mgr.content_store
        self.history = CheckpointHistory(self)

    async def current(self, context):
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            raw = await get_workspace_metadata(uow, context.workspace_uuid, _HEAD_KEY)
        return raw, json.loads(raw) if raw else {}

    async def mark_pending(self, context, raw, head, writer, session_generation):
        """Fence an editable cache before use. A first write is not a saved version."""
        require_settled(head)
        if head and head['writer'] != writer:
            raise BoxValidationError('The workspace checkpoint writer has changed')
        if head.get('pending_files') == session_generation:
            return
        await self._replace(context, raw, {**head, 'writer': writer, 'pending_files': session_generation})

    async def _replace(self, context, raw, head, *, touch=False):
        """Publish the new revision atomically, including the first concurrent publication."""
        workspace = context.workspace_uuid
        value = json.dumps(head, separators=(',', ':'))
        async with self.ap.persistence_mgr.tenant_uow(workspace) as uow:
            if touch:
                # Same lock order as idle cleanup. Rejected or rolled-back changes never extend retention.
                await upsert_workspace_metadata(
                    uow,
                    workspace,
                    LAST_USED_KEY,
                    datetime.datetime.now(datetime.UTC).isoformat(),
                    target=self.ap.persistence_mgr,
                )
            await lock_rows_for_write(uow, WorkspaceExecutionState, WorkspaceExecutionState.workspace_uuid == workspace)
            if raw is None:
                statement = (
                    upsert_insert(self.ap.persistence_mgr, WorkspaceMetadata)
                    .values(workspace_uuid=workspace, key=_HEAD_KEY, value=value)
                    .on_conflict_do_nothing(index_elements=['workspace_uuid', 'key'])
                )
            else:
                statement = (
                    sa.update(WorkspaceMetadata)
                    .where(
                        WorkspaceMetadata.workspace_uuid == workspace,
                        WorkspaceMetadata.key == _HEAD_KEY,
                        WorkspaceMetadata.value == raw,
                    )
                    .values(value=value)
                )
            changed = await uow.execute(statement)
            if changed.rowcount != 1:
                raise BoxValidationError('A newer checkpoint or takeover won the write; source files were kept')
            # Recheck the captured placement within the write transaction.
            await self.store._validate(context)
        return value

    async def save(self, context, spec, transfer, *, activity=None):
        attempt = uuid.uuid4().hex
        try:
            return await self._save_pages(context, spec, transfer, activity, attempt)
        except BaseException:
            try:
                await transfer(spec, attempt=attempt, abort=True)
            except Exception:
                self.ap.logger.exception('Could not release the checkpoint capture plan')
            raise

    async def _store_delta(self, context, refs, delta):
        for key in delta.keys() - refs.keys():
            refs[key] = await self.store.put(
                context, owner_type='workspace_checkpoint', owner='assistant', key=key, value=delta[key]
            )

    async def _save_pages(self, context, spec, transfer, activity, revision):
        from langbot_plugin.box import workspace_checkpoint as codec

        raw, old = await self.current(context)
        require_settled(old)
        previous = old.get('blobs', {})
        writer, archive = await transfer(spec, known=previous, attempt=revision)
        if old and old['writer'] != writer:
            raise BoxValidationError('This Runtime is no longer the checkpoint writer')
        limit = codec.MAX_CHECKPOINT_BYTES
        quota = (spec.workspace_quota_mb or 64) * 1024**2
        entries, delta = await asyncio.to_thread(codec.decode, archive, limit, quota, codec.MAX_ENTRIES)
        needed = {e['sha256'] for e in entries if e['kind'] == 'file'}
        refs = {key: previous[key] for key in needed & previous.keys()}
        total, pages = len(archive), 1
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            while needed - refs.keys():
                if not delta.keys() - refs.keys():
                    raise BoxValidationError('No progress transferring checkpoint files')
                await self._store_delta(context, refs, delta)
                if needed == refs.keys():
                    break
                next_writer, archive = await transfer(spec, known=refs, attempt=revision, first=False)
                page, delta = await asyncio.to_thread(codec.decode, archive, limit, quota, codec.MAX_ENTRIES)
                if next_writer != writer or page != entries:
                    raise BoxValidationError('The source changed while checkpoint pages were being transferred')
                total += len(archive)
                pages += 1
            head = dict(
                activity=activity,
                revision=revision,
                writer=writer,
                generation=context.placement_generation,
                entries=entries,
                blobs=refs,
            )
            if 'history' in old:
                head['history'] = self.history.advance(old, revision)
            if old.get('roots'):
                merge_unloaded(old, head)
                self.validate_tree(spec, head['entries'])
            await self._replace(context, raw, head)
            await self.history.collect(uow, context, old, head)
        return {
            'revision': revision,
            'entries': len(head['entries']),
            'new_blobs': len(needed - previous.keys()),
            'transfer_bytes': total,
            'pages': pages,
        }

    async def restore(self, context, spec, transfer, *, expected_revision=None):
        raw, head = await self.current(context)
        if expected_revision is not None and head.get('revision') != expected_revision:
            raise BoxValidationError('The checkpoint selected for automatic handoff has changed')
        if 'entries' not in head or (head.get('pending_files') and 'activity' not in head and not head['entries']):
            raise BoxValidationError('No checkpoint is available')
        if head.get('pending_files'):
            if expected_revision is not None:
                raise BoxValidationError('Unsaved workspace changes require explicit recovery')
            # The install CAS clears this only on successful verification or publication.
            head.pop('pending_files')
        writer, info = await transfer(spec, identity=True)
        if head.get('checkout'):
            if expected_revision is not None or info['exists'] or context.placement_generation <= head['generation']:
                require_settled(head)
            # A failed owner can no longer answer. On explicit takeover only, use the last committed tree.
            head.pop('checkout')
        return await self.install(context, spec, transfer, raw, head, writer, info)

    @staticmethod
    def supports_checkout(info):
        # Older SDK clients can forward the identity dictionary but have no exchange codec.
        from langbot_plugin.box import workspace_checkpoint as codec

        return info.get('atomic_checkout') is True and callable(getattr(codec, 'manifest_digest', None))

    @staticmethod
    def validate_tree(spec, entries):
        from langbot_plugin.box import workspace_checkpoint as codec

        codec.validate(entries, quota=(spec.workspace_quota_mb or 64) * 1024**2, max_entries=codec.MAX_ENTRIES)

    @staticmethod
    async def verify(spec, transfer, head, limit=None):
        from langbot_plugin.box import workspace_checkpoint as codec

        manifest = await asyncio.to_thread(codec.encode, visible_entries(head), {}, limit or codec.MAX_CHECKPOINT_BYTES)
        # Cancellation verifies the existing tree without preparing a new exchange.
        attempt = head['revision'] if head.get('checkout') else ''
        actual, _ = await transfer(spec, archive=manifest, verify=True, attempt=attempt)
        if actual != head['writer']:
            raise BoxValidationError('Box Runtime changed during checkout')

    async def install(
        self, context, spec, transfer, raw, head, writer, info, *, previous=None, target=None, delta=None
    ):
        """Check the target once before claiming a checkout, including a direct edit."""
        from langbot_plugin.box import workspace_checkpoint as codec

        delta = delta or {}
        entries = visible_entries(head)
        needed = {e['sha256'] for e in head['entries'] if e['kind'] == 'file'}
        if needed != head['blobs'].keys() | delta.keys():
            raise BoxValidationError('Checkpoint blob index differs from the manifest')
        if len(entries) > info.get('max_entries', codec.MAX_ENTRIES):
            raise BoxValidationError('Target workspace entry limit exceeded')
        limit = min(info['limit'], codec.MAX_CHECKPOINT_BYTES)
        try:
            self.validate_tree(spec, head['entries'])
            if entries is not head['entries']:
                self.validate_tree(spec, entries)
            manifest_page = await asyncio.to_thread(codec.encode, entries, {}, limit)
        except ValueError as exc:
            raise BoxValidationError(str(exc)) from exc
        sizes = {e['sha256']: e['size'] for e in entries if e['kind'] == 'file'}
        budget = limit - len(manifest_page)
        if any(codec.blob_size(size) > budget for size in sizes.values()):
            raise BoxValidationError('A single checkpoint file exceeds the target transfer limit')
        revision = uuid.uuid4().hex
        pages, used = [[]], 0
        existing, options = set(), {}
        if previous is not None:
            if 'checkout' not in previous:
                # Refuse dirty trees before claiming. The Runtime verifies again at exchange.
                await self.verify(spec, transfer, previous, limit)
                raw = await self._replace(context, raw, {**previous, 'checkout': target})
            elif previous['checkout'] != target:
                raise BoxValidationError('Another file checkout is pending')
            current = visible_entries(previous)
            existing = {e['sha256'] for e in current if e['kind'] == 'file'}
            options['replace_digest'] = await asyncio.to_thread(codec.manifest_digest, current)
        for key, size in sizes.items():
            if key in existing:
                continue
            if used + codec.blob_size(size) > budget:
                pages.append([])
                used = 0
            pages[-1].append(key)
            used += codec.blob_size(size)
        total = 0
        # Claim before the first install. An interrupted transaction leaves the old
        # checkpoint and owner intact; an already installed identical tree can be retried.
        started = False
        try:
            async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
                await self._store_delta(context, head['blobs'], delta)
                published = {**head, 'writer': writer, 'revision': revision, 'generation': context.placement_generation}
                await self._replace(context, raw, published, touch=target is not None)
                if previous is not None:
                    await self.history.collect(uow, context, previous, published)
                elif info['exists'] and info.get('verify_existing'):
                    actual, _ = await transfer(spec, archive=manifest_page, attempt=revision, verify=True)
                    if actual != writer:
                        raise BoxValidationError('Box Runtime changed during restore')
                    return {
                        'revision': revision,
                        'entries': len(entries),
                        'transfer_bytes': len(manifest_page),
                        'pages': 1,
                    }
                for index, keys in enumerate(pages):
                    blobs = {}
                    for key in keys:
                        data = await self.store.get(context, head['blobs'][key], max_bytes=max(1, sizes[key]))
                        if hashlib.sha256(data).hexdigest() != key:
                            raise BoxValidationError('Stored checkpoint file has a different digest')
                        blobs[key] = data
                    archive = await asyncio.to_thread(codec.encode, entries, blobs, limit) if blobs else manifest_page
                    started = True
                    actual, _ = await transfer(
                        spec,
                        archive=archive,
                        attempt=revision,
                        first=index == 0,
                        last=index == len(pages) - 1,
                        **options,
                    )
                    if actual != writer:
                        raise BoxValidationError('Box Runtime changed during restore')
                    total += len(archive)
        except BaseException as exc:
            if started:
                try:
                    await transfer(spec, attempt=revision, abort=True)
                except Exception:
                    self.ap.logger.exception('Could not clear workspace restore staging; next restore will reclaim it')
            # Only a confirmed refusal before the swap releases this attempt's claim.
            # A lost reply or a pending retry must keep the original recovery fence.
            if (
                started
                and previous is not None
                and 'checkout' not in previous
                and isinstance(exc, BoxSessionConflictError)
            ):
                await self._replace(context, raw, previous)
            raise
        return {'revision': revision, 'entries': len(entries), 'transfer_bytes': total, 'pages': len(pages)}

    async def clear(self, context, writer, delete_local, *, idle_since=None):
        raw, head = await self.current(context)
        if idle_since is not None and head and (head['writer'] != writer or head.get('checkout')):
            # A previous Runtime may still see its sleeping local files. Retention on
            # that copy has no authority to clear the checkpoint of the new owner.
            return False

        async def clear_checkpoint():
            await self._replace(
                context,
                raw,
                dict(
                    revision=uuid.uuid4().hex,
                    writer=writer,
                    generation=context.placement_generation,
                    entries=[],
                    blobs={},
                ),
            )
            if await delete_local() is False:
                return False
            async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
                await self.history.collect(uow, context, head, {})
            return True

        return await self.delete_if_idle(context, clear_checkpoint, idle_since=idle_since)

    async def delete_if_idle(self, context, delete, *, idle_since):
        """Claim the observed last use and roll it back if the Runtime is busy."""

        class WorkspaceBecameActive(Exception):
            pass

        try:
            async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
                if idle_since is not None:
                    claimed = await uow.execute(
                        sa.update(WorkspaceMetadata)
                        .where(
                            WorkspaceMetadata.workspace_uuid == context.workspace_uuid,
                            WorkspaceMetadata.key == LAST_USED_KEY,
                            WorkspaceMetadata.value == idle_since.isoformat(),
                        )
                        .values(value='')
                    )
                    if claimed.rowcount != 1:
                        return False
                if await delete() is False:
                    raise WorkspaceBecameActive()
        except WorkspaceBecameActive:
            return False
        return True
