"""Host-only transfer between a live conversation and an isolated EBA assignment."""

from __future__ import annotations

import asyncio
import hashlib

from .run_context import run_context
from ...storage.artifact_references import MAX_INPUT_FILES
from . import output_files
from .run_ledger_store import HandoffConflict
from .session_registry import get_session_registry


def _selection(items):
    if (
        not isinstance(items, list)
        or not 1 <= len(items) <= MAX_INPUT_FILES
        or any(not isinstance(key, str) or not key for key in items)
        or len(set(items)) != len(items)
    ):
        raise ValueError('Select distinct files within the input limit')


class RunFileHandoff:
    """An explicitly approved Host step. No model or runtime can construct the caller."""

    def __init__(self, handoffs, caller, query, occurrence_id):
        if not isinstance(occurrence_id, str) or not occurrence_id.strip() or len(occurrence_id) > 128:
            raise ValueError('A stable step occurrence is required')
        self.handoffs = handoffs
        self.ap = handoffs.ap
        self.caller = caller
        self.query = query
        self.parent = run_context(query).run_id
        if not self.parent:
            raise PermissionError('No active parent')
        key = hashlib.sha256(occurrence_id.encode()).hexdigest()
        self.request_id = f'files:{self.parent}:{key}'

    async def _authorize(self):
        from .handoff import _identity

        _, owner = _identity(self.caller, self.request_id)
        sender = await self.handoffs._authorized_caller(self.caller)
        session = await get_session_registry().get(self.parent)
        if not session or session['execution_query'] is not self.query:
            raise PermissionError('Parent run is no longer active')
        auth = session['authorization']
        state = run_context(self.query)
        state.require_open(self.parent)
        scope = state.execution_context
        grant = getattr(self.query, '_output_publication', None)
        if (
            not isinstance(grant, dict)
            or [grant.get('manager_type'), grant.get('manager_id')] != owner
            or not auth['available_apis'].get('input_attachments')
            or not auth['available_apis'].get('output_commit')
            or not auth['available_apis'].get('output_reply')
            or auth['workspace_id'] != sender.workspace_uuid
            or (scope.instance_uuid, scope.workspace_uuid, scope.placement_generation)
            != (sender.instance_uuid, sender.workspace_uuid, sender.placement_generation)
        ):
            raise PermissionError('A conversation and its authorized publication manager are required')
        live = await self.ap.artifact_publication_service.snapshot_for_run(
            scope, auth['processor_type'], auth['processor_id']
        )
        if live != grant:
            raise PermissionError('Parent publication grant changed')
        return sender, auth

    async def publish_and_submit(self, agent_id: str, text: str, refs: list[str], *, ttl_seconds=300):
        """Publish exactly the approved input snapshots, then transfer them using ordinary queue holds."""
        _selection(refs)
        refs = refs.copy()
        async with self.handoffs._file_submissions.setdefault(self.request_id, asyncio.Lock()):
            return await self._submit(agent_id, text, refs, ttl_seconds)

    async def _submit(self, agent_id, text, refs, ttl_seconds):
        sender, auth = await self._authorize()
        if (
            not isinstance(agent_id, str)
            or not agent_id
            or agent_id == auth['processor_id']
            or not isinstance(text, str)
            or not text.strip()
            or len(text) > 20000
        ):
            raise ValueError('An independent target and an instruction are required')
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise ValueError('Invalid dispatch lifetime')
        from .handoff import _digest, _identity

        run_id, owner = _identity(sender, self.request_id)
        selection = _digest([agent_id, text, refs, ttl_seconds])
        previous = await self.handoffs.store.get_run_authorization(run_id)
        if previous:
            prior = previous.get('handoff', {})
            if prior.get('parent_run_id') != self.parent or prior.get('selection') != selection:
                raise HandoffConflict('Request key is already in use')
            receipt = await self.handoffs.receipt(sender, self.request_id)
            return dict(run_id=run_id, status=receipt['status'], request_id=self.request_id)

        binding = await self.handoffs._binding(sender, agent_id)
        state = run_context(self.query)
        publication = await self.ap.artifact_publication_service.snapshot_for_run(
            state.execution_context, binding.processor_type, binding.processor_id
        )
        if not publication or [publication['manager_type'], publication['manager_id']] != owner:
            raise PermissionError('The target must publish to the same manager')
        inputs = state.inputs
        if not set(refs).issubset(inputs.entries):
            raise PermissionError('Unknown parent input')
        # Existing uploads must belong to the same caller. Never copy an inaccessible
        # asset into their account merely because a different Run can read it.
        existing = {ref: inputs.entries[ref].asset for ref in refs if inputs.entries[ref].asset}
        if existing:
            await self.ap.artifact_service.input_metadata(sender, list(existing.values()))
        selected = {}
        for ref in refs:
            if ref in existing:
                continue
            data, meta = await inputs.read(self.ap, self.query, self.parent, state.execution_context, ref)
            receipt = await output_files.register_output_bytes(
                self.ap,
                self.query,
                self.parent,
                meta['name'],
                data,
                meta['mime_type'],
                'handoff-' + hashlib.sha256(ref.encode()).hexdigest(),
            )
            selected[ref] = receipt['file']['id']
        if selected:
            result = await output_files.commit_run_files(
                self.ap, self.query, list(selected.values()), run_id=self.parent
            )
            existing.update({ref: item['artifact_id'] for ref, item in zip(selected, result['items'], strict=True)})
        sender, _ = await self._authorize()
        request = dict(
            source='api',
            text=text,
            parent_run_id=self.parent,
            selection=selection,
            publication=publication,
            artifact_ids=[existing[ref] for ref in refs],
        )
        receipt = await self.handoffs._accept(
            sender, run_id, owner, self.request_id, request, binding, run_id, ttl_seconds
        )
        return dict(receipt, request_id=self.request_id)

    async def collect(self, artifact_ids: list[str]):
        """Import only selected, published results. Delivery remains a separate, authorized operation."""
        _selection(artifact_ids)
        artifact_ids = artifact_ids.copy()
        sender, _ = await self._authorize()
        receipt = await self.handoffs.receipt(sender, self.request_id)
        if receipt['status'] != 'completed' or not set(artifact_ids).issubset(receipt['output_artifact_ids']):
            raise PermissionError('No such completed output for this assignment')
        row = await self.handoffs.store.get_run_authorization(receipt['run_id'])
        if row.get('handoff', {}).get('parent_run_id') != self.parent:
            raise PermissionError('Different parent')
        ids = []
        for key in artifact_ids:
            result = await self.ap.artifact_service.read(sender, key)
            await self._authorize()
            meta = result['metadata']
            item = await output_files.register_output_bytes(
                self.ap,
                self.query,
                self.parent,
                meta['name'],
                result['content'],
                meta['mime_type'],
                'receipt-' + hashlib.sha256(key.encode()).hexdigest(),
            )
            ids.append(item['file']['id'])
        return ids
