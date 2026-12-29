"""Project operations for an authorized owner. No route can supply a backend or a host path."""

from __future__ import annotations

import base64
import hashlib
import uuid
from typing import Protocol

from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.box.client import WORKSPACE_FILE_ACTIONS, WORKSPACE_FILE_LIMIT, WorkspaceOperation

from ..entity.box_session_id import matches_logical_id
from .checkpoints import WorkspaceCheckpoints


class WorkspaceFiles(Protocol):
    async def file(self, request: WorkspaceOperation) -> dict: ...


class WorkspaceVersions(Protocol):
    async def version(self, request: WorkspaceOperation) -> dict: ...

    async def checkpoint(
        self, *, restore: bool, only_if_dirty: bool, pending_generation: str | None
    ) -> dict | None: ...


class WorkspaceProvider(WorkspaceFiles, WorkspaceVersions, Protocol):
    """A per-request binding, never cached across placements."""

    async def prepare(self, payload: dict): ...

    async def pending_status(self) -> dict: ...


class NativeProvider:
    """Box owns the only version graph. A finished writer has already committed."""

    def __init__(self, client, execution, spec, actions):
        self.client = client
        self.execution = execution
        self.spec = spec
        self.actions = actions

    async def version(self, request):
        if request.action not in self.actions:
            raise BoxValidationError(f'Workspace operation {request.action} is unavailable with this provider')
        result = await self.client.workspace_operation(self.spec, self.execution, request)
        if request.action == 'list':
            result['actions'] = list(self.actions)
        return result

    file = version

    async def checkpoint(self, *, restore, only_if_dirty, pending_generation):
        if only_if_dirty:
            return None
        # No import or second snapshot. Both explicit operations verify the durable head.
        state = await self.version(WorkspaceOperation(action='list'))
        return {**state, 'version': state['branches'][state['active']]}

    async def pending_status(self):
        return {}

    async def prepare(self, payload):
        # The Runtime opens the active branch under the same lease as the mount.
        return None


class SnapshotProvider:
    """Persist file manifests through Core; staging and installation are Runtime operations."""

    def __init__(self, ap, execution, spec, transfer):
        self.store = WorkspaceCheckpoints(ap)
        self.execution = execution
        self.spec = spec
        self.transfer = transfer

    async def version(self, request):
        if request.action == 'merge':
            raise BoxValidationError('This workspace does not support branch merges')
        return await self.store.history.run(self.execution, self.spec, self.transfer, request)

    file = version

    async def checkpoint(self, *, restore, only_if_dirty, pending_generation):
        store, execution, spec, transfer = self.store, self.execution, self.spec, self.transfer
        if restore:
            return await store.restore(execution, spec, transfer)
        writer, info = await transfer(spec, identity=True)
        if only_if_dirty:
            _, head = await store.current(execution)
            if (
                info['awake']
                or not info['exists']
                or not info['activity']
                or (head and writer != head['writer'])
                or (pending_generation is not None and head.get('pending_files') != pending_generation)
                or (not head.get('pending_files') and head.get('activity') == info['activity'])
            ):
                return
        return await store.save(execution, spec, transfer, activity=info['activity'])

    async def pending_status(self):
        _, head = await self.store.current(self.execution)
        if not head.get('pending_files'):
            return {}
        writer, info = await self.transfer(self.spec, identity=True)
        if not info['exists'] or writer != head['writer']:
            return {
                'checkpoint_status': 'recovery_required',
                'reason': 'Unsaved files are unavailable. Explicitly restore the last saved checkpoint or reset the project.',
            }
        return {'checkpoint_status': 'unsaved'}

    async def prepare(self, payload):
        store, execution, spec, transfer = self.store, self.execution, self.spec, self.transfer
        managed = spec.managed_assistant
        raw, head = await store.current(execution)
        if head.get('checkout'):
            raise BoxValidationError('Finish the pending file checkout before opening this workspace')
        if managed and not head.get('pending_files') and 'activity' not in head and not head.get('entries'):
            # A reset while captures were disabled has no Runtime writer to resume.
            # Retain the raw compare-and-swap fence, but do not restore a tombstone.
            head = {}
        if not managed and not head:
            return None
        writer, kept = await transfer(spec, identity=True)
        if head.get('pending_files') and (not managed or not kept['exists'] or writer != head['writer']):
            raise BoxValidationError(
                'Unsaved workspace files are unavailable. Explicitly restore the last saved checkpoint or reset the project.'
            )
        if head.get('revision') and 'entries' in head:
            if writer != head['writer'] and (kept['exists'] or execution.placement_generation <= head['generation']):
                raise BoxValidationError('A different Runtime owns this checkpoint. Explicit restore is required')
            if not kept['exists']:
                installed = await store.restore(execution, spec, transfer, expected_revision=head['revision'])
                if managed:
                    raw, head = await store.current(execution)
                    if head.get('revision') != installed['revision']:
                        raise BoxValidationError('The workspace changed during checkpoint restore')
        if not managed:
            return None
        if kept['exists'] or 'entries' in head:
            # An idle slot can expire after inspection. Never reopen a saved project as empty.
            payload['require_workspace_files'] = True

        async def mark_pending(generation):
            await store.mark_pending(execution, raw, head, writer, generation)

        return mark_pending


class WorkspaceService:
    """Bind deployment policy and trusted scope once, then dispatch by capability."""

    def __init__(self, box):
        self.box = box
        self.ap = box.ap

    async def require_empty_checkpoint(self, context, storage) -> None:
        raw, head = await WorkspaceCheckpoints(self.ap).current(context)
        # clear() leaves an empty writer fence. A saved project still needs migration.
        if raw is not None and (head.get('entries') != [] or head.get('blobs') != {} or 'activity' in head):
            raise BoxValidationError(
                f'Restore or reset the previous assistant checkpoint before switching to {storage.label}'
            )

    async def delete(self, execution, spec, storage, *, enabled, idle_since=None):
        action = self.box.action_context(execution)
        if spec is not None:
            storage.require_backend(spec.backend)

        async def remove():
            if storage.mounted:
                # Recheck after the lock wait. Never clear the old provider's snapshot.
                await self.require_empty_checkpoint(execution, storage)
            conditional = idle_since is not None and (storage.mounted or storage.volume_backend is not None or enabled)
            return await storage.remove(self.box.client, action, spec, idle=conditional)

        if storage.mounted and idle_since is not None:
            return await WorkspaceCheckpoints(self.ap).delete_if_idle(execution, remove, idle_since=idle_since)
        if storage.mounted or storage.volume_backend:
            return await remove()
        # Disabling future captures must not resurrect an old snapshot after a reset.
        if not enabled and (
            getattr(self.ap, 'storage_mgr', None) is None
            or (await WorkspaceCheckpoints(self.ap).current(execution))[0] is None
        ):
            return await remove()

        identify = getattr(self.box.client, 'workspace_checkpoint', None)
        if spec is not None and storage.supports_checkpoints(spec.backend) and identify is not None:
            writer, _ = await identify(spec, action, identity=True)
        else:
            writer = uuid.uuid4().hex
        return await WorkspaceCheckpoints(self.ap).clear(execution, writer, remove, idle_since=idle_since)

    async def bind(self, storage, execution, spec) -> WorkspaceProvider:
        storage.require_backend(spec.backend)
        client = self.box.client
        action = self.box.action_context(execution)
        if storage.native_actions:
            if self.box.managed_admission_required or spec.managed_assistant or not storage.compatible_client(client):
                raise BoxValidationError('Native workspace storage is unavailable on this Runtime')
            await self.require_empty_checkpoint(execution, storage)
            if spec.durable_workspace != 'assistant' or not matches_logical_id(spec.session_id, 'assistant'):
                raise BoxValidationError('Native operations require the durable assistant workspace')
            # Storage identity outlives the compute limits/backend suffix.
            return NativeProvider(
                client, action, spec.model_copy(update={'session_id': 'assistant'}), storage.native_actions
            )
        if not storage.supports_checkpoints(spec.backend):
            raise BoxValidationError('The selected workspace storage does not support checkpoints')
        if storage.managed_pool and (not spec.managed_assistant or spec.credential_source != 'platform'):
            raise BoxValidationError('Managed checkpoints require the platform assistant file pool')
        call = getattr(client, 'workspace_checkpoint', None)
        if call is None:
            raise BoxValidationError('Upgrade the Box SDK and Runtime to use checkpoints')

        async def transfer(spec, **params):
            return await call(spec, action, **params)

        return SnapshotProvider(self.ap, execution, spec, transfer)

    async def operate(self, provider: WorkspaceProvider, request: WorkspaceOperation) -> dict:
        if request.action == 'list':
            state = await provider.version(request)
            actions = set(state['actions'])
            if 'read' in actions:
                actions.add('search')
                if 'write' in actions:
                    actions.add('edit')
            return {**state, 'actions': sorted(actions)}
        if request.action not in WORKSPACE_FILE_ACTIONS:
            return await provider.version(request)
        if request.action not in ('edit', 'search'):
            return await provider.file(request)
        version = request.version
        if request.action == 'edit':
            state = await provider.version(WorkspaceOperation(action='list'))
            if request.expected_revision != state['revision']:
                raise BoxValidationError('Checkpoint changed. Refresh the version list')
            version = state['branches'][state['active']]
        item = await provider.file(WorkspaceOperation(action='read', version=version, path=request.path))
        data = base64.b64decode(item['content_base64'], validate=True)
        if len(data) > WORKSPACE_FILE_LIMIT or hashlib.sha256(data).hexdigest() != item['entry']['sha256']:
            raise BoxValidationError('Unexpected project file contents')
        try:
            contents = data.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise BoxValidationError('Select a UTF-8 project file') from exc
        if request.action == 'search':
            # Bound the response even for a single very long matching line.
            matches = [i for i, line in enumerate(contents.splitlines(), 1) if request.text in line]
            return {'lines': matches[:100], 'truncated': len(matches) > 100}
        if contents.count(request.text) != 1:
            raise BoxValidationError('Edit requires exactly one match')
        updated = contents.replace(request.text, request.replacement, 1).encode('utf-8')
        if len(updated) > WORKSPACE_FILE_LIMIT:
            raise BoxValidationError('Workspace writes cannot exceed 1 MiB')
        return await provider.file(
            WorkspaceOperation(
                action='write',
                expected_revision=request.expected_revision,
                path=request.path,
                content_base64=base64.b64encode(updated).decode('ascii'),
            )
        )
