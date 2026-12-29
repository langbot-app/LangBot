"""Native storage uses the same owner, session and placement fences as Box."""

import logging
import os
from pathlib import Path
import sys

import pytest

from langbot_plugin.box import layerfs_workspace as storage
from langbot_plugin.box.errors import (
    BoxError,
    BoxSessionConflictError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.workspace_storage import (
    LocalWorkspace,
    require_unambiguous_owner,
    workspace_provider,
)
from .test_durable_workspace import context, spec, stop
from .test_runtime import FakeBackend

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="LayerFS host mounts require Linux"
)
CONFIG = {
    "backend": "docker",
    "workspace_storage": {"provider": "layerfs"},
    "assistant_workspace_checkpoints": True,
}


class FakeCLI:
    """Preserve files on disk, but let tests interrupt every teardown phase."""

    def __init__(self, binary, home):
        self.home = home
        self.mountpoint = None
        self.events = []
        self.fail = None

    def initialize(self, *, create=True):
        ready = self.home / "ready"
        if create:
            ready.touch(exist_ok=False)
        elif not ready.is_file():
            raise BoxError("missing store")

    def mount(self, branch):
        self.events.append(("mount", branch))
        self.mountpoint = self.home / "mount"
        self.mountpoint.mkdir(exist_ok=True)
        if self.fail == "mount":
            raise BoxError("unknown mount result")
        return self.mountpoint

    def stop_idle(self):
        assert self.mountpoint is None

    def dirty(self):
        return bool(list(self.mountpoint.iterdir())) and "commit" not in self.events

    def commit(self):
        if self.fail == "commit":
            raise BoxError("commit interrupted")
        self.events.append("commit")
        return "saved"

    def unmount(self, *, discard=False):
        if self.fail == "unmount":
            raise BoxError("unmount interrupted")
        self.events.append("discard" if discard else "unmount")
        self.mountpoint = None


def owner(tmp_path, generation=1):
    return storage.LayerFSWorkspace.for_owner(
        tmp_path / ("a" * 40), generation, locked=True, checkpoints=True
    )


@pytest.fixture
def simulated(tmp_path, monkeypatch):
    monkeypatch.delenv("LANGBOT_BOX_CONFIG", raising=False)
    monkeypatch.delenv("LANGBOT_BOX_LAYERFS_VIEW", raising=False)
    monkeypatch.setenv("LANGBOT_BOX_LAYERFS_BIN", sys.executable)
    monkeypatch.setattr(storage, "LayerFSCLI", FakeCLI)
    return owner(tmp_path)


def test_require_explicit_provider_and_runtime_owned_binary(monkeypatch, simulated):
    assert workspace_provider({}) is LocalWorkspace
    provider = workspace_provider(CONFIG)
    assert provider is storage.LayerFSWorkspace
    assert "layerfs_workspace" in provider.features()
    assert "fork" in provider.version_actions
    provider.validate_runtime(CONFIG)
    for backend in ("host", "e2b", "opensandbox"):
        with pytest.raises(ValueError, match="self-hosted"):
            provider.validate_runtime({**CONFIG, "backend": backend})
    with pytest.raises(ValueError, match="self-hosted"):
        provider.validate_runtime({**CONFIG, "admission": {"required": True}})
    monkeypatch.setenv("LANGBOT_BOX_LAYERFS_BIN", "layerfs")
    with pytest.raises(BoxValidationError, match="absolute path"):
        provider.validate_runtime(CONFIG)
    with pytest.raises(ValueError, match="only provider"):
        workspace_provider(
            {"workspace_storage": {"provider": "layerfs", "home": "/tmp"}}
        )


def test_release_commits_then_unmounts_and_only_reset_deletes(simulated, tmp_path):
    volume = simulated
    assert volume.describe(100) == {} and not volume.root.exists()
    path, dev, inode = volume.acquire(1, 100)
    assert (dev, inode) == (os.stat(path).st_dev, os.stat(path).st_ino)
    assert Path(path).is_relative_to(volume.root)
    stamp = volume.version_stamp.read_text()
    (Path(path) / "keep").write_bytes(b"abc")
    assert volume.usage(1, 100) == (3, 1)
    with pytest.raises(BoxSessionConflictError, match="busy"):
        owner(tmp_path, 2).acquire(1, 100)
    volume.close()
    assert volume.cli.events == [("mount", "main"), "commit", "unmount"]
    assert volume.version_stamp.read_text() != stamp
    with pytest.raises(BoxSessionConflictError, match="LayerFS"):
        require_unambiguous_owner(tmp_path / ("a" * 40), LocalWorkspace)
    volume2 = owner(tmp_path, 2)
    assert volume2.describe(100)["exists"]
    assert volume2.cli.events == []
    path = Path(volume2.acquire(1, 100)[0])
    assert (path / "keep").read_bytes() == b"abc"
    volume2.close()
    with pytest.raises(BoxSessionConflictError, match="Stale"):
        volume.reset()
    volume2.reset()
    assert not volume.root.exists()
    with pytest.raises(BoxSessionConflictError, match="Stale"):
        volume.acquire(1, 100)


@pytest.mark.parametrize("phase", ["commit", "unmount"])
def test_retry_failed_close_retains_writer_and_bytes(simulated, tmp_path, phase):
    file = Path(simulated.acquire(1, 100)[0]) / "draft"
    file.write_text("unfinished")
    simulated.cli.fail = phase
    with pytest.raises(BoxError, match="interrupted"):
        simulated.close()
    assert file.read_text() == "unfinished"
    with pytest.raises(BoxSessionConflictError, match="busy"):
        owner(tmp_path, 2).reset()
    simulated.cli.fail = None
    simulated.close()
    assert simulated.cli.events.count("commit") == 1
    assert simulated.cli.events[-1] == "unmount"


@pytest.mark.parametrize("failed_mount", [True, False])
def test_unknown_writer_fences_takeover(simulated, tmp_path, failed_mount):
    if failed_mount:
        simulated.cli.fail = "mount"
        with pytest.raises(BoxError, match="unknown mount"):
            simulated.acquire(1, 100)
    else:
        simulated.acquire(1, 100)
        simulated.close(stopped=False)
    other = owner(tmp_path, 2)
    for operation in (other.reset, lambda: other.acquire(1, 100)):
        with pytest.raises(BoxSessionConflictError, match="unresolved writer"):
            operation()
    assert "unmount" not in simulated.cli.events


def test_quota_and_mount_identity(simulated):
    path = Path(simulated.acquire(1, 1)[0])
    file = path / "oversize"
    file.write_bytes(b"x" * (1024**2 + 1))
    with pytest.raises(BoxValidationError, match="quota"):
        simulated.close()
    file.write_bytes(b"x")
    (path / "extra").touch()
    with pytest.raises(BoxValidationError, match="quota"):
        simulated.usage(1, 1)
    path.rename(path.with_name("before"))
    path.mkdir()
    with pytest.raises(BoxSessionConflictError, match="mount changed"):
        simulated.usage(1, 1)
    simulated.close(stopped=False)


def test_staged_operations_and_mount_share_entry_limit(
    simulated, monkeypatch, tmp_path
):
    monkeypatch.setenv("LANGBOT_BOX_LAYERFS_VIEW", "staged")
    monkeypatch.setattr(storage, "MAX_ENTRIES", 1)
    volume = owner(tmp_path)
    cli = volume.cli
    commit = "f" * 66
    monkeypatch.setattr(cli, "branches", lambda: {"main": commit}, raising=False)
    monkeypatch.setattr(cli, "history", lambda branch: [commit], raising=False)
    monkeypatch.setattr(
        cli, "tree", lambda version: [{"path": "note", "kind": "file"}], raising=False
    )
    monkeypatch.setattr(cli, "size", lambda version: 1, raising=False)
    state = volume.operate({"action": "list"}, quota_mb=1, max_entries=100)
    with pytest.raises(BoxValidationError, match="quota"):
        volume.operate(
            {
                "action": "write",
                "expected_revision": state["revision"],
                "path": "extra",
                "content_base64": "eA==",
            },
            quota_mb=1,
            max_entries=100,
        )
    assert volume.operate({"action": "list"}, quota_mb=1, max_entries=100) == state
    path = Path(volume.acquire(1, 100)[0])
    (path / "first").touch()
    assert volume.usage(1, 100) == (0, 1)
    (path / "extra").touch()
    with pytest.raises(BoxValidationError, match="quota"):
        volume.usage(1, 100)
    volume.discard()


def test_reject_missing_store_instead_of_recreating_it(simulated, tmp_path):
    simulated.acquire(1, 1)
    simulated.close()
    (simulated.root / "home" / "ready").unlink()
    with pytest.raises(BoxError, match="missing store"):
        owner(tmp_path).acquire(1, 1)


@pytest.mark.parametrize("step", ["create", "init", "fork"])
def test_interrupted_initialization_is_not_published(
    simulated, tmp_path, monkeypatch, step
):
    from langbot_plugin.box.layerfs_cli import LayerFSCLI

    def interrupt(self, *args):
        if args[1] == step:
            raise BoxError("initialization interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "LayerFSCLI", LayerFSCLI)
        patch.setattr(LayerFSCLI, "_call", interrupt)
        with pytest.raises(BoxError, match="interrupted"):
            owner(tmp_path, 2).acquire(1, 10)
    assert not simulated.root.exists()
    with pytest.raises(BoxSessionConflictError, match="Stale"):
        simulated.acquire(1, 10)
    retry = owner(tmp_path, 2)
    retry.acquire(1, 10)
    assert retry.branch == "main"
    retry.close()
    retry.reset()


@pytest.mark.parametrize("suffix", ["", ".opensandbox", ".docker-start"])
def test_no_implicit_migration(tmp_path, simulated, suffix):
    (tmp_path / ("a" * 40 + suffix)).touch()
    with pytest.raises(BoxSessionConflictError, match="Migrate"):
        owner(tmp_path)


async def test_runtime_native_commands_and_explicit_reset(
    simulated, tmp_path, monkeypatch
):
    log = logging.getLogger(__name__)
    backend = FakeBackend(log, name="docker")
    runtime = BoxRuntime(log, backends=[backend], data_dir=tmp_path / "box")
    runtime.init(CONFIG)
    await runtime.initialize()
    ctx = context()
    request = spec(ctx, workspace_quota_mb=1)
    operation = {"action": "list"}
    native = BoxSpec(session_id="assistant", durable_workspace="assistant")
    monkeypatch.setattr(storage, "operate", lambda v, op: {"branch": v.branch})
    try:
        assert await runtime.workspace_operation(native, ctx, operation) == {
            "branch": "main"
        }
        assert backend.started_sessions == 0
        await runtime.create_session(request, ctx)
        with pytest.raises(BoxSessionConflictError, match="sleep"):
            await runtime.workspace_operation(native, ctx, operation)
        volume = runtime._sessions[request.session_id].volume
        assert not await runtime.delete_durable_workspace(
            request, ctx, only_if_asleep=True
        )
        assert await runtime.delete_durable_workspace(request, ctx)
        assert backend.stopped_sessions == 1
        assert volume.cli.events[-1] == "discard"
        assert not volume.root.exists()
    finally:
        await stop(runtime)


@pytest.mark.skipif(
    os.environ.get("LANGBOT_BOX_LAYERFS_TEST") != "1",
    reason="set LANGBOT_BOX_LAYERFS_TEST=1 and LANGBOT_BOX_LAYERFS_BIN for real Linux FUSE",
)
def test_real_layerfs_handoff(tmp_path):
    volume = owner(tmp_path)
    before = volume.operate({"action": "list"}, quota_mb=1, max_entries=100)
    path = Path(volume.acquire(1, 100)[0])
    assert path.is_mount()
    (path / "notes.txt").write_text("saved after stop")
    volume.close()
    moved = owner(tmp_path, generation=2)
    after = moved.operate({"action": "list"}, quota_mb=1, max_entries=100)
    assert before["revision"] != after["revision"]
    path = Path(moved.acquire(1, 100)[0])
    assert (path / "notes.txt").read_text() == "saved after stop"
    moved.close()
    moved.reset()
    assert not moved.root.exists()


def test_reset_retries_only_after_partial_purge(simulated, tmp_path, monkeypatch):
    simulated.acquire(1, 10)
    simulated.close()

    def fail(root):
        (root / "stamp").unlink()
        raise OSError("interrupted deletion")

    with monkeypatch.context() as patch:
        patch.setattr(storage.shutil, "rmtree", fail)
        with pytest.raises(OSError, match="interrupted deletion"):
            simulated.reset()
    with pytest.raises(BoxSessionConflictError):
        owner(tmp_path).acquire(1, 10)
    owner(tmp_path).reset()
    assert not simulated.root.exists()


def test_missing_owner_never_auto_provisions_a_new_project(simulated, tmp_path):
    simulated.acquire(1, 10)
    simulated.close()
    simulated.root.rename(tmp_path / "detached")
    with pytest.raises(BoxSessionConflictError, match="store is missing"):
        owner(tmp_path).acquire(1, 10)


async def test_failed_start_locks_volume_until_writer_confirmed_stopped(
    simulated, tmp_path, monkeypatch
):
    from langbot_plugin.box.start_recovery import StartProbeResult

    log = logging.getLogger(__name__)
    backend = FakeBackend(log, name="docker")
    runtime = BoxRuntime(log, backends=[backend], data_dir=tmp_path / "runtime")
    runtime.init(CONFIG)
    await runtime.initialize()
    ctx = context()
    request = spec(ctx, workspace_quota_mb=1)

    async def ambiguous_launch(bound, owner):
        assert bound._workspace_bind_identity is not None
        bound._workspace_start_pending = True
        raise BoxError("lost launch receipt")

    monkeypatch.setattr(backend, "start_durable_session", ambiguous_launch)
    try:
        with pytest.raises(BoxError, match="lost launch receipt"):
            await runtime.create_session(request, ctx)
        attempt = runtime._failed_start_workspaces[request.session_id]
        volume = attempt.volume
        assert volume.cli.mountpoint is not None
        assert (await runtime.get_capacity(ctx))["used"] == 1
        with pytest.raises(BoxSessionConflictError, match="busy"):
            await runtime.delete_durable_workspace(request, ctx)
        backend.probe_result = StartProbeResult.STOPPED
        attempt.next_probe_at = 0
        await runtime._reconcile_failed_starts()
        assert volume.cli.mountpoint is None and volume.root.exists()
        assert (await runtime.get_capacity(ctx))["used"] == 0
    finally:
        await stop(runtime)


def test_staged_delta_does_not_follow_links_and_preserves_failed_work(
    simulated, monkeypatch, tmp_path
):
    monkeypatch.setenv("LANGBOT_BOX_LAYERFS_VIEW", "staged")
    volume = owner(tmp_path)
    view = Path(volume.acquire(1, 100)[0])
    assert view != volume.cli.mountpoint
    (view / "dir").mkdir()
    (view / "dir" / "data").write_bytes(b"first")
    (view / "bad").symlink_to("../outside")
    with pytest.raises(ValueError, match="link"):
        volume.close()
    assert view.exists() and volume._marker.exists()
    assert not (volume.cli.mountpoint / "dir").exists()
    (view / "bad").unlink()
    volume.close()
    assert not view.exists()
    other = owner(tmp_path)
    view = Path(other.acquire(1, 100)[0])
    assert (view / "dir" / "data").read_bytes() == b"first"
    (view / "dir" / "data").unlink()
    (view / "dir").rmdir()
    (view / "dir").write_bytes(b"second")
    backing = other.cli.mountpoint
    other.close()
    assert (backing / "dir").read_bytes() == b"second"


def test_staged_large_file_round_trip_within_quota(simulated, monkeypatch, tmp_path):
    from langbot_plugin.box.workspace_checkpoint import MAX_CHECKPOINT_BYTES

    monkeypatch.setenv("LANGBOT_BOX_LAYERFS_VIEW", "staged")
    volume = owner(tmp_path)
    path = Path(volume.acquire(128, 10)[0]) / "large"
    with path.open("wb") as file:
        file.seek(MAX_CHECKPOINT_BYTES)
        file.write(b"tail")
    volume.close()
    recovered = owner(tmp_path)
    view = Path(recovered.acquire(128, 10)[0])
    with (view / "large").open("rb") as file:
        file.seek(MAX_CHECKPOINT_BYTES)
        assert file.read() == b"tail"
    recovered.close()


def test_reset_waits_for_daemon_before_removing_home(simulated, monkeypatch):
    simulated.acquire(1, 100)
    simulated.close()

    def busy():
        raise BoxError("still running")

    with monkeypatch.context() as patch:
        patch.setattr(simulated.cli, "stop_idle", busy)
        with pytest.raises(BoxError, match="still running"):
            simulated.reset()
    assert simulated.root.exists()
    simulated.reset()
    assert not simulated.root.exists()


def test_failed_staging_keeps_original_and_releases_unexposed_writer(
    simulated, monkeypatch, tmp_path
):
    base = Path(simulated.acquire(1, 10)[0])
    (base / "note").write_text("first version")
    simulated.close()
    monkeypatch.setenv("LANGBOT_BOX_LAYERFS_VIEW", "staged")
    candidate = owner(tmp_path)
    with pytest.raises(ValueError, match="entry limit"):
        candidate.acquire(1, 0)
    assert not candidate._marker.exists()
    assert not (candidate.root / "view").exists()
    assert (base / "note").read_text() == "first version"
    recovered = owner(tmp_path)
    view = Path(recovered.acquire(1, 10)[0])
    assert (view / "note").read_text() == "first version"
    assert recovered.describe(10)["entries"] == 1
    recovered.close()
