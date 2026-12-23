"""Recover disposable, admission-controlled sandboxes after a Runtime crash."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field


from ..runtime.bounded_executor import (
    run_blocking_cleanup,
    run_blocking_with_backpressure,
)
from ..workspace import workspace_namespace
from . import e2b_recovery, opensandbox_managed
from .backend import managed_lifecycle_for
from .e2b_recovery import E2BCreateBusy, E2BCreateRejected, E2BCreateUnconfirmed
from .errors import BoxError
from .facts import BoundedCounter
from .security import BOX_CONTROL_TOKEN_ENV

# Receipts must remain recoverable after the active backend changes.
_RECOVERY = {
    "e2b": e2b_recovery.owned_ids,
    "opensandbox": opensandbox_managed.owned_ids,
}
_CREATE_GRACE_SEC = 300


@dataclass
class _Receipt:
    owner: str
    runtime: str
    scope: str
    placement: int
    connection: dict[str, str] = field(repr=False)
    created: float = field(default_factory=time.time)
    sandbox: str | None = None
    provider: str = "e2b"  # Existing encrypted receipts predate the provider field.


class ManagedSandboxRecovery:
    """The BoxIdentity lock grants exclusive use of this Runtime's journal.

    Only records found at startup or left by a failed create enter the retry
    queue. A current session, even a paused one, belongs to normal admission.
    """

    def __init__(
        self,
        data_dir: Path,
        instance_id: str,
        logger: logging.Logger,
        event_counts: BoundedCounter | None = None,
    ):
        self.event_counts = event_counts or BoundedCounter()
        # Keep the original directory and key derivation across upgrades.
        self.root = data_dir / "e2b-recovery" / instance_id.replace(":", "%3A")
        self.db = self.root / "sessions.sqlite3"
        self.logger = logger
        self._pending: dict[str, str] = {}
        self._pending_units: dict[str, int] = {}
        self._slots: Counter[str] = Counter()
        self._worker: asyncio.Task[None] | None = None
        self._key_lock = threading.Lock()
        self._retry_at = 0.0

    def _cipher(self):
        with self._key_lock:
            return self._read_cipher()

    def _read_cipher(self):
        from cryptography.fernet import Fernet

        token = os.environ.get(BOX_CONTROL_TOKEN_ENV, "").strip()
        if token:
            purpose = b"langbot-managed-e2b-v1:" + self.root.name.encode()
            key = hmac.digest(token.encode(), purpose, "sha256")
            return Fernet(base64.urlsafe_b64encode(key))
        # Embedded runtimes can run without a shared control token.
        path = self.root / "recovery.key"
        try:
            key = path.read_bytes()
        except FileNotFoundError:
            key = Fernet.generate_key()
            with os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
            ) as f:
                f.write(key)
                f.flush()
                os.fsync(f.fileno())
        return Fernet(key)

    @contextmanager
    def _journal(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS sessions "
                "(owner TEXT PRIMARY KEY, scope TEXT NOT NULL, receipt BLOB NOT NULL)"
            )
            # Older Box versions unpack the exact _Receipt shape and use a
            # positional INSERT. Keep both contracts intact across rollback.
            db.execute(
                "CREATE TABLE IF NOT EXISTS reservations_v1 "
                "(owner TEXT PRIMARY KEY, evidence BLOB NOT NULL)"
            )
            yield db

    def _save(self, receipt: _Receipt, units: int | None = None) -> None:
        with self._journal() as db:
            fields = asdict(receipt)
            if receipt.provider == "e2b":
                # Preserve the original wire format for older E2B workers.
                fields.pop("provider")
            cipher = self._cipher()
            data = cipher.encrypt(json.dumps(fields).encode())
            db.execute(
                "INSERT OR REPLACE INTO sessions VALUES (?, ?, ?)",
                (receipt.owner, receipt.scope, data),
            )
            if units is None:
                db.execute(
                    "DELETE FROM reservations_v1 WHERE owner=?", (receipt.owner,)
                )
                return
            # Bind the charge to this exact encrypted receipt. An older worker
            # may rewrite a session without updating the side table.
            proof = {"receipt": hashlib.sha256(data).hexdigest(), "units": units}
            db.execute(
                "INSERT OR REPLACE INTO reservations_v1 VALUES (?, ?)",
                (receipt.owner, cipher.encrypt(json.dumps(proof).encode())),
            )

    def _owners(self) -> dict[str, str]:
        if not self.db.exists():
            return {}
        with self._journal() as db:
            return dict(db.execute("SELECT owner, scope FROM sessions"))

    def _load(self, owner: str, scope: str) -> _Receipt:
        with self._journal() as db:
            row = db.execute(
                "SELECT receipt FROM sessions WHERE owner = ?", (owner,)
            ).fetchone()
        return self._decode_receipt(self._cipher(), owner, scope, row[0])

    def _decode_receipt(self, cipher, owner: str, scope: str, data: bytes) -> _Receipt:
        receipt = _Receipt(**json.loads(cipher.decrypt(data)))
        if (receipt.runtime, receipt.owner, receipt.scope) != (
            self.root.name,
            owner,
            scope,
        ):
            raise BoxError("Sandbox recovery receipt belongs to another owner")
        return receipt

    def _forget(self, owner: str) -> None:
        with self._journal() as db:
            db.execute("DELETE FROM sessions WHERE owner = ?", (owner,))
            db.execute("DELETE FROM reservations_v1 WHERE owner = ?", (owner,))

    def _restore_reservations(self) -> tuple[dict[str, str], dict[str, int]]:
        # Startup holds the identity lock. No other writer can acquire a slot
        # while the two snapshots are read on the blocking worker.
        owners = self._owners()
        known: dict[str, int] = {}
        if not self.db.exists():
            return owners, known
        with self._journal() as db:
            db.execute(
                "DELETE FROM reservations_v1 WHERE owner NOT IN (SELECT owner FROM sessions)"
            )
            rows = db.execute(
                "SELECT s.owner, s.scope, s.receipt, r.evidence "
                "FROM sessions s JOIN reservations_v1 r ON r.owner=s.owner"
            )
            for owner, scope, data, evidence in rows:
                try:
                    cipher = self._cipher()
                    receipt = self._decode_receipt(cipher, owner, scope, data)
                    proof = json.loads(cipher.decrypt(evidence))
                    units = proof["units"]
                    if (
                        owners.get(owner) != scope
                        or receipt.provider not in _RECOVERY
                        or proof["receipt"] != hashlib.sha256(data).hexdigest()
                        or type(units) is not int
                        or units < 0
                        or (units > 0)
                        != managed_lifecycle_for(receipt.provider).retains_units
                    ):
                        raise BoxError("Unverified managed sandbox reservation")
                    known[owner] = units
                except Exception:
                    # Missing, rotated or mismatched evidence never lowers the
                    # reservation. Cleanup still uses the original receipt.
                    self.event_counts.add("recovery.invalid_reservation")
        return owners, known

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    @property
    def pending_opensandbox_units(self) -> int | None:
        return self.pending_units

    @property
    def pending_units(self) -> int | None:
        # A single unverified reservation means that the free capacity is unknown.
        if len(self._pending_units) != self.pending_count:
            return None
        return sum(self._pending_units.values())

    def pending_units_for(self, workspace: tuple[str, str]) -> int | None:
        scope = workspace_namespace(*workspace)
        total = 0
        for owner, pending_scope in self._pending.items():
            if scope == pending_scope:
                if owner not in self._pending_units:
                    return None
                total += self._pending_units[owner]
        return total

    def workspace_slots(self, workspace: tuple[str, str]) -> int:
        return self._slots[workspace_namespace(*workspace)] if self._pending else 0

    async def restore(self) -> None:
        self._pending, self._pending_units = await run_blocking_with_backpressure(
            self._restore_reservations
        )
        if self.pending_count:
            self.event_counts.add(
                "recovery.known_reservations", len(self._pending_units)
            )
            self.event_counts.add(
                "recovery.unknown_reservations",
                self.pending_count - len(self._pending_units),
            )
        self._slots = Counter(self._pending.values())
        self.retry()

    async def start(self, backend, spec, context, *, prepare_files=None):
        # Keep the original control endpoint and credential sealed together.
        # A different tenant or a rotated deployment key cannot authorize cleanup.
        receipt = _Receipt(
            owner=uuid.uuid4().hex,
            runtime=self.root.name,
            scope=workspace_namespace(context.instance_uuid, context.workspace_uuid),
            placement=context.placement_generation,
            connection=backend.recovery_connection(),
            provider=backend.name,
        )
        units = backend.managed_lifecycle.reserved_units(spec)
        await run_blocking_with_backpressure(self._save, receipt, units)
        if prepare_files is not None:
            try:
                spec._managed_mount = await run_blocking_with_backpressure(
                    prepare_files, receipt.owner
                )
            except BaseException:
                await self.forget(receipt.owner)
                raise
        try:
            info = await backend.start_managed_session(spec, receipt.owner)
            receipt.sandbox = info.backend_session_id
            await run_blocking_with_backpressure(self._save, receipt, units)
        except E2BCreateRejected as exc:
            await self.forget(receipt.owner)
            if isinstance(exc, E2BCreateBusy):
                raise
            raise BoxError(str(exc)) from None
        except BaseException as exc:
            self._pending[receipt.owner] = receipt.scope
            self._pending_units[receipt.owner] = units
            self._slots[receipt.scope] += 1
            self.retry()
            if isinstance(exc, E2BCreateUnconfirmed):
                exc.owner = receipt.owner
            raise
        return info, receipt.owner

    async def confirm_stopped(self, owner: str, workspace: tuple[str, str]) -> None:
        try:
            record = await run_blocking_with_backpressure(
                self._load, owner, workspace_namespace(*workspace)
            )
            if record.sandbox in await asyncio.wait_for(
                self._owned_ids(record), timeout=15
            ):
                raise BoxError("Provider still lists the sandbox")
            await self.forget(owner)
        except Exception as exc:
            self.event_counts.add("recovery.confirm_stopped_failed")
            raise BoxError(
                f"Cannot confirm managed sandbox deletion ({type(exc).__name__})"
            ) from exc

    async def forget(self, owner: str) -> None:
        await run_blocking_cleanup(self._forget, owner)
        self._pending_units.pop(owner, None)
        scope = self._pending.pop(owner, None)
        if scope is not None:
            self._slots[scope] -= 1
            if not self._slots[scope]:
                del self._slots[scope]

    def retry(self) -> None:
        if not self._pending or time.monotonic() < self._retry_at:
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._drain())

    def pending_owner(self, owner: str) -> bool:
        return owner in self._pending

    async def stop(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        self._pending.clear()
        self._pending_units.clear()
        self._slots.clear()
        self._retry_at = 0.0

    async def _drain(self) -> None:
        # Bound concurrent requests. One slow account must not serialize all tenants.
        work = iter(tuple(self._pending.items()))

        async def drain_one():
            for owner, scope in work:
                try:
                    receipt = await run_blocking_with_backpressure(
                        self._load, owner, scope
                    )
                    if await asyncio.wait_for(self._remove(receipt), timeout=30):
                        await self.forget(receipt.owner)
                except Exception as exc:
                    self.event_counts.add("recovery.cleanup_failed")
                    # Provider errors can contain credentials.
                    self.logger.warning(
                        "Managed sandbox cleanup pending for owner %s (%s)",
                        owner,
                        type(exc).__name__,
                    )

        await asyncio.gather(*(drain_one() for _ in range(min(4, len(self._pending)))))
        self._retry_at = time.monotonic() + 15

    @staticmethod
    async def _owned_ids(record: _Receipt, *, remove: bool = False) -> set[str]:
        resolve = _RECOVERY.get(record.provider)
        if resolve is None:
            raise BoxError("Unsupported sandbox recovery provider")
        return await resolve(record, remove=remove)

    async def _remove(self, record: _Receipt) -> bool:
        if record.sandbox is None:
            matches = await self._owned_ids(record)
            if not matches:
                # A create may still be in flight when the old process disappears.
                return time.time() - record.created >= _CREATE_GRACE_SEC
            if len(matches) != 1:
                raise BoxError("Ambiguous sandbox creation receipt")
            record.sandbox = matches.pop()
            await run_blocking_cleanup(
                self._save, record, self._pending_units.get(record.owner)
            )
        return not await self._owned_ids(record, remove=True)
