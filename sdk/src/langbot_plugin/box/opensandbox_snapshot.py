"""Recoverable OpenSandbox snapshots. All provider operations use the lifecycle API."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from ..runtime.bounded_executor import run_blocking_with_backpressure
from .errors import BoxError, BoxSessionConflictError

_CONFLICT = "OpenSandbox workspace ownership or state could not be confirmed"


class SnapshotStore:
    """One writer under the Runtime owner lock. Never infer a missing user's data is empty."""

    def __init__(self, path: Path, generation: int):
        self.path = path
        self.generation = generation
        self.record: dict = {}

    def load(self) -> dict:
        if not os.path.lexists(self.path):
            return {}
        if self.path.is_symlink() or not self.path.is_file():
            raise BoxSessionConflictError(_CONFLICT)
        try:
            record = json.loads(self.path.read_text(encoding="utf8"))
            if (
                record["kind"] != "snapshot-v1"
                or record["owner"] != self.path.stem
                or record["generation"] > self.generation
                or not record["profile"]
                or not record["claim"]
            ):
                raise ValueError
            return record
        except (TypeError, ValueError, KeyError):
            raise BoxSessionConflictError(_CONFLICT) from None

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix("." + uuid.uuid4().hex)
        try:
            with temp.open("x", encoding="utf8") as out:
                json.dump(data, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)

    async def update(self, **changes):
        record = {**self.record, "generation": self.generation, **changes}
        await run_blocking_with_backpressure(self._write, record)
        self.record = record

    def _verify_snapshot(self, snapshot, ref):
        if (
            not ref["name"].startswith(self.record["claim"] + "-")
            or snapshot.name != ref["name"]
            or snapshot.sandbox_id != ref["source"]
            or snapshot.id != ref["id"]
        ):
            raise BoxSessionConflictError(_CONFLICT)

    async def _pending_snapshot(self, manager):
        from opensandbox.models.sandboxes import SnapshotFilter

        pending = self.record["saving"]
        matches = (
            await manager.list_snapshots(
                SnapshotFilter(
                    sandbox_id=pending["source"], name=pending["name"], page_size=2
                )
            )
        ).snapshot_infos
        if len(matches) != 1:
            raise BoxSessionConflictError(_CONFLICT)
        ref = {**pending, "id": matches[0].id}
        self._verify_snapshot(matches[0], ref)
        return matches[0]

    async def _live(self, manager):
        from opensandbox.models import SandboxFilter

        record = self.record
        if record.get("creating"):
            # A timed-out POST is never replayed. Reconcile its unique tag first.
            matches = (
                await manager.list_sandbox_infos(
                    SandboxFilter(
                        metadata={"langbot-attempt": record["creating"]}, page_size=2
                    )
                )
            ).sandbox_infos
            if (
                len(matches) != 1
                or (matches[0].metadata or {}).get("langbot-attempt")
                != record["creating"]
            ):
                raise BoxSessionConflictError(_CONFLICT)
            await self.update(creating=None, live=matches[0].id)
        if not self.record.get("live"):
            return None
        try:
            info = await manager.get_sandbox_info(self.record["live"])
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
            return None
        if (
            info.id != self.record["live"]
            or (info.metadata or {}).get("langbot-claim") != self.record["claim"]
        ):
            raise BoxSessionConflictError(_CONFLICT)
        return info

    async def _remove_snapshot(self, manager, ref):
        if not ref:
            return
        try:
            item = await manager.get_snapshot(ref["id"])
            self._verify_snapshot(item, ref)
            await manager.delete_snapshot(item.id)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise

    async def _retire_previous(self, manager, *, warm_until: float | None = None):
        # Persist the release and its cleanup in one receipt. The new checkpoint
        # is already durable. If cleanup fails, retry by ID (404 is harmless).
        changes = {}
        if warm_until is not None:
            changes["warm_until"] = warm_until
            if not warm_until:
                changes["live"] = None
        # Docker keeps the source image in use for the lifetime of a restored
        # container, including its paused intervals. Keep at most one such base.
        previous = self.record.get("previous")
        base = self.record.get("base")
        if previous:
            if previous != base:
                await self._remove_snapshot(manager, previous)
            changes["previous"] = None
        live = changes.get("live", self.record.get("live"))
        if base and not live and not self.record.get("creating"):
            if base != self.record.get("current"):
                await self._remove_snapshot(manager, base)
            changes["base"] = None
        if changes:
            await self.update(**changes)

    async def _checkpoint(self, manager, info):
        if info.status.state == "Running":
            await manager.pause_sandbox(info.id)
        elif info.status.state != "Paused":
            raise BoxSessionConflictError(_CONFLICT)
        if self.record.get("saving"):
            # This also handles a lost response from create_snapshot.
            snapshot = await self._pending_snapshot(manager)
        else:
            # Consecutive warm turns share the same sandbox ID. They must not
            # share an idempotency key when recovering a lost response.
            name = self.record["claim"] + "-" + uuid.uuid4().hex[:16]
            await self.update(saving={"name": name, "source": info.id})
            snapshot = await manager.create_snapshot(info.id, name=name)
        ref = {**self.record["saving"], "id": snapshot.id}
        self._verify_snapshot(snapshot, ref)
        started = time.monotonic()
        deadline = started + 20
        while snapshot.status.state != "Ready":
            if (
                snapshot.status.state in ("Failed", "Deleted")
                or time.monotonic() > deadline
            ):
                raise BoxError(
                    "OpenSandbox snapshot not ready; retained the original sandbox"
                )
            # Detect short Docker commits promptly, then back off on busy
            # servers. The 20s budget and the Ready/ownership checks still apply.
            elapsed = time.monotonic() - started
            interval = 0.2 if elapsed < 1 else 0.3 if elapsed < 3 else 0.5
            await asyncio.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            snapshot = await manager.get_snapshot(snapshot.id)
            self._verify_snapshot(snapshot, ref)
        await self.update(
            saving=False,
            saved=True,
            previous=self.record.get("current"),
            current=ref,
        )

    async def _finish(self, manager, *, warm_seconds=0, purge=False, removal=None):
        info = await self._live(manager)
        if (
            info is None
            and self.record.get("live")
            and not (purge or self.record.get("saved"))
        ):
            raise BoxSessionConflictError(
                "OpenSandbox disappeared before checkpoint; refusing to roll back"
            )
        warm_until = 0.0
        if info is not None:
            if not purge and not self.record.get("saved"):
                await self._checkpoint(manager, info)
            if warm_seconds and not purge:
                await manager.renew_sandbox(info.id, dt.timedelta(seconds=warm_seconds))
                warm_until = time.time() + warm_seconds
            else:
                async with removal or contextlib.nullcontext():
                    await manager.kill_sandbox(info.id)
        await self._retire_previous(manager, warm_until=warm_until)

    async def prepare(
        self, manager, profile: str, network: str, lease: int, *, attached, resources
    ):
        """Return a paused sandbox to resume, or a validated snapshot for a fresh container."""
        self.record = await run_blocking_with_backpressure(self.load)
        if not self.record:
            self.record = dict(
                kind="snapshot-v1",
                owner=self.path.stem,
                profile=profile,
                network=network,
                claim="lb-" + uuid.uuid4().hex,
            )
        elif (
            self.record["profile"] != profile
            or self.record["network"] != network
            or self.record.get("deleting")
        ):
            raise BoxSessionConflictError(
                "OpenSandbox endpoint, image or network changed; migrate or reset first"
            )
        if self.record.get("live") in attached:
            raise BoxSessionConflictError(
                "OpenSandbox workspace already has an active writer"
            )
        if (
            self.record.get("warm_until", 0) > time.time()
            and self.record.get("resources") == resources
            and self.record.get("saved")
            and self.record.get("current")
        ):
            info = await self._live(manager)
            if info and info.status.state == "Paused":
                await self._retire_previous(manager)
                try:
                    await manager.renew_sandbox(info.id, dt.timedelta(seconds=lease))
                except Exception as exc:
                    if getattr(exc, "status_code", None) != 404:
                        raise
                    # Expiration can race the renewal. Require the same owner
                    # checks as normal recovery before choosing the snapshot.
                else:
                    await self.update(warm_until=0, saved=False)
                    return info.id, None
            if info is None:
                await self.update(live=None, warm_until=0)
        if self.record.get("live") or self.record.get("creating"):
            await self._finish(manager)
        await self._retire_previous(manager)
        current = self.record.get("current")
        if current:
            snapshot = await manager.get_snapshot(current["id"])
            self._verify_snapshot(snapshot, current)
            if snapshot.status.state != "Ready":
                raise BoxSessionConflictError("OpenSandbox checkpoint is unavailable")
        await self.update(
            creating=uuid.uuid4().hex, saved=False, resources=resources, base=current
        )
        return None, current["id"] if current else None

    async def confirm(self, sandbox):
        info = await sandbox.get_info()
        if (info.metadata or {}).get("langbot-claim") != self.record["claim"]:
            raise BoxSessionConflictError(_CONFLICT)
        if (
            self.record.get("creating")
            and info.metadata.get("langbot-attempt") != self.record["creating"]
        ):
            raise BoxSessionConflictError(_CONFLICT)
        if self.record.get("live") and self.record["live"] != sandbox.id:
            raise BoxSessionConflictError(_CONFLICT)
        # A verified warm resume already persisted this exact writer before
        # unpausing. Cold creates still need the attempt-to-ID transition.
        if (
            self.record.get("creating")
            or self.record.get("live") != sandbox.id
            or self.record.get("saved")
        ):
            await self.update(creating=None, live=sandbox.id, saved=False)

    async def finish(
        self, manager, sandbox_id: str, warm_seconds: int, *, removal=None
    ):
        if self.record.get("live") != sandbox_id:
            raise BoxSessionConflictError(_CONFLICT)
        await self._finish(manager, warm_seconds=warm_seconds, removal=removal)

    async def delete(self, manager, profile: str):
        self.record = await run_blocking_with_backpressure(self.load)
        if not self.record:
            return
        if self.record["profile"] != profile:
            raise BoxSessionConflictError(_CONFLICT)
        await self.update(deleting=True)
        if self.record.get("saving"):
            pending = await self._pending_snapshot(manager)
            await self.update(
                previous={**self.record["saving"], "id": pending.id}, saving=None
            )
        await self._finish(manager, purge=True)
        await self._remove_snapshot(manager, self.record.get("current"))
        await run_blocking_with_backpressure(self.path.unlink, missing_ok=True)


def snapshot_profile(url: str, image: str) -> str:
    return hashlib.sha256(json.dumps([url.rstrip("/"), image]).encode()).hexdigest()
