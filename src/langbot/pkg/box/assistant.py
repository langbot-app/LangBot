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
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.entities.io.context import ActionContext

from ..persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata
from .backend_policy import BIND_MOUNT_BACKENDS, workspace_storage
from .binding import BoxRunContext, BoxScope, SessionHandle
from .compat import box_api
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
    receipts: dict[tuple[str, str, bool], ActionContext] = dataclasses.field(default_factory=dict)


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
            for (session_id, generation, managed), action in turn.receipts.items():
                try:
                    finish = self.box.client.finish_managed_turn if managed else self.box.client.finish_durable_turn
                    await finish(session_id, generation, turn.id, action)
                except Exception as exc:
                    # All user-visible work is complete. The Runtime still has its idle timeout.
                    self.ap.logger.warning('Could not put the assistant sandbox to sleep: %s', type(exc).__name__)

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
        return workspace_storage(get_box_config(self.ap))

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
        storage = None if ephemeral else self._storage()
        if storage and not storage.compatible_client(box.client):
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
        if storage is None:
            if backend.get('name') == 'opensandbox':
                result['effective_network'] = settings.network and box.assistant_public_network is True
                retention = status.get('managed_workspace_ttl_sec', status.get('opensandbox_pause_ttl_sec'))
                if isinstance(retention, int) and not isinstance(retention, bool):
                    result['retention_sec'] = retention
                if 'managed_workspace_ttl_sec' in status:
                    execution = await box.require_workspace_sandbox(context)
                    result.update(await box.client.managed_assistant_files(box_api(box).action_context(execution)))
                    result['persistent_files'] = True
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
        if 'durable_workspace' not in BoxSpec.model_fields or 'durable_workspace' not in features:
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
        if state.get('ephemeral') or state['state'] not in ('ready', 'off'):
            return state
        execution = await self.box.require_workspace_sandbox(context)
        kept = await self.box.client.get_durable_workspace(
            ASSISTANT_WORKSPACE, action_context=box_api(self.box).action_context(execution)
        )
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
        if self.box.managed_admission_required:
            raise BoxValidationError('Temporary assistant sandboxes do not support checkpoints')
        if not self._checkpoints_enabled():
            raise BoxValidationError('Assistant workspace checkpoints are disabled')
        async with self._lock(context):
            return await self._transfer_checkpoint(context, restore=restore)

    async def _transfer_checkpoint(self, context, *, restore, only_if_dirty=False, expected_revision=None):
        from .checkpoints import WorkspaceCheckpoints

        execution, spec = await self._spec(context)
        if self.box.managed_admission_required or spec.backend not in BIND_MOUNT_BACKENDS:
            raise BoxValidationError('Checkpoint requires a self-hosted Docker or nsjail backend')
        call = getattr(self.box.client, 'workspace_checkpoint', None)
        if call is None:
            raise BoxValidationError('Upgrade the Box SDK and Runtime to use checkpoints')

        async def transfer(spec, **params):
            return await call(spec, box_api(self.box).action_context(execution), **params)

        store = WorkspaceCheckpoints(self.ap)
        if restore:
            return await store.restore(execution, spec, transfer, expected_revision=expected_revision)
        writer, info = await transfer(spec, identity=True)
        if only_if_dirty:
            _, head = await store.current(execution)
            if (
                info['awake']
                or not info['exists']
                or not info['activity']
                or (head and writer != head['writer'])
                or head.get('activity') == info['activity']
            ):
                return
        return await store.save(execution, spec, transfer, activity=info['activity'])

    async def _delete_workspace(self, execution, spec, *, idle_since=None):
        action = box_api(self.box).action_context(execution)
        storage = self._storage()
        storage.require_backend(spec.backend)
        if storage.volume_backend:
            return await self.box.client.delete_durable_workspace(
                spec, action_context=action, only_if_asleep=idle_since is not None
            )
        if storage.mounted:
            from .checkpoints import WorkspaceCheckpoints

            async def delete_volume_files():
                # Recheck after the lock wait. Never clear the old provider's snapshot.
                await self._require_empty_checkpoint(execution, storage)
                return await self.box.client.delete_durable_workspace(
                    spec, action_context=action, only_if_asleep=idle_since is not None
                )

            if idle_since is None:
                return await delete_volume_files()
            return await WorkspaceCheckpoints(self.ap).delete_if_idle(
                execution, delete_volume_files, idle_since=idle_since
            )

        async def delete_local():
            if idle_since is not None and self._checkpoints_enabled() and spec.backend in BIND_MOUNT_BACKENDS:
                return await self.box.client.delete_durable_workspace(spec, action_context=action, only_if_asleep=True)
            await self.box.client.delete_durable_workspace(spec, action_context=action)
            return True

        if not self._checkpoints_enabled():
            if getattr(self.ap, 'storage_mgr', None) is None:
                return await delete_local()
            # Disabling future captures must not retain an old snapshot after reset.
            from .checkpoints import WorkspaceCheckpoints

            old, _ = await WorkspaceCheckpoints(self.ap).current(execution)
            if old is None:
                return await delete_local()
        from .checkpoints import WorkspaceCheckpoints

        identify = getattr(self.box.client, 'workspace_checkpoint', None)
        if spec.backend in BIND_MOUNT_BACKENDS and identify is not None:
            writer, _ = await identify(spec, action, identity=True)
        else:
            writer = uuid.uuid4().hex
        return await WorkspaceCheckpoints(self.ap).clear(execution, writer, delete_local, idle_since=idle_since)

    async def cleanup_idle(self, context, *, now: datetime.datetime | None = None) -> bool:
        """Delete the files of a sandbox nobody used for the retention period; True when deleted.

        A sandbox that holds files but has no recorded use yet (kept from before
        uses were recorded) starts its period now.
        """
        if self.box.managed_admission_required:
            return False
        days = self.retention_days()
        if days <= 0 and not self._checkpoints_enabled():
            return False
        state = await self.state(context)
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
                    and state.get('backend') in ('docker', 'nsjail')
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
            if state.get('persistent_files'):
                execution = await self.box.require_workspace_sandbox(context)
                await self.box.client.managed_assistant_files(box_api(self.box).action_context(execution), reset=True)
            else:
                execution, spec = await self._spec(context)
                await self._delete_workspace(execution, spec)
        return await self.describe(context)

    async def call(self, context, name: str, parameters: dict):
        """One of the native sandbox tools."""
        async with self._opened(context) as query:
            if name == 'exec':
                parameters = {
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
        payload = box_api(self.box).workspace_backend_payload(payload, selection)
        return execution, self.box.build_spec(payload)

    async def _stop(self, context) -> None:
        box = self.box
        if not box.enabled:
            return
        execution = await box.require_workspace_sandbox(context)
        action = box_api(box).action_context(execution)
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
            _execution_context=execution,
            _sandbox_backend=selection['backend'],
            _managed_assistant=state.get('ephemeral') is True and selection['backend'] == 'opensandbox',
            _sandbox_e2b_config=selection['e2b'],
            _sandbox_limits=selection.get('limits', {}),
        )
        if not state.get('ephemeral') and self._checkpoints_enabled() and selection['backend'] in ('docker', 'nsjail'):
            from .checkpoints import WorkspaceCheckpoints

            _, head = await WorkspaceCheckpoints(self.ap).current(execution)
            if head.get('revision') and 'entries' in head:
                _, checked_spec = await self._spec(context)
                writer, kept = await self.box.client.workspace_checkpoint(
                    checked_spec, box_api(self.box).action_context(execution), identity=True
                )
                if writer != head['writer'] and (
                    kept.get('exists') or execution.placement_generation <= head['generation']
                ):
                    raise BoxValidationError('A different Runtime owns this checkpoint. Explicit restore is required')
                if not kept.get('exists'):
                    await self._transfer_checkpoint(context, restore=True, expected_revision=head['revision'])
        service = RunnerBoxService(self.box)
        turn = _current_turn.get()
        managed = bool(state.get('ephemeral'))
        turn_field = 'managed_turn_id' if managed else 'durable_turn_id'
        if turn is not None and state.get('supports_turn_release') and turn_field in BoxSpec.model_fields:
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
            action = box_api(self.box).action_context(execution)
            turn.receipts[item['session_id'], item['session_generation'], managed] = action
            if managed:
                turn.renewals.track(self.box.client, (item['session_id'], item['session_generation'], turn.id), action)
        durable = payload.get('durable_workspace')
        receipt = SessionHandle.from_session(BoxScope.for_run(execution, query, None), item)
        await service.bind(execution, query, run_id, item['session_id'], durable=durable, acquired=receipt)
        if durable:
            query._box_binding.spec.update(durable_workspace=durable, workspace_quota_mb=item['workspace_quota_mb'])
        query._box_binding.spec['env'] = dict(ENVIRONMENT)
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
            query = await self.sandbox._open(self.context)
            await self.sandbox.touch(self.context.workspace_uuid)
        except BaseException:
            self.lock.release()
            raise
        return query

    async def __aexit__(self, *_):
        self.lock.release()
