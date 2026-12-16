"""Durable, Runtime-owned outbox for unacknowledged sandbox compute windows."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import math
import json
from pathlib import Path
import sqlite3

from ..runtime.bounded_executor import run_blocking_cleanup
from .backend import MeteredSandboxBackend
from .models import BoxSessionInfo, BoxSpec, SandboxUsageRecord

CHECKPOINT_SECONDS = 60


class SandboxUsageOutbox:
    def __init__(self, root: Path, instance_id: str):
        self.path = root / "usage" / (instance_id.replace(":", "%3A") + ".sqlite3")

    @contextlib.contextmanager
    def _connection(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS pending ("
                "seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)"
            )
            yield db

    def ensure_writable(self) -> None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")

    def append(self, record: SandboxUsageRecord) -> None:
        with self._connection() as db:
            db.execute(
                "INSERT INTO pending(event_id, payload) VALUES (?, ?)",
                (record.event_id, record.model_dump_json()),
            )

    def pending_count(self) -> int:
        if not self.path.exists():
            return 0
        with self._connection() as db:
            return int(db.execute("SELECT count(*) FROM pending").fetchone()[0])

    def peek(self, limit: int, offset: int) -> list[dict]:
        with self._connection() as db:
            rows = db.execute(
                "SELECT payload FROM pending ORDER BY seq LIMIT ? OFFSET ?",
                (max(1, min(int(limit), 500)), max(0, int(offset))),
            )
            return [json.loads(payload) for (payload,) in rows]

    def ack(self, event_ids: list[str]) -> int:
        if not event_ids:
            return 0
        with self._connection() as db:
            return db.executemany(
                "DELETE FROM pending WHERE event_id = ?", ((key,) for key in event_ids)
            ).rowcount


class SessionMeter:
    """Keep one confirmed timeline per platform allocation, independent of pricing."""

    def __init__(
        self,
        backend: MeteredSandboxBackend,
        spec: BoxSpec,
        info: BoxSessionInfo,
        workspace_uuid: str,
        outbox: SandboxUsageOutbox,
        now: float,
    ):
        self.lock = asyncio.Lock()
        self.backend = backend
        self.info = info
        self.workspace_uuid = workspace_uuid
        self.outbox = outbox
        self.revision = spec.sandbox_config_revision
        self.connection_id = spec.platform_connection_id
        self.template = backend.billing_template(spec, info)
        self.started_at = self.confirmed_at = self.billed_up_to = now
        self.window_index = 0
        self._active_time = dt.timedelta()

    def matches(self, spec: BoxSpec) -> bool:
        # Repricing alone never starts a new window or changes a pinned revision.
        return self.connection_id == spec.platform_connection_id and (
            self.info.cpus,
            self.info.memory_mb,
        ) == (spec.cpus, spec.memory_mb)

    def due(self, now: float) -> bool:
        return now - self.billed_up_to >= CHECKPOINT_SECONDS

    async def confirm(self, now: float) -> bool:
        if not await self.backend.confirm_platform_allocation(self.info):
            return False
        self.confirmed_at = max(self.confirmed_at, now)
        return True

    async def resume(self, now: float) -> bool:
        if not await self.confirm(now):
            return False
        # Resume starts a new interval. Time spent paused is never charged.
        self.billed_up_to = self.confirmed_at
        return True

    async def emit(self, *, final: bool = False) -> None:
        """Commit whole seconds periodically, rounding up only on pause or stop.

        The caller holds the meter lock across the provider operation and this
        commit. A failed write leaves the same event ID and interval for retry.
        """
        start = self.billed_up_to
        elapsed = self.confirmed_at - start
        if elapsed <= 0 or (not final and not self.due(self.confirmed_at)):
            return
        end = self.confirmed_at if final else start + int(elapsed)
        info = self.info
        generation = info.session_generation or info.session_id
        started_at = dt.datetime.fromtimestamp(start, tz=dt.timezone.utc)
        ended_at = dt.datetime.fromtimestamp(end, tz=dt.timezone.utc)
        active_time = self._active_time
        session_generation = None
        cumulative_active_ms = None
        if info.backend_name == "opensandbox":
            # Accumulate the exact intervals on the wire. Never add the per-window
            # rounded seconds or the gap between a pause and the next resume.
            session_generation = info.session_generation
            interval = ended_at - started_at
            active_time += interval
            cumulative_active_ms = max(
                1, math.ceil(active_time / dt.timedelta(milliseconds=1))
            )
            duration = max(1, math.ceil(interval.total_seconds()))
        else:
            duration = math.ceil(elapsed) if final else int(elapsed)
        record = SandboxUsageRecord(
            backend=info.backend_name if self.backend.billing_version == 2 else None,
            event_id=f"sbx:{generation}:{self.window_index}",
            workspace_uuid=self.workspace_uuid,
            session_id=info.session_id,
            session_generation=session_generation,
            cumulative_active_ms=cumulative_active_ms,
            sandbox_id=info.backend_session_id,
            template=self.template,
            cpus=info.cpus,
            memory_mb=info.memory_mb,
            sandbox_config_revision=self.revision,
            duration_seconds=duration,
            window_index=self.window_index,
            credential_source="platform",
            started_at=started_at.isoformat(),
            ended_at=ended_at.isoformat(),
        )

        def commit():
            self.outbox.append(record)
            self._active_time = active_time
            self.window_index += 1
            self.billed_up_to = end

        await run_blocking_cleanup(commit)
