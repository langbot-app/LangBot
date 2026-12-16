"""Aggregate, workspace-free counters exposed on the Box readiness surface."""

from __future__ import annotations

import collections
import threading

# Keys come from bounded vocabularies (action names, outcomes, exception class
# names), but a cap keeps an unexpected key source from growing memory.
MAX_COUNTER_KEYS = 128
OVERFLOW_KEY = "other"


class BoundedCounter:
    """Process-lifetime event counter with a fixed number of distinct keys."""

    def __init__(self, max_keys: int = MAX_COUNTER_KEYS):
        self._max_keys = max(1, int(max_keys))
        self._counts: collections.Counter[str] = collections.Counter()
        self._lock = threading.Lock()

    def add(self, key: str, amount: int = 1) -> None:
        key = str(key or OVERFLOW_KEY)[:96]
        with self._lock:
            if key not in self._counts and len(self._counts) >= self._max_keys:
                key = OVERFLOW_KEY
            self._counts[key] += amount

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(sorted(self._counts.items()))
