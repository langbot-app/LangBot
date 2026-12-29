"""One assistant workspace bound to a trusted owner, placement and storage policy per request."""

from __future__ import annotations

import base64

from langbot_plugin.box import client as box_client
from langbot_plugin.box.errors import BoxValidationError

from .backend_policy import WORKSPACE_FILE_LIMIT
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

    async def _run(self, request: box_client.WorkspaceOperation) -> dict:
        return await self.store.history.run(self.execution, self.spec, self._transfer, request)

    async def operate(self, request: box_client.WorkspaceOperation) -> dict:
        if request.action == 'list':
            state = await self._run(request)
            actions = set(state['actions'])
            if 'read' in actions:
                actions.add('search')
                if 'write' in actions:
                    actions.add('edit')
            return {**state, 'actions': sorted(actions)}
        if request.action not in ('edit', 'search'):
            return await self._run(request)
        version = request.version
        if request.action == 'edit':
            state = await self._run(box_client.WorkspaceOperation(action='list'))
            if request.expected_revision != state['revision']:
                raise BoxValidationError('Checkpoint changed. Refresh the version list')
            if not {'read', 'write'} <= set(state['actions']):
                raise BoxValidationError('Editing is unavailable for this workspace')
            version = state['branches'][state['active']]
        item = await self._run(box_client.WorkspaceOperation(action='read', version=version, path=request.path))
        data = base64.b64decode(item['content_base64'], validate=True)
        try:
            contents = data.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise BoxValidationError('Select a UTF-8 project file') from exc
        if request.action == 'search':
            # Bound the response even for a single very long matching line.
            matches = [i for i, line in enumerate(contents.splitlines(), 1) if request.text in line]
            return {'lines': matches[:100], 'truncated': len(matches) > 100}
        start = contents.find(request.text)
        if start < 0 or start != contents.rfind(request.text):
            raise BoxValidationError('Edit requires exactly one match')
        updated = contents.replace(request.text, request.replacement, 1).encode('utf-8')
        if len(updated) > WORKSPACE_FILE_LIMIT:
            raise BoxValidationError('Workspace writes cannot exceed 1 MiB')
        return await self._run(
            box_client.WorkspaceOperation(
                action='write',
                expected_revision=request.expected_revision,
                path=request.path,
                content_base64=base64.b64encode(updated).decode('ascii'),
            )
        )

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
