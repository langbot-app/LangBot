"""Use the managed provider fixture and actual lease journal, recovery, quota and checkpoint code."""

import asyncio
import hashlib
import logging
import os
import stat
import subprocess
import sys
import threading
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box import managed_files, workspace_checkpoint as codec
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxError,
    BoxSessionConflictError,
    BoxValidationError,
)
from langbot_plugin.box.managed_recovery import ManagedSandboxRecovery
from langbot_plugin.box.tenancy import box_namespace

from . import test_opensandbox_capacity

cloud = test_opensandbox_capacity.cloud
account = test_opensandbox_capacity.account

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="managed files require POSIX"
)


@pytest.mark.parametrize("retry", ["last_page", "fresh_attempt", "lost_receipt"])
def test_restore_moves_unique_bytes_and_keeps_retries_independent(
    tmp_path, monkeypatch, retry
):
    root = tmp_path / "project"
    stage = root.with_suffix(".checkpoint-staging")
    shared, single = b"a" * 65536, b"b" * 65536
    first, second = (hashlib.sha256(data).hexdigest() for data in (shared, single))
    entries = [
        dict(kind="file", path="copy", mode=0o600, size=len(shared), sha256=first),
        dict(kind="directory", path="dir", mode=0o500),
        dict(kind="file", path="unique", mode=0o640, size=len(single), sha256=second),
        dict(kind="file", path="dir/file", mode=0o400, size=len(shared), sha256=first),
    ]
    limit = 70000
    quota = 2 * len(shared) + len(single)
    one = codec.encode(entries, {first: shared}, limit)
    two = codec.encode(entries, {second: single}, limit)
    codec.hydrate(root, one, limit, quota, 8, "start", True, False)
    original = (stage / first).stat().st_ino
    rename = os.rename

    def interrupt(source, target):
        if target != root:
            return rename(source, target)
        # The slot already holds the final payload size, without any extra blobs.
        assert not (stage / first).exists() and not (stage / second).exists()
        assert (source / "dir/file").stat().st_ino == original
        assert sum(p.stat().st_size for p in source.rglob("*") if p.is_file()) == quota
        if retry == "lost_receipt":
            rename(source, target)
        raise OSError("publication interrupted")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(codec.os, "rename", interrupt)
            with pytest.raises(OSError, match="publication interrupted"):
                codec.hydrate(root, two, limit, quota, 8, "start", False, True)
        assert root.exists() == (retry == "lost_receipt")
        attempt = "start"
        if retry == "fresh_attempt":
            attempt = "fresh"
            codec.hydrate(root, one, limit, quota, 8, attempt, True, False)
        codec.hydrate(root, two, limit, quota, 8, attempt, False, True)
        assert not stage.exists()
        assert (root / "unique").read_bytes() == single
        assert stat.S_IMODE((root / "dir").stat().st_mode) == 0o500
        copy, original_path = root / "copy", root / "dir/file"
        assert copy.stat().st_nlink == original_path.stat().st_nlink == 1
        assert stat.S_IMODE(original_path.stat().st_mode) == 0o400
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
        copy.write_bytes(b"changed")
        assert original_path.read_bytes() == shared
    finally:
        if (root / "dir").is_dir():
            (root / "dir").chmod(0o700)
        codec.discard_stage(root, None)


@pytest.fixture
def project(cloud, tmp_path, monkeypatch):
    rt = cloud.runtime
    pool = managed_files.ManagedFiles(
        tmp_path / "pool", tmp_path / "files.sqlite3", rt._managed_recovery._owners
    )

    def slot(number):
        root = pool.pool / str(number)
        root.mkdir(parents=True, exist_ok=True)
        return root

    # No service, dedicated loop filesystem, or privileged mount is needed for this fixture.
    monkeypatch.setattr(pool, "_slot", slot)
    monkeypatch.setattr(rt, "_managed_files", pool)
    if os.geteuid():
        monkeypatch.setattr(managed_files, "WORKSPACE_UID", os.geteuid())
    rt.init({"assistant_workspace_checkpoints": True})
    spec = cloud.spec.model_copy(
        update={"session_id": "assistant", "managed_assistant": True}
    )
    return rt, pool, spec, cloud.contexts[0]


async def test_last_turn_releases_compute_and_restores_evicted_project(cloud, project):
    rt, pool, spec, ctx = project
    writer, empty = await rt.workspace_checkpoint(spec, ctx, (), identity=True)
    assert not empty["exists"] and not empty["atomic_checkout"]
    assert not pool.pool.exists()
    assert "managed_workspace_checkpoints" in (await rt.get_status(ctx))["features"]
    first = await rt.create_session(spec, ctx)
    sid, gen = first["session_id"], first["session_generation"]
    another = "b" * 32
    assert await rt.retain_managed_turn(sid, gen, another, ctx)
    (directory,) = pool._slot(0).iterdir()
    (directory / "project").mkdir()
    original = b"private note\0"
    (directory / "project/note").write_bytes(original)
    (directory / "project/note").chmod(0o600)
    await cloud.finish(first)
    assert rt._units_used() == 2
    with pytest.raises(BoxSessionConflictError, match="sleep"):
        await rt.workspace_checkpoint(spec, ctx, ())
    assert await rt.finish_managed_turn(sid, gen, another, ctx)
    assert not cloud.live and rt._occupied_session_slots() == rt._units_used() == 0
    assert not rt._managed_recovery._owners()
    same, archive = await rt.workspace_checkpoint(spec, ctx, ())
    assert same == writer
    entries, blobs = codec.decode(archive, 10000, 10000, 5)
    assert blobs == {hashlib.sha256(original).hexdigest(): original}
    assert [item["path"] for item in entries] == ["project", "project/note"]
    other, state = await rt.workspace_checkpoint(
        spec, cloud.contexts[1], (), identity=True
    )
    assert writer != other and not state["exists"]
    assert list(pool.journal.parent.glob("*.checkpoint-writer")) == [
        pool.journal.with_suffix(".checkpoint-writer")
    ]

    pool.reap(0)
    assert not directory.exists()
    with pytest.raises(BoxSessionConflictError, match="missing"):
        pool.acquire(
            box_namespace(ctx),
            "assistant",
            "late",
            60,
            4096,
            4096,
            require_existing=True,
        )
    await rt.workspace_checkpoint(spec, ctx, (), archive, attempt="c" * 32)
    assert not cloud.live and rt._units_used() == 0
    (restored,) = pool._slot(0).iterdir()
    assert restored != directory
    assert (restored / "project/note").read_bytes() == original
    assert (restored / "project/note").stat().st_uid == managed_files.WORKSPACE_UID
    second = await rt.create_session(
        spec.model_copy(update={"require_workspace_files": True}), ctx
    )
    assert second["session_generation"] != gen
    assert not await rt.finish_managed_turn(sid, gen, spec.managed_turn_id, ctx)
    assert (restored / "project/note").read_bytes() == original
    await cloud.finish(second)
    assert not (await rt.managed_assistant_files(ctx, reset=True))["exists"]


async def test_staged_managed_restore_never_exposes_a_partial_mount(project):
    rt, pool, spec, ctx = project
    attempt = "d" * 32
    archive = codec.encode([], {}, 4096)
    await rt.workspace_checkpoint(spec, ctx, (), archive, attempt=attempt, last=False)
    with pytest.raises(BoxSessionConflictError, match="missing"):
        pool.acquire(box_namespace(ctx), "assistant", "late", 60, 4096, 4096)
    with pytest.raises(ValueError, match="Stale"):
        await rt.workspace_checkpoint(
            spec, ctx, (), archive, attempt="e" * 32, first=False
        )
    await rt.workspace_checkpoint(spec, ctx, (), attempt=attempt, abort=True)
    assert not list(pool._slot(0).iterdir())
    assert not (await rt.managed_assistant_files(ctx))["workspace_disk_reserved_bytes"]


async def test_managed_capture_requires_exact_grant_and_platform_owner(project):
    rt, pool, spec, ctx = project
    for fields in (
        {"session_id": "global"},
        {"managed_assistant": False},
        {"credential_source": "workspace"},
        {"durable_workspace": "assistant"},
        {"host_path": "/arbitrary"},
        {"platform_connection_id": "f" * 64},
    ):
        with pytest.raises((BoxValidationError, BoxAdmissionError)):
            await rt.workspace_checkpoint(
                spec.model_copy(update=fields), ctx, (), identity=True
            )
    with pytest.raises(BoxAdmissionError, match="generation"):
        await rt.workspace_checkpoint(
            spec, ctx.model_copy(update={"placement_generation": 2}), (), identity=True
        )
    with pytest.raises(BoxValidationError, match="atomic checkout"):
        await rt.workspace_checkpoint(spec, ctx, (), replace_digest="f" * 64)
    rt.init({"assistant_workspace_checkpoints": False})
    with pytest.raises(BoxValidationError, match="unavailable"):
        await rt.workspace_checkpoint(spec, ctx, (), identity=True)
    assert not pool.pool.exists()


async def test_scan_pins_one_slot_and_shutdown_drains_work(project, cloud, monkeypatch):
    rt, pool, spec, ctx = project
    initial = await rt.create_session(spec, ctx)
    await cloud.finish(initial)
    other = cloud.contexts[1]
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    original = codec.capture_page

    def pause(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(codec, "capture_page", pause)
    scanning = asyncio.create_task(rt.workspace_checkpoint(spec, ctx, ()))
    shutdown = None
    try:
        await asyncio.wait_for(started.wait(), 5)
        # The first tenant's scan must not block another workspace or lose its own slot.
        _, untouched = await asyncio.wait_for(
            rt.workspace_checkpoint(spec, other, (), identity=True), 2
        )
        assert not untouched["exists"]
        pool.reap(0)
        assert pool.describe(box_namespace(ctx), 4096)["exists"]
        scanning.cancel()
        shutdown = asyncio.create_task(rt.shutdown())
        done, _ = await asyncio.wait({shutdown}, timeout=0.1)
        assert not done
    finally:
        release.set()
        await asyncio.gather(scanning, return_exceptions=True)
        if shutdown:
            await asyncio.wait_for(shutdown, 5)
    assert scanning.cancelled()
    with pytest.raises(BoxValidationError):
        await rt.workspace_checkpoint(spec, ctx, (), identity=True)


async def test_process_restart_waits_for_confirmed_retirement(tmp_path, monkeypatch):
    """An exited worker is not evidence that its provider stopped writing."""
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import logging, sys
from pathlib import Path
from langbot_plugin.box.managed_recovery import ManagedSandboxRecovery, _Receipt
from langbot_plugin.box.managed_files import ManagedFiles
from langbot_plugin.workspace import workspace_namespace

base = Path(sys.argv[1])
recovery = ManagedSandboxRecovery(base, 'project', logging.getLogger())
scope = workspace_namespace('instance', 'tenant')
recovery._save(_Receipt('old', 'project', scope, 1, {}, sandbox='compute', provider='opensandbox'), 2)
pool = ManagedFiles(base / 'pool', base / 'leases.db', recovery._owners)
pool.pool.mkdir()
pool._slot = lambda n: pool.pool
_, directory, *_ = pool.acquire(scope, 'assistant', 'old', 600, 4096, 4096)
(pool.pool / directory / 'project').write_bytes(b'original')
""",
            str(tmp_path),
        ],
        check=True,
        timeout=30,
    )
    from langbot_plugin.workspace import workspace_namespace

    recovery = ManagedSandboxRecovery(tmp_path, "project", logging.getLogger())
    monkeypatch.setattr(recovery, "retry", lambda: None)
    await recovery.restore()
    assert recovery.pending_units == 2
    pool = managed_files.ManagedFiles(
        tmp_path / "pool", tmp_path / "leases.db", recovery._owners
    )
    monkeypatch.setattr(pool, "_slot", lambda _: pool.pool)
    scope = workspace_namespace("instance", "tenant")
    workspace = ("instance", "tenant")
    monkeypatch.setattr(
        recovery, "_owned_ids", AsyncMock(side_effect=[{"compute"}, set()])
    )
    with pytest.raises(BoxError, match="confirm"):
        await recovery.confirm_stopped("old", workspace)
    pool.reap(0)
    with pytest.raises(BoxSessionConflictError, match="pending_cleanup"):
        pool.acquire(scope, "assistant", "replacement", 600, 4096, 4096)
    options = dict(
        identity=False,
        restore=False,
        first=True,
        abort=False,
        attempt="",
        ttl=600,
        workspace_mb=4096,
        node_mb=4096,
    )
    with pytest.raises(BoxSessionConflictError, match="sleep"):
        with pool.checkpoint(scope, **options):
            pytest.fail("Unconfirmed provider must fence checkpoint access")
    await recovery.confirm_stopped("old", workspace)
    assert recovery.pending_units == 0
    with pool.checkpoint(scope, **options) as (path, _, active):
        assert not active
        with pytest.raises(BoxAdmissionError, match="quota"):
            pool.acquire("other", "assistant", "other", 600, 4096, 4096)
        pool.reap(0)
        assert (path / "project").read_bytes() == b"original"
    _, directory, *_ = pool.acquire(scope, "assistant", "next", 600, 4096, 4096)
    assert path.name == directory
