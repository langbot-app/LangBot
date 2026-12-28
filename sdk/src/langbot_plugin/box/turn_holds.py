"""Cooperative turn ownership, independent of command and transfer activity."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from .errors import BoxValidationError


def validate_turn_lease(seconds: int | None) -> None:
    if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= 300):
        raise BoxValidationError(
            "managed_turn_lease_sec must be an integer from 1 to 300"
        )


@dataclass(slots=True)
class TurnHolds:
    """None means untracked (TTL only); an empty set permits cooperative release.

    Existing peers never send leases. A mixed session keeps legacy holds until
    explicit release or ordinary idle/admission expiry. A renewable hold has a
    monotonic deadline, independent of the Workspace's admission grant.
    """

    managed: set[str] | None = None
    durable: set[str] | None = None
    _deadlines: dict[str, float] = field(default_factory=dict)
    expiry_timer: asyncio.TimerHandle | None = None

    def register_durable(self, turn_id: str | None) -> None:
        if self.durable is None or turn_id in self.durable:
            return
        if not turn_id or len(self.durable) >= 256:
            self.durable = None
        else:
            self.durable.add(turn_id)

    def register_managed(self, turn_id: str | None, lease_sec: int | None) -> None:
        if self.managed is None:
            return
        if not turn_id or (turn_id not in self.managed and len(self.managed) >= 256):
            self.managed = None
            self._deadlines.clear()
            self.cancel_timer()
            return
        self.managed.add(turn_id)
        if lease_sec is not None:
            self._deadlines[turn_id] = asyncio.get_running_loop().time() + lease_sec

    def release(self, turn_id: str) -> bool:
        if not self.managed or turn_id not in self.managed:
            return False
        self.managed.remove(turn_id)
        self._deadlines.pop(turn_id, None)
        return True

    def renew(self, turn_id: str, seconds: int) -> bool:
        now = asyncio.get_running_loop().time()
        if self._deadlines.get(turn_id, 0) <= now:
            return False
        self._deadlines[turn_id] = now + seconds
        return True

    def expire(self) -> int:
        now = asyncio.get_running_loop().time()
        due = [key for key, deadline in self._deadlines.items() if deadline <= now]
        for key in due:
            self.release(key)
        return len(due)

    @property
    def has_live_lease(self) -> bool:
        if not self._deadlines:
            return False
        now = asyncio.get_running_loop().time()
        return any(deadline > now for deadline in self._deadlines.values())

    @property
    def next_expiry(self) -> float | None:
        return min(self._deadlines.values(), default=None)

    def cancel_timer(self) -> None:
        if self.expiry_timer is not None:
            self.expiry_timer.cancel()
            self.expiry_timer = None
