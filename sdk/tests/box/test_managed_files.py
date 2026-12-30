import os
import stat

import pytest

from langbot_plugin.box.errors import BoxAdmissionError, BoxSessionConflictError
from langbot_plugin.box.managed_files import ManagedFiles, QUOTA_MB


@pytest.fixture
def volumes(tmp_path, monkeypatch):
    owners, now = set(), [100]

    def slot(self, number):
        path = self.pool / str(number)
        path.mkdir(exist_ok=True)
        return path

    monkeypatch.setattr(ManagedFiles, "_slot", slot)

    def start():
        return ManagedFiles(
            tmp_path, tmp_path / "leases.db", lambda: owners, clock=lambda: now[0]
        )

    return start, owners, now


def test_last_use_survives_restart_and_compute_replacement(volumes):
    start, owners, now = volumes
    files = start()

    def acquire(owner):
        return files.acquire("tenant", "assistant", owner, 60, 40960, 65536)

    mount = acquire("first")
    data = files._slot(0) / mount[1] / "note"
    data.write_text("one")
    owners.add("first")
    now[0] += 50
    files.touch("first")
    files = start()
    owners.remove("first")
    now[0] += 55
    assert acquire("next") == mount
    assert data.read_text() == "one"
    now[0] += 60
    files.reap(60)
    assert not data.parent.exists()
    assert acquire("fresh")[1] != mount[1]


def test_workspace_and_node_reservations(volumes):
    start, owners, now = volumes
    files = start()

    def allocate(scope, name):
        return files.acquire(scope, name, scope + name, 3600, 40960, 65536)

    for number in range(10):
        owners.add("a" + str(number))
        allocate("a", str(number))
    with pytest.raises(BoxAdmissionError, match="workspace_disk_quota"):
        allocate("a", "another")
    for number in range(6):
        owners.add("b" + str(number))
        allocate("b", str(number))
    with pytest.raises(BoxAdmissionError, match="node_disk_quota"):
        allocate("c", "global")
    owners.clear()
    now[0] += 3600
    allocate("c", "global")


def test_full_pool_evicts_least_recently_used_idle_lease(volumes):
    start, owners, now = volumes
    files = start()

    def allocate(scope, name):
        mount = files.acquire(scope, name, scope + name, 3600, 40960, 65536)
        (files._slot(int(mount[0].rsplit("-", 1)[1])) / mount[1] / "f").write_text(name)
        now[0] += 1
        return mount

    first = allocate("a", "0")
    for number in range(1, 10):
        allocate("a", str(number))
    owners.add("a1")
    # The workspace cap evicts its own oldest idle lease, never a live one.
    allocate("a", "another")
    assert not (files._slot(0) / first[1]).exists()
    assert files.describe("a", 40960)["workspace_disk_reserved_bytes"] == (
        10 * QUOTA_MB * 1024**2
    )
    for number in range(6):
        allocate("b", str(number))
    # The node pool evicts the oldest idle lease of any workspace (a2; a1 is live).
    allocate("c", "global")
    assert files.describe("c", 40960)["workspace_disk_reserved_bytes"] == (
        QUOTA_MB * 1024**2
    )
    assert files.describe("a", 40960)["workspace_disk_reserved_bytes"] == (
        9 * QUOTA_MB * 1024**2
    )
    with pytest.raises(BoxSessionConflictError):
        files.acquire("a", "1", "a1-again", 3600, 40960, 65536)


def test_reset_fences_only_owned_assistant_and_retries(volumes):
    start, owners, now = volumes
    files = start()

    def allocate(scope, name, owner):
        return files.acquire(scope, name, owner, 3600, 40960, 65536)

    first = allocate("one", "assistant", "active")
    global_volume = allocate("one", "global", "agent")
    other = allocate("two", "assistant", "neighbour")
    owners.add("active")
    files.mark_reset("one")
    files.reap(3600)
    assert (
        files.describe("one", 40960)["workspace_disk_reserved_bytes"]
        == QUOTA_MB * 2 * 1024**2
    )
    with pytest.raises(BoxSessionConflictError):
        allocate("one", "assistant", "again")
    files = start()
    owners.clear()
    files.reap(3600)
    assert not (files._slot(0) / first[1]).exists()
    assert (files._slot(1) / global_volume[1]).exists()
    assert (files._slot(2) / other[1]).exists()


@pytest.mark.skipif(os.name != "posix", reason="managed files require POSIX")
def test_reap_read_only_tree_after_release_without_following_links(
    volumes, monkeypatch
):
    from langbot_plugin.box import managed_files

    start, owners, now = volumes
    files = start()
    _, first, *_ = files.acquire("one", "assistant", "active", 60, 40960, 65536)
    _, second, *_ = files.acquire("two", "assistant", "other", 60, 40960, 65536)
    root, other = files._slot(0) / first, files._slot(1) / second
    directory = root / "readonly"
    directory.mkdir()
    note = directory / "note"
    note.write_text("expired")
    note.chmod(0o400)
    (other / "keep").write_text("neighbour")
    (directory / "link").symlink_to(other, target_is_directory=True)
    for path in (directory, root, other):
        path.chmod(0o500)

    def mode(path):
        return stat.S_IMODE(path.lstat().st_mode)

    remove = managed_files.shutil.rmtree

    def check_permissions(path):
        # Also exercise permission repair when the runner can bypass POSIX modes.
        assert path == root
        assert mode(root) == mode(directory) == 0o700
        assert mode(note) == 0o400
        remove(path)

    try:
        owners.update(("active", "other"))
        now[0] += 60
        files.reap(60)
        assert mode(root) == mode(directory) == 0o500
        owners.remove("active")
        with monkeypatch.context() as patch:
            patch.setattr(managed_files.shutil, "rmtree", check_permissions)
            start().reap(60)
        assert not root.exists()
        assert files.describe("one", 40960)["workspace_disk_reserved_bytes"] == 0
        assert mode(other) == 0o500
        assert (other / "keep").read_text() == "neighbour"
    finally:
        for path in (root, directory, other):
            if path.is_dir():
                path.chmod(0o700)


@pytest.mark.skipif(os.name != "posix", reason="managed files require POSIX")
def test_reap_rejects_replaced_root_and_keeps_reservation(volumes, tmp_path):
    start, _, now = volumes
    files = start()
    _, first, *_ = files.acquire("one", "assistant", "old", 60, 40960, 65536)
    root = files._slot(0) / first
    other = tmp_path / "unrelated"
    other.mkdir(mode=0o500)
    root.rmdir()
    root.symlink_to(other, target_is_directory=True)
    now[0] += 60
    files.reap(60)
    assert root.is_symlink()
    assert stat.S_IMODE(other.stat().st_mode) == 0o500
    with pytest.raises(BoxSessionConflictError, match="pending_cleanup"):
        start().acquire("one", "assistant", "new", 600, 40960, 65536)
    root.unlink()
    start().reap(600)
    assert files.describe("one", 40960)["workspace_disk_reserved_bytes"] == 0


@pytest.mark.skipif(os.name != "posix", reason="managed files require POSIX")
def test_reap_when_root_may_not_chmod_sandbox_files(volumes, monkeypatch):
    # Cloud drops every capability except DAC_OVERRIDE, so chmod on a tree owned
    # by the sandbox user fails while unlinking it is allowed.
    start, _, now = volumes
    files = start()
    _, first, *_ = files.acquire("one", "global", "old", 60, 40960, 65536)
    root = files._slot(0) / first
    (root / "cache").mkdir(mode=0o755)
    (root / "cache" / "note").write_text("expired")
    (root / "empty").mkdir(mode=0o500)

    def refuse(self, mode, **_):
        raise PermissionError(1, "Operation not permitted")

    now[0] += 60
    with monkeypatch.context() as patch:
        patch.setattr(type(root), "chmod", refuse)
        files.reap(60)
    assert not root.exists()
    assert files.describe("one", 40960)["workspace_disk_reserved_bytes"] == 0


def test_stuck_removal_is_reported_once(volumes, monkeypatch, caplog):
    from langbot_plugin.box import managed_files

    start, _, now = volumes
    files = start()
    files.acquire("one", "global", "old", 60, 40960, 65536)
    now[0] += 60

    def refuse(path):
        raise PermissionError(1, "Operation not permitted")

    # Other suites may stop propagation to the root logger.
    managed_files.logger.addHandler(caplog.handler)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(managed_files.shutil, "rmtree", refuse)
            files.reap(60)
            files.reap(60)
    finally:
        managed_files.logger.removeHandler(caplog.handler)
    reports = {r for r in caplog.records if "stays reserved" in r.getMessage()}
    assert len(reports) == 1
    assert "Operation not permitted" in reports.pop().getMessage()


def test_partial_ttl_failure_stays_fenced_across_restart(volumes, monkeypatch):
    from langbot_plugin.box import managed_files

    start, owners, now = volumes
    files = start()
    paths = []
    for name in ("busy", "blocked", "expired"):
        slot, directory, *_ = files.acquire("one", name, name, 60, 40960, 65536)
        paths.append(files._slot(int(slot.split("-")[-1])) / directory)
    owners.add("busy")
    now[0] += 60
    remove = managed_files.shutil.rmtree

    def fail_one(path):
        if path == paths[1]:
            raise PermissionError("busy mount")
        remove(path)

    with monkeypatch.context() as patch:
        patch.setattr(managed_files.shutil, "rmtree", fail_one)
        files.reap(60)
        assert [p.exists() for p in paths] == [True, True, False]
        # A longer TTL after restart cannot resurrect a partially deleted tree.
        with pytest.raises(BoxSessionConflictError, match="pending_cleanup"):
            start().acquire("one", "blocked", "replacement", 600, 40960, 65536)
    start().reap(600)
    assert [p.exists() for p in paths] == [True, False, False]


def test_reduced_limits_do_not_evict_unrelated_leases_or_overbook(volumes):
    start, _, _ = volumes
    files = start()
    for name in ("a", "b"):
        files.acquire("one", name, name, 60, 40960, 65536)
    with pytest.raises(BoxAdmissionError, match="workspace_disk_quota"):
        files.acquire("one", "new", "new", 60, QUOTA_MB, 65536)
    with pytest.raises(BoxAdmissionError, match="node_disk_quota"):
        files.acquire("two", "new", "new", 60, 40960, QUOTA_MB)
    assert (
        files.describe("one", 40960)["workspace_disk_reserved_bytes"]
        == 2 * QUOTA_MB * 1024**2
    )


@pytest.mark.parametrize("operation", ["stop_background_reaper", "shutdown"])
async def test_reaper_drains_before_returning_pool_ownership(
    volumes, tmp_path, monkeypatch, operation
):
    """Cancellation after unlink must not detach the pending lease deletion."""
    import asyncio
    import logging
    import threading

    from langbot_plugin.box import managed_files
    from langbot_plugin.box.backend import ManagedLifecycle
    from langbot_plugin.box.identity import BoxIdentity
    from langbot_plugin.box.runtime import BoxRuntime
    from .test_runtime import FakeBackend

    start, _, now = volumes
    files = start()
    _, directory, *_ = files.acquire("one", "assistant", "old", 60, 40960, 65536)
    expired = files._slot(0) / directory
    now[0] += 60

    logger = logging.getLogger("test.managed.reaper")
    runtime = BoxRuntime(
        logger,
        backends=[FakeBackend(logger)],
        data_dir=tmp_path / "runtime",
        session_ttl_sec=0.05,
    )
    runtime._managed_files = files
    runtime.file_ttl = 60
    monkeypatch.setattr(
        BoxRuntime, "_managed_policy", ManagedLifecycle(uses_file_pool=True)
    )
    successor = BoxIdentity(logger, runtime.instance_id, runtime._identity.data_dir)
    loop = asyncio.get_running_loop()
    unlinked, resume = asyncio.Event(), threading.Event()
    remove = managed_files.shutil.rmtree

    def pause_after_unlink(path, *args, **kwargs):
        remove(path, *args, **kwargs)
        if path == expired:
            loop.call_soon_threadsafe(unlinked.set)
            assert resume.wait(5)

    monkeypatch.setattr(managed_files.shutil, "rmtree", pause_after_unlink)
    await runtime.initialize()
    closing = None
    try:
        await asyncio.wait_for(unlinked.wait(), 3)
        closing = asyncio.create_task(getattr(runtime, operation)())
        done, _ = await asyncio.wait({closing}, timeout=0.1)
        assert not done, "cleanup still owns the slot until its lease deletion commits"
        with pytest.raises(RuntimeError, match="already in use"):
            successor.acquire()
    finally:
        resume.set()
        successor.release()
        if closing is not None:
            await asyncio.wait_for(closing, 5)
        await runtime.stop_background_reaper()
        await runtime.shutdown()

    assert files.describe("one", 40960)["workspace_disk_reserved_bytes"] == 0


def test_failed_eviction_keeps_the_slot_until_retry(volumes, monkeypatch):
    from langbot_plugin.box import managed_files

    start, _, _ = volumes
    files = start()
    slot, directory, *_ = files.acquire("one", "old", "old", 60, QUOTA_MB, QUOTA_MB)
    with monkeypatch.context() as patch:

        def deny(path):
            raise PermissionError(path)

        patch.setattr(managed_files.shutil, "rmtree", deny)
        with pytest.raises(BoxAdmissionError, match="workspace_disk_quota"):
            files.acquire("one", "new", "new", 60, QUOTA_MB, QUOTA_MB)
        assert (files._slot(0) / directory).exists()
        with pytest.raises(BoxSessionConflictError, match="pending_cleanup"):
            files.acquire("one", "old", "late", 60, QUOTA_MB, QUOTA_MB)
    fresh = start().acquire("one", "new", "new", 60, QUOTA_MB, QUOTA_MB)
    assert fresh[0] == slot and fresh[1] != directory


async def test_pool_touch_reset_and_stale_cleanup(volumes):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from langbot_plugin.box.backend import ManagedLifecycle
    from langbot_plugin.box.errors import BoxValidationError
    from langbot_plugin.box.runtime_files import RuntimeFiles
    from langbot_plugin.box.tenancy import box_namespace, namespace_session_id
    from langbot_plugin.entities.io.context import ActionContext

    start, _, now = volumes
    pool = start()
    context = ActionContext(
        instance_uuid="test", workspace_uuid="one", placement_generation=1
    )
    scope = box_namespace(context)
    policy = ManagedLifecycle(uses_file_pool=True)

    async def delete(session_id, *, before_delete):
        assert session_id == namespace_session_id(context, "assistant")
        await before_delete()

    runtime = SimpleNamespace(
        require_sandbox_admission=AsyncMock(),
        _managed_files=pool,
        _managed_policy=policy,
        _can_cleanup_orphans=True,
        delete_session=delete,
        workspace_disk_mb=40960,
        file_ttl=60,
    )
    files = RuntimeFiles(runtime)
    session = SimpleNamespace(
        recovery_owner="old", backend=SimpleNamespace(managed_lifecycle=policy)
    )
    pool.acquire(scope, "assistant", "old", 60, 40960, 65536)
    now[0] += 55
    await files._touch_managed_files(session)
    now[0] += 10
    await files.reap_managed_files()
    assert pool.describe(scope, 40960)["exists"]
    assert not (await files.managed_assistant_files(context, reset=True))["exists"]
    runtime._can_cleanup_orphans = False
    pool.acquire(scope, "assistant", "new", 60, 40960, 65536)
    now[0] += 61
    with pytest.raises(BoxValidationError, match="managed_workspace_unavailable"):
        await files.reap_managed_files()
    assert pool.describe(scope, 40960)["exists"]
