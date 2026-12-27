"""Runtime and Workspace admission share the same reservation ledger.

A paused session releases a running slot. Its Workspace still owns the
allocation, and some providers also retain memory until confirmed deletion.
All admission decisions and mutations happen under the session registry lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import time
from typing import TYPE_CHECKING

from .admission_queue import AdmissionQueue, platform_units
from .errors import (
    BoxAdmissionError,
    BoxCapacityExceededError,
    BoxQueueTimeoutError,
    BoxRuntimeUnavailableError,
    BoxSessionNotFoundError,
)
from .managed_files import QUOTA_MB
from .session_registry import PauseState, SessionRegistry, WorkspaceKey
from .tenancy import namespace_session_id

if TYPE_CHECKING:
    from .runtime import BoxRuntime
    from .start_recovery import FailedStartAttempt


class CapacityManager:
    def __init__(self, owner: BoxRuntime, registry: SessionRegistry) -> None:
        self._runtime = owner
        self._registry = registry
        self.reserved: dict[WorkspaceKey, set[str]] = {}
        self._units: dict[str, tuple[WorkspaceKey, int]] = {}
        self._retry_owners: dict[str, str] = {}
        self.workspace_queue = AdmissionQueue()
        self.global_queue = AdmissionQueue()
        self._starting_processes = 0

    def track_uncertain_start(self, sid: str, owner: str) -> None:
        # A retry waits for confirmation that this exact allocation is gone.
        # Until then its pending receipt and start reservation share one slot.
        self._retry_owners[sid] = owner

    def _covered_by_recovery(self, sid: str) -> bool:
        owner = self._retry_owners.get(sid)
        return owner is not None and self._runtime._managed_recovery.pending_owner(
            owner
        )

    def occupied_slots(self) -> int:
        registry = self._registry
        # A start task can outlive publication of the session or cleanup fence.
        starting = sum(
            sid not in registry.live
            and sid not in registry.closing
            and sid not in registry.failed
            and not self._covered_by_recovery(sid)
            for sid in registry.creating
        )
        return (
            len(registry.live)
            - len(registry.paused)
            + len(registry.closing)
            + len(registry.failed)
            + self._runtime._managed_recovery.pending_count
            + starting
        )

    def _workspace_slots(self, key: WorkspaceKey) -> int:
        reserved = self.reserved.get(key, ())
        overlap = sum(
            self._covered_by_recovery(sid)
            for sid in self._retry_owners
            if sid in reserved
        )
        return (
            len(reserved)
            + self._runtime._managed_recovery.workspace_slots(key)
            - overlap
        )

    def snapshot(
        self, key: WorkspaceKey, workspace_limit: int | None
    ) -> dict[str, int]:
        """Running slots only. A particular allocation may also need units."""
        limit = self._runtime.max_sessions
        if workspace_limit is not None:
            limit = min(limit, workspace_limit)
        used = self._workspace_slots(key) - len(
            self._registry.paused.intersection(self.reserved.get(key, ()))
        )
        remaining = min(
            limit - used, self._runtime.max_sessions - self.occupied_slots()
        )
        return {"limit": limit, "used": used, "remaining": max(0, remaining)}

    def reported_units(self, sessions) -> int:
        """Managed providers report all reservations, including pending starts.

        Direct runtimes have no platform admission ledger, so use the observed
        running allocations from the diagnostics snapshot.
        """
        if self._runtime.admission_required:
            return self.units_used()
        return sum(
            platform_units(session.info)
            for session in sessions
            if session.info.session_id not in self._registry.paused
        )

    def units_used(self, key: WorkspaceKey | None = None) -> int:
        retained = self._runtime._managed_policy.retains_units
        pending: int | None = 0
        if retained:
            recovery = self._runtime._managed_recovery
            pending = (
                recovery.pending_units
                if key is None
                else recovery.pending_units_for(key)
            )
        if pending is None:
            # Unversioned receipts have no verifiable reservation size.
            return self._runtime.max_units
        return pending + sum(
            units
            for sid, (owner, units) in self._units.items()
            if (key is None or key == owner)
            and not (retained and self._covered_by_recovery(sid))
            and ((key is None and retained) or sid not in self._registry.paused)
        )

    def _reserve(self, sid: str, key: WorkspaceKey | None, units: int = 0) -> None:
        self._registry.start(sid)
        if key is not None:
            self.reserved.setdefault(key, set()).add(sid)
            if units:
                self._units[sid] = key, units

    def reserve_local(self, spec, key: WorkspaceKey | None) -> None:
        if key is not None and spec.workspace_max_sessions is not None:
            if self._workspace_slots(key) >= min(
                spec.workspace_max_sessions, self._runtime.max_sessions
            ):
                raise BoxCapacityExceededError("Workspace Box session capacity reached")
        if self.occupied_slots() >= self._runtime.max_sessions:
            raise BoxCapacityExceededError(
                f"Box session capacity reached ({self._runtime.max_sessions})"
            )
        self._reserve(spec.session_id, key)

    def finish_start(
        self, key: WorkspaceKey | None, sid: str, failed: FailedStartAttempt | None
    ) -> None:
        self._retry_owners.pop(sid, None)
        if self._registry.finish_start(sid, failed):
            self.release(key, sid)

    def release(self, key: WorkspaceKey | None, sid: str) -> None:
        self._units.pop(sid, None)
        if key is not None and key in self.reserved:
            self.reserved[key].discard(sid)
            if not self.reserved[key]:
                del self.reserved[key]

    def reserve_process(self, target, process_id: str) -> None:
        running = sum(
            1
            for sid in self._registry.with_processes
            if (session := self._registry.live.get(sid)) is not None
            for managed_id, managed in session.managed_processes.items()
            if managed.is_running
            and not (session is target and managed_id == process_id)
        )
        if running + self._starting_processes >= self._runtime.max_managed_processes:
            raise BoxCapacityExceededError(
                f"Box managed process capacity reached ({self._runtime.max_managed_processes})"
            )
        self._starting_processes += 1

    def finish_process_start(self) -> None:
        self._starting_processes -= 1

    def configure(self, limits, max_sessions):
        from .runtime import _bounded_runtime_limit

        def setting(name, default, minimum=1):
            return _bounded_runtime_limit(
                limits, name, default, minimum=minimum, maximum=65536
            )

        max_units = setting("max_units", max_sessions, 0)
        opensandbox_pause_ttl_sec = _bounded_runtime_limit(
            limits, "opensandbox_pause_ttl_sec", 120, minimum=0, maximum=3600
        )
        file_ttl = _bounded_runtime_limit(
            limits, "managed_workspace_ttl_sec", 3600, minimum=1, maximum=86400
        )
        workspace_disk_mb = setting("workspace_disk_quota_mb", 40960, QUOTA_MB)
        node_disk_mb = _bounded_runtime_limit(
            limits, "node_disk_quota_mb", 65536, minimum=QUOTA_MB, maximum=1048576
        )
        create_limit = setting("create_concurrency", 8)
        queue_timeout = setting("queue_wait_sec", 60)
        reclaim_idle_sec = setting("reclaim_idle_sec", 30)
        queue_length = setting("workspace_queue_length", 20)
        provider_threshold = setting("provider_failure_threshold", 3)
        provider_cooldown = setting("provider_cooldown_sec", 10)

        # Do not expose a partial queue policy if a later limit is invalid.
        self._runtime.max_units = max_units
        self._runtime.opensandbox_pause_ttl_sec = opensandbox_pause_ttl_sec
        self._runtime.file_ttl = file_ttl
        self._runtime.workspace_disk_mb = workspace_disk_mb
        self._runtime.node_disk_mb = node_disk_mb
        self._runtime.create_limit = create_limit
        self._runtime.queue_timeout = queue_timeout
        self._runtime.reclaim_idle_sec = reclaim_idle_sec
        self._runtime.queue_length = queue_length
        self._runtime.provider_threshold = provider_threshold
        self._runtime.provider_cooldown = provider_cooldown

    def _reclaim_paused_locked(self, shortage: int) -> asyncio.Task | None:
        # Wait for an in-flight cleanup before evicting another Workspace.
        if self._registry.cleanups:
            return None
        candidates = [
            session
            for sid in self._registry.paused
            if (session := self._registry.live.get(sid))
            and session.paused_at is not None
            and not session.closing
            and not session.managed_turns
            and not self._runtime._durable_session_busy(session)
        ]
        if sum(platform_units(s.info) for s in candidates) < shortage:
            return None
        oldest = min(candidates, key=lambda s: s.paused_at or 0.0)
        return self._runtime._drop_session_locked(oldest.info.session_id)

    async def reserve_managed(self, spec, context, *, resume=None):
        ticket = (time.monotonic(), object())
        key = (context.instance_uuid, context.workspace_uuid)
        units = platform_units(spec)
        workspace, shared = self.workspace_queue, self.global_queue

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
                    self._registry.live.get(spec.session_id) is not resume
                    or resume.closing
                ):
                    raise BoxSessionNotFoundError(
                        "Managed session is no longer available"
                    )
                if spec.session_id not in self._registry.paused:
                    return True, None
            # A cold start may be waiting for this retained allocation to
            # finish. A resume uses no extra memory and must not wait behind it.
            retained = (
                resume is not None and resume.backend.managed_lifecycle.retains_units
            )
            reserved = self.reserved.get(key, ())
            count_full = resume is None and (
                self._workspace_slots(key) >= grant.max_sessions
            )
            units_full = units > 0 and self.units_used(key) + units > grant.max_units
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
                    idle_before = dt.datetime.now(dt.timezone.utc) - dt.timedelta(
                        seconds=self._runtime.reclaim_idle_sec
                    )
                    candidates = [
                        s
                        for sid in reserved
                        if (s := self._registry.live.get(sid))
                        and not self._runtime._durable_session_busy(s)
                        and not s.managed_turns
                        and not s.durable_turns
                        and (
                            (count_full and sid in self._registry.paused)
                            or (
                                units_full
                                and units <= grant.max_units
                                and platform_units(s.info)
                                and s.info.last_used_at <= idle_before
                                and sid not in self._registry.paused
                            )
                        )
                    ]
                    if candidates and not any(
                        sid in self._registry.cleanups for sid in reserved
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
                    and self.occupied_slots() < self._runtime.max_sessions
                    and (
                        resume is not None
                        or len(self._registry.creating) < self._runtime.create_limit
                    )
                ):
                    shortage = self.units_used() + units - self._runtime.max_units
                    if retained or not units or shortage <= 0:
                        shared.leave(key, ticket, served=True)
                        if resume is not None:
                            self._registry.reserve_resume(resume)
                            return True, None
                        self._reserve(spec.session_id, key, units)
                        return True, None
                    if (
                        self._runtime._managed_policy.retains_units
                        and self._runtime._managed_recovery.pending_units is not None
                    ):
                        shared.enter(key, ticket, self._runtime.queue_length)
                        cleanup = self._reclaim_paused_locked(shortage)
            remaining = self._runtime.queue_timeout - (time.monotonic() - ticket[0])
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
                    async with self._registry.lock:
                        admitted, cleanup = try_admit_locked()
                    if admitted:
                        if (
                            resume is not None
                            and resume.pause_state != PauseState.ACTIVE
                        ):
                            try:
                                await self._runtime._connect_managed_session(
                                    resume, context
                                )
                            except BaseException:
                                if resume.backend.managed_lifecycle.retire_on_uncertain:
                                    await self._runtime._retire_unconfirmed_session(
                                        resume
                                    )
                                raise
                        return ticket[0] + self._runtime.queue_timeout
                remaining = max(
                    0,
                    ticket[0] + self._runtime.queue_timeout - time.monotonic(),
                )
                if cleanup is None:
                    await asyncio.sleep(min(0.05, remaining))
                else:
                    await asyncio.wait({cleanup}, timeout=remaining)
        finally:
            workspace.leave(key, ticket)
            shared.leave(key, ticket)
