"""Operator-selected LayerFS Stores for self-hosted Linux Box.

Each durable owner has a separate home and SQLite Store. Only its FUSE
checkout enters a guest. The writer marker survives an unconfirmed stop.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import uuid

from .errors import BoxSessionConflictError, BoxValidationError
from .file_io import workspace_usage
from .workspace_checkpoint import (
    MAX_ENTRIES,
    directory_manifest,
    remove_private_tree,
    stream_stopped_file,
)
from .layerfs_cli import LayerFSCLI
from .layerfs_versions import VERSION_ACTIONS, operate
from .workspace_storage import MountedWorkspace


def _binary() -> Path:
    path = Path(os.environ.get("LANGBOT_BOX_LAYERFS_BIN", ""))
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise BoxValidationError(
            "Set LANGBOT_BOX_LAYERFS_BIN to an executable absolute path"
        )
    return path


def _replace(path: Path, value: str) -> None:
    temporary = path.with_name(uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="ascii") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _directory(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise BoxValidationError("LayerFS requires private Runtime-owned directories")


class LayerFSWorkspace(MountedWorkspace):
    provider = "layerfs"
    label = "LayerFS"
    feature = "layerfs_workspace"
    sdk_flag = "supports_workspace_operations"
    store_suffix = ".layerfs"
    owns_reset = True
    retain_start_handle = True
    version_actions = VERSION_ACTIONS

    @classmethod
    def validate_runtime(cls, config: dict) -> None:
        super().validate_runtime(config)
        if os.environ.get("LANGBOT_BOX_LAYERFS_VIEW", "mount") not in (
            "mount",
            "staged",
        ):
            raise ValueError("Invalid LayerFS view mode")
        _binary()

    @classmethod
    def for_owner(
        cls, local_path: Path, generation: int, *, locked: bool, checkpoints: bool
    ) -> LayerFSWorkspace:
        if not locked or not re.fullmatch("[0-9a-f]{40}", local_path.name):
            raise BoxValidationError(
                "LayerFS requires a locked Runtime and durable owner"
            )
        parent = local_path.parent
        if not parent.resolve().is_relative_to(parent.parent.resolve()):
            raise BoxValidationError("LayerFS owner escapes the Runtime data directory")
        if any(
            os.path.lexists(local_path.with_suffix(suffix))
            for suffix in ("", ".docker-start", ".opensandbox", ".checkpoint-activity")
        ):
            raise BoxSessionConflictError(
                "Migrate the existing workspace before selecting LayerFS"
            )
        return cls(local_path.with_suffix(cls.store_suffix), generation)

    def __init__(self, root: Path, generation: int):
        self.root = root
        self.generation = generation
        self.cli = LayerFSCLI(_binary(), root / "home")
        self.version_stamp = root / "stamp"
        self._marker = root / "active"
        self._placement = root.with_suffix(".layerfs-generation")
        self._active: tuple[int, int] | None = None
        self._lock: int | None = None
        self._identity: tuple[str, int, int] | None = None
        self._staged = os.environ.get("LANGBOT_BOX_LAYERFS_VIEW", "mount") == "staged"
        self._mount_identity: tuple[int, int] | None = None
        self.quota_mb = 0
        self.max_entries = 0

    @property
    def branch(self) -> str:
        return (self.root / "branch").read_text(encoding="ascii")

    def set_branch(self, name: str) -> None:
        _replace(self.root / "branch", name)

    def advance_stamp(self) -> None:
        _replace(self.version_stamp, uuid.uuid4().hex)

    def _lock_store(self, *, reset: bool = False) -> None:
        import fcntl

        if self._lock is not None:
            raise BoxSessionConflictError("LayerFS writer already claimed")
        self.root.parent.mkdir(parents=True, exist_ok=True)
        # Keep the exclusion lock and the high-water mark across explicit resets.
        lock = self.root.with_suffix(".layerfs-lock")
        fd = os.open(
            lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
                raise BoxValidationError("Invalid LayerFS lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise BoxSessionConflictError("LayerFS workspace is busy") from exc
            self._check_generation(reset=reset)
            if os.path.lexists(self.root):
                _directory(self.root)
            if os.path.lexists(self._marker):
                raise BoxSessionConflictError(
                    "LayerFS has an unresolved writer; verify the mount and recover its changes"
                )
            if self.root.exists() and not reset:
                self._record("present")
        except BaseException:
            os.close(fd)
            raise
        self._lock = fd

    def _record(self, state: str) -> None:
        value = f"{self.generation}:{state}"
        if (
            not self._placement.exists()
            or self._placement.read_text(encoding="ascii") != value
        ):
            _replace(self._placement, value)

    def _check_generation(self, *, reset: bool = False) -> None:
        if os.path.lexists(self._placement):
            value, _, state = self._placement.read_text(encoding="ascii").partition(":")
            if not value.isdigit() or int(value) > self.generation:
                raise BoxSessionConflictError("Stale LayerFS placement")
            if reset and state == "deleting":
                return
            if state not in ("present", "reset") or (
                state == "present" and not os.path.lexists(self.root)
            ):
                raise BoxSessionConflictError("Expected LayerFS store is missing")

    def _unlock(self) -> None:
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    def _entry_limit(self, max_entries: int) -> int:
        # A direct edit must not create a tree the next staged mount rejects.
        return min(max_entries, MAX_ENTRIES) if self._staged else max_entries

    def _prepare(self, quota_mb: int, max_entries: int) -> None:
        self.quota_mb = quota_mb
        self.max_entries = self._entry_limit(max_entries)
        if not self.root.exists():
            # Publish only a complete, never-mounted Store. A failed CLI command
            # cannot strand an incomplete project at the owner's durable path.
            self._record("reset")
            with tempfile.TemporaryDirectory(dir=self.root.parent) as tmp:
                fresh = LayerFSWorkspace(Path(tmp) / "project", self.generation)
                fresh.root.mkdir(mode=0o700)
                (fresh.root / "home").mkdir(mode=0o700)
                fresh.cli.initialize()
                fresh.advance_stamp()
                fresh.set_branch("main")
                fresh.root.rename(self.root)
            self._record("present")
        else:
            _directory(self.root / "home")
            if not self.version_stamp.is_file() or not self.branch:
                raise BoxSessionConflictError("Incomplete LayerFS initialization")
            self.cli.initialize(create=False)

    def operate(self, request: dict, *, quota_mb: int, max_entries: int) -> dict:
        self._lock_store()
        try:
            self._prepare(quota_mb, max_entries)
            return operate(self, request)
        finally:
            self._unlock()

    def acquire(self, quota_mb: int, max_entries: int) -> tuple[str, int, int]:
        self._lock_store()
        try:
            self._prepare(quota_mb, max_entries)
            with self._marker.open("x") as marker:
                info = os.fstat(marker.fileno())
                self._active = (info.st_dev, info.st_ino)
            path = self.cli.mount(self.branch)
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or any(c in str(path) for c in ":,"):
                raise BoxValidationError("Invalid LayerFS mount")
            self._mount_identity = info.st_dev, info.st_ino
            if self._staged:
                view = self.root / "view"
                view.mkdir(mode=0o700)
                try:
                    self._sync_stopped(path, view)
                except BaseException:
                    # This copy has never been writable by a guest.
                    self.cli.unmount()
                    remove_private_tree(view)
                    self._finish(discard=False)
                    raise
                path = view
                info = path.lstat()
            self._identity = str(path), info.st_dev, info.st_ino
            try:
                self.usage(quota_mb, max_entries)
            except BoxValidationError:
                # This mount has not been handed off. A lowered quota may require
                # switching to a smaller branch before it can be opened again.
                self._finish(discard=False)
                raise
            return self._identity
        except BaseException:
            # An uncertain mount may still be live. Its marker excludes successors.
            self._unlock()
            raise

    def _sync_stopped(self, source: Path, target: Path) -> None:
        """Copy a bounded, verified delta. Both roots are private and strictly quiescent."""
        quota = self.quota_mb * 1024**2 if self.quota_mb else 1 << 63

        def manifest(root):
            return {
                e["path"]: e for e in directory_manifest(root, quota, self.max_entries)
            }

        wanted, current = manifest(source), manifest(target)
        if wanted == current:
            return
        # Unlink changed leaves before directories. Never open a destination
        # symlink, including one replaced by a directory in the source.
        for name in sorted(current, key=lambda n: n.count("/"), reverse=True):
            old, new = current[name], wanted.get(name)
            if old == new:
                continue
            if old["kind"] == "directory":
                if not new or new["kind"] != "directory":
                    (target / name).rmdir()
            else:
                (target / name).unlink()
        for name, entry in wanted.items():
            if entry == current.get(name):
                continue
            path = target / name
            if entry["kind"] == "directory":
                path.mkdir(exist_ok=True, mode=0o700)
            elif entry["kind"] == "link":
                path.symlink_to(entry["target"])
            else:
                with path.open("xb") as out:
                    stream_stopped_file(source, name, entry["size"], out.write)
                path.chmod(entry["mode"])
        for name, entry in reversed(wanted.items()):
            if entry["kind"] == "directory" and entry != current.get(name):
                (target / name).chmod(entry["mode"])
        if wanted != manifest(target):
            raise BoxSessionConflictError("LayerFS staged project verification failed")

    def _check_marker(self) -> None:
        info = self._marker.lstat()
        if self._lock is None or self._active != (info.st_dev, info.st_ino):
            raise BoxSessionConflictError("LayerFS session marker was replaced")

    def usage(self, quota_mb: int, max_entries: int) -> tuple[int, int]:
        path = self._view()
        limit = quota_mb * 1024**2 if quota_mb else 1 << 63
        size, entries, exceeded = workspace_usage(
            str(path), limit, self._entry_limit(max_entries)
        )
        if exceeded or size > limit:
            raise BoxValidationError("LayerFS workspace quota exceeded")
        return size, entries

    def _view(self) -> Path:
        self._check_marker()
        path = self.cli.mountpoint
        if path is None:
            raise BoxValidationError("Missing LayerFS mount")
        info = path.lstat()
        if self._mount_identity != (info.st_dev, info.st_ino):
            raise BoxSessionConflictError("LayerFS backing mount changed")
        if self._staged:
            path = self.root / "view"
            info = path.lstat()
        if self._identity != (str(path), info.st_dev, info.st_ino):
            raise BoxSessionConflictError("LayerFS mount changed")
        return path

    def describe(self, max_entries: int) -> dict:
        self._check_generation()
        if not os.path.lexists(self.root):
            return {}
        _directory(self.root)
        if self._identity is None:
            # Inspecting a sleeping project must not start a daemon or mount it.
            return {"exists": True, "partial": True}
        used, entries = self.usage(self.quota_mb, max_entries)
        return {
            "exists": True,
            "size_bytes": used,
            "entries": entries,
            "partial": False,
        }

    def close(self, stopped: bool = True) -> None:
        if self._lock is None:
            return
        if not stopped:
            self._unlock()
            return
        self._check_marker()
        if self._identity is not None:
            self.usage(self.quota_mb, self.max_entries)
            if self._staged:
                view = self._view()
                assert self.cli.mountpoint is not None
                self._sync_stopped(view, self.cli.mountpoint)
            if self.cli.dirty():
                self.advance_stamp()
                self.cli.commit()
        self._finish(discard=False)

    def discard(self) -> None:
        if self._lock is not None:
            self._finish(discard=True)

    def _finish(self, *, discard: bool) -> None:
        if self._identity is not None:
            self._view()
            self.cli.unmount(discard=discard)
            self._identity = None
        if self._staged and (self.root / "view").exists():
            remove_private_tree(self.root / "view")
        self._check_marker()
        self._marker.unlink()
        self._active = None
        self._unlock()

    def reset(self) -> None:
        self._lock_store(reset=True)
        try:
            if self.root.exists():
                if os.path.ismount(self.root / "home" / "mount"):
                    raise BoxSessionConflictError(
                        "Cannot reset a mounted LayerFS workspace"
                    )
                # Only a previous, confirmed idle reset can leave a deleting journal.
                if not self._placement.read_text(encoding="ascii").endswith(
                    ":deleting"
                ):
                    self.cli.stop_idle()
                self._record("deleting")
                shutil.rmtree(self.root)
            self._record("reset")
        finally:
            self._unlock()
