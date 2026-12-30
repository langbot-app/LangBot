from __future__ import annotations

import asyncio
import datetime as dt

from langbot_plugin.entities.io.context import ActionContext

from . import runtime
from .async_utils import await_shielded_deferred_cancel
from .session_registry import PauseState
from .turn_holds import validate_turn_lease
from .errors import (
    BoxAdmissionError,
    BoxError,
    BoxValidationError,
)
from .tenancy import namespace_session_id, session_belongs_to_placement
from .workspace_binding import SessionWorkspace


class ManagedLifecycleCoordinator:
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

    def register_turn(
        self,
        session: runtime._RuntimeSession,
        turn_id: str | None,
        lease_sec: int | None,
    ) -> None:
        if session.managed_turns is None:
            return
        session.cancel_pause()
        session.turns.register_managed(turn_id, lease_sec)
        self._arm_expiry(session)

    def _arm_expiry(self, session: runtime._RuntimeSession) -> None:
        """At most one lease timer per incarnation. Renewals need no polling."""
        holds = session.turns
        deadline = holds.next_expiry
        if deadline is None:
            holds.cancel_timer()
            return
        if holds.expiry_timer is not None and holds.expiry_timer.when() == deadline:
            return
        holds.cancel_timer()

        def on_expiry() -> None:
            holds.expiry_timer = None
            self._runtime._track_background_task(
                asyncio.create_task(self._expire_holds(session))
            )

        holds.expiry_timer = asyncio.get_running_loop().call_at(deadline, on_expiry)

    async def _expire_holds(self, session: runtime._RuntimeSession) -> None:
        async with self._runtime._lock:
            if (
                session.closing
                or self._runtime._sessions.get(session.info.session_id) is not session
            ):
                return
            expired = session.turns.expire()
            if expired:
                self._runtime.event_counts.add("turn.lease_expired", expired)
                self._after_release(session)
            else:
                self._arm_expiry(session)

    def _after_release(self, session: runtime._RuntimeSession) -> None:
        self._arm_expiry(session)
        if session.paused_at is not None:
            self._runtime._reaper_wakeup.set()
        self._schedule_managed_pause(session)

    async def renew_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
        *,
        managed_turn_lease_sec: int,
    ) -> bool:
        """Extend a live lease. A delayed heartbeat cannot recreate a hold."""
        if managed_turn_lease_sec is None:
            raise BoxValidationError("A managed turn renewal requires a lease duration")
        validate_turn_lease(managed_turn_lease_sec)
        async with self._runtime._lock:
            session = self._managed_turn_session_locked(
                session_id, generation, turn_id, action_context
            )
            if session is None or not session.turns.renew(
                turn_id, managed_turn_lease_sec
            ):
                return False
            self._arm_expiry(session)
            return True

    async def retain_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
        *,
        managed_turn_lease_sec: int | None = None,
    ) -> bool:
        """Claim an existing generation without waking it just for a binding."""
        validate_turn_lease(managed_turn_lease_sec)
        async with self._runtime._lock:
            session = self._managed_turn_session_locked(
                session_id, generation, turn_id, action_context
            )
            if session is None:
                return False
            self.register_turn(session, turn_id, managed_turn_lease_sec)
            return True

    async def finish_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
    ) -> bool:
        """Only checkpointable projects must confirm shutdown before the next capture."""
        cleanup = None
        async with self._runtime._lock:
            session = self._managed_turn_session_locked(
                session_id, generation, turn_id, action_context
            )
            if session is None or not session.turns.release(turn_id):
                return False
            if (
                self._can_pause_managed(session)
                and SessionWorkspace.managed_checkpoints(self._runtime)
                and self._runtime._public_assistant_scope(action_context, session_id)
            ):
                cleanup = self._runtime._drop_session_locked(session_id)
            else:
                self._after_release(session)
        await self._runtime._touch_managed_files(session)
        if cleanup is not None:
            await self._runtime._wait_for_session_cleanup(session_id, cleanup)
        return True

    def _can_pause_managed(self, session: runtime._RuntimeSession) -> bool:
        sid = session.info.session_id
        return (
            session.managed_turns == set()
            and not session.closing
            and session.pause_state == PauseState.ACTIVE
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
        policy = session.backend.managed_lifecycle
        async with session.lock:
            async with self._runtime._lock:
                grant = self._runtime._admission_grants.get(session.workspace_key)
                if (
                    not self._can_pause_managed(session)
                    or grant is None
                    or grant.is_expired()
                ):
                    return
                # A turn may release while a final operation is still in flight.
                # Drop the allocation once that operation (or a lost lease) drains.
                if policy.retains_units and (
                    not self._runtime.opensandbox_pause_ttl_sec
                    or (
                        SessionWorkspace.managed_checkpoints(self._runtime)
                        and self._runtime._public_assistant_scope(
                            self._runtime._admission._grant_context(grant), sid
                        )
                    )
                ):
                    self._runtime._drop_session_locked(sid)
                    return
                if not self._runtime._registry.begin_pause(session):
                    return
            try:
                if session.meter is not None:
                    async with session.meter.lock:
                        running = await session.meter.confirm(runtime.time.time())
                        if policy.require_running_before_pause and not running:
                            raise BoxError(
                                "Cannot confirm managed sandbox before pause"
                            )
                pause = policy.pause(
                    session.backend,
                    session.info,
                    retain_sec=self._runtime.opensandbox_pause_ttl_sec,
                )
                await asyncio.wait_for(pause, timeout=35)
            except (Exception, asyncio.CancelledError) as exc:
                self._runtime.event_counts.add("pause.unconfirmed")
                await await_shielded_deferred_cancel(
                    self._record_unconfirmed_pause(session)
                )
                if isinstance(exc, asyncio.CancelledError):
                    raise
                self._runtime.logger.warning(
                    "Managed sandbox pause unconfirmed, retaining slot (%s)",
                    type(exc).__name__,
                )
                return
            await self._record_managed_pause(session)

    async def _record_unconfirmed_pause(self, session: runtime._RuntimeSession) -> None:
        async with self._runtime._lock:
            self._runtime._registry.pause_unconfirmed(session)
            sid = session.info.session_id
            if (
                session.backend.managed_lifecycle.retire_on_uncertain
                and self._runtime._sessions.get(sid) is session
            ):
                self._runtime._drop_session_locked(sid)

    async def _publish_managed_pause(self, session: runtime._RuntimeSession) -> None:
        async with self._runtime._lock:
            self._publish_managed_pause_locked(session)

    def _publish_managed_pause_locked(self, session: runtime._RuntimeSession) -> None:
        retain = session.backend.managed_lifecycle.retains_units
        paused_at = runtime.time.monotonic() if retain else None
        if self._runtime._registry.mark_paused(session, paused_at) and retain:
            self._runtime._reaper_wakeup.set()

    async def _record_managed_pause(self, session: runtime._RuntimeSession) -> None:
        try:
            if session.meter is not None:
                async with session.meter.lock:
                    await session.meter.emit(final=True)
        except Exception as exc:
            self._runtime.event_counts.add("pause.usage_failed")
            self._runtime.logger.warning(
                "Failed to finalize paused usage (%s)", type(exc).__name__
            )
        finally:
            # Once the provider confirms pause, cancellation must not strand
            # the slot in PAUSING while waiting for the registry lock.
            await await_shielded_deferred_cancel(self._publish_managed_pause(session))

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
        if session.pause_state != PauseState.ACTIVE:
            await self._runtime._reserve_managed_start(
                session.info, context, resume=session
            )

    async def _connect_managed_session(self, session, context):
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
            self._runtime._registry.mark_resumed(session, runtime.time.monotonic())
