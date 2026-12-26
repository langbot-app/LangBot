from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import re
import time
from typing import TYPE_CHECKING
import uuid

from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.runtime.bounded_executor import run_blocking_with_backpressure

from .session_registry import PauseState, REAPER_INTERVAL_SEC, _RuntimeSession
from .admission_queue import platform_units
from .async_utils import wait_shielded_completion
from .backend import BaseSandboxBackend, MeteredSandboxBackend
from .durable_workspaces import durable_owner_fingerprint
from .e2b_recovery import E2BCreateBusy, E2BCreateUnconfirmed
from .errors import (
    BoxAdmissionError,
    BoxBackendUnavailableError,
    BoxError,
    BoxQueueTimeoutError,
    BoxReadinessError,
    BoxRuntimeUnavailableError,
    BoxSessionConflictError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from .models import BoxSessionInfo, BoxSpec
from .turn_holds import TurnHolds
from .tenancy import box_namespace, namespace_session_id
from .usage import SessionMeter
from .workspace_binding import SessionWorkspace


if TYPE_CHECKING:
    from .runtime import BoxRuntime

# shortcut: a 5-second freshness window can surface one stale exec failure, lower only with an explicit backend health protocol.
_SESSION_LIVENESS_RECHECK_SEC = 5.0


def _compute_extra_mounts_key(
    spec: BoxSpec,
    *,
    content_addressed_mounts: bool = False,
) -> frozenset[tuple[str, str, str, str, str]]:
    """Signature of a spec's effective extra bind mounts.

    Mirrors the backend's mount filtering (``mode == "none"`` mounts are not
    bind-mounted; see ``DockerBackend.start_session``) so two specs that produce
    the same set of ``-v`` flags compare equal. A bind mount cannot be added to
    an already-running container, so this is used to detect when a reused
    session would be missing newly-requested mounts and must reject reuse.
    """
    key: set[tuple[str, str, str, str, str]] = set()
    for mount in spec.extra_mounts:
        mode_val = mount.mode.value if hasattr(mount.mode, "value") else str(mount.mode)
        if mode_val == "none" or (
            content_addressed_mounts and mount.is_content_addressed
        ):
            continue
        key.add(
            (
                mount.host_path,
                mount.mount_path,
                mode_val,
                str(mount.content_digest or ""),
                str(mount.manifest_path or ""),
            )
        )
    return frozenset(key)


class SessionAcquisitionCoordinator:
    """Serialize acquisition under optional owner lock, then operation lock."""

    def __init__(self, owner: BoxRuntime) -> None:
        self._runtime = owner

    async def _start_managed_provider(
        self, backend, spec, context, deadline, cancelled
    ):
        delay = 0.25
        uncertain = None
        while True:
            if cancelled():
                raise asyncio.CancelledError
            self._runtime._require_admission_locked(context)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BoxQueueTimeoutError("Sandbox is busy; try again later")
            if uncertain and self._runtime._managed_recovery.pending_owner(uncertain):
                self._runtime._managed_recovery.retry()
                await asyncio.sleep(min(remaining, delay))
                continue
            cooldown = self._runtime._provider_open_until - time.monotonic()
            if cooldown > 0:
                await asyncio.sleep(min(cooldown, remaining, 0.25))
                continue
            try:
                if (
                    self._runtime._managed_files
                    and backend.managed_lifecycle.uses_file_pool
                ):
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
                if uncertain:
                    async with self._runtime._lock:
                        self._runtime._capacity.track_uncertain_start(
                            spec.session_id, uncertain
                        )
                self._runtime._provider_failures += 1
                if self._runtime._provider_failures >= self._runtime.provider_threshold:
                    self._runtime._provider_open_until = (
                        time.monotonic() + self._runtime.provider_cooldown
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
        managed_turn_lease_sec: int | None = None,
        action_context: ActionContext | None = None,
    ) -> _RuntimeSession:
        if action_context is None and spec.workspace_max_sessions is not None:
            raise BoxValidationError(
                "Workspace session limits require a trusted Workspace context"
            )
        if spec.durable_workspace:
            if action_context is None:
                raise BoxValidationError(
                    "Durable workspaces require a trusted Workspace context"
                )
            context = ActionContext.model_validate(
                action_context
            ).without_installation()
            existing_session = self._runtime._sessions.get(spec.session_id)
            if existing_session is not None and not (
                self._runtime.admission_required
                and existing_session.backend.requires_connection_config_match_on_reuse
                and not existing_session.backend.connection_matches(spec)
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
                    managed_turn_lease_sec=managed_turn_lease_sec,
                    action_context=action_context,
                )
        return await self._acquire_session(
            spec,
            track_active_exec=track_active_exec,
            register_turn=register_turn,
            managed_turn_lease_sec=managed_turn_lease_sec,
            action_context=action_context,
        )

    def _reuse_locked(
        self,
        existing: _RuntimeSession,
        spec: BoxSpec,
        *,
        register_turn: bool,
        managed_turn_lease_sec: int | None,
        track_active_exec: bool,
    ) -> _RuntimeSession:
        """Register the turn or command under the lock that verified the session."""
        existing.info.last_used_at = dt.datetime.now(dt.timezone.utc)
        if register_turn or spec.expected_session_generation is None:
            existing.turns.register_durable(
                spec.durable_turn_id if register_turn else None
            )
            self._runtime._managed_lifecycle.register_turn(
                existing,
                spec.managed_turn_id if register_turn else None,
                managed_turn_lease_sec,
            )
        if track_active_exec:
            self._runtime._registry.claim_execution(existing)
        self._runtime.logger.info(
            "LangBot Box session reused: "
            f"session_id={spec.session_id} "
            f"backend_session_id={existing.info.backend_session_id} "
            f"backend={existing.info.backend_name}"
        )
        return existing

    async def _acquire_session(
        self,
        spec: BoxSpec,
        backend: BaseSandboxBackend | None = None,
        *,
        track_active_exec: bool = False,
        register_turn: bool = False,
        managed_turn_lease_sec: int | None = None,
        action_context: ActionContext | None = None,
    ) -> _RuntimeSession:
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
                existing: _RuntimeSession | None = None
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
                            or retirement.connection_fingerprint
                            != backend.connection_fingerprint()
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
                            and existing.backend.managed_lifecycle.replace_on_network_change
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
                            and existing.backend.allocation_changed(
                                spec, existing.info, existing.meter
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
                                and not existing.backend.connection_matches(spec)
                            ):
                                raise BoxSessionConflictError(
                                    "E2B configuration cannot change after Box creation"
                                )
                            backend = existing.backend
                            backend.reuse_environment(
                                spec, existing.info
                            ).require_compatible(existing.info)
                            if (
                                not backend.execution_scoped_mounts
                                and existing.extra_mounts_key
                                != _compute_extra_mounts_key(
                                    spec,
                                    content_addressed_mounts=backend.content_addressed_mounts,
                                )
                            ):
                                raise BoxSessionConflictError(
                                    "Box mounts differ from this session's immutable mount set; "
                                    "acquire a Box with a distinct reuse key for different host mounts. "
                                    "The existing session was preserved."
                                )
                            # Only a real probe or resume can suspend. A fresh active
                            # session can hand off ownership in this critical section.
                            if (
                                existing.pause_state == PauseState.ACTIVE
                                and existing.liveness_checked_at is not None
                                and time.monotonic() - existing.liveness_checked_at
                                < _SESSION_LIVENESS_RECHECK_SEC
                            ):
                                self._runtime.logger.info(
                                    "box_session_probe_timing "
                                    f"session_id={spec.session_id} probe_ms=0.000 alive=True cached=True"
                                )
                                return self._reuse_locked(
                                    existing,
                                    spec,
                                    register_turn=register_turn,
                                    managed_turn_lease_sec=managed_turn_lease_sec,
                                    track_active_exec=track_active_exec,
                                )
                            self._runtime._registry.lease(spec.session_id)

                if cleanup_task is not None:
                    await self._runtime._wait_for_session_cleanup(
                        spec.session_id, cleanup_task
                    )
                    continue

                if existing is not None:
                    probe_started = time.perf_counter()
                    leased = True
                    try:
                        if existing.pause_state != PauseState.ACTIVE:
                            if action_context is None:
                                raise BoxAdmissionError(
                                    "Managed sandbox session requires a trusted Workspace context"
                                )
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
                        else:
                            try:
                                if existing.meter is not None:
                                    async with existing.meter.lock:
                                        alive = await existing.meter.confirm(
                                            time.time()
                                        )
                                else:
                                    alive = await existing.backend.is_session_alive(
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
                                time.monotonic() if alive else None
                            )
                        probe_ms = (time.perf_counter() - probe_started) * 1000
                        self._runtime.logger.info(
                            "box_session_probe_timing "
                            f"session_id={spec.session_id} probe_ms={probe_ms:.3f} "
                            f"alive={alive} cached=False"
                        )

                        async with self._runtime._lock:
                            # Hand off the probe lease to a turn or an execution
                            # atomically. Idle reaping must never see a gap.
                            self._runtime._registry.release_lease(existing)
                            leased = False
                            current = self._runtime._sessions.get(spec.session_id)
                            if current is existing and not existing.closing and alive:
                                return self._reuse_locked(
                                    existing,
                                    spec,
                                    register_turn=register_turn,
                                    managed_turn_lease_sec=managed_turn_lease_sec,
                                    track_active_exec=track_active_exec,
                                )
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
                    finally:
                        if leased:
                            # The last hold may have ended while this probe
                            # was running. A failed probe cannot strand a VM.
                            async with self._runtime._registry.finalizing():
                                if self._runtime._registry.release_lease(existing):
                                    self._runtime._schedule_managed_pause(existing)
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
                    deadline = await self._runtime._capacity.reserve_managed(
                        spec, context
                    )
                else:
                    async with self._runtime._lock:
                        self._runtime._capacity.reserve_local(spec, workspace_key)

                info: BoxSessionInfo | None = None
                workspace = SessionWorkspace()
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
                            + REAPER_INTERVAL_SEC
                            if self._runtime.admission_required
                            else None
                        ),
                    )
                    backend_spec = await workspace.prepare(
                        self._runtime, backend, spec, backend_spec, context
                    )

                    admission_error = None
                    execution_claimed = False

                    async def start_session():
                        nonlocal admission_error, execution_claimed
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
                        if spec.durable_workspace:
                            info = await workspace.start_durable(
                                self._runtime, backend, backend_spec, context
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
                        info._runtime_workspace_owner = workspace.owned_workspace
                        runtime_session = _RuntimeSession(
                            info=info,
                            backend=backend,
                            lock=asyncio.Lock(),
                            workspace_key=workspace_key,
                            placement_generation=placement,
                            sandbox_config_revision=spec.sandbox_config_revision,
                            recovery_owner=recovery_owner,
                            durable_owner_fingerprint=(
                                durable_owner_fingerprint(
                                    self._runtime._durable_owner_key(
                                        backend, context, spec.durable_workspace
                                    )
                                )
                                if spec.durable_workspace and context is not None
                                else None
                            ),
                            extra_mounts_key=_compute_extra_mounts_key(
                                spec,
                                content_addressed_mounts=backend.content_addressed_mounts,
                            ),
                            liveness_checked_at=time.monotonic(),
                            idle_ttl_sec=runtime_idle_ttl,
                            owned_workspace=workspace.owned_workspace,
                            volume=workspace.volume,
                            meter=(
                                SessionMeter(
                                    backend,
                                    spec,
                                    info,
                                    workspace_key[1],
                                    self._runtime._usage_outbox,
                                    time.time(),
                                )
                                if spec.credential_source == "platform"
                                else None
                            ),
                            turns=TurnHolds(
                                durable={spec.durable_turn_id}
                                if register_turn
                                and spec.durable_workspace
                                and spec.durable_turn_id
                                else None,
                                managed=set()
                                if recovery_owner
                                and self._runtime.managed_turn_release
                                and register_turn
                                and spec.managed_turn_id
                                else None,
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
                                        and self._runtime._capacity.units_used(
                                            workspace_key
                                        )
                                        > grant.max_units
                                    ):
                                        raise BoxAdmissionError(
                                            "Sandbox unit capacity changed; retry acquisition"
                                        )
                                except (BoxAdmissionError, BoxReadinessError) as exc:
                                    admission_error = exc
                            if (
                                self._runtime._shutdown_in_progress
                                or admission_error is not None
                            ):
                                self._runtime._registry.fence(runtime_session)
                            self._runtime._registry.publish(
                                runtime_session,
                                retirement if recovery is not None else None,
                            )
                            self._runtime.event_counts.add(
                                f"session.started.{runtime_session.info.credential_source}"
                            )
                            if register_turn:
                                self._runtime._managed_lifecycle.register_turn(
                                    runtime_session,
                                    spec.managed_turn_id,
                                    managed_turn_lease_sec,
                                )
                            if track_active_exec and not runtime_session.closing:
                                self._runtime._registry.claim_execution(runtime_session)
                                execution_claimed = True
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
                except BaseException as exc:
                    if info is None:
                        failed_start = await workspace.failed_start(
                            self._runtime,
                            backend,
                            spec,
                            backend_spec,
                            workspace_key,
                            exc,
                            placement_generation=placement,
                        )
                    if cancelled:
                        raise asyncio.CancelledError from None
                    raise
                finally:
                    try:
                        async with self._runtime._registry.finalizing():
                            self._runtime._capacity.finish_start(
                                workspace_key, spec.session_id, failed_start
                            )
                            if failed_start is not None:
                                self._runtime.start_background_reaper()
                    except asyncio.CancelledError:
                        if info is None:
                            raise
                        # A published start cancelled during handoff must use
                        # the same retirement path as cancellation during I/O.
                        cancelled = True

                if cancelled or runtime_session.closing:

                    async def retire_created_session():
                        async with self._runtime._lock:
                            if execution_claimed:
                                # Publication charged an execution that will never
                                # be dispatched. A failed stop must not retain it.
                                self._runtime._registry.finish_execution(
                                    runtime_session
                                )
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
