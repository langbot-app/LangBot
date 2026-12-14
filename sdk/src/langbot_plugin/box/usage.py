"""Durable, Runtime-owned outbox for unacknowledged sandbox compute windows."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sqlite3

from .models import SandboxUsageRecord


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
