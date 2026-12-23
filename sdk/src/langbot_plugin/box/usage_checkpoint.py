from __future__ import annotations

import asyncio

from ..runtime.bounded_executor import run_blocking_cleanup
from . import runtime
from .session_registry import PauseState
from .errors import BoxValidationError


class UsageCheckpointCoordinator:
    def __init__(self, owner: runtime.BoxRuntime) -> None:
        self._runtime = owner

    async def recover_confirmed_windows(self) -> None:
        """Run once under the Box identity lock, before any new allocations."""
        recovered, invalid = await run_blocking_cleanup(
            self._runtime._usage_outbox.recover_confirmed
        )
        if recovered:
            self._runtime.event_counts.add("checkpoint.recovered", recovered)
        if invalid:
            self._runtime.event_counts.add("checkpoint.corrupt", invalid)
            self._runtime.logger.warning(
                "Retained %d invalid compute windows for investigation", invalid
            )

    async def finalize_usage(self) -> None:
        """Stop sessions and commit final windows while the control channel is still available."""
        await self._runtime.shutdown(release_identity=False)

    async def emit_active_usage_checkpoints(self, now: float | None = None) -> None:
        ts = runtime.time.time() if now is None else now
        sessions = [
            s
            for s in self._runtime._sessions.values()
            if s.meter is not None and not s.closing and s.meter.due(ts)
        ]

        async def checkpoint(session: runtime._RuntimeSession):
            try:
                meter = session.meter
                async with meter.lock:
                    if session.closing or session.pause_state in (
                        PauseState.PAUSING,
                        PauseState.PAUSED,
                    ):
                        return
                    try:
                        running = await meter.confirm(ts)
                    except BoxValidationError as exc:
                        self._runtime.event_counts.add("checkpoint.invalid_allocation")
                        self._runtime.logger.warning(
                            "Retiring unverified sandbox %s: %s",
                            session.info.session_id,
                            exc,
                        )
                        running = False
                    if running:
                        await meter.emit()
                        return
                    # A missing or paused sandbox is no longer billable.
                    async with self._runtime._lock:
                        if (
                            self._runtime._sessions.get(session.info.session_id)
                            is session
                        ):
                            self._runtime._drop_session_locked(session.info.session_id)
            except Exception as exc:
                self._runtime.event_counts.add("checkpoint.failed")
                self._runtime.logger.warning(
                    "Sandbox usage checkpoint failed for %s: %s",
                    session.info.session_id,
                    exc,
                )

        for start in range(0, len(sessions), 16):
            await asyncio.gather(
                *(checkpoint(session) for session in sessions[start : start + 16])
            )

    def peek_usage_records(self, limit: int = 200, offset: int = 0) -> list[dict]:
        return self._runtime._usage_outbox.peek(limit, offset)

    def ack_usage_records(self, event_ids: list[str]) -> int:
        return self._runtime._usage_outbox.ack(event_ids)
