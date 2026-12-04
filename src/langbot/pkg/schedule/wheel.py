"""A bounded, single-level monotonic timing wheel."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from typing import Callable, Iterable

from .clock import Clock, SystemClock


TICK_SECONDS = 1.0
WHEEL_SLOTS = 256
HORIZON_SECONDS = 180
LOADER_INTERVAL_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class WheelEntry:
    task_uuid: str
    workspace_uuid: str
    due_utc: dt.datetime
    schedule_version: int

    def __post_init__(self) -> None:
        if self.due_utc.tzinfo is not None:
            object.__setattr__(self, 'due_utc', self.due_utc.astimezone(dt.timezone.utc).replace(tzinfo=None))


class WindowedTimingWheel:
    """256-slot wheel with O(1) replacement and removal by task UUID."""

    def __init__(
        self,
        clock: Clock | None = None,
        *,
        on_rebuild: Callable[[], object] | None = None,
        tick_seconds: float = TICK_SECONDS,
        wheel_slots: int = WHEEL_SLOTS,
    ) -> None:
        if tick_seconds <= 0 or wheel_slots <= 0:
            raise ValueError('wheel geometry must be positive')
        self.clock = clock or SystemClock()
        self.tick_seconds = float(tick_seconds)
        self.wheel_slots = int(wheel_slots)
        self.slots: list[dict[str, WheelEntry]] = [dict() for _ in range(self.wheel_slots)]
        self.task_slot: dict[str, int] = {}
        self.cursor = 0
        self.tick_seq = 0
        self.anchor_monotonic = self.clock.monotonic()
        self.anchor_wall = self.clock.utc_now()
        self._on_rebuild = on_rebuild
        self.rebuild_requested = False

    def _request_rebuild(self) -> None:
        self.clear()
        self.rebuild_requested = True
        if self._on_rebuild is not None:
            self._on_rebuild()

    def _slot_for(self, due_utc: dt.datetime) -> int:
        delta = (due_utc - self.clock.utc_now()).total_seconds()
        ticks = max(1, math.ceil(delta / self.tick_seconds))
        return (self.cursor + ticks) % self.wheel_slots

    def add(self, entry: WheelEntry) -> None:
        self.remove(entry.task_uuid)
        # A single wheel cannot represent entries beyond one full horizon.
        # Leave those entries to the horizon loader instead of placing them in
        # a wrapped slot that would be revisited before its due time.
        if (entry.due_utc - self.clock.utc_now()).total_seconds() > HORIZON_SECONDS:
            return
        slot = self._slot_for(entry.due_utc)
        self.slots[slot][entry.task_uuid] = entry
        self.task_slot[entry.task_uuid] = slot

    schedule = add
    upsert = add

    def remove(self, task_uuid: str) -> WheelEntry | None:
        slot = self.task_slot.pop(task_uuid, None)
        if slot is None:
            return None
        return self.slots[slot].pop(task_uuid, None)

    discard = remove

    def get(self, task_uuid: str) -> WheelEntry | None:
        slot = self.task_slot.get(task_uuid)
        return None if slot is None else self.slots[slot].get(task_uuid)

    def clear(self) -> None:
        for slot in self.slots:
            slot.clear()
        self.task_slot.clear()

    def __len__(self) -> int:
        return len(self.task_slot)

    def _pop_slot(self, slot: int, now: dt.datetime) -> list[WheelEntry]:
        entries = list(self.slots[slot].values())
        self.slots[slot].clear()
        due: list[WheelEntry] = []
        for entry in entries:
            self.task_slot.pop(entry.task_uuid, None)
            if entry.due_utc <= now:
                due.append(entry)
            else:
                self.add(entry)
        return due

    def tick(self, *, now_utc: dt.datetime | None = None) -> list[WheelEntry]:
        now = now_utc or self.clock.utc_now()
        wall_delta = (now - self.anchor_wall).total_seconds()
        if wall_delta < -5:
            self._request_rebuild()
            self.anchor_wall = now
            self.anchor_monotonic = self.clock.monotonic()
            self.tick_seq = 0
            return []
        self.cursor = (self.cursor + 1) % self.wheel_slots
        self.tick_seq += 1
        self.anchor_wall = now
        return self._pop_slot(self.cursor, now)

    def advance(
        self,
        *,
        now_monotonic: float | None = None,
        now_utc: dt.datetime | None = None,
    ) -> list[WheelEntry]:
        monotonic_now = self.clock.monotonic() if now_monotonic is None else float(now_monotonic)
        wall_now = self.clock.utc_now() if now_utc is None else now_utc
        elapsed = monotonic_now - self.anchor_monotonic
        wall_elapsed = (wall_now - self.anchor_wall).total_seconds()
        if wall_elapsed < -5 or elapsed < 0 or elapsed - max(0.0, wall_elapsed) > 30:
            self._request_rebuild()
            self.anchor_monotonic = monotonic_now
            self.anchor_wall = wall_now
            self.tick_seq = 0
            return []
        ticks = int(elapsed // self.tick_seconds)
        if ticks <= 0:
            return []
        result: list[WheelEntry] = []
        for _ in range(min(ticks, self.wheel_slots * 2)):
            result.extend(self.tick(now_utc=wall_now))
        self.anchor_monotonic += ticks * self.tick_seconds
        return result

    def pop_due(self, now_utc: dt.datetime | None = None) -> list[WheelEntry]:
        """Pop entries in the current slot after a wall-clock due check."""
        now = now_utc or self.clock.utc_now()
        return self._pop_slot(self.cursor, now)

    def entries(self) -> Iterable[WheelEntry]:
        for slot in self.slots:
            yield from slot.values()


__all__ = [
    'HORIZON_SECONDS',
    'LOADER_INTERVAL_SECONDS',
    'TICK_SECONDS',
    'WHEEL_SLOTS',
    'WheelEntry',
    'WindowedTimingWheel',
]
