"""Clocks used by the scheduler.

Production code uses two clocks. Wall time determines whether an occurrence is
due while monotonic time drives the wheel and is immune to NTP adjustments.
"""

from __future__ import annotations

import datetime as _datetime
import time
from typing import Protocol


class Clock(Protocol):
    """Clock contract used by all scheduler components."""

    def utc_now(self) -> _datetime.datetime:
        """Return a timezone-naive UTC datetime."""

    def monotonic(self) -> float:
        """Return a monotonic seconds reading."""


class SystemClock:
    """Clock backed by the host system."""

    def utc_now(self) -> _datetime.datetime:
        return _datetime.datetime.now(_datetime.timezone.utc).replace(tzinfo=None)

    def monotonic(self) -> float:
        return time.monotonic()


class FakeClock:
    """Deterministic clock for tests and replay tools.

    ``advance`` moves both clocks by default.  ``monotonic_seconds`` can be
    supplied independently to model a host suspend or a wall-clock correction.
    ``set_utc`` and ``set_monotonic`` are convenient aliases for explicit jumps.
    """

    def __init__(
        self,
        now: _datetime.datetime | None = None,
        *,
        monotonic_start: float = 0.0,
        utc_now: _datetime.datetime | None = None,
    ) -> None:
        value = utc_now if utc_now is not None else now
        if value is None:
            value = _datetime.datetime(2000, 1, 1)
        self._utc = self._normalize(value)
        self._monotonic = float(monotonic_start)

    @staticmethod
    def _normalize(value: _datetime.datetime) -> _datetime.datetime:
        if value.tzinfo is not None:
            value = value.astimezone(_datetime.timezone.utc).replace(tzinfo=None)
        return value

    def utc_now(self) -> _datetime.datetime:
        return self._utc

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float, *, monotonic_seconds: float | None = None) -> None:
        seconds = float(seconds)
        self._utc += _datetime.timedelta(seconds=seconds)
        self._monotonic += seconds if monotonic_seconds is None else float(monotonic_seconds)

    def set_utc(self, value: _datetime.datetime) -> None:
        self._utc = self._normalize(value)

    def set_wall(self, value: _datetime.datetime) -> None:
        self.set_utc(value)

    def jump_wall(self, seconds: float) -> None:
        self._utc += _datetime.timedelta(seconds=float(seconds))

    def set_monotonic(self, value: float) -> None:
        self._monotonic = float(value)

    def jump_monotonic(self, seconds: float) -> None:
        self._monotonic += float(seconds)
