"""FIFO admission for Agent invocations owned by one Core event loop."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

MAX_CONCURRENT_RUNS = 64


@dataclass
class _Pool:
    limit: int
    active: int = 0
    waiting: deque[asyncio.Future[None]] = field(default_factory=deque)

    def admit(self) -> None:
        while self.waiting and (not self.limit or self.active < self.limit):
            future = self.waiting.popleft()
            if not future.cancelled():
                self.active += 1
                future.set_result(None)


class AgentConcurrency:
    """One instance per orchestrator. No await between reservation and accounting."""

    def __init__(self):
        self._pools: dict[tuple[str, str], _Pool] = {}
        self._pending: dict[str, asyncio.Future[None]] = {}

    def visible_run(self, run: dict) -> dict:
        # Local waiters retain their Host lease. Setting the ledger status to
        # queued would allow a remote Runtime to claim the same invocation.
        future = self._pending.get(run['run_id'])
        if future is not None and not future.done() and run.get('status') == 'running':
            return {**run, 'status': 'queued', 'status_reason': 'agent_concurrency_limit'}
        return run

    @contextmanager
    def reserve(self, workspace: str, agent: str | None, run_id: str, limit: int) -> Iterator[asyncio.Future[None]]:
        future = asyncio.get_running_loop().create_future()
        if not agent:
            future.set_result(None)
            yield future
            return

        key = (workspace, agent)
        pool = self._pools.setdefault(key, _Pool(limit))
        # Each new binding carries the saved setting. Never preempt a live
        # run on a decrease. Track unlimited runs too, in case the cap changes.
        pool.limit = limit
        pool.waiting.append(future)
        pool.admit()
        if not future.done():
            self._pending[run_id] = future
        try:
            yield future
        finally:
            self._pending.pop(run_id, None)
            if future.done() and not future.cancelled():
                # Includes cancellation just after the waiter was granted.
                pool.active -= 1
            else:
                future.cancel()
                if future in pool.waiting:
                    pool.waiting.remove(future)
            pool.admit()
            if pool.active == 0 and not pool.waiting:
                del self._pools[key]
