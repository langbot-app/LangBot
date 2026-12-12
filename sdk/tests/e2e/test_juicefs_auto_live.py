"""The operator supplies one admin mount. Box manages every per-owner mount."""

from datetime import timedelta
import os
from unittest.mock import patch

import pytest

from langbot_plugin.box.errors import BoxSessionConflictError
from tests.box.test_durable_workspace import context, spec
from tests.e2e.test_juicefs_workspace_live import box, formatted_volume, request

_BINARY = os.environ.get("LANGBOT_TEST_JUICEFS")
_FILE = "/workspace/report.bin"
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not _BINARY, reason="requires the disposable JuiceFS CI stack"),
]


@pytest.fixture(scope="module")
def admin(tmp_path_factory):
    from scripts.probes.box_lazy_workspace import mounted

    work = tmp_path_factory.mktemp("juicefs-auto")
    with (
        formatted_volume(work) as meta,
        mounted(
            _BINARY,
            meta,
            work,
            "admin",
            mount_options=[
                "--entry-cache=0s",
                "--dir-entry-cache=0s",
                "--attr-cache=0s",
            ],
        ) as mount,
        pytest.MonkeyPatch.context() as env,
    ):
        env.setenv("LANGBOT_BOX_JUICEFS_AUTO", "1")
        env.setenv("LANGBOT_BOX_JUICEFS_ADMIN", str(mount))
        env.setenv("LANGBOT_BOX_JUICEFS_META_URL", meta.url)
        env.setenv("LANGBOT_BOX_JUICEFS_BIN", os.path.abspath(_BINARY))
        for key, value in meta.env.items():
            env.setenv(key, value)
        yield mount


async def check_asleep(runtime, ctx, view, *, exists):
    assert not view.is_mount()
    # A status poll must not launch a temporary mount and immediately retire it.
    with patch(
        "subprocess.Popen", side_effect=AssertionError("status started a client")
    ):
        state = await runtime.get_durable_workspace("assistant", ctx)
    assert state["exists"] is exists and not state["awake"]
    assert not view.is_mount()


async def test_first_use_sleep_and_fresh_runtime(tmp_path, monkeypatch, admin):
    a = context("managed-handoff")
    root = tmp_path / "first"
    async with box(root, monkeypatch, None, [a]) as runtime:
        assert "juicefs_auto_mount" in (await runtime.get_status())["features"]
        owner = runtime._durable_owner(a, "assistant")
        remote = admin / owner
        view = root / owner
        await check_asleep(runtime, a, view, exists=False)
        assert not remote.exists()

        req = request(a)
        info = await runtime.create_session(req, a)
        assert view.is_mount()
        assert (remote / ".langbot-owner").read_text().strip() == owner
        stats = os.statvfs(view / "files")
        assert stats.f_blocks * stats.f_frsize == 64 * 1024**2
        assert stats.f_files == 4000
        second = request(a)
        await runtime.create_session(second, a)
        assert not await runtime.finish_durable_turn(
            req.session_id, info["session_generation"], req.durable_turn_id
        )
        assert view.is_mount()
        await runtime.upload_file(second.session_id, _FILE, b"persisted", a)
        assert await runtime.finish_durable_turn(
            second.session_id, info["session_generation"], second.durable_turn_id
        )
        assert (await runtime.get_capacity(a))["used"] == 0
        await check_asleep(runtime, a, view, exists=True)
        assert not (remote / ".langbot-active").exists()
        assert (remote / "files/report.bin").read_bytes() == b"persisted"

    b = context("managed-handoff", generation=2)
    root = tmp_path / "second"
    async with box(root, monkeypatch, None, [b]) as runtime:
        await check_asleep(runtime, b, root / owner, exists=True)
        req = request(b)
        await runtime.create_session(req, b)
        assert (root / owner).is_mount()
        assert await runtime.download_file(req.session_id, _FILE, b) == b"persisted"
    assert not (root / owner).is_mount()


async def test_reset_sleeping_owner_preserves_other_mount(tmp_path, monkeypatch, admin):
    first, other = context("managed-a", generation=2), context("managed-b")
    root = tmp_path / "nodes"
    async with box(root, monkeypatch, None, [first, other]) as runtime:
        req, peer = request(first), request(other)
        for ctx, target, data in ((first, req, b"one"), (other, peer, b"two")):
            await runtime.create_session(target, ctx)
            await runtime.upload_file(target.session_id, _FILE, data, ctx)
        owner = runtime._durable_owner(first, "assistant")
        peer_view = root / runtime._durable_owner(other, "assistant")
        assert (root / owner).is_mount() and peer_view.is_mount()
        assert not await runtime.delete_durable_workspace(
            req, first, only_if_asleep=True
        )
        await runtime.delete_session(req.session_id)
        assert not (root / owner).is_mount()
        assert await runtime.delete_durable_workspace(req, first, only_if_asleep=True)
        await check_asleep(runtime, first, root / owner, exists=False)
        assert (admin / owner / ".langbot-owner").read_text().strip() == owner
        assert not (admin / owner / "files").exists()

        stale = context("managed-a", generation=1)
        with pytest.raises(BoxSessionConflictError):
            await runtime.create_session(request(stale), stale)
        assert not (root / owner).is_mount()
        await runtime.create_session(request(first), first)
        assert not any((root / owner / "files").iterdir())
        assert peer_view.is_mount()
        assert await runtime.download_file(peer.session_id, _FILE, other) == b"two"
    assert not (root / owner).is_mount() and not peer_view.is_mount()


async def test_idle_reaper_unmounts_without_erasing_data(tmp_path, monkeypatch, admin):
    ctx = context("managed-idle")
    root = tmp_path / "idle"
    async with box(root, monkeypatch, None, [ctx]) as runtime:
        req = spec(ctx, workspace_quota_mb=64, idle_ttl_sec=600)
        await runtime.create_session(req, ctx)
        await runtime.upload_file(req.session_id, _FILE, b"kept", ctx)
        owner = runtime._durable_owner(ctx, "assistant")
        assert (root / owner).is_mount()
        async with runtime._lock:
            runtime._sessions[req.session_id].info.last_used_at -= timedelta(
                seconds=601
            )
            tasks = await runtime._reap_expired_sessions_locked()
        await runtime._wait_for_session_cleanups(tasks)
        await check_asleep(runtime, ctx, root / owner, exists=True)
        assert (admin / owner / "files/report.bin").read_bytes() == b"kept"


async def test_rejected_writer_retires_only_its_local_mount(
    tmp_path, monkeypatch, admin
):
    current = context("managed-contended")
    next_node = context("managed-contended", generation=2)
    first, second = tmp_path / "primary", tmp_path / "contender"
    async with box(first, monkeypatch, None, [current]) as writer:
        owner = writer._durable_owner(current, "assistant")
        req = request(current)
        await writer.create_session(req, current)
        await writer.upload_file(req.session_id, _FILE, b"live", current)
        marker = admin / owner / ".langbot-active"
        active_inode = marker.stat().st_ino

        with monkeypatch.context() as env:
            async with box(second, env, None, [next_node]) as contender:
                with pytest.raises(BoxSessionConflictError, match="writer"):
                    await contender.create_session(request(next_node), next_node)
                assert contender.backends[0].started_sessions == 0
                assert (await contender.get_capacity(next_node))["used"] == 0
                assert not (second / owner).is_mount()

        assert marker.stat().st_ino == active_inode
        assert (first / owner).is_mount()
        assert await writer.download_file(req.session_id, _FILE, current) == b"live"
    assert not marker.exists() and not (first / owner).is_mount()


async def test_retry_detach_after_successful_reset(tmp_path, monkeypatch, admin):
    from langbot_plugin.box.juicefs_mount import JuiceFSMountManager
    from langbot_plugin.box.errors import BoxError, BoxValidationError

    ctx = context("managed-retry")
    root = tmp_path / "retry"
    async with box(root, monkeypatch, None, [ctx]) as runtime:
        req = request(ctx)
        owner = runtime._durable_owner(ctx, "assistant")
        await runtime.create_session(req, ctx)
        await runtime.upload_file(req.session_id, _FILE, b"remove", ctx)
        with patch.object(
            JuiceFSMountManager, "unmount", side_effect=BoxValidationError("busy mount")
        ):
            with pytest.raises(BoxError, match="busy mount"):
                await runtime.delete_durable_workspace(req, ctx)
        assert not (admin / owner / "files").exists()
        assert (root / owner).is_mount()
        await runtime.delete_session(req.session_id)
        await check_asleep(runtime, ctx, root / owner, exists=False)
