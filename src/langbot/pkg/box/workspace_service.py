"""One assistant workspace bound to a trusted owner, placement and storage policy per request."""

from __future__ import annotations

from langbot_plugin.box import client as box_client
from langbot_plugin.box.errors import BoxValidationError

from .checkpoints import WorkspaceCheckpoints


class AssistantWorkspace:
    def __init__(self, box, storage, execution, spec):
        storage.require_backend(spec.backend)
        self.execution = execution
        self.spec = spec
        self.action = box.action_context(execution)
        self.store = WorkspaceCheckpoints(box.ap)
        if not storage.supports_checkpoints(spec.backend):
            raise BoxValidationError('The selected workspace storage does not support checkpoints')
        if storage.managed_pool and (not spec.managed_assistant or spec.credential_source != 'platform'):
            raise BoxValidationError('Managed checkpoints require the platform assistant file pool')
        self._checkpoint = getattr(box.client, 'workspace_checkpoint', None)
        if self._checkpoint is None:
            raise BoxValidationError('Upgrade the Box SDK and Runtime to use checkpoints')

    async def _transfer(self, spec, **params):
        return await self._checkpoint(spec, self.action, **params)

    async def operate(self, request: box_client.WorkspaceOperation) -> dict:
        return await self.store.history.run(self.execution, self.spec, self._transfer, request)

    async def checkpoint(self, *, restore=False, only_if_dirty=False, pending_generation=None):
        if restore:
            return await self.store.restore(self.execution, self.spec, self._transfer)
        writer, info = await self._transfer(self.spec, identity=True)
        if only_if_dirty:
            _, head = await self.store.current(self.execution)
            if (
                info['awake']
                or not info['exists']
                or not info['activity']
                or (head and writer != head['writer'])
                or (pending_generation is not None and head.get('pending_files') != pending_generation)
                or (not head.get('pending_files') and head.get('activity') == info['activity'])
            ):
                return
        return await self.store.save(self.execution, self.spec, self._transfer, activity=info['activity'])

    async def pending_status(self, expected_writer):
        writer, info = await self._transfer(self.spec, identity=True)
        if not info['exists'] or writer != expected_writer:
            return {
                'checkpoint_status': 'recovery_required',
                'reason': 'Unsaved files are unavailable. Explicitly restore the last saved checkpoint or reset the project.',
            }
        return {'checkpoint_status': 'unsaved'}

    async def prepare(self, payload):
        managed = self.spec.managed_assistant
        raw, head = await self.store.current(self.execution)
        if head.get('checkout'):
            raise BoxValidationError('Finish the pending file checkout before opening this workspace')
        if managed and not head.get('pending_files') and 'activity' not in head and not head.get('entries'):
            # A reset while captures were disabled has no Runtime writer to resume.
            # Retain the raw compare-and-swap fence, but do not restore a tombstone.
            head = {}
        if not managed and not head:
            return None
        writer, kept = await self._transfer(self.spec, identity=True)
        if head.get('pending_files') and (not managed or not kept['exists'] or writer != head['writer']):
            raise BoxValidationError(
                'Unsaved workspace files are unavailable. Explicitly restore the last saved checkpoint or reset the project.'
            )
        if head.get('revision') and 'entries' in head:
            if writer != head['writer'] and (
                kept['exists'] or self.execution.placement_generation <= head['generation']
            ):
                raise BoxValidationError('A different Runtime owns this checkpoint. Explicit restore is required')
            if not kept['exists']:
                installed = await self.store.restore(
                    self.execution, self.spec, self._transfer, expected_revision=head['revision']
                )
                if managed:
                    raw, head = await self.store.current(self.execution)
                    if head.get('revision') != installed['revision']:
                        raise BoxValidationError('The workspace changed during checkpoint restore')
        if not managed:
            return None
        if kept['exists'] or 'entries' in head:
            # An idle slot can expire after inspection. Never reopen a saved project as empty.
            payload['require_workspace_files'] = True

        async def mark_pending(generation):
            await self.store.mark_pending(self.execution, raw, head, writer, generation)

        return mark_pending
