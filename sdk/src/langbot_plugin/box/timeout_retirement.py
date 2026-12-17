"""Short-lived proof of a completed command-timeout retirement."""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass


@dataclass
class TimeoutRetirement:
    workspace_key: tuple[str, str]
    placement_generation: int
    session_id: str
    retired_generation: str
    expires_at: float
    reason: str = "command_timeout"
    successor_generation: str | None = None
    backend_name: str | None = None
    sandbox_config_revision: int | None = None
    e2b_config_fingerprint: str | None = None
    durable_owner_fingerprint: str | None = None


class TimeoutRetirementRegistry:
    """One record per physical session ID. Access is serialized by Runtime."""

    def __init__(self, max_records: int = 10_000, ttl_sec: float = 900):
        if max_records < 1 or ttl_sec <= 0:
            raise ValueError("Timeout retirement limits must be positive")
        self.max_records = max_records
        self.ttl_sec = ttl_sec
        self._records: OrderedDict[str, TimeoutRetirement] = OrderedDict()

    def record(
        self,
        workspace_key,
        placement_generation,
        session_id,
        retired_generation,
        *,
        backend_name=None,
        sandbox_config_revision=None,
        e2b_config_fingerprint: str | None = None,
        durable_owner_fingerprint: str | None = None,
    ):
        self.discard(session_id)
        self._records[session_id] = TimeoutRetirement(
            workspace_key,
            placement_generation,
            session_id,
            retired_generation,
            time.monotonic() + self.ttl_sec,
            backend_name=backend_name,
            sandbox_config_revision=sandbox_config_revision,
            e2b_config_fingerprint=e2b_config_fingerprint,
            durable_owner_fingerprint=durable_owner_fingerprint,
        )
        if len(self._records) > self.max_records:
            self._records.popitem(last=False)

    def snapshot(self) -> tuple[TimeoutRetirement, ...]:
        return tuple(self._records.values())

    def discard(self, session_id: str) -> None:
        self._records.pop(session_id, None)

    def match(
        self, workspace_key, placement_generation, session_id, generation
    ) -> TimeoutRetirement | None:
        record = self._records.get(session_id)
        if record is None or record.workspace_key != workspace_key:
            return None
        if (
            record.placement_generation != placement_generation
            or time.monotonic() >= record.expires_at
        ):
            self.discard(session_id)
            return None
        return record if generation == record.retired_generation else None
