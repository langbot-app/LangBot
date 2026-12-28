"""Protocol, failure and cleanup checks without a JuiceFS daemon.

The isolated real-mount job exercises the kernel, native quotas and fresh clients.
"""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box import juicefs_workspace as storage
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.errors import (
    BoxError,
    BoxRuntimeCompatibilityError,
    BoxSessionConflictError,
    BoxValidationError,
)
from langbot_plugin.box.protocol import BOX_PROTOCOL_VERSION
from langbot_plugin.box.runtime import BoxRuntime
from .test_durable_workspace import context, spec, stop
from .test_runtime import FakeBackend


CONFIG = {"workspace_storage": {"provider": "juicefs"}}
LOG = logging.getLogger(__name__)


@pytest.mark.parametrize(
    "config",
    [
        {"workspace_storage": None},
        {"workspace_storage": {"provider": "auto"}},
        {"workspace_storage": {"provider": "juicefs", "root": "/tmp"}},
        {**CONFIG, "backend": "e2b"},
        {**CONFIG, "backend": "host"},
        {**CONFIG, "admission": {"required": True}},
        {**CONFIG, "assistant_workspace_checkpoints": True},
    ],
)
def test_invalid_storage_is_not_silently_ignored(config):
    with pytest.raises(ValueError):
        storage.storage_provider(config)
    assert storage.storage_provider({}) == "local"


async def test_juicefs_needs_explicit_runtime_acknowledgement():
    client = ActionRPCBoxClient(LOG)
    ack = {
        "network_workspace": True,
        "directory_archive": True,
        "artifact_cache_preflight": True,
    }
    call = AsyncMock(return_value=ack)
    client.set_handler(SimpleNamespace(call_action=call))
    await client.init({})
    for value in (None, False, "true", 1):
        ack["juicefs_workspace"] = value
        with pytest.raises(BoxRuntimeCompatibilityError):
            await client.init(CONFIG)
    ack["juicefs_workspace"] = True
    await client.init(CONFIG)
    assert call.await_args.args[1] == {
        **CONFIG,
        "protocol_version": BOX_PROTOCOL_VERSION,
    }


@pytest.fixture
async def mounted(tmp_path, monkeypatch):
    if not sys.platform.startswith("linux"):
        pytest.skip("JuiceFS requires Linux")
    monkeypatch.delenv("LANGBOT_BOX_CONFIG", raising=False)
    monkeypatch.setenv("LANGBOT_BOX_JUICEFS_ROOT", str(tmp_path))
    backend = FakeBackend(LOG, name="docker")
    runtime = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path / "box")
    runtime.init({"backend": "docker", **CONFIG})
    await runtime.initialize()
    ctx = context()
    owner = runtime._durable_owner(ctx, "assistant")
    root = tmp_path / owner
    root.mkdir()
    (root / ".langbot-owner").write_text(owner + "\n")
    settings = dict(
        AttrTimeout=0,
        EntryTimeout=0,
        DirEntryTimeout=0,
        NegEntryTimeout=0,
        ReaddirCache=False,
        Meta=dict(OpenCache=0, FastStatfs=False),
        Chunk=dict(Writeback=False),
        FuseOpts=dict(EnableWriteback=False),
    )
    (root / ".config").write_text(json.dumps(settings))
    monkeypatch.setattr(storage, "_check_mount", lambda path: path.stat().st_dev)
    monkeypatch.setattr(storage, "_counters", lambda path: (1024**2, 128, 8192, 2))
    try:
        yield runtime, backend, ctx, spec(ctx, workspace_quota_mb=1), root
    finally:
        await stop(runtime)


async def test_handoff_unlocks_only_a_confirmed_writer_before_close(
    mounted, monkeypatch
):
    import fcntl

    _, _, _, _, root = mounted
    marker = root / ".langbot-active"
    owner = storage.JuiceFSWorkspace(root.parent, root.name, 1)
    peer = storage.JuiceFSWorkspace(root.parent, root.name, 2)
    flock = fcntl.flock
    unlocked = []

    def observe(fd, operation):
        if operation == fcntl.LOCK_UN:
            assert not marker.exists()
            assert not os.get_inheritable(fd)
            unlocked.append(fd)
        flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", observe)
    owner.acquire(1, 128)
    try:
        with pytest.raises(BoxSessionConflictError, match="writer"):
            peer.acquire(1, 128)
    finally:
        peer.close()
        owner.close()
    owner.close()
    assert len(unlocked) == 1
    peer.acquire(1, 128)
    peer.close(stopped=False)
    assert marker.exists()
    assert len(unlocked) == 1


async def test_unlock_failure_reports_error_and_closes_descriptor(mounted, monkeypatch):
    import fcntl

    _, _, _, _, root = mounted
    owner = storage.JuiceFSWorkspace(root.parent, root.name, 1)
    owner.acquire(1, 128)
    fd = owner._lock_fd
    assert fd is not None

    def fail_unlock(descriptor, operation):
        assert descriptor == fd and operation == fcntl.LOCK_UN
        raise OSError("unlock failed")

    with monkeypatch.context() as env:
        env.setattr(fcntl, "flock", fail_unlock)
        with pytest.raises(BoxValidationError, match="workspace lock"):
            owner.close()
    with pytest.raises(OSError):
        os.fstat(fd)
    owner.close()


async def test_active_mount_status_does_not_wait_for_guest_command(mounted):
    rt, backend, ctx, req, _ = mounted
    entered, release = asyncio.Event(), asyncio.Event()
    execute = backend.exec

    async def hold_command(session, command):
        entered.set()
        await release.wait()
        return await execute(session, command)

    backend.exec = hold_command
    command = asyncio.create_task(rt.execute(req, ctx))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        status = await asyncio.wait_for(
            rt.get_durable_workspace("assistant", ctx), timeout=5
        )
        assert status["running"] and status["size_bytes"] == 8192
    finally:
        release.set()
        await command


async def test_active_mount_status_rejects_an_older_placement(mounted):
    rt, _, old, _, _ = mounted
    current = context(generation=2)
    await rt.create_session(spec(current, workspace_quota_mb=1), current)
    with pytest.raises(BoxSessionConflictError, match="placement"):
        await rt.get_durable_workspace("assistant", old)


async def test_missing_or_changed_storage_cannot_replace_an_existing_workspace(
    mounted, monkeypatch
):
    rt, backend, ctx, req, root = mounted
    assert "juicefs_workspace" in (await rt.get_status())["features"]
    with pytest.raises(ValueError, match="restarting"):
        rt.init({"workspace_storage": {"provider": "local"}})
    with pytest.raises(BoxValidationError, match="checkpoints"):
        await rt.workspace_checkpoint(req, ctx, {})
    with monkeypatch.context() as env:
        env.delenv("LANGBOT_BOX_JUICEFS_ROOT")
        with pytest.raises(BoxValidationError, match="absolute"):
            await rt.create_session(req, ctx)
    local = rt._durable_path(ctx, "assistant")
    local.mkdir()
    (local / "keep").write_text("saved")
    with pytest.raises(BoxSessionConflictError):
        await rt.delete_durable_workspace(req, ctx)
    assert (local / "keep").read_text() == "saved"
    assert not (root / "files").exists() and not backend.started_sessions


@pytest.mark.parametrize(
    "case",
    [
        "wrong-owner",
        "files-link",
        "bad-generation",
        "writeback",
        "bad-config",
        "oversized",
    ],
)
async def test_reject_bad_mount_before_guest_start(mounted, case, monkeypatch):
    rt, backend, ctx, req, root = mounted
    if case == "wrong-owner":
        (root / ".langbot-owner").write_text("a" * 40)
    elif case == "files-link":
        (root / "files").symlink_to(root.parent, target_is_directory=True)
    elif case == "bad-generation":
        (root / ".langbot-generation-corrupt").touch()
    elif case == "writeback":
        cfg = json.loads((root / ".config").read_text())
        cfg["Chunk"]["Writeback"] = True
        (root / ".config").write_text(json.dumps(cfg))
    elif case == "bad-config":
        (root / ".config").write_text("PRIVATE-INFORMATION")
    else:
        monkeypatch.setattr(storage, "_counters", lambda path: (2 * 1024**2, 128, 0, 0))
    with pytest.raises(BoxError) as exc:
        await rt.create_session(req, ctx)
    assert "PRIVATE-INFORMATION" not in str(exc.value)
    assert not (root / ".langbot-active").exists()
    assert not backend.started_sessions and (await rt.get_capacity(ctx))["used"] == 0


async def test_mount_identity_checked_on_every_guest_access(mounted):
    rt, backend, ctx, req, root = mounted
    assert (await rt.get_durable_workspace("assistant", ctx))["exists"] is False
    await rt.create_session(req, ctx)
    await rt.upload_file(req.session_id, "/workspace/in", b"input", ctx)
    assert (await rt.get_storage_analysis(ctx))["size_bytes"] == 8192
    (root / "files").rename(root / "gone")
    (root / "files").mkdir()
    with pytest.raises(BoxValidationError):
        await rt.download_file(req.session_id, "/workspace/in", ctx)
    with pytest.raises(BoxValidationError):
        await rt.upload_file(req.session_id, "/workspace/out", b"new", ctx)
    with pytest.raises(BoxValidationError):
        await rt.execute(req, ctx)
    assert not backend.exec_calls
    assert not any((root / "files").iterdir())
    await rt.delete_session(req.session_id)
    assert not (root / ".langbot-active").exists()
    assert (root / "gone/in").read_bytes() == b"input"


async def test_interrupted_start_retains_marker_until_operator_recovery(
    mounted, monkeypatch
):
    rt, backend, ctx, req, root = mounted

    async def uncertain(request, owner):
        request._workspace_start_pending = True
        raise BoxError("daemon unavailable")

    with monkeypatch.context() as m:
        m.setattr(backend, "start_durable_session", uncertain)
        with pytest.raises(BoxError, match="daemon unavailable"):
            await rt.create_session(req, ctx)
    assert (root / ".langbot-active").is_file()
    with pytest.raises(BoxSessionConflictError):
        await rt.create_session(req, ctx)
    (root / ".langbot-active").unlink()
    await rt.create_session(req, ctx)
    await rt.delete_session(req.session_id)
    assert not (root / ".langbot-active").exists()


async def test_ordinary_session_stays_private_and_never_attempts_fuse(mounted):
    rt, backend, ctx, req, root = mounted
    ordinary = req.model_copy(update={"durable_workspace": None})
    await rt.create_session(ordinary, ctx)
    path = Path(rt._sessions[req.session_id].info.host_path)
    assert path.is_relative_to(root.parent / "box") and not (root / "files").exists()
    await rt.delete_session(req.session_id)
    assert not path.exists()
