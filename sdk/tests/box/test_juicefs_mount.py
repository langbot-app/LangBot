"""Automatic JuiceFS management without a running metadata service."""

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from langbot_plugin.box import juicefs_mount as mount
from langbot_plugin.box.errors import BoxSessionConflictError, BoxValidationError

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux JuiceFS mounts")
OWNER = "a" * 40
META = "postgres://probe@127.0.0.1:5432/db?sslmode=disable"
CONFIG = {
    "Format": {"UUID": "volume"},
    "Meta": {"Subdir": "", "Sid": 1},
    "Pid": 77,
    "PPid": 76,
}


@pytest.fixture
def manager(tmp_path, monkeypatch):
    root, admin = tmp_path / "node", tmp_path / "admin"
    root.mkdir(mode=0o700)
    admin.mkdir(mode=0o700)
    (admin / ".config").write_text(json.dumps(CONFIG))
    monkeypatch.setenv("LANGBOT_BOX_JUICEFS_ROOT", str(root))
    monkeypatch.setenv("LANGBOT_BOX_JUICEFS_ADMIN", str(admin))
    monkeypatch.setenv("LANGBOT_BOX_JUICEFS_BIN", sys.executable)
    monkeypatch.setenv("LANGBOT_BOX_JUICEFS_META_URL", META)
    monkeypatch.setenv("META_PASSWORD", "test-only")
    monkeypatch.setenv("LANGBOT_BOX_CONFIG", "private-control-state")
    monkeypatch.setattr(mount, "_check_mount", lambda path: 1)
    monkeypatch.setattr(mount, "_check_client", lambda path: None)
    monkeypatch.setattr(mount, "_counters", lambda path: (64 * 1024**2, 4000, 4096, 1))
    return mount.JuiceFSMountManager.from_env()


@pytest.fixture
def client(manager, monkeypatch):
    state = SimpleNamespace(mounted=False, calls=[], child=Mock(pid=76))
    state.child.poll.return_value = None
    path = manager.root / OWNER
    monkeypatch.setattr(Path, "is_mount", lambda p: p == path and state.mounted)

    def detach():
        state.mounted = False
        for name in (".config", ".langbot-owner", ".langbot-auto"):
            (path / name).unlink(missing_ok=True)

    def launch(cmd, **options):
        state.calls.append(cmd)
        assert "--subdir" in cmd and cmd[cmd.index("--subdir") + 1] == "/" + OWNER
        assert not options.get("shell")
        assert options["env"]["META_PASSWORD"] == "test-only"
        assert "test-only" not in " ".join(cmd)
        assert "LANGBOT_BOX_CONFIG" not in options["env"]
        assert cmd[cmd.index("--cache-size") + 1] == "0"
        assert all(
            x in cmd
            for x in ("--entry-cache=0s", "--dir-entry-cache=0s", "--attr-cache=0s")
        )
        for name in (".langbot-owner", ".langbot-auto"):
            (path / name).write_bytes((manager.admin / OWNER / name).read_bytes())
        (path / ".config").write_text(
            json.dumps({**CONFIG, "Meta": {"Subdir": "/" + OWNER, "Sid": 2}})
        )
        state.mounted = True
        return state.child

    def run(*cmd):
        state.calls.append(cmd)
        if cmd[1] == "status":
            return b'{"Setting":{"UUID":"volume"}}'
        if cmd[0] == "fusermount3":
            detach()
        return b""

    state.child.terminate.side_effect = detach
    monkeypatch.setattr(mount.subprocess, "Popen", launch)
    monkeypatch.setattr(manager, "_run", run)
    return state


def test_lifecycle_provisions_once_and_reads_sleeping_status(manager, client):
    assert not manager.exists(OWNER)
    assert not manager.has_files(OWNER)
    assert not manager.ensure(OWNER, 0, 4000, create=False)
    assert not client.calls
    assert manager.ensure(OWNER, 64, 4000)
    assert manager.exists(OWNER)
    assert not manager.has_files(OWNER)
    assert manager.ensure(OWNER, 64, 4000)
    assert len(client.calls) == 3
    assert client.calls[1][1:] == (
        "quota",
        "set",
        META,
        "--path",
        "/" + OWNER,
        "--capacity",
        "64M",
        "--inodes",
        "4000",
    )
    assert mount.JuiceFSMountManager.from_env().is_mounted(OWNER)
    (manager.admin / OWNER / "files").mkdir()
    manager.unmount(OWNER)
    assert not manager.is_mounted(OWNER)
    assert manager.has_files(OWNER)
    assert not (manager.root / OWNER).exists()
    assert not manager._record(OWNER).exists()
    assert manager.ensure(OWNER, 64, 4000, create=False)
    assert sum(c[1] == "quota" for c in client.calls) == 1


@pytest.mark.parametrize("has_files", [False, True])
def test_sleeping_status_checks_generation_without_claiming(manager, client, has_files):
    manager.ensure(OWNER, 64, 4000)
    manager.unmount(OWNER)
    directory = manager.admin / OWNER
    (directory / ".langbot-generation-2").touch()
    if has_files:
        (directory / "files").mkdir()
    with pytest.raises(BoxSessionConflictError, match="newer placement"):
        manager.has_files(OWNER, generation=1)
    assert manager.has_files(OWNER, generation=3) is has_files
    assert (directory / ".langbot-generation-2").exists()
    assert not (directory / ".langbot-generation-3").exists()
    assert not client.mounted


def test_active_writer_requires_proof_of_an_unused_fresh_client(manager, client):
    manager.ensure(OWNER, 64, 4000)
    marker = manager.root / OWNER / ".langbot-active"
    marker.touch()
    with pytest.raises(BoxSessionConflictError, match="active"):
        manager.unmount(OWNER)
    with pytest.raises(BoxSessionConflictError, match="active"):
        mount.JuiceFSMountManager.from_env().unmount(OWNER, created_here=True)
    client.child.pid = 999
    with pytest.raises(BoxSessionConflictError, match="active"):
        manager.unmount(OWNER, created_here=True)
    assert marker.exists() and client.mounted
    client.child.pid = 76
    # The marker belongs to a peer. Simulate its disappearance from the local
    # view on unmount without authorizing the manager to unlink it.
    path = manager.admin / OWNER / ".langbot-active"
    client.child.terminate.side_effect = lambda: marker.rename(path)
    manager.unmount(OWNER, created_here=True)
    assert path.exists() and not manager.is_mounted(OWNER)


def test_replaced_mount_or_node_record_cannot_be_adopted(manager, client):
    manager.ensure(OWNER, 64, 4000)
    with pytest.raises(BoxSessionConflictError, match="mounted"):
        manager.purge_cache(OWNER)
    manager._record(OWNER).write_text("stale")
    with pytest.raises(BoxSessionConflictError, match="not managed"):
        manager.unmount(OWNER)
    assert client.mounted
    manager._record(OWNER).unlink()
    with pytest.raises(BoxSessionConflictError, match="not managed"):
        manager.ensure(OWNER, 64, 4000)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "postgres://probe:secret@localhost/db",
        "redis://host/?password=secret",
        "postgres://[invalid",
        "file:///tmp/meta",
    ],
)
def test_metadata_credentials_must_not_appear_on_command_line(
    manager, monkeypatch, url
):
    monkeypatch.setenv("LANGBOT_BOX_JUICEFS_META_URL", url)
    with pytest.raises(BoxValidationError, match="credential-free") as error:
        mount.JuiceFSMountManager.from_env()
    assert "secret" not in str(error.value)


def test_invalid_configuration_and_owner_paths(manager, monkeypatch):
    for owner in ("..", "../victim", OWNER.upper(), ""):
        with pytest.raises(BoxValidationError, match="owner"):
            manager.ensure(owner, 64, 4000)
    monkeypatch.setenv("LANGBOT_BOX_JUICEFS_ROOT", str(manager.admin))
    with pytest.raises(BoxValidationError, match="separate"):
        mount.JuiceFSMountManager.from_env()
    monkeypatch.setenv("LANGBOT_BOX_JUICEFS_BIN", "relative")
    with pytest.raises(BoxValidationError, match="executable"):
        mount.JuiceFSMountManager.from_env()


def test_provision_rejects_unknown_owner_and_symlinks(manager, client):
    directory = manager.admin / OWNER
    directory.mkdir()
    (directory / ".langbot-owner").write_text(OWNER)
    with pytest.raises(BoxSessionConflictError, match="not provisioned"):
        manager.ensure(OWNER, 64, 4000)
    assert not client.calls
    (directory / ".langbot-auto").write_text("volume")
    (directory / "files").symlink_to(manager.root)
    with pytest.raises(BoxValidationError, match="workspace directory"):
        manager.has_files(OWNER)
    (manager.root / OWNER).symlink_to(directory)
    with pytest.raises(BoxValidationError, match="mount directory"):
        manager.purge_cache(OWNER)
    assert (directory / ".langbot-owner").read_text() == OWNER


def test_unknown_admin_or_mismatched_metadata_never_provisions(manager, monkeypatch):
    run = Mock(return_value=b'{"Setting":{"UUID":"other"}}')
    monkeypatch.setattr(manager, "_run", run)
    with pytest.raises(BoxValidationError, match="disagree"):
        manager.ensure(OWNER, 64, 4000)
    run.return_value = b"invalid"
    with pytest.raises(BoxValidationError, match="Cannot inspect"):
        manager.ensure(OWNER, 64, 4000)
    (manager.admin / ".config").write_text("{}")
    with pytest.raises(BoxValidationError, match="identity"):
        manager.ensure(OWNER, 64, 4000)
    assert not (manager.admin / OWNER).exists()


def test_quota_command_failure_is_private_and_retriable(manager, monkeypatch):
    call = Mock(
        side_effect=[
            SimpleNamespace(stdout=b'{"Setting":{"UUID":"volume"}}'),
            subprocess.CalledProcessError(1, "secret", stderr=b"secret"),
        ]
    )
    monkeypatch.setattr(subprocess, "run", call)
    with pytest.raises(BoxValidationError, match="command failed") as error:
        manager.ensure(OWNER, 64, 4000)
    assert "secret" not in str(error.value)
    assert not manager.exists(OWNER)


@pytest.mark.parametrize("name", [".langbot-auto", ".langbot-owner"])
def test_marker_open_failure_can_retry_first_use(manager, client, monkeypatch, name):
    directory = manager.admin / OWNER
    original = Path.open

    def fail_open(path, mode="r", *args, **kwargs):
        if path == directory / name and mode == "xb":
            raise OSError("marker unavailable")
        return original(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_open)
        with pytest.raises(OSError, match="marker unavailable"):
            manager.ensure(OWNER, 64, 4000)
    assert not directory.exists()
    assert not manager.exists(OWNER) and not manager.has_files(OWNER)
    assert not client.mounted
    assert manager.ensure(OWNER, 64, 4000)


@pytest.mark.parametrize("published", [False, True])
def test_failed_marker_write_preserves_a_visible_claim(
    manager, client, monkeypatch, published
):
    directory = manager.admin / OWNER
    original = Path.open

    @contextmanager
    def fail_write(path, mode="r", *args, **kwargs):
        with original(path, mode, *args, **kwargs) as stream:
            if path != directory / ".langbot-owner" or mode != "xb":
                yield stream
                return

            def write(data):
                stream.write(data if published else data[:2])
                stream.flush()
                if published:
                    assert manager.exists(OWNER)
                raise OSError("write failed")

            yield SimpleNamespace(fileno=stream.fileno, write=write)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_write)
        with pytest.raises(OSError, match="write failed"):
            manager.ensure(OWNER, 64, 4000)
    assert manager.exists(OWNER) is published
    assert manager.ensure(OWNER, 64, 4000)
    assert sum(cmd[1] == "quota" for cmd in client.calls) == (1 if published else 2)


def test_marker_failure_leaves_replaced_records_untouched(manager, client, monkeypatch):
    directory = manager.admin / OWNER
    original = Path.open

    def replace_record(path, mode="r", *args, **kwargs):
        if path == directory / ".langbot-owner" and mode == "xb":
            auto = directory / ".langbot-auto"
            auto.rename(manager.admin / "original")
            auto.write_text("replacement")
            raise OSError("write failed")
        return original(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", replace_record)
        with pytest.raises(OSError, match="write failed"):
            manager.ensure(OWNER, 64, 4000)
    assert (directory / ".langbot-auto").read_text() == "replacement"
    with pytest.raises(BoxSessionConflictError, match="not provisioned"):
        manager.ensure(OWNER, 64, 4000)
    assert not client.mounted


def test_effective_byte_and_inode_limits_must_match(manager, client):
    with pytest.raises(BoxValidationError, match="positive"):
        manager.ensure(OWNER, 0, 4000)
    assert not client.calls
    with pytest.raises(BoxValidationError, match="quotas"):
        manager.ensure(OWNER, 128, 4000)
    assert not client.mounted
    assert manager.ensure(OWNER, 64, 4000)
    with pytest.raises(BoxValidationError, match="quotas"):
        manager.ensure(OWNER, 64, 5000)


def test_failed_mount_is_fenced_and_stops_child(manager, client):
    client.child.pid = 999
    with pytest.raises(BoxSessionConflictError, match="Unexpected"):
        manager.ensure(OWNER, 64, 4000)
    assert not client.mounted
    client.child.terminate.assert_called_once()


def test_remote_and_node_directory_failures_preserve_unknown_data(manager, client):
    manager.unmount(OWNER)
    path = manager.root / OWNER
    path.mkdir()
    (path / "unmanaged").touch()
    with pytest.raises(BoxValidationError, match="empty"):
        manager.ensure(OWNER, 64, 4000)
    assert not client.calls
    assert (path / "unmanaged").is_file()
    directory = manager.admin / OWNER
    directory.symlink_to(path)
    with pytest.raises(BoxValidationError, match="owner directory"):
        manager.exists(OWNER)
    directory.unlink()
    directory.mkdir()
    (directory / ".langbot-auto").write_text("other")
    with pytest.raises(BoxSessionConflictError, match="not provisioned"):
        manager.has_files(OWNER)
    (directory / ".langbot-auto").unlink()
    (directory / ".langbot-auto").mkdir()
    with pytest.raises(BoxValidationError, match="management record"):
        manager.exists(OWNER)


def test_unexpected_volume_or_mount_replacement_during_use(manager, client):
    manager.ensure(OWNER, 64, 4000)
    (manager.admin / OWNER).rename(manager.admin / "old")
    with pytest.raises(BoxSessionConflictError, match="disappeared"):
        manager.ensure(OWNER, 64, 4000)
    (manager.root / OWNER / ".config").write_text(json.dumps(CONFIG))
    with pytest.raises(BoxValidationError, match="identity"):
        manager.unmount(OWNER)
    assert client.mounted


def test_client_start_error_and_early_exit_do_not_leak_command_arguments(
    manager, client, monkeypatch
):
    launch = Mock(side_effect=[OSError("sensitive"), Mock(pid=76)])
    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(BoxValidationError, match="Could not start") as err:
        manager.ensure(OWNER, 64, 4000)
    assert "sensitive" not in str(err.value)
    with pytest.raises(BoxValidationError, match="mount failed"):
        manager.ensure(OWNER, 64, 4000)
    assert not manager.is_mounted(OWNER)
    assert not manager._children


def test_stuck_client_is_reaped_after_timeout(manager, client, monkeypatch):
    launch = Mock(return_value=client.child)
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(
        mount,
        "time",
        SimpleNamespace(monotonic=Mock(side_effect=[0, 1, 31]), sleep=Mock()),
    )
    client.child.wait.side_effect = [subprocess.TimeoutExpired("test", 10), 0]
    with pytest.raises(BoxValidationError, match="timed out"):
        manager.ensure(OWNER, 64, 4000)
    client.child.kill.assert_called_once()
    assert not manager._children


def test_mount_disappears_before_admission(manager, client, monkeypatch):
    monkeypatch.setattr(manager, "is_mounted", Mock(return_value=False))
    with pytest.raises(BoxValidationError, match="disappeared"):
        manager.ensure(OWNER, 64, 4000)
    assert not client.mounted


def test_conflicting_initialization_never_removes_another_owners_data(
    manager, monkeypatch
):
    directory = manager.admin / OWNER

    def race(*command):
        if command[1] == "status":
            directory.mkdir()
            return b'{"Setting":{"UUID":"volume"}}'

    monkeypatch.setattr(manager, "_run", race)
    with pytest.raises(BoxSessionConflictError, match="Concurrent"):
        manager.ensure(OWNER, 64, 4000)
    assert directory.is_dir()
    directory.rmdir()

    def failed_quota(*command):
        if command[1] == "status":
            return b'{"Setting":{"UUID":"volume"}}'
        (directory / "unmanaged").touch()
        raise BoxValidationError("quota error")

    monkeypatch.setattr(manager, "_run", failed_quota)
    with pytest.raises(BoxValidationError, match="quota error"):
        manager.ensure(OWNER, 64, 4000)
    assert (directory / "unmanaged").exists()


@pytest.mark.parametrize("outcome", ["transient", "persistent", "writer", "denied"])
def test_unmount_retries_only_transient_busy(manager, client, monkeypatch, outcome):
    manager.ensure(OWNER, 64, 4000)
    detach = manager._run
    monkeypatch.delattr(manager, "_run")
    attempts = []

    def unmount(cmd, **options):
        assert cmd == ("fusermount3", "-u", str(manager.root / OWNER))
        assert options["env"]["LC_ALL"] == "C"
        attempts.append(cmd)
        if outcome == "transient" and len(attempts) == 2:
            return SimpleNamespace(stdout=detach(*cmd))
        if outcome == "writer":
            (manager.root / OWNER / ".langbot-active").touch()
        error = (
            b"Permission denied" if outcome == "denied" else b"Device or resource busy"
        )
        raise subprocess.CalledProcessError(1, cmd, stderr=b"private: " + error + b"\n")

    monkeypatch.setattr(subprocess, "run", unmount)
    monkeypatch.setattr(mount.time, "sleep", lambda seconds: None)
    if outcome == "transient":
        manager.unmount(OWNER)
        assert len(attempts) == 2 and not client.mounted
        assert not manager._record(OWNER).exists()
    else:
        error = BoxSessionConflictError if outcome == "writer" else BoxValidationError
        with pytest.raises(error) as failure:
            manager.unmount(OWNER)
        assert "private" not in str(failure.value)
        assert len(attempts) == (4 if outcome == "persistent" else 1)
        assert client.mounted and manager._record(OWNER).exists()
        client.child.terminate.assert_not_called()


def test_unmount_command_never_inherits_metadata_password(manager, monkeypatch):
    run = Mock(return_value=SimpleNamespace(stdout=b""))
    monkeypatch.setattr(subprocess, "run", run)
    manager._run("fusermount3", "-u", str(manager.root / OWNER))
    assert "META_PASSWORD" not in run.call_args.kwargs["env"]
    assert run.call_args.kwargs["timeout"] > 0
