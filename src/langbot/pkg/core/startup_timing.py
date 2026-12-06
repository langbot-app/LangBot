"""Startup phase timing.

Cloud restarts take minutes and most boot work emits no log line, so a slow
phase used to be invisible (LANG-901). Every boot now logs how long each phase
took and the time since process start, which makes regressions attributable
from production logs alone.
"""

from __future__ import annotations

import logging
import time


class StartupTimer:
    """Record elapsed time between consecutive startup milestones."""

    def __init__(self) -> None:
        self.started_at = time.monotonic()
        self._last_lap_at = self.started_at
        self._logger: logging.Logger | None = None
        self._pending: list[str] = []
        self._finished = False

    def attach_logger(self, logger: logging.Logger) -> None:
        """Flush phases recorded before the application logger existed."""

        self._logger = logger
        pending, self._pending = self._pending, []
        for message in pending:
            logger.info(message)

    def since_start(self) -> float:
        return time.monotonic() - self.started_at

    def record(self, name: str, elapsed: float) -> None:
        """Log an externally measured phase without touching the lap clock."""

        self._emit(f'Startup phase {name} took {elapsed:.2f}s (t+{self.since_start():.1f}s)')

    def restart_lap(self) -> None:
        self._last_lap_at = time.monotonic()

    def lap(self, name: str) -> float:
        """Log the time spent since the previous lap and start a new one."""

        now = time.monotonic()
        elapsed = now - self._last_lap_at
        self._last_lap_at = now
        self._emit(f'Startup phase {name} took {elapsed:.2f}s (t+{now - self.started_at:.1f}s)')
        return elapsed

    def milestone(self, name: str) -> None:
        """Log a point-in-time milestone without resetting the current lap."""

        if self._finished:
            return
        self._emit(f'Startup milestone {name} at t+{self.since_start():.1f}s')

    def finish(self, name: str) -> None:
        """Log the final milestone once; later reconnects are not startup."""

        if self._finished:
            return
        self.milestone(name)
        self._finished = True

    def _emit(self, message: str) -> None:
        if self._logger is None:
            self._pending.append(message)
        else:
            self._logger.info(message)
