"""Recover disposable, admission-controlled E2B sandboxes after a Runtime crash."""

from __future__ import annotations

import asyncio
import base64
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

import httpx

from ..runtime.bounded_executor import (
    run_blocking_cleanup,
    run_blocking_with_backpressure,
)
from ..workspace import workspace_namespace
from .errors import BoxError
from .security import BOX_CONTROL_TOKEN_ENV

MANAGED_OWNER = "langbot-managed-owner"
# A create may still be in flight when the old process disappears.
_CREATE_GRACE_SEC = 300


class E2BCreateRejected(BoxError):
    """The provider refused the request before allocating a sandbox."""


class E2BCreateBusy(E2BCreateRejected):
    """Creation can safely be attempted again."""


class E2BCreateUnconfirmed(BoxError):
    owner: str


@dataclass
class _Receipt:
    owner: str
    runtime: str
    scope: str
    placement: int
    connection: dict[str, str] = field(repr=False)
    created: float = field(default_factory=time.time)
    sandbox: str | None = None


async def managed_sandbox_states(
    connection: dict[str, str],
    owner: str,
    *,
    include_pausing: bool = False,
    expected_id: str | None = None,
) -> dict[str, str | None]:
    # CubeSandbox can omit fields required by the SDK's SandboxInfo model.
    # Read only ownership, ID and state, never connect to a paused guest.
    headers = {"X-API-Key": connection["api_key"]}
    params = {
        "metadata": f"{MANAGED_OWNER}={owner}",
        "state": "running,paused,pausing" if include_pausing else "running,paused",
        "limit": "100",
    }
    matches = {}
    async with httpx.AsyncClient(
        base_url=connection["api_url"], headers=headers, timeout=10
    ) as client:
        while True:
            reply = await client.get("v2/sandboxes", params=params)
            # CubeSandbox folds pausing into paused unless explicitly requested.
            # E2B itself understands only running and paused.
            if (
                include_pausing
                and reply.status_code in (400, 422)
                and "nextToken" not in params
            ):
                include_pausing = False
                params["state"] = "running,paused"
                continue
            reply.raise_for_status()
            rows = reply.json()
            if not isinstance(rows, list):
                raise BoxError("Invalid E2B sandbox listing")
            for item in rows:
                if (item.get("metadata") or {}).get(MANAGED_OWNER) != owner:
                    if expected_id and item.get("sandboxID") == expected_id:
                        raise BoxError("E2B sandbox owner changed")
                    continue
                sandbox_id = item["sandboxID"]
                if not isinstance(sandbox_id, str) or not sandbox_id:
                    raise BoxError("Invalid E2B sandbox ID")
                if sandbox_id in matches and matches[sandbox_id] != item.get("state"):
                    raise BoxError("Inconsistent E2B sandbox state")
                matches[sandbox_id] = item.get("state")
            token = reply.headers.get("x-next-token")
            if not token:
                break
            params["nextToken"] = token

    return matches


class ManagedE2BRecovery:
    """The BoxIdentity lock grants exclusive use of this Runtime's journal.

    Only records found at startup or left by a failed create enter the retry
    queue. A current session, even a paused one, belongs to normal admission.
    """

    def __init__(self, data_dir: Path, instance_id: str, logger: logging.Logger):
        self.root = data_dir / "e2b-recovery" / instance_id.replace(":", "%3A")
        self.db = self.root / "sessions.sqlite3"
        self.logger = logger
        self._pending: dict[str, str] = {}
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
            yield db

    def _save(self, receipt: _Receipt) -> None:
        with self._journal() as db:
            data = self._cipher().encrypt(json.dumps(asdict(receipt)).encode())
            db.execute(
                "INSERT OR REPLACE INTO sessions VALUES (?, ?, ?)",
                (receipt.owner, receipt.scope, data),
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
        receipt = _Receipt(**json.loads(self._cipher().decrypt(row[0])))
        if (receipt.runtime, receipt.owner, receipt.scope) != (
            self.root.name,
            owner,
            scope,
        ):
            raise BoxError("E2B recovery receipt belongs to another owner")
        return receipt

    def _forget(self, owner: str) -> None:
        with self._journal() as db:
            db.execute("DELETE FROM sessions WHERE owner = ?", (owner,))

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def workspace_slots(self, workspace: tuple[str, str]) -> int:
        return self._slots[workspace_namespace(*workspace)] if self._pending else 0

    async def restore(self) -> None:
        self._pending = await run_blocking_with_backpressure(self._owners)
        self._slots = Counter(self._pending.values())
        self.retry()

    async def start(self, backend, spec, context):
        # Keep the original control endpoint and credential sealed together.
        # A different tenant or a rotated deployment key cannot authorize cleanup.
        receipt = _Receipt(
            owner=uuid.uuid4().hex,
            runtime=self.root.name,
            scope=workspace_namespace(context.instance_uuid, context.workspace_uuid),
            placement=context.placement_generation,
            connection=backend.recovery_connection(),
        )
        await run_blocking_with_backpressure(self._save, receipt)
        try:
            info = await backend.start_managed_session(spec, receipt.owner)
            receipt.sandbox = info.backend_session_id
            await run_blocking_with_backpressure(self._save, receipt)
        except E2BCreateRejected as exc:
            await self.forget(receipt.owner)
            if isinstance(exc, E2BCreateBusy):
                raise
            raise BoxError(str(exc)) from None
        except BaseException as exc:
            self._pending[receipt.owner] = receipt.scope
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
            raise BoxError(
                f"Cannot confirm managed E2B deletion ({type(exc).__name__})"
            ) from None

    async def forget(self, owner: str) -> None:
        await run_blocking_cleanup(self._forget, owner)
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
                    # Provider errors can contain credentials.
                    self.logger.warning(
                        "Managed E2B cleanup pending for owner %s (%s)",
                        owner,
                        type(exc).__name__,
                    )

        await asyncio.gather(*(drain_one() for _ in range(min(4, len(self._pending)))))
        self._retry_at = time.monotonic() + 15

    @staticmethod
    async def _owned_ids(record: _Receipt) -> set[str]:
        return set(await managed_sandbox_states(record.connection, record.owner))

    async def _remove(self, record: _Receipt) -> bool:
        from e2b import AsyncSandbox

        matches = await self._owned_ids(record)
        if record.sandbox is None:
            if not matches:
                return time.time() - record.created >= _CREATE_GRACE_SEC
            if len(matches) != 1:
                raise BoxError("Ambiguous E2B creation receipt")
            record.sandbox = matches.pop()
            await run_blocking_cleanup(self._save, record)
        elif record.sandbox not in matches:
            if matches:
                raise BoxError("E2B ownership marker belongs to a different sandbox")
            # A list miss alone cannot confirm a delete whose reply was lost.
            from e2b import SandboxNotFoundException

            try:
                info = await AsyncSandbox.get_info(
                    sandbox_id=record.sandbox,
                    request_timeout=10,
                    debug=False,
                    **record.connection,
                )
            except SandboxNotFoundException:
                return True
            if (
                info.sandbox_id != record.sandbox
                or (info.metadata or {}).get(MANAGED_OWNER) != record.owner
            ):
                raise BoxError("E2B sandbox ownership could not be verified")

        deleted = await AsyncSandbox.kill(
            sandbox_id=record.sandbox,
            request_timeout=10,
            debug=False,
            **record.connection,
        )
        # SDK False can be an unsupported DELETE route. Check absence on the next sweep.
        if deleted is False or record.sandbox in await self._owned_ids(record):
            raise BoxError("E2B deletion has not been confirmed")
        return True
