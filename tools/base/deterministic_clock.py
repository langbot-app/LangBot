"""Inject as a module-local time object without touching asyncio's clock."""

import math
import time


class VirtualClock:
    def __init__(self, start=0.0):
        self.now = float(start)

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        if seconds < 0 or not math.isfinite(self.now + seconds):
            raise ValueError('Clock requires a finite nonnegative increment')
        self.now += seconds
        return self.now

    time = staticmethod(time.time)
    perf_counter = monotonic
