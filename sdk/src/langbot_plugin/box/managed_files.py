"""Managed OpenSandbox file leases on dedicated, operator-mounted ext4 slots."""

from contextlib import closing
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
import uuid

from .errors import BoxAdmissionError, BoxSessionConflictError


logger = logging.getLogger(__name__)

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

    def _reap(self, db, owners, ttl):
        for row in db.execute(
            "SELECT * FROM leases WHERE deleting OR used <= ?", (self.clock() - ttl,)
        ).fetchall():
            if row["owner"] in owners:
                continue
            path = self._slot(row["slot"]) / row["directory"]
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                if path.exists():
                    continue
            except OSError as exc:
                # Sandbox files are owned by another uid; Box needs CAP_DAC_OVERRIDE.
                logger.warning(
                    "managed_workspace_cleanup_failed slot=%s errno=%s",
                    row["slot"],
                    exc.errno,
                )
                continue
            db.execute("DELETE FROM leases WHERE slot=?", (row["slot"],))
            db.commit()

    def _free_slot(self, db, node_mb):
        occupied = {item[0] for item in db.execute("SELECT slot FROM leases")}
        return next(
            (index for index in range(node_mb // QUOTA_MB) if index not in occupied),
            None,
        )

    def _evict(self, db, owners, scope=None):
        # Retention is best effort: when the pool or a workspace is full, the
        # least recently used idle lease gives way instead of failing compute.
        query = "SELECT * FROM leases WHERE NOT deleting"
        args = ()
        if scope is not None:
            query += " AND scope=?"
            args = (scope,)
        for row in db.execute(query + " ORDER BY used", args).fetchall():
            if row["owner"] in owners:
                continue
            path = self._slot(row["slot"]) / row["directory"]
            db.execute("UPDATE leases SET deleting=1 WHERE slot=?", (row["slot"],))
            db.commit()
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                if path.exists():
                    return False
            except OSError as exc:
                # Keep the fenced reservation; the reaper retries the removal.
                logger.warning(
                    "managed_workspace_eviction_failed slot=%s errno=%s",
                    row["slot"],
                    exc.errno,
                )
                return False
            db.execute("DELETE FROM leases WHERE slot=?", (row["slot"],))
            db.commit()
            return True
        return False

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
                reserved = db.execute(
                    "SELECT COUNT(*) FROM leases WHERE scope=?", (scope,)
                ).fetchone()[0]
                if (reserved + 1) * QUOTA_MB > workspace_mb and not self._evict(
                    db, owners, scope
                ):
                    raise BoxAdmissionError("managed_workspace_disk_quota")
                slot = self._free_slot(db, node_mb)
                if slot is None and self._evict(db, owners):
                    slot = self._free_slot(db, node_mb)
                if slot is None:
                    raise BoxAdmissionError("managed_node_disk_quota")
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
