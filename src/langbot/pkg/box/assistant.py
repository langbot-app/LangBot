"""The sandbox of the workspace assistant: one per Workspace, its files stay.

It is used through the same bindings, tools and file exchange as the sandbox of a
Runner. What differs is who it belongs to: plugins, Agents and workflows neither see
nor bind it, and its ``/workspace`` outlives the session that happens to serve it.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import datetime
import posixpath
import uuid
import weakref

import pydantic
from langbot_plugin.box.errors import BoxError, BoxValidationError
from langbot_plugin.entities.io.context import ActionContext

from ..persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata
from .backend_policy import workspace_storage
from .binding import BoxRunContext, BoxScope, SessionHandle
from .config import get_assistant_retention_days, get_box_config
from .runner import ASSISTANT_WORKSPACE, RunnerBoxService
from .managed_turn import TurnRenewals

SETTINGS_KEY = 'assistant_sandbox'
#: When the sandbox was last used (ISO time, UTC); what idle cleanup measures.
LAST_USED_KEY = 'assistant_sandbox_last_used'
#: Recording a use more often than this would only add writes.
LAST_USED_EVERY = datetime.timedelta(hours=1)
IDLE_SEC = 600
QUOTA_MB = 2048
#: How long a call waits for another conversation to finish its command.
WAIT_SEC = 60
MAX_TIMEOUT_SEC = 120
MAX_EXPORT_FILES = 10
HOME = '/workspace/.home'
#: What is installed goes where it is kept; nothing in there is run on entering.
ENVIRONMENT = {
    'HOME': HOME,
    'NPM_CONFIG_PREFIX': f'{HOME}/.npm-global',
    'PIP_DISABLE_PIP_VERSION_CHECK': '1',
    'PIP_ROOT_USER_ACTION': 'ignore',
}
_PREPARE = (
    'mkdir -p "$HOME" 2>/dev/null; unset BASH_ENV ENV PYTHONSTARTUP; '
    'export PATH="$HOME/.local/bin:$NPM_CONFIG_PREFIX/bin:$PATH"; '
)


@dataclasses.dataclass
class _SandboxTurn:
    id: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex)
    renewals: TurnRenewals = dataclasses.field(default_factory=TurnRenewals)
    # Releases are keyed by generation so retries and later uses release exactly once.
    receipts: dict[tuple[str, str, bool], tuple[ActionContext, object | None]] = dataclasses.field(default_factory=dict)


_current_turn = contextvars.ContextVar('_assistant_sandbox_turn', default=None)


class Settings(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra='forbid')
    enabled: bool = True
    network: bool = True


class SandboxUnavailable(BoxError):
    def __init__(self, state: str):
        self.state = state
        super().__init__(f'The sandbox is not available: {state}')


class AssistantSandbox:
    def __init__(self, box):
        self.box = box
        self.ap = box.ap
        self._storage_mismatch = False
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    @contextlib.asynccontextmanager
    async def turn(self):
        turn = _SandboxTurn()
        token = _current_turn.set(turn)
        try:
            yield
        finally:
            _current_turn.reset(token)
            await turn.renewals.close()
            for (session_id, generation, managed), (action, context) in turn.receipts.items():
                try:
                    finish = self.box.client.finish_managed_turn if managed else self.box.client.finish_durable_turn
                    await finish(session_id, generation, turn.id, action)
                except Exception as exc:
                    # All user-visible work is complete. The Runtime still has its idle timeout.
                    self.ap.logger.warning('Could not put the assistant sandbox to sleep: %s', type(exc).__name__)
                # A lost acknowledgement does not prove the writer is still alive.
                # Recheck its generation and quiescence instead of replaying release.
                if context is not None:
                    for _ in range(2):
                        try:
                            async with self._lock(context):
                                # Recheck the head before retrying a possibly committed save.
                                await self._transfer_checkpoint(
                                    context, restore=False, only_if_dirty=True, pending_generation=generation
                                )
                            break
                        except Exception as exc:
                            self.ap.logger.warning(
                                'Could not checkpoint the managed assistant workspace: %s', type(exc).__name__
                            )

    async def settings(self, context) -> Settings:
        if getattr(self.ap, 'persistence_mgr', None) is None:
            return Settings()
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            stored = await get_workspace_metadata(uow, context.workspace_uuid, SETTINGS_KEY)
        try:
            return Settings.model_validate_json(stored) if stored else Settings()
        except pydantic.ValidationError:
            return Settings()

    def _storage(self):
        return workspace_storage(get_box_config(self.ap), managed=self.box.managed_admission_required)

    async def _require_empty_checkpoint(self, context, storage) -> None:
        from .checkpoints import WorkspaceCheckpoints

        raw, head = await WorkspaceCheckpoints(self.ap).current(context)
        # clear() leaves an empty writer fence. A saved project still needs migration.
        if raw is not None and (head.get('entries') != [] or head.get('blobs') != {} or 'activity' in head):
            raise BoxValidationError(
                f'Restore or reset the previous assistant checkpoint before switching to {storage.label}'
            )

    async def state(self, context) -> dict:
        """Whether it can be used, and if not why: a code the interface explains."""
        settings = await self.settings(context)
        result = {'state': 'ready', 'backend': None, **settings.model_dump()}
        box = self.box
        if not box.enabled:
            return {**result, 'state': 'disabled'}
        ephemeral = box.managed_admission_required
        if ephemeral:
            result['ephemeral'] = True
        storage = self._storage()
        if not storage.compatible_client(box.client):
            return {**result, 'state': 'outdated', 'reason': f'{storage.label} requires an updated Box SDK'}
        status = await box.get_status(context)
        features = status.get('features') or ()
        backend = status.get('backend') or {}
        result['backend'] = backend.get('name')
        if not status.get('available'):
            return {
                **result,
                'state': 'backend_unavailable' if backend.get('name') else 'unreachable',
                'reason': str(status.get('connector_error') or '')[:300],
            }
        if backend.get('name') == 'host':
            return {**result, 'state': 'unsafe'}
        if storage.managed_pool:
            if backend.get('name') == 'opensandbox':
                result['effective_network'] = settings.network and box.assistant_public_network is True
                retention = status.get('managed_workspace_ttl_sec', status.get('opensandbox_pause_ttl_sec'))
                if isinstance(retention, int) and not isinstance(retention, bool):
                    result['retention_sec'] = retention
                if 'managed_workspace_ttl_sec' in status:
                    execution = await box.require_workspace_sandbox(context)
                    result.update(
                        await storage.describe(box.client, box.action_context(execution), ASSISTANT_WORKSPACE)
                    )
                    result['persistent_files'] = True
                    if self._checkpoints_enabled() and storage.supports_checkpoints(result['backend'], features):
                        result['managed_workspace_checkpoints'] = True
                        # The pool reports its slot size. Core also enforces admission and deployment caps.
                        quota_mb = box.workspace_limit_defaults()['workspace_quota_mb']
                        result['checkpoint_quota_bytes'] = min(result['quota_bytes'], quota_mb * 1024**2)
                if self._checkpoints_enabled() and not result.get('managed_workspace_checkpoints'):
                    return {
                        **result,
                        'state': 'backend_unavailable',
                        'reason': 'Managed workspace checkpoints require a compatible file pool and Runtime',
                    }
            elif backend.get('name') == 'e2b':
                result['effective_network'] = box.profile.network.value == 'on'
            if 'managed_turn_release' in features:
                result['supports_turn_release'] = True
            return {**result, 'state': 'ready' if settings.enabled else 'off'}
        mismatch = storage.mismatch(features)
        self._storage_mismatch = bool(mismatch)
        if mismatch:
            return {**result, 'state': 'backend_unavailable', 'reason': mismatch}
        try:
            storage.check_assistant(backend, features, network=settings.network)
        except BoxValidationError as exc:
            return {**result, 'state': 'backend_unavailable', 'reason': str(exc)}
        if 'durable_workspace' not in features:
            return {**result, 'state': 'outdated'}
        if storage.mounted:
            if storage.feature not in features:
                return {**result, 'state': 'outdated', 'reason': f'{storage.label} requires an updated Box Runtime'}
            try:
                await self._require_empty_checkpoint(context, storage)
            except BoxValidationError as exc:
                return {**result, 'state': 'backend_unavailable', 'reason': str(exc)}
        if 'durable_turn_release' in features:
            result['supports_turn_release'] = True
        if not settings.enabled:
            return {**result, 'state': 'off'}
        return result

    async def describe(self, context) -> dict:
        """The state with what is kept and whether it is awake."""
        state = await self.state(context)
        if state.get('managed_workspace_checkpoints'):
            from .checkpoints import WorkspaceCheckpoints

            _, head = await WorkspaceCheckpoints(self.ap).current(context)
            if head.get('pending_files'):
                _, spec, transfer = await self._checkpoint_target(context)
                writer, info = await transfer(spec, identity=True)
                if not info['exists'] or writer != head['writer']:
                    state['checkpoint_status'] = 'recovery_required'
                    state['reason'] = (
                        'Unsaved files are unavailable. Explicitly restore the last saved checkpoint or reset the project.'
                    )
                else:
                    state['checkpoint_status'] = 'unsaved'
        if state.get('ephemeral') or state['state'] not in ('ready', 'off'):
            return state
        execution = await self.box.require_workspace_sandbox(context)
        kept = await self._storage().describe(self.box.client, self.box.action_context(execution), ASSISTANT_WORKSPACE)
        quota = await self._quota(context) * 1024 * 1024
        if self._storage().mounted and kept.get('quota_bytes') is not None:
            quota = min(quota, kept['quota_bytes'])
        return {**state, **kept, 'quota_bytes': quota}

    async def update(self, context, *, enabled: bool | None = None, network: bool | None = None) -> dict:
        settings = await self.settings(context)
        changed = settings.model_copy(
            update={k: v for k, v in (('enabled', enabled), ('network', network)) if v is not None}
        )
        async with self._lock(context):
            if changed != settings and (self._storage().mounted or self._storage_mismatch):
                state = await self.state(context)
                if state['state'] not in ('ready', 'off'):
                    raise SandboxUnavailable(state['state'])
            async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
                await upsert_workspace_metadata(
                    uow,
                    context.workspace_uuid,
                    SETTINGS_KEY,
                    changed.model_dump_json(),
                    target=self.ap.persistence_mgr,
                )
            if changed != settings:
                # The next call starts one that fits; the files are the same.
                await self._stop(context)
        return await self.describe(context)

    def retention_days(self) -> int:
        return get_assistant_retention_days(self.ap)

    async def last_used(self, workspace_uuid: str) -> datetime.datetime | None:
        async with self.ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            stored = await get_workspace_metadata(uow, workspace_uuid, LAST_USED_KEY)
        try:
            return datetime.datetime.fromisoformat(stored) if stored else None
        except ValueError:
            return None

    async def _set_last_used(self, workspace_uuid: str, when: datetime.datetime | None) -> None:
        async with self.ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            await upsert_workspace_metadata(
                uow,
                workspace_uuid,
                LAST_USED_KEY,
                when.isoformat() if when else '',
                target=self.ap.persistence_mgr,
            )

    async def touch(self, workspace_uuid: str) -> None:
        """Note a use; best effort, never in the way of the command itself."""
        now = datetime.datetime.now(datetime.UTC)
        try:
            previous = await self.last_used(workspace_uuid)
            if previous is None or now - previous >= LAST_USED_EVERY:
                await self._set_last_used(workspace_uuid, now)
        except Exception as exc:
            self.ap.logger.warning(f'Could not record use of the assistant sandbox: {type(exc).__name__}')

    def _checkpoints_enabled(self):
        return get_box_config(self.ap).get('assistant_workspace_checkpoints') is True

    async def checkpoint(self, context, *, restore=False):
        if not self._checkpoints_enabled():
            raise BoxValidationError('Assistant workspace checkpoints are disabled')
        async with self._lock(context):
            return await self._transfer_checkpoint(context, restore=restore)

    async def versions(self, context, request):
        from .checkpoints import WorkspaceCheckpoints

        if not self._checkpoints_enabled():
            raise BoxValidationError('Assistant workspace checkpoints are disabled')
        async with self._lock(context):
            state = await self.state(context)
            if state['state'] not in ('ready', 'off') or (
                state.get('ephemeral') and not state.get('managed_workspace_checkpoints')
            ):
                raise BoxValidationError('Checkpoint storage is unavailable on this Runtime')
            execution, spec, transfer = await self._checkpoint_target(context)
            return await WorkspaceCheckpoints(self.ap).history.run(execution, spec, transfer, request)

    async def _checkpoint_target(self, context):
        execution, spec = await self._spec(context)
        storage = self._storage()
        if not storage.supports_checkpoints(spec.backend):
            raise BoxValidationError('The selected workspace storage does not support checkpoints')
        if storage.managed_pool and (not spec.managed_assistant or spec.credential_source != 'platform'):
            raise BoxValidationError('Managed checkpoints require the platform assistant file pool')
        call = getattr(self.box.client, 'workspace_checkpoint', None)
        if call is None:
            raise BoxValidationError('Upgrade the Box SDK and Runtime to use checkpoints')

        async def transfer(spec, **params):
            return await call(spec, self.box.action_context(execution), **params)

        return execution, spec, transfer

    async def _transfer_checkpoint(self, context, *, restore, only_if_dirty=False, pending_generation=None):
        from .checkpoints import WorkspaceCheckpoints

        execution, spec, transfer = await self._checkpoint_target(context)
        store = WorkspaceCheckpoints(self.ap)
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

    async def _delete_workspace(self, execution, spec, *, idle_since=None):
        from .checkpoints import WorkspaceCheckpoints

        action = self.box.action_context(execution)
        storage = self._storage()
        if spec is not None:
            storage.require_backend(spec.backend)
        enabled = self._checkpoints_enabled()

        async def remove():
            if storage.mounted:
                # Recheck after the lock wait. Never clear the old provider's snapshot.
                await self._require_empty_checkpoint(execution, storage)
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

    async def cleanup_idle(self, context, *, now: datetime.datetime | None = None) -> bool:
        """Delete the files of a sandbox nobody used for the retention period; True when deleted.

        A sandbox that holds files but has no recorded use yet (kept from before
        uses were recorded) starts its period now.
        """
        if self.box.managed_admission_required and not self._checkpoints_enabled():
            return False
        days = self.retention_days()
        if days <= 0 and not self._checkpoints_enabled():
            return False
        state = await self.state(context)
        if self.box.managed_admission_required and not state.get('managed_workspace_checkpoints'):
            return False
        if state['state'] not in ('ready', 'off'):
            return False
        now = now or datetime.datetime.now(datetime.UTC)
        async with self._lock(context):
            last_used = await self.last_used(context.workspace_uuid)
            if last_used is None:
                kept = await self.describe(context)
                if kept.get('exists'):
                    await self._set_last_used(context.workspace_uuid, now)
                return False
            if days <= 0 or now - last_used < datetime.timedelta(days=days):
                if (
                    self._checkpoints_enabled()
                    and state['state'] == 'ready'
                    and self._storage().supports_checkpoints(state.get('backend'))
                ):
                    await self._transfer_checkpoint(context, restore=False, only_if_dirty=True)
                return False
            execution, spec = await self._spec(context)
            if not await self._delete_workspace(execution, spec, idle_since=last_used):
                return False
            if not self._checkpoints_enabled() and not self._storage().mounted:
                await self._set_last_used(context.workspace_uuid, None)
        return True

    async def reset(self, context) -> dict:
        """Delete everything in it."""
        state = await self.state(context)
        if self.box.managed_admission_required and not state.get('persistent_files'):
            raise BoxValidationError('Temporary assistant sandboxes cannot be reset')
        if state['state'] not in ('ready', 'off'):
            raise SandboxUnavailable(state['state'])
        async with self._lock(context):
            if state.get('persistent_files') and not state.get('managed_workspace_checkpoints'):
                execution, spec = await self.box.require_workspace_sandbox(context), None
            else:
                execution, spec = await self._spec(context)
            await self._delete_workspace(execution, spec)
        return await self.describe(context)

    async def call(self, context, name: str, parameters: dict):
        """One of the native sandbox tools."""
        async with self._opened(context) as query:
            if name == 'exec':
                parameters = {
                    'env': dict(ENVIRONMENT),
                    **parameters,
                    'command': _PREPARE + parameters['command'],
                    'timeout_sec': min(parameters.get('timeout_sec') or 60, MAX_TIMEOUT_SEC),
                }
            return await self.ap.tool_mgr.native_tool_loader.invoke_tool(name, parameters, query)

    async def export(self, context, paths: list[str]) -> list[dict]:
        """Hand files over as Artifacts of whoever asked."""
        if not 1 <= len(paths) <= MAX_EXPORT_FILES or len(set(paths)) != len(paths):
            raise BoxValidationError(f'Export 1 to {MAX_EXPORT_FILES} different files at a time')
        if any(
            not path.startswith('/workspace/') or posixpath.normpath(path) != path or '\x00' in path or '\\' in path
            for path in paths
        ):
            raise BoxValidationError('Paths must be absolute file paths below /workspace')
        async with self._opened(context) as query:
            items = await self.box.collect_selected_files(query, paths)
        found = {item['_outbox_path']: item for item in items}
        exported = []
        for path in paths:
            item = found[path]
            artifact = await self.ap.artifact_service.create(
                context, posixpath.basename(path), item['content'], item.get('mime_type') or 'application/octet-stream'
            )
            exported.append({'path': path, 'artifact_id': artifact['id'], 'size': len(item['content'])})
        return exported

    def _lock(self, context) -> asyncio.Lock:
        return self._locks.setdefault(context.workspace_uuid, asyncio.Lock())

    async def _quota(self, context) -> int:
        limits = ((await self.box.resolve_workspace_selection(context)).get('limits') or {}).get('config') or {}
        configured = limits.get('workspace_quota_mb') or self.box.workspace_quota_mb or QUOTA_MB
        # Caps are optional: an unset cap (the default `workspace_limit_caps: {}`) means no ceiling.
        cap = self.box.workspace_limit_caps().get('workspace_quota_mb')
        return min(configured, cap) if cap else configured

    async def _payload(self, context) -> tuple[dict, dict]:
        settings = await self.settings(context)
        selection = await self.box.resolve_workspace_selection(context)
        if self.box.managed_admission_required:
            if selection['backend'] == 'opensandbox':
                network = 'on' if settings.network and self.box.assistant_public_network is True else 'off'
                return {'session_id': 'assistant', 'network': network, 'preserve_existing': True}, selection
            return {'session_id': await self.box.assistant_session_name(context), 'preserve_existing': True}, selection
        self._storage().require_backend(selection['backend'])
        payload = {
            'session_id': ASSISTANT_WORKSPACE,
            'durable_workspace': ASSISTANT_WORKSPACE,
            'idle_ttl_sec': IDLE_SEC,
            'workspace_quota_mb': await self._quota(context),
        }
        if not settings.network:
            # Otherwise the profile of the deployment decides.
            payload['network'] = 'off'
        return payload, selection

    async def _spec(self, context):
        payload, selection = await self._payload(context)
        execution = await self.box.require_workspace_sandbox(context)
        if self.box.managed_admission_required:
            payload = self.box._managed_policy_payload(execution, payload, managed_assistant=True)
        payload = self.box.workspace_backend_payload(payload, selection)
        return execution, self.box.build_spec(payload)

    async def _stop(self, context) -> None:
        box = self.box
        if not box.enabled:
            return
        execution = await box.require_workspace_sandbox(context)
        action = box.action_context(execution)
        try:
            for item in await box.client.get_sessions(action_context=action):
                if box.managed_admission_required:
                    if item['session_id'] != 'assistant' or item.get('backend_name') != 'opensandbox':
                        continue
                elif item.get('durable_workspace') != ASSISTANT_WORKSPACE:
                    continue
                await box.client.delete_session(item['session_id'], action_context=action)
        except BoxError as exc:
            self.ap.logger.warning(f'Could not stop the assistant sandbox: {exc}')

    def _opened(self, context):
        return _Opened(self, context)

    async def _prepare_workspace(self, execution, payload, *, managed):
        from .checkpoints import WorkspaceCheckpoints

        store = WorkspaceCheckpoints(self.ap)
        raw, head = await store.current(execution)
        if head.get('checkout'):
            raise BoxValidationError('Finish the pending file checkout before opening this workspace')
        if managed and not head.get('pending_files') and 'activity' not in head and not head.get('entries'):
            # A reset while captures were disabled has no Runtime writer to resume.
            # Retain the raw compare-and-swap fence, but do not restore a tombstone.
            head = {}
        if not managed and not head:
            return None
        _, spec, transfer = await self._checkpoint_target(execution)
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

    async def _open(self, context):
        from ..api.context import ExecutionContext

        state = await self.state(context)
        if state['state'] != 'ready':
            raise SandboxUnavailable(state['state'])
        payload, selection = await self._payload(context)
        execution = ExecutionContext.from_request(context)
        run_id = uuid.uuid4().hex
        query = BoxRunContext(
            run_id=run_id,
            execution_context=execution,
            assistant=True,
            backend=selection['backend'],
            managed_assistant=state.get('ephemeral') is True and selection['backend'] == 'opensandbox',
            e2b_config=selection['e2b'],
            limits=selection.get('limits', {}),
        )
        mark_pending = None
        if state.get('managed_workspace_checkpoints') or (
            not state.get('ephemeral')
            and self._checkpoints_enabled()
            and self._storage().supports_checkpoints(selection['backend'])
        ):
            mark_pending = await self._prepare_workspace(
                execution, payload, managed=bool(state.get('managed_workspace_checkpoints'))
            )
        service = RunnerBoxService(self.box)
        turn = _current_turn.get()
        managed = bool(state.get('ephemeral'))
        turn_field = 'managed_turn_id' if managed else 'durable_turn_id'
        if turn is not None and state.get('supports_turn_release'):
            payload[turn_field] = turn.id
        item = await self.box.create_session(
            execution,
            payload,
            selected_backend=selection['backend'],
            selected_e2b_config=selection['e2b'],
            selected_limits=selection.get('limits', {}),
            query=query,
        )
        if turn is not None and item.get('managed_turn_tracked' if managed else 'durable_turn_tracked'):
            action = self.box.action_context(execution)
            capture = context if state.get('managed_workspace_checkpoints') else None
            turn.receipts[item['session_id'], item['session_generation'], managed] = action, capture
            if managed:
                turn.renewals.track(self.box.client, (item['session_id'], item['session_generation'], turn.id), action)
        durable = payload.get('durable_workspace')
        receipt = SessionHandle.from_session(BoxScope.for_run(execution, query, None), item)
        if mark_pending:
            await mark_pending(receipt.generation)
        query.receipts[receipt.session_id] = receipt
        await service.bind(execution, query, run_id, item['session_id'], durable=durable)
        if durable:
            query.binding.spec.update(durable_workspace=durable, workspace_quota_mb=item['workspace_quota_mb'])
        return query


class _Opened:
    def __init__(self, sandbox: AssistantSandbox, context):
        self.sandbox, self.context = sandbox, context

    async def __aenter__(self):
        self.lock = self.sandbox._lock(self.context)
        try:
            await asyncio.wait_for(self.lock.acquire(), WAIT_SEC)
        except TimeoutError:
            raise SandboxUnavailable('busy') from None
        try:
            query = self.run = await self.sandbox._open(self.context)
            await self.sandbox.touch(self.context.workspace_uuid)
        except BaseException:
            self.lock.release()
            raise
        return query

    async def __aexit__(self, *_):
        self.run.close()
        self.lock.release()
