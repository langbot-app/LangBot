"""Opt-in node-local JuiceFS mounts for self-hosted Box.

The operator supplies the trusted full-volume admin mount and metadata service.
The Runtime holds a local per-owner lock from ensure through final unmount.
No CLI arguments, credentials or paths come from a sandbox or an RPC.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from urllib.parse import parse_qsl, urlsplit

from .errors import BoxSessionConflictError, BoxValidationError
from .juicefs_workspace import _check_client, _check_generation, _check_mount, _counters


class _MountBusy(BoxValidationError):
    """The kernel still has a reference to the mount."""


def _owner(owner: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", owner):
        raise BoxValidationError("Invalid durable workspace owner")
    return owner


def _read(path: Path, limit: int = 1024) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BoxValidationError("Invalid JuiceFS management record")
        return os.read(fd, limit)
    finally:
        os.close(fd)


def _identity(path: Path, subdir: str) -> tuple[str, int, int, int]:
    """An operator mount and an automatically started client must agree on the volume."""
    _check_mount(path)
    _check_client(path)
    try:
        with (path / ".config").open("rb") as stream:
            config = json.loads(stream.read(1024 * 1024))
        volume = config["Format"]["UUID"]
        session = int(config["Meta"]["Sid"])
        pid = int(config["Pid"])
        if (
            isinstance(volume, str)
            and volume
            and pid > 0
            and session > 0
            and config["Meta"]["Subdir"] == subdir
        ):
            return volume, session, pid, int(config["PPid"])
    except (OSError, KeyError, ValueError, TypeError):
        pass
    raise BoxValidationError("Cannot verify JuiceFS volume identity or mount scope")


def _metadata_url(value: str) -> str:
    # The CLI receives the URL as argv. Passwords belong in META_PASSWORD only.
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme in {"postgres", "mysql", "redis", "rediss", "sqlite3"}
            and (
                parsed.hostname
                or (parsed.scheme == "sqlite3" and parsed.path.startswith("/"))
            )
            and parsed.password is None
            and not parsed.fragment
            and all(
                k == "sslmode"
                and v in {"disable", "require", "verify-ca", "verify-full"}
                for k, v in parse_qsl(
                    parsed.query, strict_parsing=True, keep_blank_values=True
                )
            )
        ):
            return value
    except ValueError:
        pass
    raise BoxValidationError("Set a credential-free JuiceFS metadata URL")


def _check_quota(path: Path, quota_mb: int, max_entries: int) -> None:
    size, inodes, used, entries = _counters(path)
    if (
        size != quota_mb * 1024**2
        or inodes != max_entries
        or not 0 <= used <= size
        or not 0 <= entries <= inodes
    ):
        raise BoxValidationError(
            "Automatic JuiceFS quotas must match the requested byte and inode limits"
        )


def _discard_unpublished(
    path: Path, directory: os.stat_result, records: dict[Path, os.stat_result]
) -> None:
    """Roll back only an incomplete directory created by this attempt."""
    try:
        if not os.path.samestat(path.lstat(), directory):
            return
        if set(path.iterdir()) != records.keys():
            return
        for marker, created in records.items():
            current = marker.lstat()
            if not os.path.samestat(current, created) or current.st_nlink != 1:
                return
            # A failed flush/close may still publish the last marker. Another
            # node can already be mounting this owner, so leave it intact.
            if marker.name == ".langbot-owner" and current.st_size >= len(path.name):
                return
        for marker in reversed(records):
            marker.unlink()
        path.rmdir()
    except OSError:
        # Preserve the provisioning failure and leave uncertain data alone.
        pass


class JuiceFSMountManager:
    """Provision and attach owner-specific volumes without exposing the admin tree."""

    def __init__(self, root: Path, admin: Path, binary: str, meta_url: str):
        self.root = root
        self.admin = admin
        self.binary = binary
        self._meta = _metadata_url(meta_url)
        self._children: dict[str, subprocess.Popen] = {}

    @classmethod
    def from_env(cls) -> JuiceFSMountManager:
        root = Path(os.getenv("LANGBOT_BOX_JUICEFS_ROOT", ""))
        admin = Path(os.getenv("LANGBOT_BOX_JUICEFS_ADMIN", ""))
        binary = os.getenv("LANGBOT_BOX_JUICEFS_BIN") or shutil.which("juicefs")
        if (
            not binary
            or not os.path.isabs(binary)
            or not os.path.isfile(binary)
            or not os.access(binary, os.X_OK)
        ):
            raise BoxValidationError(
                "Set an absolute executable LANGBOT_BOX_JUICEFS_BIN"
            )
        if (
            any(
                not path.is_absolute() or path.resolve() != path or not path.is_dir()
                for path in (root, admin)
            )
            or root.is_relative_to(admin)
            or admin.is_relative_to(root)
            or root.stat().st_uid != os.geteuid()
            or root.stat().st_mode & 0o077
            or any(c in str(root) for c in ":,")
        ):
            raise BoxValidationError(
                "Provide separate JuiceFS admin and private (0700) node mount directories"
            )
        return cls(root, admin, binary, os.getenv("LANGBOT_BOX_JUICEFS_META_URL", ""))

    @staticmethod
    def _env() -> dict[str, str]:
        return {
            key: os.environ[key]
            for key in ("PATH", "HOME", "META_PASSWORD", "SSL_CERT_FILE")
            if key in os.environ
        }

    def _run(self, *cmd: str) -> bytes:
        unmount = cmd[0] == "fusermount3"
        try:
            env = self._env()
            if cmd[0] != self.binary:
                env.pop("META_PASSWORD", None)
            if unmount:
                env["LC_ALL"] = "C"
            return subprocess.run(
                cmd,
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if unmount else subprocess.DEVNULL,
                timeout=30,
                env=env,
            ).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            if (
                unmount
                and isinstance(exc, subprocess.CalledProcessError)
                and (exc.stderr or b"").rstrip().endswith(b"Device or resource busy")
            ):
                raise _MountBusy("JuiceFS mount is busy") from None
            raise BoxValidationError("JuiceFS management command failed") from None

    def _directory(self, owner: str, volume: str) -> Path | None:
        path = self.admin / _owner(owner)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(info.st_mode) or info.st_dev != self.admin.stat().st_dev:
            raise BoxValidationError("Invalid JuiceFS owner directory")
        try:
            if (
                _read(path / ".langbot-auto") == volume.encode()
                and _read(path / ".langbot-owner") == owner.encode()
            ):
                return path
        except OSError:
            pass
        raise BoxSessionConflictError(
            "JuiceFS owner was not provisioned by automatic management"
        )

    def exists(self, owner: str) -> bool:
        return self._directory(owner, _identity(self.admin, "")[0]) is not None

    def has_files(self, owner: str, *, generation: int | None = None) -> bool:
        path = self._directory(owner, _identity(self.admin, "")[0])
        if path is None:
            return False
        if generation is not None:
            _check_generation(path, generation, claim=False)
        try:
            info = (path / "files").lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(info.st_mode) or info.st_dev != path.stat().st_dev:
            raise BoxValidationError("Invalid JuiceFS workspace directory")
        return True

    def _provision(
        self, owner: str, volume: str, quota_mb: int, max_entries: int
    ) -> None:
        # Verify the CLI endpoint before any mutation. Never change quota on a
        # pre-existing owner, including a manual workspace with a matching name.
        try:
            target = json.loads(self._run(self.binary, "status", self._meta))[
                "Setting"
            ]["UUID"]
        except (KeyError, TypeError, ValueError):
            raise BoxValidationError(
                "Cannot inspect JuiceFS metadata service"
            ) from None
        if target != volume:
            raise BoxValidationError(
                "JuiceFS admin mount and metadata service disagree"
            )
        path = self.admin / owner
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            raise BoxSessionConflictError(
                "Concurrent JuiceFS owner provisioning"
            ) from None
        directory = path.lstat()
        records: dict[Path, os.stat_result] = {}
        try:
            self._run(
                self.binary,
                "quota",
                "set",
                self._meta,
                "--path",
                "/" + owner,
                "--capacity",
                f"{quota_mb}M",
                "--inodes",
                str(max_entries),
            )
            for name, value in ((".langbot-auto", volume), (".langbot-owner", owner)):
                record = path / name
                with record.open("xb") as marker:
                    records[record] = os.fstat(marker.fileno())
                    marker.write(value.encode())
        except (BoxValidationError, OSError):
            _discard_unpublished(path, directory, records)
            raise

    def _record(self, owner: str) -> Path:
        return self.root / f".langbot-mount-{_owner(owner)}"

    def is_mounted(self, owner: str) -> bool:
        path = self.root / _owner(owner)
        if path.is_symlink():
            raise BoxValidationError("Invalid JuiceFS mount directory")
        if not path.is_mount():
            return False
        identity = _identity(path, "/" + owner)
        try:
            if (
                _read(self._record(owner)) == json.dumps(identity).encode()
                and identity[0] == _identity(self.admin, "")[0]
                and _read(path / ".langbot-owner") == owner.encode()
                and _read(path / ".langbot-auto") == identity[0].encode()
            ):
                return True
        except OSError:
            pass
        raise BoxSessionConflictError("JuiceFS mount is not managed by this node")

    def ensure(
        self, owner: str, quota_mb: int, max_entries: int, *, create: bool = True
    ) -> bool:
        """Mount an existing managed workspace, provisioning only on request."""
        path = self.root / _owner(owner)
        volume = _identity(self.admin, "")[0]
        mounted = self.is_mounted(owner)
        missing = self._directory(owner, volume) is None
        if missing:
            if mounted:
                raise BoxSessionConflictError("Managed JuiceFS workspace disappeared")
            if not create:
                return False
        if quota_mb <= 0 or max_entries <= 0:
            raise BoxValidationError(
                "Automatic JuiceFS requires positive byte and inode limits"
            )
        if mounted:
            _check_quota(path, quota_mb, max_entries)
            return True
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink() or any(path.iterdir()):
            raise BoxValidationError("Expected an empty private JuiceFS mount point")
        if missing:
            self._provision(owner, volume, quota_mb, max_entries)
        self._record(owner).unlink(missing_ok=True)
        try:
            child = subprocess.Popen(
                [
                    self.binary,
                    "mount",
                    "--no-usage-report",
                    "--no-syslog",
                    "--cache-size",
                    "0",
                    "--entry-cache=0s",
                    "--dir-entry-cache=0s",
                    "--attr-cache=0s",
                    "--subdir",
                    "/" + owner,
                    self._meta,
                    str(path),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self._env(),
                start_new_session=True,
            )
        except OSError:
            raise BoxValidationError("Could not start JuiceFS client") from None
        self._children[owner] = child
        try:
            deadline = time.monotonic() + 30
            while not path.is_mount():
                if child.poll() is not None or time.monotonic() >= deadline:
                    raise BoxValidationError("JuiceFS mount failed or timed out")
                time.sleep(0.05)
            identity = _identity(path, "/" + owner)
            if identity[0] != volume or child.pid not in identity[2:]:
                raise BoxSessionConflictError("Unexpected JuiceFS client or volume")
            with self._record(owner).open("xb") as record:
                record.write(json.dumps(identity).encode())
            if not self.is_mounted(owner):
                raise BoxValidationError("JuiceFS mount disappeared")
            _check_quota(path, quota_mb, max_entries)
            return True
        except BaseException:
            self._stop_child(owner)
            raise

    def _stop_child(self, owner: str) -> None:
        child = self._children.pop(owner, None)
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)

    def unmount(self, owner: str, *, created_here: bool = False) -> None:
        """Retire a local mount, never a remote active marker.

        A rejected claim can encounter a writer on another node. The caller may
        set created_here only for a fresh client that has not started a guest.
        """
        path = self.root / _owner(owner)
        # A short-lived kernel reference can outlast the final file operation.
        # Revalidate the mount and writer on every attempt. Never force detach.
        for attempt in range(4):
            if not self.is_mounted(owner):
                break
            try:
                (path / ".langbot-active").lstat()
            except FileNotFoundError:
                pass
            else:
                child = self._children.get(owner)
                if not (
                    created_here
                    and child is not None
                    and child.poll() is None
                    and child.pid in _identity(path, "/" + owner)[2:]
                ):
                    raise BoxSessionConflictError(
                        "Cannot detach an active JuiceFS workspace"
                    )
            try:
                self._run("fusermount3", "-u", str(path))
                break
            except _MountBusy:
                if attempt == 3:
                    raise
                time.sleep(0.1)
        self._stop_child(owner)
        self.purge_cache(owner)

    def purge_cache(self, owner: str) -> None:
        """Clients use memory-only caches. Retire only an empty local mount and its record."""
        path = self.root / _owner(owner)
        if self.is_mounted(owner):
            raise BoxSessionConflictError("Cannot clean a mounted JuiceFS workspace")
        try:
            path.rmdir()
        except FileNotFoundError:
            pass
        self._record(owner).unlink(missing_ok=True)
