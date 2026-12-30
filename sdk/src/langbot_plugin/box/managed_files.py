"""Managed OpenSandbox file leases on dedicated, operator-mounted ext4 slots."""

from contextlib import closing, contextmanager
import hashlib
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import threading
import time
import uuid

from .errors import BoxAdmissionError, BoxSessionConflictError, BoxValidationError
from .workspace_checkpoint import discard_stage, remove_private_tree


QUOTA_MB = 4096
MIB = 1024 * 1024
WORKSPACE_UID = 65534

logger = logging.getLogger(__name__)


class ManagedFiles:
    def __init__(self, pool: Path, journal: Path, owners, *, clock=time.time):
        self.pool = pool
        self.journal = journal
        self.owners = owners
        self.clock = clock
        self.lock = threading.Lock()
        self._transfers: set[str] = set()
        self._removal_failures: set[str] = set()

    def _busy(self):
        # An idle slot being scanned or restored cannot be mounted or reclaimed.
        return set(self.owners()).union(self._transfers)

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
                discard_stage(path, None)
                remove_private_tree(path)
            except OSError as exc:
                # The reaper retries often. Report each stuck lease once.
                if row["directory"] not in self._removal_failures:
                    self._removal_failures.add(row["directory"])
                    logger.warning(
                        "Could not remove expired workspace files; slot %s stays reserved: %s",
                        row["slot"],
                        exc.strerror or type(exc).__name__,
                    )
                continue
            self._removal_failures.discard(row["directory"])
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
            self._reap(db, self._busy(), ttl)

    def _reserve(self, db, owners, scope, session, owner, workspace_mb, node_mb):
        slot = self._allocate_slot(db, owners, scope, workspace_mb, node_mb)
        root = self._slot(slot)
        if any(child.name != "lost+found" for child in root.iterdir()):
            raise BoxSessionConflictError("managed_workspace_unclaimed_files")
        directory = uuid.uuid4().hex
        with db:
            db.execute(
                "INSERT INTO leases VALUES(?,?,?,?,?,?,0)",
                (scope, session, slot, directory, owner, self.clock()),
            )
        return slot, directory

    @staticmethod
    def _identity(path):
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                return info
        except FileNotFoundError:
            pass
        raise BoxSessionConflictError("managed_workspace_missing")

    def acquire(
        self,
        scope,
        session,
        owner,
        ttl,
        workspace_mb,
        node_mb,
        *,
        require_existing=False,
    ):
        with self.lock, closing(self._connect()) as db:
            owners = self._busy()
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
                identity = self._identity(self._slot(slot) / directory)
                db.execute(
                    "UPDATE leases SET owner=?,used=? WHERE slot=?",
                    (owner, self.clock(), slot),
                )
            elif require_existing:
                # The files could have expired between checking the manifest and attaching the slot.
                raise BoxSessionConflictError("managed_workspace_missing")
            else:
                slot, directory = self._reserve(
                    db, owners, scope, session, owner, workspace_mb, node_mb
                )
                path = self._slot(slot) / directory
                path.mkdir(mode=0o700)
                identity = self._identity(path)
            db.commit()
            return f"langbot-slot-{slot}", directory, identity.st_dev, identity.st_ino

    @contextmanager
    def checkpoint(
        self,
        scope,
        *,
        identity,
        restore,
        first,
        abort,
        attempt,
        ttl,
        workspace_mb,
        node_mb,
    ):
        """Lease only this Workspace's assistant slot. No path crosses the RPC boundary."""
        staged = f"restore:{scope}:{attempt}"
        with self.lock, closing(self._connect()) as db:
            owners = self._busy()
            row = db.execute(
                "SELECT * FROM leases WHERE scope=? AND session='assistant'", (scope,)
            ).fetchone()
            if row and row["deleting"]:
                raise BoxSessionConflictError("managed_workspace_pending_cleanup")
            owner = row["owner"] if row else None
            active = owner in owners
            if active and (not identity or abort):
                raise BoxSessionConflictError("Wait for the managed workspace to sleep")
            path = None
            if row:
                path = self._slot(row["slot"]) / row["directory"]
                if os.path.lexists(path) or not owner.startswith("restore:"):
                    self._identity(path)
                elif restore and first:
                    owner = staged
                    with db:
                        db.execute(
                            "UPDATE leases SET owner=?,used=? WHERE slot=?",
                            (owner, self.clock(), row["slot"]),
                        )
                elif not (identity or abort or restore):
                    raise BoxSessionConflictError("managed_workspace_missing")
            elif restore and first:
                self._reap(db, owners, ttl)
                owner = staged
                slot, directory = self._reserve(
                    db, owners, scope, "assistant", owner, workspace_mb, node_mb
                )
                path = self._slot(slot) / directory
            elif not (identity or abort):
                raise BoxValidationError("Managed workspace is absent")
            if path and not identity:
                self._transfers.add(owner)
        try:
            # Hashing and staging must not hold the allocation lock for other tenants.
            activity = hashlib.sha256(owner.encode()).hexdigest() if owner else None
            yield path, activity, active
        finally:
            if path and not identity:
                with self.lock, closing(self._connect()) as db:
                    self._transfers.remove(owner)
                    if abort and owner == staged and not os.path.lexists(path):
                        rows = db.execute(
                            "SELECT * FROM leases WHERE scope=? AND session='assistant' AND owner=?",
                            (scope, owner),
                        ).fetchall()
                        self._remove_idle(db, rows)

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
