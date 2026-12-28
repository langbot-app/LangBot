"""Cross-restart resource and confirmed-usage contracts. No external provider."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from pathlib import Path
import signal
import sqlite3
import sys
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box.backend import managed_lifecycle_for
from langbot_plugin.box.errors import BoxQueueTimeoutError
from langbot_plugin.box.managed_recovery import ManagedSandboxRecovery, _Receipt
from langbot_plugin.box.models import BoxSessionInfo, BoxSpec
from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.usage import SandboxUsageOutbox, SessionMeter
from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.workspace import workspace_namespace

from . import test_opensandbox_capacity as capacity

cloud = capacity.cloud
account = capacity.account
LOG = logging.getLogger(__name__)
INSTANCE = "meter-test"
GENERATION = "a" * 32
START = 1_800_000_000.0


def _receipt(workspace: tuple[str, str], owner="owner", provider="opensandbox"):
    return _Receipt(
        owner=owner,
        runtime=INSTANCE,
        scope=workspace_namespace(*workspace),
        placement=1,
        connection={},
        provider=provider,
    )


@pytest.mark.parametrize(
    "failure", ["missing", "corrupt", "stale", "mismatched", "invalid"]
)
async def test_unknown_reservation_never_releases_capacity(
    tmp_path, monkeypatch, failure
):
    first = ManagedSandboxRecovery(tmp_path, INSTANCE, LOG)
    workspace = ("instance", "workspace")
    record = _receipt(workspace)
    first._save(record, units={"missing": None, "invalid": True}.get(failure, 2))
    with first._journal() as db:
        if failure == "corrupt":
            db.execute("UPDATE reservations_v1 SET evidence=?", (b"broken",))
        elif failure == "stale":
            # Simulate an older binary rewriting the encrypted recovery receipt.
            record.sandbox = "different"
            data = first._cipher().encrypt(json.dumps(vars(record)).encode())
            db.execute(
                "INSERT OR REPLACE INTO sessions VALUES (?,?,?)",
                (record.owner, record.scope, data),
            )
        elif failure == "mismatched":
            db.execute("UPDATE sessions SET scope='another-owner'")
    replacement = ManagedSandboxRecovery(tmp_path, INSTANCE, LOG)
    monkeypatch.setattr(replacement, "retry", lambda: None)
    await replacement.restore()
    assert replacement.pending_count == 1
    assert replacement.pending_units is None
    assert replacement.pending_units_for(("instance", "other")) == 0
    if failure != "mismatched":
        assert replacement.pending_units_for(workspace) is None
        assert replacement._load(record.owner, record.scope) == record
    await replacement.forget(record.owner)
    assert replacement.pending_units == 0
    with replacement._journal() as db:
        assert not db.execute("SELECT * FROM reservations_v1").fetchall()


async def test_recovery_keeps_legacy_receipt_shape_and_capacity_across_claim(
    tmp_path, monkeypatch
):
    before = ManagedSandboxRecovery(tmp_path, INSTANCE, LOG)
    workspace = ("instance", "workspace")
    before._save(_receipt(workspace, "byo", "e2b"), 0)
    before._save(_receipt(workspace), 2)
    with before._journal() as db:
        rows = dict(db.execute("SELECT owner, receipt FROM sessions"))
        assert [col[1] for col in db.execute("PRAGMA table_info(sessions)")] == [
            "owner",
            "scope",
            "receipt",
        ]
    for owner, raw in rows.items():
        fields = json.loads(before._cipher().decrypt(raw))
        assert ("provider" in fields) is (owner != "byo")
        assert set(fields) - {"provider"} == {
            "owner",
            "runtime",
            "scope",
            "placement",
            "connection",
            "created",
            "sandbox",
        }

    after = ManagedSandboxRecovery(tmp_path, INSTANCE, LOG)
    monkeypatch.setattr(after, "retry", lambda: None)
    await after.restore()
    assert after.pending_units == after.pending_units_for(workspace) == 2
    assert after.workspace_slots(workspace) == 2
    monkeypatch.setattr(
        after, "_owned_ids", AsyncMock(side_effect=[{"allocation"}, {"allocation"}])
    )
    assert not await after._remove(
        after._load("owner", workspace_namespace(*workspace))
    )
    await after.restore()
    assert after.pending_units == 2
    await after.forget("owner")
    assert after.pending_units == 0 and after.workspace_slots(workspace) == 1


async def test_restored_units_allow_other_workspaces_only_remaining_memory(
    cloud, monkeypatch
):
    rt = cloud.runtime
    recovery = rt._managed_recovery
    monkeypatch.setattr(recovery, "retry", lambda: None)
    ctx = cloud.contexts[0]
    workspace = ctx.instance_uuid, ctx.workspace_uuid
    record = _receipt(workspace)
    record.runtime = recovery.root.name
    recovery._save(record, 2)
    await recovery.restore()
    rt.queue_timeout = 0.15
    assert rt._units_used() == 2
    await cloud.acquire(1)
    assert rt._units_used() == 4
    with pytest.raises(BoxQueueTimeoutError):
        await cloud.acquire(2)
    await recovery.forget(record.owner)
    await cloud.acquire(2)
    assert rt._units_used() == 4


@pytest.mark.parametrize("confirmed", [False, True])
async def test_reservation_is_persisted_before_provider_create_and_linked_after(
    tmp_path, monkeypatch, confirmed
):
    ctx = ActionContext(
        instance_uuid="instance", workspace_uuid="workspace", placement_generation=1
    )
    recovery = ManagedSandboxRecovery(tmp_path, INSTANCE, LOG)
    monkeypatch.setattr(recovery, "retry", lambda: None)
    backend = OpenSandboxBackend(LOG)
    monkeypatch.setattr(backend, "recovery_connection", lambda: {})
    meter = _meter(tmp_path)
    spec = BoxSpec(session_id="global", credential_source="platform", memory_mb=1024)

    async def create(request, owner):
        owners, units = recovery._restore_reservations()
        assert units == {owner: 2}
        assert recovery._load(owner, owners[owner]).sandbox is None
        if not confirmed:
            raise TimeoutError
        return meter.info

    monkeypatch.setattr(backend, "start_managed_session", create)
    if confirmed:
        await recovery.start(backend, spec, ctx)
    else:
        with pytest.raises(TimeoutError):
            await recovery.start(backend, spec, ctx)
    await recovery.restore()
    assert recovery.pending_units == 2
    ((owner, scope),) = recovery._owners().items()
    assert recovery._load(owner, scope).sandbox == ("allocation" if confirmed else None)


def _meter(root: Path) -> SessionMeter:
    backend = OpenSandboxBackend(LOG)
    backend.confirm_platform_allocation = AsyncMock(return_value=True)
    spec = BoxSpec(
        session_id="global",
        backend=backend.name,
        credential_source="platform",
        sandbox_config_revision=9,
        platform_connection_id="e" * 64,
    )
    stamp = dt.datetime.fromtimestamp(START, tz=dt.timezone.utc)
    info = BoxSessionInfo(
        session_id=spec.session_id,
        backend_name=backend.name,
        backend_session_id="allocation",
        session_generation=GENERATION,
        credential_source="platform",
        image="qa",
        network=spec.network,
        created_at=stamp,
        last_used_at=stamp,
    )
    return SessionMeter(
        backend, spec, info, "workspace", SandboxUsageOutbox(root, INSTANCE), START
    )


async def _writer(root: Path):
    rt = BoxRuntime(LOG, backends=[], data_dir=root, instance_id=INSTANCE)
    await rt.initialize()
    meter = _meter(root)
    async with meter.lock:
        await meter.confirm(START + 62.25)
        await meter.emit()
        # No provider confirmation after this point. The elapsed downtime is unknown.
        print("confirmed", flush=True)
        await asyncio.Event().wait()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux SIGKILL")
async def test_sigkill_recovers_only_the_last_confirmed_fraction(tmp_path):
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from tests.box.test_recovery_accounting import _writer; "
        "import asyncio, pathlib, sys; asyncio.run(_writer(pathlib.Path(sys.argv[1])))",
        str(tmp_path),
        cwd=Path(__file__).parents[2],
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert (
            await asyncio.wait_for(proc.stdout.readline(), timeout=20) == b"confirmed\n"
        )
        proc.kill()
        assert await asyncio.wait_for(proc.wait(), timeout=5) == -signal.SIGKILL
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()

    outbox = SandboxUsageOutbox(tmp_path, INSTANCE)
    (first,) = outbox.peek(10, 0)
    assert first["cumulative_active_ms"] == 62000
    rt = BoxRuntime(LOG, backends=[], data_dir=tmp_path, instance_id=INSTANCE)
    await rt.initialize()
    try:
        assert rt.event_counts.snapshot()["checkpoint.recovered"] == 1
        rows = rt.peek_usage_records()
        assert rows[0] == first and len(rows) == 2
        assert rows[1]["event_id"] == f"sbx:{GENERATION}:1"
        assert rows[1]["started_at"] == first["ended_at"]
        assert rows[1]["duration_seconds"] == 1
        assert rows[1]["cumulative_active_ms"] == 62250
        assert rows[1]["sandbox_config_revision"] == 9
        # Simulate an older worker acknowledging the unchanged pending schema.
        with outbox._connection() as db:
            db.execute("DELETE FROM pending WHERE event_id=?", (first["event_id"],))
    finally:
        await rt.shutdown()
    assert outbox.recover_confirmed() == (0, 0)
    assert outbox.peek(10, 0) == [rows[1]]
    assert outbox.ack([rows[1]["event_id"]]) == 1
    assert outbox.recover_confirmed() == (0, 0) and not outbox.pending_count()


async def test_resume_cannot_stage_sleep_or_unconfirmed_time(tmp_path):
    meter = _meter(tmp_path)
    async with meter.lock:
        await meter.confirm(START + 0.125)
        await meter.emit(final=True)
        assert await meter.resume(START + 90)
        assert meter.outbox.recover_confirmed() == (0, 0)
        assert await meter.confirm(START + 92.25)
        meter.backend.confirm_platform_allocation.return_value = False
        assert not await meter.confirm(START + 2000)
    assert meter.outbox.recover_confirmed() == (1, 0)
    assert meter.outbox.recover_confirmed() == (0, 0)
    assert [r["cumulative_active_ms"] for r in meter.outbox.peek(10, 0)] == [125, 2375]


async def test_failure_between_pending_insert_and_fraction_rolls_back(
    tmp_path, monkeypatch
):
    meter = _meter(tmp_path)
    async with meter.lock:
        await meter.confirm(START + 65.125)
        with monkeypatch.context() as patch:

            def fail(db, record):
                raise sqlite3.OperationalError("fixture disk full")

            patch.setattr(meter.outbox, "_stage", fail)
            with pytest.raises(sqlite3.OperationalError):
                await meter.emit()
        assert not meter.outbox.pending_count() and meter.window_index == 0
    assert meter.outbox.recover_confirmed() == (1, 0)
    (row,) = meter.outbox.peek(10, 0)
    assert row["event_id"] == f"sbx:{GENERATION}:0"
    assert row["cumulative_active_ms"] == 65125


async def test_damaged_window_is_retained_without_publishing(tmp_path):
    meter = _meter(tmp_path)
    async with meter.lock:
        await meter.confirm(START + 2)
    with meter.outbox._connection() as db:
        db.execute("UPDATE confirmed_windows_v1 SET payload='{}'")
    assert meter.outbox.recover_confirmed() == (0, 1)
    assert meter.outbox.recover_confirmed() == (0, 1)
    assert not meter.outbox.pending_count()


async def test_existing_pending_event_is_not_duplicated_on_recovery_or_after_ack(
    tmp_path,
):
    meter = _meter(tmp_path)
    async with meter.lock:
        await meter.confirm(START + 2)
    with meter.outbox._connection() as db:
        db.execute(
            "INSERT INTO pending(event_id,payload) SELECT event_id,payload FROM confirmed_windows_v1"
        )
    assert meter.outbox.recover_confirmed() == (0, 0)
    (row,) = meter.outbox.peek(10, 0)
    assert meter.outbox.ack([row["event_id"]]) == 1
    assert meter.outbox.recover_confirmed() == (0, 0)
    assert not meter.outbox.pending_count()


@pytest.mark.parametrize("name", [None, "docker", "e2b", "unknown"])
def test_unknown_or_unfunded_backend_has_no_retained_platform_capabilities(name):
    lifecycle = managed_lifecycle_for(name)
    assert not lifecycle.uses_file_pool
    assert not lifecycle.retains_units
    assert not lifecycle.supports_public_assistant
