from __future__ import annotations

import math
import time
from collections import Counter, defaultdict, deque

from .errors import BoxQueueFullError


def platform_units(spec):
    if spec.credential_source != "platform":
        return 0
    return max(math.ceil(spec.cpus), (spec.memory_mb + 511) // 512)


class AdmissionQueue:
    def __init__(self):
        self.waiters = defaultdict(deque)
        self.rotation = deque()
        self.counts = Counter()
        self.waits = deque(maxlen=512)
        self.arrivals = {}

    def enter(self, key, ticket, limit):
        queue = self.waiters[key]
        if ticket in queue:
            return
        if len(queue) >= limit:
            self.counts["full"] += 1
            raise BoxQueueFullError("Sandbox is busy; try again later")
        if not queue:
            self.rotation.append(key)
        queue.append(ticket)
        self.arrivals[ticket] = time.monotonic()
        self.counts["enqueued"] += 1

    def leave(self, key, ticket, *, served=False):
        queue = self.waiters.get(key)
        if not queue or ticket not in queue:
            return
        queue.remove(ticket)
        self.waits.append(time.monotonic() - self.arrivals.pop(ticket))
        if not queue:
            del self.waiters[key]
            self.rotation.remove(key)
        elif served and self.rotation[0] == key:
            self.rotation.rotate(-1)

    def facts(self):
        waits = sorted(self.waits)
        return {
            "length": sum(map(len, self.waiters.values())),
            **{name: self.counts[name] for name in ("enqueued", "full", "timeout")},
            **{
                f"wait_p{p}_sec": waits[math.ceil(len(waits) * p / 100) - 1]
                if waits
                else 0
                for p in (50, 95)
            },
        }
