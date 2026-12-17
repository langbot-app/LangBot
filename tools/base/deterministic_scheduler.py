"""Cooperative scheduling at named checkpoints on a single event loop."""

import asyncio
from collections import deque
from contextlib import contextmanager
import random


class CheckpointScheduler:
    """Permute ready peers, or require an exact prefix of checkpoint names.

    Use hold() to stop at an arrival across arbitrary IO delays. Seed replay
    assumes deterministic arrivals (use barriers before racing IO producers).
    """

    def __init__(self, seed=0, script=()):
        self.seed = seed
        self.trace = []
        self._rng = random.Random(seed)
        self._script = deque(script)
        self._waiting = []
        self._holds = {}
        self._scheduled = False

    @contextmanager
    def hold(self, name):
        if name in self._holds:
            raise ValueError(f'Already holding {name}')
        reached = self._holds[name] = asyncio.Event()
        try:
            yield reached
        finally:
            del self._holds[name]
            self._schedule()

    async def checkpoint(self, name):
        future = asyncio.get_running_loop().create_future()
        entry = name, future
        self._waiting.append(entry)
        if name in self._holds:
            self._holds[name].set()
        self._schedule()
        try:
            await future
        finally:
            if entry in self._waiting:
                self._waiting.remove(entry)
                self.trace.append(f'cancel:{name}')
                self._schedule()

    def _schedule(self):
        if self._waiting and not self._scheduled:
            self._scheduled = True
            asyncio.get_running_loop().call_soon(self._release_one)

    def _release_one(self):
        self._scheduled = False
        ready = [
            (name, f)
            for name, f in self._waiting
            if not f.done() and name not in self._holds and (not self._script or name == self._script[0])
        ]
        if not ready:
            return
        if self._script:
            self._script.popleft()
            entry = ready[0]
        else:
            entry = self._rng.choice(ready)
        self._waiting.remove(entry)
        name, future = entry
        self.trace.append(name)
        future.set_result(None)
        self._schedule()

    def assert_drained(self):
        assert not self._script and not self._waiting and not self._holds, (
            list(self._script),
            [name for name, _ in self._waiting],
            list(self._holds),
        )

    def abort_script(self):
        """Let teardown checkpoints run even after an impossible script."""
        if self._script:
            self.trace.append(f'blocked:{self._script[0]}')
            self._script.clear()
            self._schedule()
