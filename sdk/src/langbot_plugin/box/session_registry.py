"""In-memory session ownership and atomic lifecycle transitions.

The operation lock serializes create and delete for one physical ID. The
registry lock protects publication, expiry, pause, and retirement across IDs.
All transition methods are synchronous. Provider I/O belongs outside this lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING
import weakref

from .async_utils import wait_shielded_completion
from .errors import BoxSessionNotFoundError
from .turn_holds import TurnHolds
from .timeout_retirement import TimeoutRetirement, TimeoutRetirementRegistry

if TYPE_CHECKING:
    from .backend import BaseSandboxBackend
    from .models import BoxSessionInfo
    from .runtime import _ManagedProcess
    from .usage import SessionMeter
    from .workspace_storage import DurableWorkspace
    from .start_recovery import FailedStartAttempt

REAPER_INTERVAL_SEC = 30
WorkspaceKey = tuple[str, str]


class PauseState(str, Enum):
    """Provider state. A reserved resume slot alone never proves a running VM."""

    ACTIVE = "active"
    PAUSING = "pausing"
    PAUSED = "paused"
    UNKNOWN = "pause_unknown"


@dataclass(slots=True)
class SessionOperations:
    """Counts are incarnation-local, including callers waiting for the guest lock."""

    active_exec_count: int = 0
    lease_count: int = 0


@dataclass(slots=True)
class _RuntimeSession:
    info: BoxSessionInfo
    lock: asyncio.Lock
    backend: BaseSandboxBackend
    workspace_key: tuple[str, str] | None = None
    placement_generation: int | None = None
    operations: SessionOperations = field(default_factory=SessionOperations)
    timed_out: bool = False
    managed_processes: dict[str, _ManagedProcess] = field(default_factory=dict)
    # Signature of the extra bind mounts the container was created with. Used
    # to detect when a reused session would be missing newly-requested mounts.
    extra_mounts_key: frozenset[tuple[str, str, str, str, str]] = frozenset()
    liveness_checked_at: float | None = None
    closing: bool = False
    idle_ttl_sec: int | None = None
    owned_workspace: tuple[str, int, int] | None = None
    volume: DurableWorkspace | None = None
    # Status reads must not wait for a guest command, but must finish before detach.
    volume_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    meter: SessionMeter | None = None
    turns: TurnHolds = field(default_factory=TurnHolds)
    durable_owner_fingerprint: str | None = None
    recovery_owner: str | None = None
    pause_timer: asyncio.TimerHandle | None = None
    # OpenSandbox retains the allocation while paused. Wall-clock changes
    # must not extend its retention deadline.
    sandbox_config_revision: int | None = None
    paused_at: float | None = None
    pause_state: PauseState = PauseState.ACTIVE

    @property
    def needs_resume(self) -> bool:
        return self.pause_state == PauseState.PAUSED

    def cancel_pause(self) -> None:
        if self.pause_timer is not None:
            self.pause_timer.cancel()
            self.pause_timer = None

    @property
    def lease_count(self) -> int:
        return self.operations.lease_count

    @property
    def active_exec_count(self) -> int:
        return self.operations.active_exec_count

    @property
    def managed_turns(self) -> set[str] | None:
        return self.turns.managed

    @property
    def durable_turns(self) -> set[str] | None:
        return self.turns.durable


class SessionRegistry:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self._operation_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self.live: dict[str, _RuntimeSession] = {}
        self.closing: dict[str, _RuntimeSession] = {}
        self.cleanups: dict[str, asyncio.Task[None]] = {}
        self.creating: dict[str, asyncio.Task] = {}
        self.failed: dict[str, FailedStartAttempt] = {}
        self.by_workspace: dict[WorkspaceKey, set[str]] = {}
        self.expirable: set[str] = set()
        self.paused: set[str] = set()
        self.with_processes: set[str] = set()
        self.retirements = TimeoutRetirementRegistry()

    @contextlib.asynccontextmanager
    async def finalizing(self):
        """Defer cancellation until the owner has returned its reservation.

        Only a cancelled lock wait needs a helper. The transition itself must
        run on the owner task for finish_start and finish_close to recognize it.
        Never await provider I/O inside this context.
        """
        interrupted = None
        try:
            await self.lock.acquire()
        except asyncio.CancelledError as exc:
            interrupted = exc
            waiter = asyncio.create_task(self.lock.acquire())
            await wait_shielded_completion(waiter)
            waiter.result()
        try:
            yield
        finally:
            self.lock.release()
        if interrupted is not None:
            raise interrupted

    def operation_lock(self, sid: str) -> asyncio.Lock:
        lock = self._operation_locks.get(sid)
        if lock is None:
            lock = self._operation_locks[sid] = asyncio.Lock()
        return lock

    def start(self, sid: str) -> None:
        task = asyncio.current_task()
        assert task is not None
        self.creating[sid] = task

    def finish_start(self, sid: str, failed: FailedStartAttempt | None) -> bool:
        """Return whether the start left no resources behind."""
        if self.creating.get(sid) is not asyncio.current_task():
            return False
        self.creating.pop(sid)
        if failed is not None:
            self.failed[sid] = failed
        return (
            sid not in self.live and sid not in self.closing and sid not in self.failed
        )

    def reclaim_failed(self, attempt: FailedStartAttempt) -> None:
        # The reaper checks attempt_id while holding the registry lock.
        del self.failed[attempt.session_id]

    def _index(self, session: _RuntimeSession) -> None:
        sid = session.info.session_id
        self.live[sid] = session
        if session.workspace_key is not None:
            self.by_workspace.setdefault(session.workspace_key, set()).add(sid)
        if (
            not session.info.persistent
            or session.idle_ttl_sec is not None
            or (session.closing and session.recovery_owner is not None)
        ):
            self.expirable.add(sid)
        if session.managed_processes:
            self.with_processes.add(sid)

    def publish(
        self, session: _RuntimeSession, predecessor: TimeoutRetirement | None
    ) -> None:
        if predecessor is not None:
            predecessor.successor_generation = session.info.session_generation
        else:
            self.retirements.discard(session.info.session_id)
        self._index(session)

    def sync_processes(self, sid: str, session: _RuntimeSession | None) -> None:
        if self.live.get(sid) is not session:
            return
        if session is not None and session.managed_processes:
            self.with_processes.add(sid)
        else:
            self.with_processes.discard(sid)

    def begin_pause(self, session: _RuntimeSession) -> bool:
        sid = session.info.session_id
        if (
            self.live.get(sid) is not session
            or session.closing
            or session.pause_state != PauseState.ACTIVE
        ):
            return False
        session.liveness_checked_at = None
        session.pause_state = PauseState.PAUSING
        return True

    def pause_unconfirmed(self, session: _RuntimeSession) -> None:
        if (
            self.live.get(session.info.session_id) is session
            and session.pause_state == PauseState.PAUSING
        ):
            session.pause_state = PauseState.UNKNOWN

    def mark_paused(self, session: _RuntimeSession, paused_at: float | None) -> bool:
        sid = session.info.session_id
        if session.pause_state != PauseState.PAUSING:
            return False
        # An overlapping close still needs the last confirmed state for
        # final metering, but must never release a replacement's slot.
        if self.live.get(sid) is not session and self.closing.get(sid) is not session:
            return False
        session.pause_state = PauseState.PAUSED
        if self.live.get(sid) is not session or session.closing:
            return False
        self.paused.add(sid)
        if paused_at is not None:
            session.paused_at = paused_at
            self.expirable.add(sid)
        return True

    def reserve_resume(self, session: _RuntimeSession) -> None:
        # Count the slot while the provider is waking. Do not publish the
        # active state until allocation and admission have been verified.
        sid = session.info.session_id
        if (
            self.live.get(sid) is not session
            or session.closing
            or session.pause_state != PauseState.PAUSED
        ):
            raise BoxSessionNotFoundError("Managed session is no longer paused")
        self.paused.discard(sid)
        if session.paused_at is not None:
            session.paused_at = None
            if session.info.persistent and session.idle_ttl_sec is None:
                self.expirable.discard(sid)

    def mark_resumed(self, session: _RuntimeSession, checked_at: float) -> None:
        sid = session.info.session_id
        if (
            self.live.get(sid) is not session
            or session.closing
            or sid in self.paused
            or session.pause_state not in (PauseState.PAUSED, PauseState.UNKNOWN)
        ):
            raise BoxSessionNotFoundError("Managed session is no longer available")
        session.pause_state = PauseState.ACTIVE
        session.liveness_checked_at = checked_at

    @staticmethod
    def fence(session: _RuntimeSession, *, timed_out: bool = False) -> None:
        """Reject queued work before releasing the guest or registry lock.

        Only the first close can be a recoverable command timeout. A concurrent
        explicit delete revokes that right and a failed stop never reopens it.
        """
        if not session.closing:
            session.closing = True
            session.timed_out = timed_out

    def request_delete(self, sid: str, expected_generation: str | None) -> None:
        session = self.closing.get(sid) or self.live.get(sid)
        if expected_generation is not None and (
            session is None or session.info.session_generation != expected_generation
        ):
            # A late release cannot revoke another run's right to recover.
            raise BoxSessionNotFoundError("Bound Box generation is no longer available")
        # An explicit, unconditional delete also revokes a completed timeout.
        self.retirements.discard(sid)
        if session is None:
            raise BoxSessionNotFoundError(f"session {sid} not found")
        session.timed_out = False

    def begin_close(self, sid: str, cleanup) -> asyncio.Task[None] | None:
        if sid in self.cleanups:
            return self.cleanups[sid]
        self.retirements.discard(sid)
        session = self.live.pop(sid, None)
        self.expirable.discard(sid)
        self.with_processes.discard(sid)
        if session is None:
            return None
        self.fence(session)
        session.cancel_pause()
        session.turns.cancel_timer()
        key = session.workspace_key
        if key is not None and key in self.by_workspace:
            self.by_workspace[key].discard(sid)
            if not self.by_workspace[key]:
                del self.by_workspace[key]
        task = asyncio.create_task(cleanup(sid, session, session.backend))
        # Reaper-triggered tasks can have no waiter. Cleanup logs the failure.
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        self.cleanups[sid] = task
        self.closing[sid] = session
        return task

    def finish_close(
        self,
        session: _RuntimeSession,
        *,
        stopped: bool,
        connection_fingerprint: str | None,
    ) -> bool:
        """Only the owning cleanup can free a slot or authorize timeout recovery."""
        sid = session.info.session_id
        if self.cleanups.get(sid) is not asyncio.current_task():
            return False
        del self.cleanups[sid]
        del self.closing[sid]
        if not stopped:
            # Preserve the fence and retryable handles. Do not permit recovery
            # from a timeout whose cleanup failed.
            session.timed_out = False
            self._index(session)
            return False
        self.paused.discard(sid)
        if (
            session.timed_out
            and session.workspace_key is not None
            and session.placement_generation is not None
        ):
            self.retirements.record(
                session.workspace_key,
                session.placement_generation,
                sid,
                session.info.session_generation,
                backend_name=session.info.backend_name,
                sandbox_config_revision=session.sandbox_config_revision,
                connection_fingerprint=connection_fingerprint,
                durable_owner_fingerprint=session.durable_owner_fingerprint,
            )
        return True

    def claim_execution(self, session: _RuntimeSession) -> None:
        """Charge the published incarnation before releasing the registry lock."""
        if self.live.get(session.info.session_id) is not session or session.closing:
            raise BoxSessionNotFoundError("Bound Box generation is no longer available")
        session.operations.active_exec_count += 1

    def current(
        self, sid: str, generation: str | None = None
    ) -> _RuntimeSession | None:
        session = self.live.get(sid)
        if (
            session is None
            or session.closing
            or (
                generation is not None and session.info.session_generation != generation
            )
        ):
            return None
        return session

    def lease(self, sid: str, generation: str | None = None) -> _RuntimeSession | None:
        session = self.current(sid, generation)
        if session is None:
            return None
        session.operations.lease_count += 1
        return session

    def release_lease(self, session: _RuntimeSession, *, touch: bool = False) -> bool:
        """Return true when the final lease on this live incarnation ends."""
        sid = session.info.session_id
        live = self.live.get(sid) is session
        if not live and self.closing.get(sid) is not session:
            return False
        if live and touch:
            session.info.last_used_at = dt.datetime.now(dt.timezone.utc)
        session.operations.lease_count -= 1
        return live and not session.operations.lease_count

    def finish_execution(self, session: _RuntimeSession) -> bool:
        sid = session.info.session_id
        live = self.live.get(sid) is session
        # A failed stop may put this same incarnation back in the registry.
        if not live and self.closing.get(sid) is not session:
            return False
        if live:
            session.info.last_used_at = dt.datetime.now(dt.timezone.utc)
        session.operations.active_exec_count -= 1
        return live
