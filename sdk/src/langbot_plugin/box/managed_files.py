"""Managed OpenSandbox file leases on dedicated, operator-mounted ext4 slots."""

from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
import uuid

from .errors import BoxAdmissionError, BoxSessionConflictError


QUOTA_MB = 4096
MIB = 1024 * 1024


class ManagedFiles:
    def __init__(self, pool: Path, journal: Path, owners, *, clock=time.time):
        self.pool = pool
        self.journal = journal
        self.owners = owners
        self.clock = clock
        self.lock = threading.Lock()

    def _connect(self):
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.journal)
        db.row_factory = sqlite3.Row
        db.execute(
            "CREATE TABLE IF NOT EXISTS leases (scope TEXT, session TEXT, slot INTEGER UNIQUE, "
            "directory TEXT, owner TEXT, used REAL, deleting INTEGER DEFAULT 0, PRIMARY KEY(scope,session))"
        )
        return db

    def _slot(self, number):
        path = self.pool / f"langbot-slot-{number}"
        stat = os.statvfs(path)
        if not path.is_mount() or not (
            QUOTA_MB // 2 * MIB < stat.f_blocks * stat.f_frsize <= QUOTA_MB * MIB
        ):
            raise BoxAdmissionError("managed_workspace_invalid_mount")
        return path

    @staticmethod
    def _update_slots(db, statement, slots):
        if slots:
            with db:
                db.execute(statement % ",".join("?" for _ in slots), slots)

    def _remove_idle(self, db, rows):
        """Fence the whole selection before touching disk, including TTL cleanup.

        Called under the pool lock. A failed removal or interrupted sweep retains
        its reservation until the reaper confirms that the directory is gone.
        """
        self._update_slots(
            db,
            "UPDATE leases SET deleting=1 WHERE slot IN (%s)",
            [row["slot"] for row in rows if not row["deleting"]],
        )
        removed = []
        for row in rows:
            path = self._slot(row["slot"]) / row["directory"]
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                if path.exists():
                    continue
            except OSError:
                continue
            removed.append(row["slot"])
        self._update_slots(
            db, "DELETE FROM leases WHERE deleting AND slot IN (%s)", removed
        )
        return removed

    def _reap(self, db, owners, ttl):
        rows = db.execute(
            "SELECT * FROM leases WHERE deleting OR used <= ?", (self.clock() - ttl,)
        )
        self._remove_idle(db, [row for row in rows if row["owner"] not in owners])

    def _allocate_slot(self, db, owners, scope, workspace_mb, node_mb):
        # One reservation scan covers both limits. Never evict for a new
        # allocation if a reduced limit cannot be met by replacing one slot.
        occupied = dict(db.execute("SELECT slot,scope FROM leases"))
        slots = node_mb // QUOTA_MB
        reserved = sum(value == scope for value in occupied.values())
        quota = workspace_mb // QUOTA_MB
        if reserved > quota:
            raise BoxAdmissionError("managed_workspace_disk_quota")
        if len(occupied) > slots:
            raise BoxAdmissionError("managed_node_disk_quota")
        free = next((n for n in range(slots) if n not in occupied), None)
        if reserved < quota and len(occupied) < slots:
            return free
        # At a workspace limit only that scope may give up an idle lease.
        rows = db.execute("SELECT * FROM leases WHERE NOT deleting ORDER BY used,slot")
        for row in rows:
            if row["owner"] in owners or (reserved == quota and row["scope"] != scope):
                continue
            if not self._remove_idle(db, [row]):
                break
            return row["slot"] if row["slot"] < slots else free
        raise BoxAdmissionError(
            "managed_workspace_disk_quota"
            if reserved == quota
            else "managed_node_disk_quota"
        )

    def reap(self, ttl):
        with self.lock, closing(self._connect()) as db:
            self._reap(db, self.owners(), ttl)

    def acquire(self, scope, session, owner, ttl, workspace_mb, node_mb):
        with self.lock, closing(self._connect()) as db:
            owners = self.owners()
            self._reap(db, owners, ttl)
            row = db.execute(
                "SELECT * FROM leases WHERE scope=? AND session=?", (scope, session)
            ).fetchone()
            if row:
                if (
                    row["deleting"]
                    or row["owner"] in owners
                    or row["used"] <= self.clock() - ttl
                ):
                    raise BoxSessionConflictError("managed_workspace_pending_cleanup")
                slot, directory = row["slot"], row["directory"]
                if not (self._slot(slot) / directory).is_dir():
                    raise BoxSessionConflictError("managed_workspace_missing")
                db.execute(
                    "UPDATE leases SET owner=?,used=? WHERE slot=?",
                    (owner, self.clock(), slot),
                )
            else:
                slot = self._allocate_slot(db, owners, scope, workspace_mb, node_mb)
                root = self._slot(slot)
                if any(child.name != "lost+found" for child in root.iterdir()):
                    raise BoxSessionConflictError("managed_workspace_unclaimed_files")
                directory = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO leases VALUES(?,?,?,?,?,?,0)",
                    (scope, session, slot, directory, owner, self.clock()),
                )
                db.commit()
                (root / directory).mkdir(mode=0o700)
            db.commit()
            identity = (self._slot(slot) / directory).stat()
            return f"langbot-slot-{slot}", directory, identity.st_dev, identity.st_ino

    def touch(self, owner):
        with self.lock, closing(self._connect()) as db, db:
            db.execute(
                "UPDATE leases SET used=? WHERE owner=? AND NOT deleting",
                (self.clock(), owner),
            )

    def mark_reset(self, scope):
        with self.lock, closing(self._connect()) as db, db:
            db.execute(
                "UPDATE leases SET deleting=1 WHERE scope=? AND session='assistant'",
                (scope,),
            )

    def describe(self, scope, workspace_mb):
        with self.lock, closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM leases WHERE scope=?", (scope,)).fetchall()
            size = None
            for row in rows:
                if row["session"] == "assistant":
                    slot = self._slot(row["slot"])
                    if hasattr(os, "statvfs"):
                        stat = os.statvfs(slot)
                        size = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
                    else:
                        size = shutil.disk_usage(slot).used
            return {
                "exists": size is not None,
                "size_bytes": size or 0,
                "quota_bytes": QUOTA_MB * MIB,
                "workspace_disk_reserved_bytes": len(rows) * QUOTA_MB * MIB,
                "workspace_disk_limit_bytes": workspace_mb * MIB,
            }
