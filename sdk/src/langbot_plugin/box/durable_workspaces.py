from __future__ import annotations

import asyncio
import contextlib
from functools import partial
import hashlib
import json
import os
import weakref
from pathlib import Path
from typing import TYPE_CHECKING

from langbot_plugin.entities.io.context import ActionContext

from .backend import BaseSandboxBackend, VolumeSandboxBackend
from . import managed_files
from .errors import (
    BoxError,
    BoxSessionConflictError,
    BoxSessionNotFoundError,
    BoxValidationError,
)
from .models import BoxSpec
from .tenancy import box_namespace, namespace_session_id
from .workspace_binding import SessionWorkspace
from .workspace_storage import (
    DurableWorkspace,
    LocalWorkspace,
    MountedWorkspace,
    durable_owner,
    require_unambiguous_owner,
)

if TYPE_CHECKING:
    from . import runtime


def durable_owner_fingerprint(owner_key: tuple) -> str:
    # The owner key includes credentials. Retain only its digest across session IDs.
    return hashlib.sha256(json.dumps(owner_key).encode()).hexdigest()


class DurableWorkspaceManager:
    def __init__(self, owner: runtime.BoxRuntime) -> None:
        self._runtime = owner
        # Per-attempt immutable metadata only; never keep file bytes between RPCs.
        self._checkpoint_plans: dict[str, tuple[str, int, bytes]] = {}
        self._durable_owner_locks: weakref.WeakValueDictionary[tuple, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

    def _durable_owner(self, context: ActionContext, name: str) -> str:
        # Placements and sessions come and go; the Workspace and the name stay.
        return durable_owner(context, name)

    def _local_candidate(self, context: ActionContext, name: str) -> Path:
        path = (
            Path(self._runtime._runtime_workspace_root())
            / ".langbot-durable-workspaces"
            / self._durable_owner(context, name)
        )
        require_unambiguous_owner(path, self._runtime._storage)
        return path

    def _durable_volume(self, context: ActionContext, name: str) -> DurableWorkspace:
        return self._runtime._storage.for_owner(
            self._local_candidate(context, name),
            context.placement_generation,
            locked=self._runtime._can_cleanup_orphans
            and not self._runtime.admission_required,
            checkpoints=self._runtime._box_config.get("assistant_workspace_checkpoints")
            is True,
        )

    async def _mount_usage(
        self, session: runtime._RuntimeSession
    ) -> tuple[int, int] | None:
        """Recheck mounted volumes on every guest access. Local quotas use the directory scan."""
        volume = session.volume
        if not isinstance(volume, MountedWorkspace):
            return None
        return await self._runtime._artifact_work(
            volume.usage,
            session.info.workspace_quota_mb,
            self._runtime.max_workspace_entries,
        )

    def _durable_path(self, context: ActionContext, name: str) -> Path:
        # Local checkpoint staging needs the parent even before first acquisition.
        return LocalWorkspace.checked_path(
            self._local_candidate(context, name), create_parent=True
        )

    def _durable_session_busy(self, session: runtime._RuntimeSession) -> bool:
        return bool(
            session.lock.locked()
            or session.active_exec_count
            or session.lease_count
            or any(p.is_running for p in session.managed_processes.values())
        )

    async def finish_durable_turn(
        self, session_id: str, generation: str, turn_id: str
    ) -> bool:
        """Release this turn's interest and sleep only an exclusively tracked, quiescent workspace."""
        async with self._runtime._lock:
            session = self._runtime._sessions.get(session_id)
            if (
                session is None
                or session.info.session_generation != generation
                or not session.durable_turns
                or turn_id not in session.durable_turns
            ):
                return False
            session.durable_turns.remove(turn_id)
            if (
                session.durable_turns
                or session.closing
                or self._durable_session_busy(session)
            ):
                return False
            cleanup = self._runtime._drop_session_locked(session_id)
        if cleanup is None:
            return False
        await self._runtime._wait_for_session_cleanup(session_id, cleanup)
        return True

    def _durable_owner_key(
        self, backend: BaseSandboxBackend, context: ActionContext, name: str
    ) -> tuple:
        # Templates and sandbox proxies share the service/account owner namespace.
        return (
            backend.durable_owner_namespace(),
            *backend.durable_owner_account(),
            self._durable_owner(context, name),
        )

    def _durable_owner_lock(self, key: tuple) -> asyncio.Lock:
        lock = self._durable_owner_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._durable_owner_locks[key] = lock
        return lock

    @contextlib.asynccontextmanager
    async def _checkpoint_owner(self, spec, context):
        """Hold the same writer lock as acquisition. Never resolve a host path from a request."""
        rt = self._runtime
        if rt.admission_required:
            if spec.session_id != "assistant":
                raise BoxValidationError(
                    "Managed assistant checkpoints are unavailable"
                )
            sid = namespace_session_id(context, "assistant")
            async with await rt._get_session_operation_lock(sid):
                grant = await rt.require_sandbox_admission(context)
                normalized = rt._normalize_admitted_spec(spec, context, grant)
                SessionWorkspace.require_managed_project(rt, normalized, context)
                rt._validate_network_spec(normalized, context)
                with rt._files.pool_access():
                    yield normalized, False
                    rt._require_admission_locked(context)
            return
        if not spec.durable_workspace or spec.managed_assistant:
            raise BoxValidationError("Checkpoint requires a named durable workspace")
        rt._validate_network_spec(spec, context)
        backend = await rt._get_backend(
            spec.backend, spec.e2b_config, credential_source=spec.credential_source
        )
        if not backend.supports_workspace_checkpoints:
            raise BoxValidationError(
                "Checkpoint requires a Docker or nsjail durable workspace"
            )
        key = self._durable_owner_key(backend, context, spec.durable_workspace)
        async with self._durable_owner_lock(key):
            yield spec, self._owner_awake(context, spec.durable_workspace)

    def _owner_awake(self, context, name):
        return any(
            s.workspace_key == (context.instance_uuid, context.workspace_uuid)
            and s.info.durable_workspace == name
            for sessions in (self._runtime._sessions, self._runtime._closing_sessions)
            for s in sessions.values()
        )

    async def workspace_operation(
        self, spec: BoxSpec, action_context: ActionContext, request: dict
    ) -> dict:
        """Native operations share the acquisition fence and never create a session."""
        rt = self._runtime
        if (
            rt.admission_required
            or not rt._can_cleanup_orphans
            or spec.durable_workspace != "assistant"
            or spec.managed_assistant
            or not isinstance(request, dict)
            or request.get("action") not in rt._storage.version_actions
        ):
            raise BoxValidationError("Native workspace operation unavailable")
        context = ActionContext.model_validate(action_context).without_installation()
        rt._validate_network_spec(spec, context)
        backend = await rt._get_backend(
            spec.backend, spec.e2b_config, credential_source=spec.credential_source
        )
        rt._storage.require_backend(backend.name)
        key = self._durable_owner_key(backend, context, spec.durable_workspace)
        async with self._durable_owner_lock(key):
            if self._owner_awake(context, spec.durable_workspace):
                raise BoxSessionConflictError("Wait for the workspace to sleep")
            volume = self._durable_volume(context, spec.durable_workspace)
            return await rt._artifact_work(
                partial(
                    volume.operate,
                    request,
                    quota_mb=spec.workspace_quota_mb,
                    max_entries=rt.max_workspace_entries,
                )
            )

    async def workspace_checkpoint(
        self,
        spec,
        context,
        known,
        payload=None,
        *,
        identity=False,
        attempt="",
        first=True,
        last=True,
        abort=False,
        verify=False,
        replace_digest=None,
    ):
        """Transfer a sleeping private workspace through the bounded checkpoint codec."""
        if not self._runtime._storage.supports_checkpoints:
            raise BoxValidationError(
                f"Workspace checkpoints cannot access {self._runtime._storage.label} volumes"
            )
        from . import workspace_checkpoint as snapshots

        if (
            context is None
            or os.name != "posix"
            or not self._runtime._can_cleanup_orphans
        ):
            raise BoxValidationError(
                "Checkpoint requires an exclusively owned POSIX Box data directory"
            )
        context = ActionContext.model_validate(context).without_installation()
        managed = self._runtime.admission_required
        if managed and replace_digest is not None:
            raise BoxValidationError(
                "Managed workspaces do not support atomic checkout"
            )
        async with self._checkpoint_owner(spec, context) as (spec, active):
            if active and not (identity or abort):
                raise BoxValidationError(
                    "Wait for the durable workspace to sleep before checkpoint or restore"
                )
            owner = self._durable_owner(context, spec.durable_workspace or "assistant")
            limit = min(
                self._runtime.max_rpc_file_bytes, snapshots.MAX_CHECKPOINT_BYTES
            )
            quota = (spec.workspace_quota_mb or 64) * 1024 * 1024

            plan = self._checkpoint_plans.get(owner)
            capturing = not (identity or abort or payload is not None)
            frozen = None
            if capturing:
                if attempt and not first:
                    if not plan or plan[:2] != (attempt, context.placement_generation):
                        raise BoxValidationError(
                            "Checkpoint capture expired or the workspace was reopened; retry capture"
                        )
                    frozen = plan[2] or None
                self._checkpoint_plans.pop(owner, None)
            elif abort:
                if plan and plan[0] == attempt:
                    self._checkpoint_plans.pop(owner, None)
            elif not identity:
                self._checkpoint_plans.pop(owner, None)
            pending = None

            def transfer(path, stamp, activity, awake):
                nonlocal pending
                # This token belongs to the private Runtime volume, outside the mounted workspace.
                writer = snapshots.read_writer(stamp)
                if len(writer) != 32:
                    raise BoxError("Invalid checkpoint writer identity")
                if managed:
                    # One stable pool identity, scoped per tenant without leaving per-lease markers.
                    writer = hashlib.sha256(f"{writer}:{owner}".encode()).hexdigest()[
                        :32
                    ]
                if abort and path is not None:
                    snapshots.discard_stage(path, attempt)
                if identity or abort:
                    return writer, dict(
                        limit=limit,
                        max_entries=min(
                            self._runtime.max_workspace_entries, snapshots.MAX_ENTRIES
                        ),
                        verify_existing=True,
                        atomic_checkout=not managed
                        and snapshots.atomic_checkout_available(),
                        awake=awake,
                        exists=path is not None and path.is_dir(),
                        activity=activity,
                    )
                if payload is None:
                    archive, pending = snapshots.capture_page(
                        path,
                        set(known),
                        limit,
                        quota,
                        self._runtime.max_workspace_entries,
                        frozen,
                    )
                    return writer, archive
                if verify:
                    entries, blobs = snapshots.decode(
                        payload, limit, quota, self._runtime.max_workspace_entries
                    )
                    if blobs:
                        raise ValueError(
                            "Workspace verification only accepts a manifest"
                        )
                    snapshots.verify_tree(
                        path, entries, limit, quota, self._runtime.max_workspace_entries
                    )
                    return writer, None
                snapshots.hydrate(
                    path,
                    payload,
                    limit,
                    quota,
                    self._runtime.max_workspace_entries,
                    attempt,
                    first,
                    last,
                    replace_digest=replace_digest,
                    owner_uid=managed_files.WORKSPACE_UID
                    if managed and os.geteuid() == 0
                    else None,
                )
                return writer, None

            def page():
                if managed:
                    pool = self._runtime._managed_files
                    with pool.checkpoint(
                        box_namespace(context),
                        identity=identity,
                        restore=payload is not None and not verify,
                        first=first,
                        abort=abort,
                        attempt=attempt,
                        ttl=self._runtime.file_ttl,
                        workspace_mb=self._runtime.workspace_disk_mb,
                        node_mb=self._runtime.node_disk_mb,
                    ) as (path, lease, awake):
                        stamp = pool.journal.with_suffix(".checkpoint-writer")
                        return transfer(path, stamp, lease, awake)
                path = self._durable_path(context, spec.durable_workspace)
                activity = path.with_suffix(".checkpoint-activity")
                return transfer(
                    path,
                    path.with_suffix(".checkpoint-writer"),
                    activity.read_text() if activity.is_file() else None,
                    active,
                )

            result = await self._runtime._artifact_work(page)
            if attempt and pending is not None:
                # A stalled caller cannot retain unbounded manifests. Evicted clients retry
                # with a fresh scan; insertion order gives oldest-first eviction.
                if len(pending) > snapshots.MAX_CHECKPOINT_BYTES:
                    # A near-limit manifest plus inode metadata may exceed the cache budget.
                    # Keep a cursor but fall back to scanning for these exceptional trees.
                    pending = b""
                while self._checkpoint_plans and (
                    len(self._checkpoint_plans) >= max(1, self._runtime.max_sessions)
                    or sum(len(x[2]) for x in self._checkpoint_plans.values())
                    + len(pending)
                    > snapshots.MAX_CHECKPOINT_BYTES
                ):
                    self._checkpoint_plans.pop(next(iter(self._checkpoint_plans)))
                self._checkpoint_plans[owner] = (
                    attempt,
                    context.placement_generation,
                    pending,
                )
            return result

    async def delete_durable_workspace(
        self,
        spec: BoxSpec,
        action_context: ActionContext,
        *,
        only_if_asleep=False,
    ) -> bool:
        """Delete a durable workspace with everything in it.

        Remote backends can delete directly; local backends remove files in a session.
        """
        if not spec.durable_workspace:
            raise BoxValidationError("durable_workspace is required")
        self._runtime._validate_network_spec(spec, action_context)
        context = ActionContext.model_validate(action_context).without_installation()
        backend = await self._runtime._get_backend(
            spec.backend, spec.e2b_config, credential_source=spec.credential_source
        )
        backend = backend.for_workspace(context.workspace_uuid)
        owner_key = self._durable_owner_key(backend, context, spec.durable_workspace)
        async with self._durable_owner_lock(owner_key):
            if only_if_asleep and self._owner_awake(context, spec.durable_workspace):
                return False
            self._checkpoint_plans.pop(owner_key[-1], None)
            await self._delete_durable_workspace(spec, context, backend, owner_key)
            if (
                self._runtime._storage.supports_checkpoints
                and backend.supports_workspace_checkpoints
            ):
                from .workspace_checkpoint import discard_stage

                path = self._durable_path(context, spec.durable_workspace)
                await self._runtime._artifact_work(discard_stage, path, None)
                path.with_suffix(".checkpoint-activity").unlink(missing_ok=True)
            return True

    async def _discard_timeout_retirements(
        self, session_id: str, owner_key: tuple
    ) -> None:
        owner = durable_owner_fingerprint(owner_key)
        async with self._runtime._lock:
            registry = self._runtime._timeout_retirements
            registry.discard(session_id)
            for record in registry.snapshot():
                if record.durable_owner_fingerprint == owner:
                    registry.discard(record.session_id)

    async def _delete_durable_workspace(
        self,
        spec: BoxSpec,
        context: ActionContext,
        backend: BaseSandboxBackend,
        owner_key: tuple,
    ) -> None:
        if not spec.durable_workspace:
            raise BoxValidationError("A workspace name is required for reset")
        self._runtime._storage.require_backend(backend.name)
        if issubclass(self._runtime._storage, MountedWorkspace):
            volume = self._durable_volume(context, spec.durable_workspace)
            if not await self._runtime._artifact_work(volume.needs_reset):
                await self._discard_timeout_retirements(spec.session_id, owner_key)
                return
        remote_volume = None
        if isinstance(backend, VolumeSandboxBackend):
            remote_volume = self._durable_volume(context, spec.durable_workspace)
            backend.require_volume(remote_volume)
        provider_delete = backend.supports_durable_workspace_deletion
        store_delete = self._runtime._storage.owns_reset
        delete_after_stop = remote_volume is not None or provider_delete or store_delete
        async with self._runtime._lock:
            matching = {
                session_id: session
                for session_id, session in {
                    **self._runtime._sessions,
                    **self._runtime._closing_sessions,
                }.items()
                if session.info.durable_workspace == spec.durable_workspace
                and session.workspace_key
                == (context.instance_uuid, context.workspace_uuid)
                and self._durable_owner_key(
                    session.backend, context, spec.durable_workspace
                )
                == owner_key
            }
            if any(
                s.volume is not None
                and s.volume.generation > context.placement_generation
                for s in matching.values()
            ):
                raise BoxSessionConflictError(
                    f"Cannot reset a newer {self._runtime._storage.label} placement"
                )
            if delete_after_stop:
                for session in matching.values():
                    session.info._durable_purge = True
        for session_id in matching:
            if delete_after_stop or session_id != spec.session_id:
                with contextlib.suppress(BoxSessionNotFoundError):
                    await self._runtime.delete_session(session_id)
        await self._discard_timeout_retirements(spec.session_id, owner_key)
        if store_delete:
            store = self._durable_volume(context, spec.durable_workspace)
            await self._runtime._artifact_work(store.reset)
            return
        if remote_volume is not None:
            await backend.delete_volume(remote_volume, self._runtime._artifact_work)
            return
        if provider_delete:
            await backend.delete_durable_workspace(
                self._durable_owner(context, spec.durable_workspace)
            )
            return
        session = await self._runtime._acquire_session(
            spec, backend, action_context=context
        )
        async with session.lock:
            if not session.closing and session.owned_workspace is not None:
                await self._mount_usage(session)
                # Files of another user go most surely the way they came.
                await self._runtime._run_inside(
                    session, "find /workspace -xdev -mindepth 1 -delete", 120
                )
        session.info._durable_purge = True
        with contextlib.suppress(BoxSessionNotFoundError):
            await self._runtime.delete_session(spec.session_id)

    async def get_durable_workspace(
        self, name: str, action_context: ActionContext
    ) -> dict:
        """Whether there is one and how large it is, as far as this Runtime can see."""
        context = ActionContext.model_validate(action_context).without_installation()
        async with self._runtime._lock:
            session = next(
                (
                    item
                    for session_id in self._runtime._workspace_session_ids_locked(
                        context
                    )
                    if (item := self._runtime._sessions.get(session_id)) is not None
                    and item.info.durable_workspace == name
                ),
                None,
            )
            awake = session is not None and not session.closing
            running = session is not None and session.active_exec_count > 0
        result = {"awake": awake, "running": running, "exists": awake}
        if not self._runtime.network_workspace or self._runtime.admission_required:
            return result
        # Reuse the live handle for current native usage. Sleeping volumes
        # expose only the metadata that is available without mounting.
        if (
            session is not None
            and isinstance(session.volume, MountedWorkspace)
            and awake
        ):
            if session.volume.generation > context.placement_generation:
                raise BoxSessionConflictError(
                    f"Cannot inspect a newer {self._runtime._storage.label} placement"
                )
            async with session.volume_lock:
                if not session.closing:
                    result.update(
                        await self._runtime._artifact_work(
                            session.volume.describe, self._runtime.max_workspace_entries
                        )
                    )
                    return result
        volume = self._durable_volume(context, name)
        try:
            result.update(
                await self._runtime._artifact_work(
                    volume.describe, self._runtime.max_workspace_entries
                )
            )
        except OSError:
            if not isinstance(volume, LocalWorkspace):
                raise
            # A local directory may only be readable by the sandbox user.
            result["exists"] = True
            if session is None or not awake or running:
                return result
            async with session.lock:
                measured = (
                    None
                    if session.closing
                    else await self._runtime._usage_from_inside(session)
                )
            if measured is not None:
                used, entries = measured
                result.update(
                    size_bytes=used,
                    entries=entries,
                    partial=entries > self._runtime.max_workspace_entries,
                )
        return result

    async def _prepare_agent_workspace_turn(
        self, spec: BoxSpec, context: ActionContext, register_turn: bool
    ) -> None:
        if register_turn and not spec.durable_turn_id:
            raise BoxValidationError("Agent workspaces require a tracked turn")
        if not register_turn and not spec.expected_session_generation:
            raise BoxValidationError("Agent workspaces require a bound session")
        # The owner lock spans this check, any retirement and the next acquisition.
        # A limits change can give the same owner a different session ID.
        key = context.instance_uuid, context.workspace_uuid
        async with self._runtime._lock:
            session = next(
                (
                    s
                    for sessions in (
                        self._runtime._sessions,
                        self._runtime._closing_sessions,
                    )
                    for s in sessions.values()
                    if s.info.durable_workspace == spec.durable_workspace
                    and s.workspace_key == key
                ),
                None,
            )
            if session is None:
                return
            sid = session.info.session_id
            if sid == spec.session_id and (
                not register_turn or session.durable_turns == {spec.durable_turn_id}
            ):
                return
            # finish_durable_turn may have released the last turn during a
            # transfer, storage probe or command. Retire that generation before
            # admitting its successor, without waiting for the idle reaper.
            if not register_turn or (
                not session.closing
                and (
                    session.durable_turns != set()
                    or self._durable_session_busy(session)
                )
            ):
                raise BoxSessionConflictError("Agent workspace is busy")
            cleanup = self._runtime._drop_session_locked(sid)
        if cleanup is not None:
            await self._runtime._wait_for_session_cleanup(sid, cleanup)
