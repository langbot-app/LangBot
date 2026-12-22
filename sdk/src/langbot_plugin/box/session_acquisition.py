from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import re
import uuid

from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.runtime.bounded_executor import run_blocking_with_backpressure

from . import runtime
from .admission_queue import platform_units
from .async_utils import wait_shielded_completion
from .backend import BaseSandboxBackend, MeteredSandboxBackend, VolumeSandboxBackend
from .durable_workspaces import durable_owner_fingerprint
from .e2b_recovery import E2BCreateBusy, E2BCreateUnconfirmed
from .errors import (
    BoxAdmissionError,
    BoxBackendUnavailableError,
    BoxCapacityExceededError,
    BoxError,
    BoxQueueTimeoutError,
    BoxReadinessError,
    BoxRuntimeUnavailableError,
    BoxSessionConflictError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from .managed_files import QUOTA_MB
from .models import BoxHostMountMode, BoxSessionInfo, BoxSpec
from .start_recovery import FailedStartAttempt
from .tenancy import box_namespace, namespace_session_id
from .usage import SessionMeter
from .workspace_storage import LocalWorkspace, MountedWorkspace


class SessionAcquisitionCoordinator:
    """Serialize acquisition under optional owner lock, then operation lock."""

    def __init__(self, owner: runtime.BoxRuntime) -> None:
        self._runtime = owner

    def _configure_queue(self, limits, max_sessions):
        def setting(name, default, minimum=1):
            return runtime._bounded_runtime_limit(
                limits, name, default, minimum=minimum, maximum=65536
            )

        self._runtime.max_units = setting("max_units", max_sessions, 0)
        self._runtime.opensandbox_pause_ttl_sec = runtime._bounded_runtime_limit(
            limits, "opensandbox_pause_ttl_sec", 120, minimum=0, maximum=3600
        )
        self._runtime.file_ttl = runtime._bounded_runtime_limit(
            limits, "managed_workspace_ttl_sec", 3600, minimum=1, maximum=86400
        )
        self._runtime.workspace_disk_mb = setting(
            "workspace_disk_quota_mb", 40960, QUOTA_MB
        )
        self._runtime.node_disk_mb = runtime._bounded_runtime_limit(
            limits, "node_disk_quota_mb", 65536, minimum=QUOTA_MB, maximum=1048576
        )
        self._runtime.create_limit = setting("create_concurrency", 8)
        self._runtime.queue_timeout = setting("queue_wait_sec", 60)
        self._runtime.reclaim_idle_sec = setting("reclaim_idle_sec", 30)
        self._runtime.queue_length = setting("workspace_queue_length", 20)
        self._runtime.provider_threshold = setting("provider_failure_threshold", 3)
        self._runtime.provider_cooldown = setting("provider_cooldown_sec", 10)

    def _units_used(self, key=None):
        if key is None and self._runtime._managed_opensandbox:
            # Grants cover active compute. The operator's global ceiling also
            # covers retained memory, pending starts and unconfirmed deletion.
            pending = self._runtime._managed_recovery.pending_opensandbox_units
            if pending is None:
                return self._runtime.max_units
            return pending + sum(
                units for _, units in self._runtime._unit_reservations.values()
            )
        return sum(
            units
            for sid, (owner, units) in self._runtime._unit_reservations.items()
            if sid not in self._runtime._paused_session_ids
            and (key is None or key == owner)
        )

    async def _reserve_managed_start(self, spec, context, *, resume=None):
        ticket = (runtime.time.monotonic(), object())
        key = (context.instance_uuid, context.workspace_uuid)
        units = platform_units(spec)
        workspace, shared = self._runtime._workspace_queue, self._runtime._global_queue

        def try_admit_locked():
            cleanup = None
            grant = self._runtime._require_admission_locked(context)
            if self._runtime._shutdown_in_progress:
                raise BoxRuntimeUnavailableError("Box runtime is shutting down")
            if (
                not grant.custom_scope
                and not self._runtime._public_assistant_scope(
                    context, spec.session_id, spec
                )
                and spec.session_id
                != namespace_session_id(
                    context, self._runtime.admission_policy.logical_session_id
                )
            ):
                raise BoxAdmissionError("Sandbox scope changed; retry acquisition")
            if resume is not None:
                if (
                    self._runtime._sessions.get(spec.session_id) is not resume
                    or resume.closing
                ):
                    raise BoxSessionNotFoundError(
                        "Managed session is no longer available"
                    )
                if spec.session_id not in self._runtime._paused_session_ids:
                    return True, None
            # A cold start may be waiting for this retained allocation to
            # finish. A resume uses no extra memory and must not wait behind it.
            retained = self._runtime._managed_opensandbox and resume is not None
            reserved = self._runtime._workspace_reserved_sessions.get(key, ())
            count_full = resume is None and (
                len(reserved) + self._runtime._managed_recovery.workspace_slots(key)
                >= grant.max_sessions
            )
            units_full = units > 0 and self._units_used(key) + units > grant.max_units
            local = workspace.waiters.get(key, ())
            if (
                units_full
                or count_full
                or (
                    local
                    and not retained
                    and units > 0
                    and local[0] != ticket
                    and ticket not in shared.waiters.get(key, ())
                )
            ):
                layer = workspace
                shared.leave(key, ticket)
                if (not local or local[0] == ticket) and (units_full or count_full):
                    idle_before = dt.datetime.now(runtime._UTC) - dt.timedelta(
                        seconds=self._runtime.reclaim_idle_sec
                    )
                    candidates = [
                        s
                        for sid in reserved
                        if (s := self._runtime._sessions.get(sid))
                        and not self._runtime._durable_session_busy(s)
                        and not s.managed_turns
                        and not s.durable_turns
                        and (
                            (count_full and sid in self._runtime._paused_session_ids)
                            or (
                                units_full
                                and units <= grant.max_units
                                and platform_units(s.info)
                                and s.info.last_used_at <= idle_before
                                and sid not in self._runtime._paused_session_ids
                            )
                        )
                    ]
                    if candidates and not any(
                        sid in self._runtime._closing_session_tasks for sid in reserved
                    ):
                        cleanup = self._runtime._drop_session_locked(
                            min(
                                candidates, key=lambda s: s.info.last_used_at
                            ).info.session_id
                        )
            else:
                layer = shared
                workspace.leave(key, ticket)
                if (
                    (
                        retained
                        or not units
                        or not shared.rotation
                        or (
                            shared.rotation[0] == key
                            and shared.waiters[key][0] == ticket
                        )
                    )
                    and self._runtime._occupied_session_slots()
                    < self._runtime.max_sessions
                    and (
                        resume is not None
                        or len(self._runtime._creating_session_tasks)
                        < self._runtime.create_limit
                    )
                ):
                    shortage = self._units_used() + units - self._runtime.max_units
                    if retained or not units or shortage <= 0:
                        shared.leave(key, ticket, served=True)
                        if resume is not None:
                            self._runtime._paused_session_ids.discard(spec.session_id)
                            if resume.paused_at is not None:
                                resume.paused_at = None
                                if (
                                    resume.info.persistent
                                    and resume.idle_ttl_sec is None
                                ):
                                    self._runtime._expirable_session_ids.discard(
                                        spec.session_id
                                    )
                            return True, None
                        self._runtime._unit_reservations[spec.session_id] = key, units
                        self._runtime._workspace_reserved_sessions.setdefault(
                            key, set()
                        ).add(spec.session_id)
                        self._runtime._creating_session_tasks[spec.session_id] = (
                            asyncio.current_task()
                        )
                        return True, None
                    if (
                        self._runtime._managed_opensandbox
                        and self._runtime._managed_recovery.pending_opensandbox_units
                        is not None
                    ):
                        shared.enter(key, ticket, self._runtime.queue_length)
                        cleanup = self._runtime._reclaim_paused_locked(shortage)
            remaining = self._runtime.queue_timeout - (
                runtime.time.monotonic() - ticket[0]
            )
            if remaining <= 0:
                layer.counts["timeout"] += 1
                raise BoxQueueTimeoutError("Sandbox is busy; try again later")
            if cleanup is None:
                layer.enter(key, ticket, self._runtime.queue_length)
            return False, cleanup

        try:
            while True:
                async with (
                    resume.lock if resume is not None else contextlib.nullcontext()
                ):
                    async with self._runtime._lock:
                        admitted, cleanup = try_admit_locked()
                    if admitted:
                        if resume is not None and resume.pause_state != "active":
                            try:
                                await self._runtime._connect_managed_session(
                                    resume, context
                                )
                            except BaseException:
                                if resume.info.backend_name == "opensandbox":
                                    await self._runtime._retire_unconfirmed_session(
                                        resume
                                    )
                                raise
                        return ticket[0] + self._runtime.queue_timeout
                remaining = max(
                    0,
                    ticket[0] + self._runtime.queue_timeout - runtime.time.monotonic(),
                )
                if cleanup is None:
                    await asyncio.sleep(min(0.05, remaining))
                else:
                    await asyncio.wait({cleanup}, timeout=remaining)
        finally:
            workspace.leave(key, ticket)
            shared.leave(key, ticket)

    async def _start_managed_provider(
        self, backend, spec, context, deadline, cancelled
    ):
        delay = 0.25
        uncertain = None
        while True:
            if cancelled():
                raise asyncio.CancelledError
            self._runtime._require_admission_locked(context)
            remaining = deadline - runtime.time.monotonic()
            if remaining <= 0:
                raise BoxQueueTimeoutError("Sandbox is busy; try again later")
            if uncertain and self._runtime._managed_recovery.pending_owner(uncertain):
                self._runtime._managed_recovery.retry()
                await asyncio.sleep(min(remaining, delay))
                continue
            cooldown = self._runtime._provider_open_until - runtime.time.monotonic()
            if cooldown > 0:
                await asyncio.sleep(min(cooldown, remaining, 0.25))
                continue
            try:
                if self._runtime._managed_files and backend.name == "opensandbox":
                    from .tenancy import logical_session_id

                    def prepare_files(owner):
                        return self._runtime._managed_files.acquire(
                            box_namespace(context),
                            logical_session_id(context, spec.session_id),
                            owner,
                            self._runtime.file_ttl,
                            self._runtime.workspace_disk_mb,
                            self._runtime.node_disk_mb,
                        )

                    result = await self._runtime._managed_recovery.start(
                        backend, spec, context, prepare_files=prepare_files
                    )
                else:
                    result = await self._runtime._managed_recovery.start(
                        backend, spec, context
                    )
            except (E2BCreateBusy, E2BCreateUnconfirmed) as exc:
                uncertain = getattr(exc, "owner", None)
                self._runtime._provider_failures += 1
                if self._runtime._provider_failures >= self._runtime.provider_threshold:
                    self._runtime._provider_open_until = (
                        runtime.time.monotonic() + self._runtime.provider_cooldown
                    )
                    self._runtime._provider_failures = 0
                self._runtime._provider_retries += 1
                await asyncio.sleep(min(remaining, delay))
                delay = min(2, delay * 2)
            else:
                self._runtime._provider_failures = 0
                return result

    async def _get_or_create_session(
        self,
        spec: BoxSpec,
        *,
        track_active_exec: bool = False,
        register_turn: bool = False,
        action_context: ActionContext | None = None,
    ) -> runtime._RuntimeSession:
        context = None
        if action_context is not None:
            context = ActionContext.model_validate(
                action_context
            ).without_installation()
        elif spec.workspace_max_sessions is not None:
            raise BoxValidationError(
                "Workspace session limits require a trusted Workspace context"
            )
        if spec.durable_workspace:
            existing_session = self._runtime._sessions.get(spec.session_id)
            if existing_session is not None and not (
                self._runtime.admission_required
                and existing_session.backend.requires_connection_config_match_on_reuse
                and existing_session.backend.connection_config != spec.e2b_config
            ):
                owner_backend = existing_session.backend
            else:
                owner_backend = await self._runtime._get_backend(
                    spec.backend,
                    spec.e2b_config,
                    credential_source=spec.credential_source,
                )
                owner_backend = owner_backend.for_workspace(context.workspace_uuid)
            self._runtime._storage.require_backend(owner_backend.name)
            owner_key = self._runtime._durable_owner_key(
                owner_backend, context, spec.durable_workspace
            )
            async with self._runtime._durable_owner_lock(owner_key):
                if re.fullmatch(r"agent-[a-f0-9]{26}", spec.durable_workspace):
                    await self._runtime._prepare_agent_workspace_turn(
                        spec, context, register_turn
                    )
                return await self._acquire_session(
                    spec,
                    track_active_exec=track_active_exec,
                    register_turn=register_turn,
                    action_context=action_context,
                )
        return await self._acquire_session(
            spec,
            track_active_exec=track_active_exec,
            register_turn=register_turn,
            action_context=action_context,
        )

    async def _acquire_session(
        self,
        spec: BoxSpec,
        backend: BaseSandboxBackend | None = None,
        *,
        track_active_exec: bool = False,
        register_turn: bool = False,
        action_context: ActionContext | None = None,
    ) -> runtime._RuntimeSession:
        context = (
            ActionContext.model_validate(action_context).without_installation()
            if action_context is not None
            else None
        )
        workspace_key = (
            (context.instance_uuid, context.workspace_uuid)
            if context is not None
            else None
        )
        placement = context.placement_generation if context else None
        recovery = spec.recover_from_generation
        if recovery is not None and (
            not register_turn or spec.expected_session_generation is not None
        ):
            raise BoxValidationError(
                "Timeout recovery requires a conditional session create"
            )
        operation_lock = await self._runtime._get_session_operation_lock(
            spec.session_id
        )

        async with contextlib.AsyncExitStack() as operation:
            await operation.enter_async_context(operation_lock)
            if recovery is not None and backend is None:
                backend = await self._runtime._get_backend(
                    spec.backend,
                    spec.e2b_config,
                    credential_source=spec.credential_source,
                )
            while True:
                cleanup_task: asyncio.Task[None] | None = None
                existing: runtime._RuntimeSession | None = None
                async with self._runtime._lock:
                    if self._runtime._shutdown_in_progress:
                        raise BoxRuntimeUnavailableError("Box runtime is shutting down")
                    if spec.session_id in self._runtime._failed_start_workspaces:
                        raise BoxError(
                            "Box startup failed with uncertain workspace consumers; "
                            "the workspace remains fenced pending confirmed cleanup"
                        )
                    self._runtime._reap_expired_admissions_locked()
                    await self._runtime._reap_expired_sessions_locked()
                    if self._runtime.admission_required:
                        if action_context is None:
                            raise BoxAdmissionError(
                                "Managed sandbox session requires a trusted Workspace context"
                            )
                        self._runtime._require_admission_locked(action_context)

                    bound = self._runtime._sessions.get(spec.session_id)
                    expected = spec.expected_session_generation
                    retirement = self._runtime._timeout_retirements.match(
                        workspace_key, placement, spec.session_id, recovery or expected
                    )
                    if recovery is not None:
                        expected_durable_owner = (
                            durable_owner_fingerprint(
                                self._runtime._durable_owner_key(
                                    backend, context, spec.durable_workspace
                                )
                            )
                            if spec.durable_workspace
                            and context is not None
                            and backend is not None
                            else None
                        )
                        if (
                            retirement is None
                            or retirement.durable_owner_fingerprint
                            != expected_durable_owner
                            or (bound is not None and bound.closing)
                            or retirement.successor_generation
                            != (bound.info.session_generation if bound else None)
                            or (
                                spec.backend is not None
                                and retirement.backend_name != spec.backend
                            )
                            or backend is None
                            or retirement.backend_name != backend.name
                            or retirement.sandbox_config_revision
                            != spec.sandbox_config_revision
                            or retirement.e2b_config_fingerprint
                            != runtime._e2b_config_fingerprint(
                                getattr(backend, "connection_config", None)
                            )
                        ):
                            raise BoxSessionNotFoundError(
                                "Box timeout recovery generation is no longer available"
                            )
                    if expected is not None and (
                        bound is None
                        or bound.closing
                        or bound.info.session_generation != expected
                        or spec.session_id in self._runtime._closing_session_tasks
                    ):
                        if track_active_exec and retirement is not None:
                            raise BoxSessionRetiredByTimeoutError(
                                "Bound Box generation retired after command timeout",
                                retired_generation=expected,
                            )
                        if track_active_exec and retirement is None:
                            pending_cleanup = self._runtime._closing_session_tasks.get(
                                spec.session_id
                            )
                            closing = self._runtime._closing_sessions.get(
                                spec.session_id
                            )
                            if (
                                pending_cleanup is not None
                                and closing is not None
                                and closing.timed_out
                                and closing.info.session_generation == expected
                                and closing.workspace_key == workspace_key
                                and closing.placement_generation == placement
                            ):
                                cleanup_task = pending_cleanup
                            elif (
                                pending_cleanup is None
                                and bound is not None
                                and bound.closing
                                and bound.timed_out
                                and bound.info.session_generation == expected
                                and bound.workspace_key == workspace_key
                                and bound.placement_generation == placement
                            ):
                                cleanup_task = self._runtime._drop_session_locked(
                                    spec.session_id
                                )
                            else:
                                raise BoxSessionNotFoundError(
                                    "Bound Box generation is no longer available; start a new run and explicitly acquire a Box"
                                )
                        else:
                            raise BoxSessionNotFoundError(
                                "Bound Box generation is no longer available; start a new run and explicitly acquire a Box"
                            )
                    if cleanup_task is None:
                        cleanup_task = self._runtime._closing_session_tasks.get(
                            spec.session_id
                        )
                    if cleanup_task is None:
                        existing = self._runtime._sessions.get(spec.session_id)
                        if existing is not None and existing.closing:
                            cleanup_task = self._runtime._drop_session_locked(
                                spec.session_id
                            )
                        elif (
                            existing is not None
                            and self._runtime.admission_required
                            and existing.backend.name == "opensandbox"
                            and existing.info.network != spec.network
                        ):
                            if spec.expected_session_generation is not None:
                                raise BoxSessionConflictError(
                                    "Bound sandbox network mode changed"
                                )
                            cleanup_task = self._runtime._drop_session_locked(
                                spec.session_id
                            )
                        elif (
                            existing is not None
                            and self._runtime.admission_required
                            and (
                                existing.backend.requires_connection_config_match_on_reuse
                                or isinstance(existing.backend, MeteredSandboxBackend)
                            )
                            and (
                                getattr(existing.backend, "connection_config", None)
                                != spec.e2b_config
                                or existing.info.credential_source
                                != spec.credential_source
                                or (
                                    existing.meter is not None
                                    and not existing.meter.matches(spec)
                                )
                            )
                        ):
                            if (
                                spec.preserve_existing
                                or expected is not None
                                or recovery is not None
                            ):
                                raise BoxSessionConflictError(
                                    "Bound Box E2B configuration changed; acquire a new Box"
                                )
                            cleanup_task = self._runtime._drop_session_locked(
                                spec.session_id
                            )
                        elif existing is not None:
                            if (
                                spec.backend is not None
                                and existing.info.backend_name != spec.backend
                            ):
                                raise BoxSessionConflictError(
                                    "Box backend cannot change after creation"
                                )
                            if (
                                spec.e2b_config is not None
                                and getattr(existing.backend, "connection_config", None)
                                != spec.e2b_config
                            ):
                                raise BoxSessionConflictError(
                                    "E2B configuration cannot change after Box creation"
                                )
                            backend = existing.backend
                            comparison = backend.session_spec(spec).model_copy(
                                update={
                                    "host_path": existing.info.host_path,
                                    "image": backend.resolve_image(spec),
                                }
                            )
                            self._assert_session_compatible(existing.info, comparison)
                            if (
                                not backend.execution_scoped_mounts
                                and existing.extra_mounts_key
                                != runtime._compute_extra_mounts_key(
                                    spec,
                                    content_addressed_mounts=backend.content_addressed_mounts,
                                )
                            ):
                                raise BoxSessionConflictError(
                                    "Box mounts differ from this session's immutable mount set; "
                                    "acquire a Box with a distinct reuse key for different host mounts. "
                                    "The existing session was preserved."
                                )
                            existing.lease_count += 1

                if cleanup_task is not None:
                    await self._runtime._wait_for_session_cleanup(
                        spec.session_id, cleanup_task
                    )
                    continue

                if existing is not None:
                    probe_due = (
                        existing.liveness_checked_at is None
                        or runtime.time.monotonic() - existing.liveness_checked_at
                        >= runtime._SESSION_LIVENESS_RECHECK_SEC
                    )
                    probe_started = runtime.time.perf_counter()
                    try:
                        if existing.pause_state != "active":
                            await operation.aclose()
                            try:
                                await self._runtime._resume_managed_session(
                                    existing, action_context
                                )
                                alive = True
                            except BoxSessionNotFoundError:
                                # Only a fresh, admitted acquire can replace a
                                # confirmed lost VM. Never replay bound work.
                                if (
                                    not register_turn
                                    or spec.expected_session_generation is not None
                                    or existing.info.credential_source != "platform"
                                    or existing.info.durable_workspace
                                    or existing.closing
                                ):
                                    raise
                                alive = False
                            await operation.enter_async_context(operation_lock)
                        elif probe_due:
                            try:
                                if existing.meter is not None:
                                    async with existing.meter.lock:
                                        alive = await existing.meter.confirm(
                                            runtime.time.time()
                                        )
                                else:
                                    alive = await backend.is_session_alive(
                                        existing.info
                                    )
                            except Exception as exc:
                                # A failed probe does not authorize retiring the bound VM.
                                if existing.recovery_owner is not None or isinstance(
                                    exc, BoxBackendUnavailableError
                                ):
                                    raise
                                alive = False
                                self._runtime.logger.warning(
                                    "LangBot Box session liveness probe failed: "
                                    f"session_id={spec.session_id} error={exc}"
                                )
                            existing.liveness_checked_at = (
                                runtime.time.monotonic() if alive else None
                            )
                        else:
                            alive = True
                    finally:
                        probe_ms = (
                            (runtime.time.perf_counter() - probe_started) * 1000
                            if probe_due
                            else 0.0
                        )
                        async with self._runtime._lock:
                            if (
                                self._runtime._sessions.get(spec.session_id)
                                or self._runtime._closing_sessions.get(spec.session_id)
                            ) is existing:
                                existing.lease_count -= 1
                    self._runtime.logger.info(
                        "box_session_probe_timing "
                        f"session_id={spec.session_id} probe_ms={probe_ms:.3f} "
                        f"alive={alive} cached={not probe_due}"
                    )

                    async with self._runtime._lock:
                        current = self._runtime._sessions.get(spec.session_id)
                        if current is existing and not existing.closing and alive:
                            existing.info.last_used_at = dt.datetime.now(runtime._UTC)
                            if (
                                register_turn
                                or spec.expected_session_generation is None
                            ):
                                existing.register_turn(
                                    spec.durable_turn_id if register_turn else None
                                )
                                existing.register_managed_turn(
                                    spec.managed_turn_id if register_turn else None
                                )
                            if track_active_exec:
                                existing.active_exec_count += 1
                            self._runtime.logger.info(
                                "LangBot Box session reused: "
                                f"session_id={spec.session_id} "
                                f"backend_session_id={existing.info.backend_session_id} "
                                f"backend={existing.info.backend_name}"
                            )
                            return existing
                        if current is existing:
                            self._runtime.logger.warning(
                                "LangBot Box session backend disappeared, "
                                f"recreating: session_id={spec.session_id}"
                            )
                            cleanup_task = self._runtime._drop_session_locked(
                                spec.session_id
                            )
                        else:
                            cleanup_task = self._runtime._closing_session_tasks.get(
                                spec.session_id
                            )
                    if cleanup_task is not None:
                        await self._runtime._wait_for_session_cleanup(
                            spec.session_id, cleanup_task
                        )
                    continue

                if backend is None:
                    backend = await self._runtime._get_backend(
                        spec.backend,
                        spec.e2b_config,
                        credential_source=spec.credential_source,
                    )
                backend = backend.for_workspace(
                    context.workspace_uuid if context else None
                )
                if self._runtime.admission_required:
                    deadline = await self._reserve_managed_start(spec, context)
                else:
                    async with self._runtime._lock:
                        if (
                            workspace_key is not None
                            and spec.workspace_max_sessions is not None
                        ):
                            used = len(
                                self._runtime._workspace_reserved_sessions.get(
                                    workspace_key, ()
                                )
                            )
                            if used >= min(
                                spec.workspace_max_sessions, self._runtime.max_sessions
                            ):
                                raise BoxCapacityExceededError(
                                    "Workspace Box session capacity reached"
                                )
                        if (
                            self._runtime._occupied_session_slots()
                            >= self._runtime.max_sessions
                        ):
                            raise BoxCapacityExceededError(
                                f"Box session capacity reached ({self._runtime.max_sessions})"
                            )
                        if workspace_key is not None:
                            self._runtime._workspace_reserved_sessions.setdefault(
                                workspace_key, set()
                            ).add(spec.session_id)
                        self._runtime._creating_session_tasks[spec.session_id] = (
                            asyncio.current_task()
                        )

                info: BoxSessionInfo | None = None
                owned_workspace = None
                volume = None
                backend_spec = None
                failed_start = None
                runtime_idle_ttl = spec.idle_ttl_sec
                cancelled = False
                try:
                    backend_spec, runtime_idle_ttl = backend.prepare_session(
                        spec,
                        default_idle_sec=self._runtime.session_ttl_sec,
                        managed_grace_sec=(
                            self._runtime.admission_policy.max_timeout_sec
                            + runtime._REAPER_INTERVAL_SEC
                            if self._runtime.admission_required
                            else None
                        ),
                    )
                    if (
                        isinstance(backend, VolumeSandboxBackend)
                        and spec.durable_workspace
                    ):
                        volume = self._runtime._durable_volume(
                            context, spec.durable_workspace
                        )
                        backend.require_volume(volume)
                    if backend.uses_runtime_directory:
                        if spec.host_path_mode == BoxHostMountMode.NONE:
                            raise BoxValidationError(
                                "Network workspace mount cannot be disabled"
                            )
                        if spec.durable_workspace:
                            volume = self._runtime._durable_volume(
                                context, spec.durable_workspace
                            )
                            self._runtime._checkpoint_plans.pop(
                                self._runtime._durable_owner(
                                    context, spec.durable_workspace
                                ),
                                None,
                            )
                            owned_workspace = await self._runtime._artifact_work(
                                volume.acquire,
                                spec.workspace_quota_mb,
                                self._runtime.max_workspace_entries,
                            )
                        else:
                            owned_workspace = self._runtime._allocate_network_workspace(
                                context, spec.session_id
                            )
                        backend_spec = backend_spec.model_copy(
                            update={"host_path": owned_workspace[0]}
                        )
                        if isinstance(volume, MountedWorkspace):
                            backend_spec._workspace_bind_identity = owned_workspace[1:]
                        elif isinstance(volume, LocalWorkspace):
                            backend_spec._local_workspace = volume

                    admission_error = None

                    async def start_session():
                        nonlocal admission_error
                        if spec.credential_source == "platform":
                            if (
                                not isinstance(backend, MeteredSandboxBackend)
                                or not workspace_key
                                or not workspace_key[1]
                            ):
                                raise BoxAdmissionError(
                                    "Platform sandbox metering is unavailable"
                                )
                            if not self._runtime._identity.persistent:
                                raise BoxError(
                                    "Platform metering requires persistent Box storage"
                                )
                            await run_blocking_with_backpressure(
                                self._runtime._usage_outbox.ensure_writable
                            )
                        recovery_owner = None
                        if volume is not None and isinstance(
                            backend, VolumeSandboxBackend
                        ):
                            info = await backend.start_volume_session(
                                backend_spec,
                                volume,
                                self._runtime.max_workspace_entries,
                            )
                        elif spec.durable_workspace:
                            info = await backend.start_durable_session(
                                backend_spec,
                                self._runtime._durable_owner(
                                    context, spec.durable_workspace
                                ),
                            )
                        elif (
                            self._runtime.admission_required
                            and backend.supports_managed_remote_lifecycle
                        ):
                            if not self._runtime._can_cleanup_orphans:
                                raise BoxRuntimeUnavailableError(
                                    "Managed sandbox requires a locked Box data directory"
                                )
                            info, recovery_owner = await self._start_managed_provider(
                                backend,
                                backend_spec,
                                context,
                                deadline,
                                lambda: cancelled,
                            )
                        else:
                            info = await backend.start_session(backend_spec)
                        info.durable_workspace = spec.durable_workspace
                        info.session_generation = uuid.uuid4().hex
                        info.credential_source = spec.credential_source
                        info._admission_required = self._runtime.admission_required
                        info._runtime_workspace_owner = owned_workspace
                        runtime_session = runtime._RuntimeSession(
                            info=info,
                            backend=backend,
                            lock=asyncio.Lock(),
                            workspace_key=workspace_key,
                            placement_generation=placement,
                            sandbox_config_revision=spec.sandbox_config_revision,
                            recovery_owner=recovery_owner,
                            managed_turns=(
                                {spec.managed_turn_id}
                                if recovery_owner
                                and self._runtime.managed_turn_release
                                and register_turn
                                and spec.managed_turn_id
                                else None
                            ),
                            durable_owner_fingerprint=(
                                durable_owner_fingerprint(
                                    self._runtime._durable_owner_key(
                                        backend, context, spec.durable_workspace
                                    )
                                )
                                if spec.durable_workspace and context is not None
                                else None
                            ),
                            extra_mounts_key=runtime._compute_extra_mounts_key(
                                spec,
                                content_addressed_mounts=backend.content_addressed_mounts,
                            ),
                            liveness_checked_at=runtime.time.monotonic(),
                            idle_ttl_sec=runtime_idle_ttl,
                            owned_workspace=owned_workspace,
                            volume=volume,
                            meter=(
                                SessionMeter(
                                    backend,
                                    spec,
                                    info,
                                    workspace_key[1],
                                    self._runtime._usage_outbox,
                                    runtime.time.time(),
                                )
                                if spec.credential_source == "platform"
                                else None
                            ),
                            durable_turns=(
                                {spec.durable_turn_id}
                                if register_turn
                                and spec.durable_workspace
                                and spec.durable_turn_id
                                else None
                            ),
                        )
                        async with self._runtime._lock:
                            if self._runtime.admission_required:
                                try:
                                    grant = self._runtime._require_admission_locked(
                                        action_context
                                    )
                                    if (
                                        not grant.custom_scope
                                        and not self._runtime._public_assistant_scope(
                                            context, spec.session_id, spec
                                        )
                                        and spec.session_id
                                        != namespace_session_id(
                                            context,
                                            self._runtime.admission_policy.logical_session_id,
                                        )
                                    ):
                                        raise BoxAdmissionError(
                                            "Sandbox scope changed; retry acquisition"
                                        )
                                    if (
                                        platform_units(spec)
                                        and self._units_used(workspace_key)
                                        > grant.max_units
                                    ):
                                        raise BoxAdmissionError(
                                            "Sandbox unit capacity changed; retry acquisition"
                                        )
                                except (BoxAdmissionError, BoxReadinessError) as exc:
                                    admission_error = exc
                            runtime_session.closing = (
                                self._runtime._shutdown_in_progress
                                or admission_error is not None
                            )
                            if recovery is not None:
                                retirement.successor_generation = (
                                    info.session_generation
                                )
                            else:
                                self._runtime._timeout_retirements.discard(
                                    spec.session_id
                                )
                            self._runtime._sessions[spec.session_id] = runtime_session
                            self._runtime.event_counts.add(
                                f"session.started.{runtime_session.info.credential_source}"
                            )
                            if (
                                not runtime_session.info.persistent
                                or runtime_idle_ttl is not None
                            ):
                                self._runtime._expirable_session_ids.add(
                                    spec.session_id
                                )
                            if workspace_key is not None:
                                self._runtime._session_ids_by_workspace.setdefault(
                                    workspace_key,
                                    set(),
                                ).add(spec.session_id)
                            if track_active_exec:
                                runtime_session.active_exec_count += 1
                        return runtime_session

                    def mark_cancelled() -> None:
                        nonlocal cancelled
                        cancelled = True

                    creation = asyncio.create_task(start_session())
                    if (
                        await wait_shielded_completion(
                            creation, on_cancel=mark_cancelled
                        )
                        is not None
                    ):
                        cancelled = True
                    runtime_session = creation.result()
                    info = runtime_session.info
                    if cancelled or runtime_session.closing:

                        async def retire_created_session():
                            async with self._runtime._lock:
                                cleanup = self._runtime._drop_session_locked(
                                    spec.session_id
                                )
                            if cleanup is not None:
                                await self._runtime._wait_for_session_cleanup(
                                    spec.session_id, cleanup
                                )

                        retirement = asyncio.create_task(retire_created_session())
                        if await wait_shielded_completion(retirement) is not None:
                            cancelled = True
                        try:
                            retirement.result()
                        except Exception:
                            if not cancelled:
                                raise
                            self._runtime.logger.exception(
                                "Cancelled Box startup cleanup failed; session remains fenced"
                            )
                        if cancelled:
                            raise asyncio.CancelledError
                        if admission_error is not None:
                            raise admission_error
                        raise BoxRuntimeUnavailableError("Box runtime is shutting down")
                except BaseException as exc:
                    pending = (
                        backend_spec is not None
                        and backend_spec._workspace_start_pending
                    )
                    retain = not spec.durable_workspace or (
                        isinstance(volume, LocalWorkspace) and pending
                    )
                    if volume is not None and info is None and not retain:
                        try:
                            await self._runtime._artifact_work(
                                volume.close, not pending
                            )
                        except Exception:
                            if (
                                not isinstance(volume, LocalWorkspace)
                                or owned_workspace is None
                            ):
                                raise
                            retain = True
                            self._runtime.event_counts.add(
                                "box.failed_start.cleanup_error"
                            )
                            self._runtime.logger.warning(
                                "Failed to close local start marker", exc_info=True
                            )
                    if (
                        retain
                        and info is None
                        and owned_workspace is not None
                        and backend_spec is not None
                    ):
                        failed_start = FailedStartAttempt(
                            session_id=spec.session_id,
                            backend=backend,
                            workspace_key=workspace_key,
                            owned_workspace=owned_workspace,
                            volume=volume,
                            backend_session_id=backend_spec._start_backend_session_id,
                            container_name=backend_spec._start_container_name,
                            session_dir=backend_spec._start_session_dir,
                            workspace_start_pending=pending,
                            start_resolved=backend_spec._start_resolved,
                            last_error=type(exc).__name__,
                        )
                    if cancelled:
                        raise asyncio.CancelledError from None
                    raise
                finally:
                    async with self._runtime._lock:
                        if failed_start is not None:
                            self._runtime._failed_start_workspaces[spec.session_id] = (
                                failed_start
                            )
                            self._runtime.start_background_reaper()
                        if (
                            self._runtime._creating_session_tasks.get(spec.session_id)
                            is asyncio.current_task()
                        ):
                            self._runtime._creating_session_tasks.pop(
                                spec.session_id, None
                            )
                        if (
                            spec.session_id not in self._runtime._sessions
                            and spec.session_id
                            not in self._runtime._closing_session_tasks
                            and spec.session_id
                            not in self._runtime._failed_start_workspaces
                        ):
                            self._runtime._release_workspace_slot_locked(
                                workspace_key, spec.session_id
                            )

                if runtime_idle_ttl is not None:
                    self._runtime.start_background_reaper()
                self._runtime.logger.info(
                    "LangBot Box session created: "
                    f"session_id={spec.session_id} "
                    f"backend_session_id={info.backend_session_id} "
                    f"backend={info.backend_name} image={info.image} "
                    f"network={info.network.value} host_path={info.host_path} "
                    f"host_path_mode={info.host_path_mode.value} "
                    f"mount_path={info.mount_path} "
                    f"workspace_quota_mb={info.workspace_quota_mb}"
                )
                return runtime_session

    def _assert_session_compatible(self, session: BoxSessionInfo, spec: BoxSpec):
        _COMPAT_FIELDS = (
            "network",
            "image",
            "host_path",
            "host_path_mode",
            "mount_path",
            "persistent",
            "durable_workspace",
            "cpus",
            "memory_mb",
            "pids_limit",
            "read_only_rootfs",
            "workspace_quota_mb",
            "credential_source",
        )
        for field in _COMPAT_FIELDS:
            session_val = getattr(session, field)
            spec_val = getattr(spec, field)
            if session_val != spec_val:
                display = (
                    session_val.value if hasattr(session_val, "value") else session_val
                )
                raise BoxSessionConflictError(
                    f"Box session {spec.session_id} already exists with {field}={display}"
                )
