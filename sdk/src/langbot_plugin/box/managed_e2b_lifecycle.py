from __future__ import annotations

import asyncio
import datetime as dt

from langbot_plugin.entities.io.context import ActionContext

from . import runtime
from .admission_queue import platform_units
from .errors import (
    BoxAdmissionError,
    BoxError,
    BoxSessionNotFoundError,
    BoxValidationError,
)
from .tenancy import namespace_session_id, session_belongs_to_placement


class ManagedE2BLifecycleCoordinator:
    def __init__(self, owner: runtime.BoxRuntime) -> None:
        self._runtime = owner

    def _managed_turn_session_locked(
        self, session_id: str, generation: str, turn_id: str, context: ActionContext
    ) -> runtime._RuntimeSession | None:
        grant = self._runtime._require_admission_locked(context)
        if (
            not grant.custom_scope
            and not self._runtime._public_assistant_scope(context, session_id)
            and session_id
            != namespace_session_id(
                context, self._runtime.admission_policy.logical_session_id
            )
        ):
            raise BoxAdmissionError("Managed sandbox session_id is runtime-owned")
        if not session_belongs_to_placement(context, session_id):
            raise BoxAdmissionError("Invalid managed turn placement")
        if (
            not isinstance(turn_id, str)
            or len(turn_id) != 32
            or any(c not in "0123456789abcdef" for c in turn_id)
        ):
            raise BoxValidationError("Invalid managed turn ID")
        session = self._runtime._sessions.get(session_id)
        if (
            session is None
            or session.closing
            or session.info.session_generation != generation
            or session.managed_turns is None
        ):
            return None
        return session

    async def retain_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
    ) -> bool:
        """Claim an existing generation without waking it just for a binding."""
        async with self._runtime._lock:
            session = self._managed_turn_session_locked(
                session_id, generation, turn_id, action_context
            )
            if session is None:
                return False
            session.register_managed_turn(turn_id)
            return True

    async def finish_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
    ) -> bool:
        """Acknowledge only the caller's release. Provider I/O runs off the reply path."""
        async with self._runtime._lock:
            session = self._managed_turn_session_locked(
                session_id, generation, turn_id, action_context
            )
            if (
                session is None
                or not session.managed_turns
                or turn_id not in session.managed_turns
            ):
                return False
            session.managed_turns.remove(turn_id)
            if session.paused_at is not None:
                self._runtime._reaper_wakeup.set()
            self._schedule_managed_pause(session)
        await self._runtime._touch_managed_files(session)
        return True

    def _can_pause_managed(self, session: runtime._RuntimeSession) -> bool:
        sid = session.info.session_id
        return (
            session.managed_turns == set()
            and not session.closing
            and session.pause_state == "active"
            and session.pause_timer is None
            and self._runtime.managed_turn_release
            and not self._runtime._shutdown_in_progress
            and self._runtime._sessions.get(sid) is session
            and not session.active_exec_count
            and not session.lease_count
            and not any(mp.is_running for mp in session.managed_processes.values())
        )

    def _schedule_managed_pause(self, session: runtime._RuntimeSession) -> None:
        if not self._can_pause_managed(session):
            return

        def on_idle() -> None:
            session.pause_timer = None
            self._runtime._track_background_task(
                asyncio.create_task(self._pause_managed_session(session))
            )

        session.pause_timer = asyncio.get_running_loop().call_later(
            self._runtime._box_config.get("managed_turn_idle_sec", 2), on_idle
        )

    async def _pause_managed_session(self, session: runtime._RuntimeSession) -> None:
        sid = session.info.session_id
        opensandbox = session.info.backend_name == "opensandbox"
        async with session.lock:
            async with self._runtime._lock:
                grant = self._runtime._admission_grants.get(session.workspace_key)
                if (
                    not self._can_pause_managed(session)
                    or grant is None
                    or grant.is_expired()
                ):
                    return
                if opensandbox and not self._runtime.opensandbox_pause_ttl_sec:
                    self._runtime._drop_session_locked(sid)
                    return
                session.liveness_checked_at = None
                # Fence concurrent acquires while keeping an in-flight pause distinct
                # from an unconfirmed failure so usage checkpoints do not drop it.
                session.pause_state = "pausing"
            try:
                if session.meter is not None:
                    async with session.meter.lock:
                        running = await session.meter.confirm(runtime.time.time())
                        if opensandbox and not running:
                            raise BoxError("Cannot confirm OpenSandbox before pause")
                pause = (
                    session.backend.pause_managed_session(
                        session.info, retain_sec=self._runtime.opensandbox_pause_ttl_sec
                    )
                    if opensandbox
                    else session.backend.pause_managed_session(session.info)
                )
                await asyncio.wait_for(pause, timeout=35)
            except (Exception, asyncio.CancelledError) as exc:
                if self._runtime._sessions.get(sid) is session and not session.closing:
                    session.pause_state = "pause_unknown"
                self._runtime.event_counts.add("pause.unconfirmed")
                if opensandbox:
                    await self._retire_unconfirmed_session(session)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                self._runtime.logger.warning(
                    "Managed sandbox pause unconfirmed, retaining slot (%s)",
                    type(exc).__name__,
                )
                return
            await self._record_managed_pause(session, opensandbox=opensandbox)

    def _publish_managed_pause_locked(
        self, session: runtime._RuntimeSession, *, opensandbox: bool
    ) -> None:
        sid = session.info.session_id
        session.pause_state = "paused"
        if self._runtime._sessions.get(sid) is session and not session.closing:
            self._runtime._paused_session_ids.add(sid)
            if opensandbox:
                session.paused_at = runtime.time.monotonic()
                self._runtime._expirable_session_ids.add(sid)
                self._runtime._reaper_wakeup.set()

    async def _record_managed_pause(
        self, session: runtime._RuntimeSession, *, opensandbox: bool
    ) -> None:
        if session.meter is not None:
            try:
                async with session.meter.lock:
                    await session.meter.emit(final=True)
            except asyncio.CancelledError:
                self._publish_managed_pause_locked(session, opensandbox=opensandbox)
                raise
            except Exception as exc:
                self._runtime.event_counts.add("pause.usage_failed")
                self._runtime.logger.warning(
                    "Failed to finalize paused usage (%s)", type(exc).__name__
                )
        async with self._runtime._lock:
            self._publish_managed_pause_locked(session, opensandbox=opensandbox)

    async def _retire_unconfirmed_session(
        self, session: runtime._RuntimeSession
    ) -> None:
        # A lost pause or resume response may leave compute running outside a
        # verified billing interval. Fence it until provider deletion succeeds.
        async with self._runtime._lock:
            sid = session.info.session_id
            if self._runtime._sessions.get(sid) is session:
                self._runtime._drop_session_locked(sid)

    def _pause_remaining(self, session: runtime._RuntimeSession) -> float:
        assert session.paused_at is not None
        remaining = (
            session.paused_at
            + self._runtime.opensandbox_pause_ttl_sec
            - runtime.time.monotonic()
        )
        # A paused allocation is not billed, so only the file retention limit
        # applies. The Runtime-wide session_ttl_sec bounds running idle time;
        # an explicit per-session idle_ttl_sec still wins when it is shorter.
        if session.idle_ttl_sec:
            idle = (
                dt.datetime.now(runtime._UTC) - session.info.last_used_at
            ).total_seconds()
            remaining = min(remaining, session.idle_ttl_sec - idle)
        return remaining

    async def _resume_managed_session(
        self, session: runtime._RuntimeSession, context: ActionContext
    ) -> None:
        if session.pause_state != "active":
            await self._runtime._reserve_managed_start(
                session.info, context, resume=session
            )

    async def _connect_managed_session(self, session, context):
        sid = session.info.session_id
        if session.meter is not None:
            async with session.meter.lock:
                # Retry a failed outbox commit before starting another window.
                await session.meter.emit(final=True)
                await session.backend.resume_managed_session(session.info)
                if not await session.meter.resume(runtime.time.time()):
                    raise BoxError("Cannot verify resumed platform sandbox")
        else:
            await session.backend.resume_managed_session(session.info)
        async with self._runtime._lock:
            self._runtime._require_admission_locked(context)
            if self._runtime._sessions.get(sid) is not session or session.closing:
                raise BoxSessionNotFoundError("Managed session is no longer available")
            session.pause_state = "active"
            session.liveness_checked_at = runtime.time.monotonic()

    def _reclaim_paused_locked(self, shortage: int) -> asyncio.Task | None:
        # Wait for an in-flight cleanup before evicting another Workspace.
        if self._runtime._closing_session_tasks:
            return None
        candidates = [
            session
            for sid in self._runtime._paused_session_ids
            if (session := self._runtime._sessions.get(sid))
            and session.paused_at is not None
            and not session.closing
            and not session.managed_turns
            and not self._runtime._durable_session_busy(session)
        ]
        if sum(platform_units(s.info) for s in candidates) < shortage:
            return None
        oldest = min(candidates, key=lambda s: s.paused_at or 0.0)
        return self._runtime._drop_session_locked(oldest.info.session_id)
