"""Per-invocation input selection, authorization, byte budgets and drain."""

from __future__ import annotations

import asyncio
import contextlib
import mimetypes
from collections import Counter
from dataclasses import dataclass, field
from functools import partial

from langbot_plugin.api.entities.builtin.runner.input import MAX_INPUT_BATCH_BYTES

from ...api.context import ExecutionContext, RequestContext
from ...i18n import t
from ...storage.artifact_reader import read_artifact_content
from ...storage.artifact_references import InputHold
from ...storage.artifacts import InputBindingDenied, input_binding
from . import input_media
from .dashboard_inputs import admission_scope, dashboard_upload
from .input_spool import MAX_CHUNK_BYTES, RunSpool, Snapshot, SpoolError


@dataclass(frozen=True, slots=True)
class InputGrant:
    """Trusted selection kept out of the event. The run ledger authorizes the actual read."""

    sender: RequestContext
    ids: frozenset[str]
    hold: InputHold | None = None
    required_permission: str | None = None
    required: frozenset[str] = frozenset()

    @classmethod
    async def prepare(
        cls, service, sender, ids, agent_input, *, hold=None, required_permission=None, required=frozenset()
    ):
        files = await service.input_metadata(sender, ids, hold=hold, required=required)
        input_media.append_artifacts(agent_input, files)
        return cls(
            sender,
            frozenset(item['id'] for item in files),
            hold=hold,
            required_permission=required_permission,
            required=required,
        )

    @classmethod
    async def for_task(
        cls,
        service,
        execution,
        owner: RequestContext,
        ids,
        agent_input,
        *,
        hold,
        required_permission=None,
        required=frozenset(),
    ):
        """Only the host supplies the original principal and execution identity."""
        if not isinstance(hold, InputHold) or (
            owner.instance_uuid,
            owner.workspace_uuid,
            owner.placement_generation,
        ) != (
            execution.instance_uuid,
            execution.workspace_uuid,
            execution.placement_generation,
        ):
            raise InputBindingDenied('Missing or mismatched task identity')
        with input_binding():
            return await cls.prepare(
                service,
                owner,
                ids,
                agent_input,
                hold=hold,
                required_permission=required_permission,
                required=required,
            )


@dataclass(slots=True)
class RunInput:
    """A ref pins its source. A materialized copy never grants access by itself."""

    ref: str
    component: input_media.MediaComponent | None = field(repr=False)
    asset: str | None = None
    whole_only: bool = False
    materialized: str | None = None
    pending: asyncio.Task | None = field(default=None, repr=False)
    snapshot: Snapshot | None = field(default=None, repr=False)

    def metadata(self, snapshot):
        return {
            'ref': self.ref,
            'name': getattr(self.component, 'name', None) or None,
            'mime_type': snapshot.mime_type,
            'size': snapshot.size,
        }


class InputReadError(Exception):
    """A selection or budget refusal safe to return to a caller."""


class RunInputs:
    """One invocation owns its reads, quotas and any in-flight source work."""

    def __init__(self, is_current):
        self._is_current = is_current
        self.entries: dict[str, RunInput] = {}
        self.grant: InputGrant | None = None
        self.lock = asyncio.Lock()
        self.spool: RunSpool | None = None
        self.read_bytes = 0
        self.content_read_bytes = 0
        self._readers: Counter[str | None] = Counter()
        self.closing = False
        self.drained = asyncio.Event()

    def register(self, query, components):
        """Only Host-provided bindings can designate a ref as an existing asset."""
        if self.closing:
            raise SpoolError('The current execution context has expired')
        explicit = self.grant.ids if self.grant else ()
        for ref, component in components.items():
            # Explicit assets retain their display component and single-chunk protocol.
            asset = ref if ref in explicit else getattr(dashboard_upload(component), 'artifact_id', None)
            entry = self.entries.setdefault(ref, RunInput(ref, component, asset=asset, whole_only=ref in explicit))
            if entry.component is not component or entry.asset != asset:
                raise InputReadError('Input reference already registered')
        for ref in explicit:
            self.entries.setdefault(ref, RunInput(ref, None, asset=ref, whole_only=True))

    def prepare(self, query, agent_input):
        previous = {ref: e.component for ref, e in self.entries.items() if e.component is not None}
        self.register(query, input_media.prepare_input_files(query, agent_input, previous))

    def _sources(self, query):
        # Directly registered sessions may not have an AgentInput envelope.
        if not self.entries and not self.closing:
            self.register(query, {ref: item.component for ref, item in input_media.media_by_ref(query).items()})
        return self.entries

    def files(self, query):
        return {ref: e.component for ref, e in self._sources(query).items() if e.component is not None}

    def bound_assets(self, query, refs):
        entries = self._sources(query)
        if all(ref in entries and entries[ref].asset for ref in refs):
            return [entries[ref].asset for ref in refs]
        return None

    async def bind(self, ap, query, run_context) -> bool:
        """Bind one authorized union after the ledger starts. Never trust wire refs."""
        uploads = {u for entry in self._sources(query).values() if (u := dashboard_upload(entry.component))}
        if not self.grant and not uploads:
            return False
        grant = self.grant or InputGrant(next(iter(uploads)).context, frozenset())
        context = grant.sender
        if not isinstance(context, RequestContext):
            raise PermissionError('Input binding requires the original authenticated sender')
        scope = admission_scope(context)
        if any(admission_scope(u.context) != scope for u in uploads):
            raise PermissionError('Input binding requires the same sender and execution scope')
        self.check(query, getattr(run_context.trigger_principal, 'run_id', None))
        ids = list(grant.ids.union(u.artifact_id for u in uploads))
        target = self.get_spool() if uploads else None
        await ap.artifact_service.bind_run_inputs(
            context,
            run_context,
            ids,
            handoffs={u.handoff for u in uploads},
            hold=grant.hold,
            required_permission=grant.required_permission,
            required=grant.required,
        )
        # A late grant can only transfer to the original run.
        for upload in uploads:
            upload.pending.transfer(target, upload.artifact_id)
        return True

    def get_spool(self):
        if self.closing:
            raise SpoolError('The current execution context has expired')
        if self.spool is None:
            self.spool = RunSpool()
        return self.spool

    def check(self, query, run_id):
        if self.closing or not self._is_current(self, query, run_id):
            raise SpoolError('The current execution context has expired')

    @contextlib.asynccontextmanager
    async def _access(self, query, run_id, ref=None, *, chunked=False):
        """Track the operation through close. Only a single ref can own a pending platform fetch."""
        self.check(query, run_id)
        entry = self._sources(query).get(ref)
        if ref is not None and entry is None:
            raise InputReadError(f'Unknown input attachment reference: {ref}')
        self._readers[ref] += 1
        try:
            # Independent platform streams may download together. Publish only complete
            # snapshots, then serialize cursor use, charging and asset materialization.
            if entry and not entry.asset and chunked:
                await self._snapshot(query, run_id, entry, None)
            elif entry and entry.pending is not None:
                # Waiting for a sibling stream must not hold up an unrelated reader.
                await asyncio.shield(asyncio.gather(entry.pending, return_exceptions=True))
            async with self.lock:
                self.check(query, run_id)
                yield entry
                self.check(query, run_id)
        finally:
            self._readers[ref] -= 1
            if not self._readers[ref]:
                del self._readers[ref]
                if entry and entry.pending is not None:
                    task = entry.pending
                    self._cancel(task)
                    # The completion callback owns cleanup even on repeated cancellation.
                    await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            self._finish_close()

    @staticmethod
    def _cancel(task):
        if not task.cancelling():
            task.cancel()

    def _finished(self, entry, task):
        if not task.cancelled() and task.exception() is None:
            entry.snapshot = task.result()
        entry.pending = None
        self._finish_close()

    def _finish_close(self):
        if self.closing and not self._readers and not any(e.pending for e in self.entries.values()):
            if self.spool is not None:
                self.spool.close()
            self.grant = None
            self.entries.clear()
            self.drained.set()

    async def _snapshot(self, query, run_id, entry, limit: int | None) -> Snapshot:
        # Recheck after a failed attempt. Only one waiter may start the next fetch.
        while entry.pending is not None:
            await asyncio.shield(asyncio.gather(entry.pending, return_exceptions=True))
        self.check(query, run_id)
        spool = self.get_spool()
        item = entry.snapshot
        if item is None:
            # A failed or interrupted narrow read must not limit a later stream.
            adapter = getattr(query, 'adapter', None)
            task = entry.pending = asyncio.create_task(spool.acquire(entry.component, adapter, limit))
            task.add_done_callback(lambda done: self._finished(entry, done))
            try:
                item = await asyncio.shield(task)
            except asyncio.CancelledError:
                if self.closing and not asyncio.current_task().cancelling():
                    raise SpoolError('The current execution context has expired') from None
                raise
        if self.closing:
            raise SpoolError('The current execution context has expired')
        if limit is not None and item.size > limit:
            raise SpoolError('no payload is available or it exceeds the size limit')
        return item

    async def _read_bound(self, ap, query, run_id, context, assets, limit):
        if not isinstance(context, ExecutionContext):
            raise SpoolError('Input files require a trusted execution context')
        read = partial(ap.artifact_service.read_bound_run_inputs, context.for_run(run_id), max_bytes=limit)
        results = await self.get_spool().read_uploads(assets, read)
        self.check(query, run_id)
        return results

    def _remaining(self, limit):
        remaining = input_media.MAX_RUN_READ_BYTES - self.read_bytes
        if remaining <= 0:
            raise InputReadError('Input attachment read budget for this run is exhausted')
        return min(limit, remaining)

    async def read_batch(self, ap, query, run_id, context, refs):
        async with self._access(query, run_id):
            assets = self.bound_assets(query, refs)
            if not assets:
                raise InputReadError('Batch reads require bound input attachments')
            results = await self._read_bound(ap, query, run_id, context, assets, self._remaining(MAX_INPUT_BATCH_BYTES))
            # Authorize and charge every position even when two refs share an asset.
            self.read_bytes += sum(len(results[key]['content']) for key in assets)
            return assets, results

    async def _read_whole(self, ap, query, run_id, context, entry, limit):
        """Read under _access(). Transfer callers enforce their own budget."""
        if entry.asset:
            results = await self._read_bound(ap, query, run_id, context, [entry.asset], limit)
            result = results[entry.asset]
            return result['content'], result['metadata']
        item = await self._snapshot(query, run_id, entry, limit)
        payload = await item.read(0, item.size)
        self.check(query, run_id)
        return payload, entry.metadata(item)

    async def read_for_import(self, ap, query, run_id, context, ref, *, limit, check_target):
        """Recheck the selected destination after queueing, then release the lock before transfer."""
        async with self._access(query, run_id, ref) as entry:
            check_target()
            data, _ = await self._read_whole(ap, query, run_id, context, entry, limit)
            return data

    async def _runner_file(self, ap, query, run_id, context, entry, *, render):
        charge = not render or not entry.materialized
        limit = self._remaining(input_media.MAX_ATTACHMENT_BYTES) if charge else input_media.MAX_ATTACHMENT_BYTES
        payload, metadata = await self._read_whole(ap, query, run_id, context, entry, limit)
        if not entry.asset and entry.materialized:
            # Revalidate an earlier model read against its original pinned bytes.
            result = await ap.artifact_service.read_run_input(
                context.for_run(run_id), entry.materialized, max_bytes=limit, cached_content=payload
            )
            metadata = result['metadata']
        elif render and not entry.asset:
            name = (metadata['name'] or entry.ref).replace('\\', '/').rsplit('/', 1)[-1]
            mime = metadata['mime_type'].split(';', 1)[0].strip()
            if mime == 'application/octet-stream':
                mime = mimetypes.guess_type(name)[0] or mime
            metadata = await ap.artifact_service.create_run_input(context.for_run(run_id), name, payload, mime)
        self.check(query, run_id)
        if charge:
            self.read_bytes += len(payload)
        if render:
            entry.materialized = entry.asset or metadata['id']
        return payload, metadata

    async def read(self, ap, query, run_id, context, ref, *, offset=None, length=MAX_CHUNK_BYTES, exact=False):
        """SDK single-message inputs stay whole. Binary transfers request exact byte ranges."""
        if exact:
            # _access may start a platform transfer before it takes the cursor lock.
            self.check(query, run_id)
            source = self._sources(query).get(ref)
            limit = input_media.MAX_ATTACHMENT_BYTES if source and source.whole_only else MAX_CHUNK_BYTES
            if length is ...:
                length = limit
            if type(offset) is not int or offset < 0 or type(length) is not int or not 1 <= length <= limit:
                raise ValueError('Invalid chunk range')
        async with self._access(query, run_id, ref, chunked=offset is not None) as entry:
            if offset is None or (entry.whole_only and not exact):
                result = await self._runner_file(ap, query, run_id, context, entry, render=False)
                if offset:
                    raise InputReadError('Attachment offset is past the end of the file')
                return result
            if entry.asset:
                remaining = self._remaining(input_media.MAX_ATTACHMENT_BYTES) if entry.whole_only else None
                data, metadata = await self._read_whole(
                    ap, query, run_id, context, entry, input_media.MAX_ATTACHMENT_BYTES
                )
                if remaining is not None:
                    # Bound files retain the whole-read budget, charged only for bytes returned.
                    if offset > len(data):
                        raise ValueError('Offset beyond attachment')
                    payload = data[offset : offset + length]
                    if len(payload) > remaining:
                        raise InputReadError('Input attachment read budget for this run is exhausted')
                    self.read_bytes += len(payload)
                    return payload, {**metadata, 'size': len(data)}
                item = Snapshot(len(data), metadata['mime_type'], data=data)
            else:
                item = entry.snapshot
                assert item is not None
            payload = await self.get_spool().read(item, offset, length)
            return payload, entry.metadata(item)

    async def read_content(self, ap, query, run_id, context, ref, **options):
        async with self._access(query, run_id, ref) as entry:
            remaining = input_media.MAX_RUN_READ_BYTES - self.content_read_bytes
            if remaining <= 0:
                raise InputReadError(t('Input attachment content budget for this run is exhausted'))
            payload, metadata = await self._runner_file(ap, query, run_id, context, entry, render=True)
            contents = await read_artifact_content(payload, {**metadata, 'ref': ref}, **options)
            # Continuation pays for returned content independently of source materialization.
            size = sum(len(item['text'].encode('utf-8')) for item in contents if item['type'] == 'text')
            if any(item['type'] != 'text' for item in contents):
                size += len(payload)
            if size > remaining:
                raise InputReadError(t('Input attachment content budget for this run is exhausted'))
            self.check(query, run_id)
            self.content_read_bytes += size
            return contents

    def close(self):
        if self.closing:
            return
        self.closing = True
        for entry in self.entries.values():
            if entry.pending is not None:
                self._cancel(entry.pending)
        self._finish_close()
