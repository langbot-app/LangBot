"""Exclusive use of an operator-mounted JuiceFS volume for one durable owner.

The deployment mounts each volume separately and owns its credentials, cache and
unmount policy. Only the files/ directory is exposed to the sandbox.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import time
import weakref

from .errors import BoxSessionConflictError, BoxValidationError
from .workspace_storage import (
    MountedWorkspace,
    durable_owner as durable_owner,
    workspace_provider,
)


def storage_provider(config: dict) -> str:
    """Compatibility entry point for existing configuration checks."""
    provider = workspace_provider(config)
    provider.validate_runtime(config)
    return provider.provider


def _check_mount(root: Path) -> int:
    """Reject ordinary directories, shared parent mounts, symlinks and bind subtrees."""
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise BoxValidationError("Expected a private JuiceFS mount directory")
    device = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
    mountpoint = (
        os.fsencode(root)
        .replace(b"\\", b"\\134")
        .replace(b" ", b"\\040")
        .replace(b"\t", b"\\011")
        .replace(b"\n", b"\\012")
    )
    with open("/proc/self/mountinfo", "rb") as rows:
        for row in rows:
            fields = row.split()
            if (
                fields[4] == mountpoint
                and fields[2] == device.encode()
                and fields[3] == b"/"
                and row.partition(b" - ")[2].startswith(b"fuse.juicefs ")
            ):
                return info.st_dev
    raise BoxValidationError("A dedicated JuiceFS mount is required for this workspace")


def _check_client(root: Path) -> None:
    # Inspect only the mount's effective settings. Never log the configuration.
    try:
        with (root / ".config").open("rb") as stream:
            config = json.loads(stream.read(1024 * 1024))
        safe = (
            all(
                config[key] == 0
                for key in (
                    "AttrTimeout",
                    "EntryTimeout",
                    "DirEntryTimeout",
                    "NegEntryTimeout",
                )
            )
            and config["ReaddirCache"] is False
            and config["Meta"]["OpenCache"] == 0
            and config["Meta"]["FastStatfs"] is False
            and config["Chunk"]["Writeback"] is False
            and config["FuseOpts"]["EnableWriteback"] is False
        )
    except (OSError, ValueError, KeyError, TypeError):
        raise BoxValidationError(
            "Cannot verify JuiceFS client settings. Run Box as the mount owner"
        ) from None
    if not safe:
        raise BoxValidationError(
            "JuiceFS metadata caches, fast-statfs and writeback must be disabled"
        )


def _counters(path: Path) -> tuple[int, int, int, int]:
    # JuiceFS reports quota-charged bytes and inodes, not logical file lengths.
    v = os.statvfs(path)
    return (
        v.f_blocks * v.f_frsize,
        v.f_files,
        (v.f_blocks - v.f_bfree) * v.f_frsize,
        v.f_files - v.f_ffree,
    )


def _check_generation(root: Path, generation: int, *, claim: bool) -> None:
    # Look up the current name in the private mount root. An old client
    # may cache the inode at a fixed path even after another client renames it.
    prefix = ".langbot-generation-"
    records = [name for name in os.listdir(root) if name.startswith(prefix)]
    if (
        len(records) > 1
        or (records and not records[0][len(prefix) :].isascii())
        or (records and not records[0][len(prefix) :].isdigit())
    ):
        raise BoxValidationError("Invalid JuiceFS placement record")
    previous = int(records[0][len(prefix) :]) if records else -1
    if previous > generation:
        raise BoxSessionConflictError("JuiceFS workspace belongs to a newer placement")
    if claim and previous < generation:
        target = root / f"{prefix}{generation}"
        if records:
            (root / records[0]).rename(target)
        else:
            target.touch(exist_ok=False)


class JuiceFSWorkspace(MountedWorkspace):
    provider = "juicefs"
    agent_mount = "juicefs_auto_mount"
    sdk_flag = "supports_juicefs_workspace"
    label = "JuiceFS"
    feature = "juicefs_workspace"

    @classmethod
    def automatic(cls) -> bool:
        option = os.getenv("LANGBOT_BOX_JUICEFS_AUTO", "0")
        if option not in ("0", "1"):
            raise BoxValidationError("LANGBOT_BOX_JUICEFS_AUTO must be 0 or 1")
        return option == "1"

    @classmethod
    def features(cls) -> list[str]:
        return super().features() + (["juicefs_auto_mount"] if cls.automatic() else [])

    @classmethod
    def from_mount(cls, owner: str, generation: int) -> JuiceFSWorkspace:
        root = Path(os.environ.get("LANGBOT_BOX_JUICEFS_ROOT", ""))
        if not root.is_absolute() or any(c in str(root) for c in ":,"):
            raise BoxValidationError(
                "Set LANGBOT_BOX_JUICEFS_ROOT to an absolute Runtime path without commas or colons"
            )
        if cls.automatic():
            return AutomaticJuiceFSWorkspace(root, owner, generation)
        return cls(root, owner, generation)

    def __init__(self, parent: Path, owner: str, generation: int):
        self.root = parent / owner
        self.files = self.root / "files"
        self.generation = generation
        self._lock_fd: int | None = None
        self._active: tuple[int, int] | None = None
        self.identity: tuple[str, int, int] | None = None

    def _open_owner(self, *, lock: bool = False) -> int:
        device = _check_mount(self.root)
        _check_client(self.root)
        fd = os.open(
            self.root / ".langbot-owner", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        try:
            info = os.fstat(fd)
            if (
                info.st_dev != device
                or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or os.read(fd, 42)
                not in (self.root.name.encode(), self.root.name.encode() + b"\n")
            ):
                raise BoxValidationError("JuiceFS workspace owner mismatch")
            if lock:
                import fcntl

                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise BoxSessionConflictError(
                        "JuiceFS workspace already has an active writer"
                    ) from exc
            return fd
        except BaseException:
            os.close(fd)
            raise

    def acquire(self, quota_mb: int, max_entries: int) -> tuple[str, int, int]:
        try:
            self._lock_fd = self._open_owner(lock=True)
            _check_generation(self.root, self.generation, claim=False)
            self._check_limits(self.root, quota_mb, max_entries)
            # A daemon-owned container can outlive the process holding flock.
            # A crash or an unconfirmed start must block even a higher placement.
            try:
                with (self.root / ".langbot-active").open("xb") as marker:
                    info = os.fstat(marker.fileno())
                    self._active = (info.st_dev, info.st_ino)
            except FileExistsError as exc:
                raise BoxSessionConflictError(
                    "JuiceFS has an unclean prior session. Verify all writers have stopped before recovery"
                ) from exc
            self.files.mkdir(mode=0o700, exist_ok=True)
            info = self.files.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_dev != os.fstat(self._lock_fd).st_dev
            ):
                raise BoxValidationError("Invalid JuiceFS workspace directory")
            self.identity = (str(self.files), info.st_dev, info.st_ino)
            # A freshly created subdirectory may briefly report whole-volume
            # limits. Do not give the guest access until it inherits the quota.
            deadline = time.monotonic() + 3
            while True:
                try:
                    self._check_limits(self.files, quota_mb, max_entries)
                    break
                except BoxValidationError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
            _check_generation(self.root, self.generation, claim=True)
            return self.identity
        except OSError as exc:
            raise BoxValidationError(
                "Cannot access the provisioned JuiceFS workspace"
            ) from exc

    @staticmethod
    def _check_limits(path: Path, quota_mb: int, max_entries: int) -> tuple[int, int]:
        size, inodes, used, entries = _counters(path)
        if (
            size <= 0
            or (quota_mb and size > quota_mb * 1024**2)
            or not 0 < inodes <= max_entries
            or not 0 <= used <= size
            or not 0 <= entries <= inodes
        ):
            raise BoxValidationError(
                "JuiceFS byte and inode quotas must fit the Box limits"
            )
        return used, entries

    def usage(self, quota_mb: int, max_entries: int) -> tuple[int, int]:
        try:
            info = self.files.lstat()
            if (
                self._lock_fd is None
                or self.identity != (str(self.files), info.st_dev, info.st_ino)
                or not stat.S_ISDIR(info.st_mode)
            ):
                raise BoxValidationError(
                    "JuiceFS workspace changed during this session"
                )
            return self._check_limits(self.files, quota_mb, max_entries)
        except OSError as exc:
            raise BoxValidationError("JuiceFS workspace is unavailable") from exc

    def describe(self, max_entries: int = 0) -> dict:
        try:
            fd = self._open_owner()
            try:
                _check_generation(self.root, self.generation, claim=False)
                try:
                    info = self.files.lstat()
                except FileNotFoundError:
                    return {"exists": False, "quota_bytes": _counters(self.root)[0]}
                if not stat.S_ISDIR(info.st_mode) or info.st_dev != os.fstat(fd).st_dev:
                    raise BoxValidationError("Invalid JuiceFS workspace directory")
                capacity, _, used, entries = _counters(self.root)
                return {
                    "exists": True,
                    "size_bytes": used,
                    "entries": entries,
                    "quota_bytes": capacity,
                    "partial": False,
                }
            finally:
                os.close(fd)
        except OSError as exc:
            raise BoxValidationError(
                "Cannot inspect the provisioned JuiceFS workspace"
            ) from exc

    def close(self, stopped: bool = True) -> None:
        try:
            if self._active is not None and stopped:
                marker = self.root / ".langbot-active"
                info = marker.lstat()
                if (info.st_dev, info.st_ino) != self._active:
                    raise BoxSessionConflictError("JuiceFS session marker was replaced")
                marker.unlink()
                self._active = None
            if stopped and self._lock_fd is not None:
                # FUSE can defer release after close. Complete the handoff before
                # another mount attempts a nonblocking claim on this owner.
                import fcntl

                try:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                except OSError:
                    raise BoxValidationError(
                        "Could not release the JuiceFS workspace lock"
                    ) from None
        except OSError:
            raise BoxValidationError(
                "Could not retire the JuiceFS session marker"
            ) from None
        finally:
            if self._lock_fd is not None:
                fd, self._lock_fd = self._lock_fd, None
                os.close(fd)


class AutomaticJuiceFSWorkspace(JuiceFSWorkspace):
    """Manage one node's mount while the normal volume claim protects the remote owner."""

    _release_lock: weakref.finalize | None = None
    _attached = False
    _created_here = False
    _manager = None

    def _mount_manager(self):
        from .juicefs_mount import JuiceFSMountManager

        if self._manager is None:
            self._manager = JuiceFSMountManager.from_env()
            if self._manager.root != self.root.parent:
                raise BoxValidationError("JuiceFS node mount directory changed")
        return self._manager

    def needs_reset(self) -> bool:
        return self._mount_manager().exists(self.root.name)

    def describe(self, max_entries: int = 0) -> dict:
        # Polling a sleeping workspace must never mount it or refresh its idle time.
        if not self._attached:
            return {
                "exists": self._mount_manager().has_files(
                    self.root.name, generation=self.generation
                )
            }
        return super().describe(max_entries)

    def acquire(self, quota_mb: int, max_entries: int) -> tuple[str, int, int]:
        import fcntl

        manager = self._mount_manager()
        owner = self.root.name
        fd = os.open(
            manager.root / f".{owner}.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise BoxSessionConflictError(
                "JuiceFS mount is already in use on this node"
            ) from exc
        self._release_lock = weakref.finalize(self, os.close, fd)
        self._created_here = not manager.is_mounted(owner)
        manager.ensure(owner, quota_mb, max_entries)
        self._attached = True
        return super().acquire(quota_mb, max_entries)

    def close(self, stopped: bool = True) -> None:
        # A daemon-owned container may outlive the Runtime. Never detach an
        # uncertain writer, even after a placement change or a lost start reply.
        super().close(stopped)
        if stopped and self._attached:
            # Retain the node claim through a busy unmount and cleanup retry.
            # The finalizer also covers failed starts without a session.
            self._mount_manager().unmount(
                self.root.name, created_here=self._created_here
            )
            self._attached = False
        if self._release_lock is not None:
            self._release_lock()
            self._release_lock = None
