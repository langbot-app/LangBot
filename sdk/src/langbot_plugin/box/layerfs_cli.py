"""Bounded, synchronous LayerFS 2.0.1 host operations for an exclusive owner.

The owner lock is held by LayerFSWorkspace. Never ask LayerFS to execute guest
commands. Only the FUSE mount is exposed to the sandbox; a private Store, home
and worker belong to this one owner. LayerFS reserves 'main' for publication,
so even our main is an ordinary writable branch.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

from .errors import BoxError, BoxExecutionOutcomeUnknownError

_PROJECT = "lb/project"
_SLOT = "host:guest"
# file.read caps the whole JSON response at 48 KiB. Leave headroom for
# metadata and a long path, including when a single escaped line is returned.
TEXT_LIMIT = 32 * 1024


class LayerFSError(BoxError):
    """Safe provider error. Never propagate paths, command lines or CLI output."""


def validate_text(data: bytes) -> None:
    if len(data) > TEXT_LIMIT or b"\0" in data:
        raise LayerFSError("LayerFS direct access requires small text files")
    try:
        encoded = json.dumps(data.decode(), ensure_ascii=False).encode()
    except UnicodeDecodeError:
        raise LayerFSError("Invalid UTF-8 payload") from None
    if len(encoded) - 2 > TEXT_LIMIT:
        raise LayerFSError("Escaped text exceeds the LayerFS direct access limit")


def _branch(name: str) -> str:
    if not re.fullmatch("[a-z][a-z0-9-]{0,31}", name):
        raise LayerFSError("Invalid LayerFS branch")
    return "work-" + name


def _revision(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{66}", value):
        raise LayerFSError("Invalid LayerFS commit")
    return value


def _path(name: str) -> str:
    if (
        len(name) > 4096
        or "\x00" in name
        or "\\" in name
        or any(part in ("", ".", "..") for part in name.split("/"))
    ):
        raise LayerFSError("Invalid project path")
    return "/" + name


def _cursor(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if not re.fullmatch("[a-zA-Z0-9_+/][a-zA-Z0-9_+/=-]{0,32767}", value):
        raise LayerFSError("Invalid LayerFS cursor")
    return ("--cursor", value)


class LayerFSCLI:
    def __init__(self, binary: Path, home: Path):
        if not binary.is_absolute() or not home.is_absolute():
            raise LayerFSError("LayerFS requires absolute deployment paths")
        self._binary = binary
        self._home = home
        self.mountpoint: Path | None = None
        self._base = ""

    def _call(self, *args: str, data: bytes = b"", timeout: float = 30) -> dict:
        env = {
            "HOME": str(self._home),
            "LAYERFS_ROOT": str(self._home / "root"),
            "LAYERFS_CALLER": "langbot",
            "TMPDIR": str(self._home),
            "PATH": os.defpath,
        }
        try:
            result = subprocess.run(
                [str(self._binary), *args, "--json"],
                input=data,
                capture_output=True,
                timeout=timeout,
                cwd=self._home,
                env=env,
            )
        except subprocess.TimeoutExpired:
            raise BoxExecutionOutcomeUnknownError(
                "LayerFS timed out; reconcile before retrying"
            ) from None
        except OSError:
            raise LayerFSError("Unable to start the LayerFS client") from None
        if result.returncode == 125:
            raise LayerFSError(f"LayerFS refused {args[0]} {args[1]}")
        if result.returncode == 0:
            try:
                reply = json.loads(result.stdout)
                if isinstance(reply, dict) and "error" not in reply and reply:
                    if args[1] in ("remove", "unmount", "create"):
                        if reply.get("ok") is not True:
                            raise ValueError
                    elif args[1] in (
                        "fork",
                        "mount",
                        "commit",
                        "merge",
                        "write",
                        "init",
                    ):
                        if not re.fullmatch("[0-9a-f]{66}", str(reply.get("commit"))):
                            raise ValueError
                    return reply
            except ValueError:
                pass
        raise BoxExecutionOutcomeUnknownError(
            "LayerFS result unavailable; reconcile before retrying"
        )

    def initialize(self, *, create: bool = True) -> None:
        info = self._home.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise LayerFSError("LayerFS requires a private home")
        root, ready = self._home / "root", self._home / "ready"
        if not os.path.lexists(ready):
            if not create or os.path.lexists(root):
                raise LayerFSError("Incomplete LayerFS home")
            root.mkdir(mode=0o700)
            empty = self._home / "seed"
            empty.mkdir(mode=0o700)
            self._call("store", "create", "lb")
            self._call("project", "init", _PROJECT, str(empty))
            self._call("branch", "fork", _PROJECT, _branch("main"), "main")
            ready.touch(mode=0o600, exist_ok=False)
        else:
            if not stat.S_ISREG(ready.lstat().st_mode):
                raise LayerFSError("Invalid LayerFS marker")
            store = root / "home" / "store" / "lb" / "store.sqlite"
            if not store.is_file() or store.resolve() != store:
                raise LayerFSError("Missing LayerFS store")

    def mount(self, branch: str = "main") -> Path:
        path = self._home / "mount"
        path.mkdir(mode=0o700, exist_ok=True)
        if (
            self.mountpoint
            or not stat.S_ISDIR(path.lstat().st_mode)
            or path.is_mount()
            or any(path.iterdir())
        ):
            raise LayerFSError("LayerFS mount path is in use")
        name = _branch(branch)
        result = self._call(
            "workspace",
            "mount",
            _PROJECT,
            name,
            "--host",
            "--name",
            "guest",
            "--path",
            str(path),
            "--detail",
        )
        if (
            result.get("workspace") != _SLOT
            or result.get("path") != str(path)
            or result.get("branch") != name
            or not path.is_mount()
        ):
            raise BoxExecutionOutcomeUnknownError("Cannot verify the LayerFS mount")
        self._base = _revision(result["commit"])
        self.mountpoint = path
        return path

    def _require_mount(self) -> Path:
        if not self.mountpoint or not self.mountpoint.is_mount():
            raise LayerFSError("LayerFS mount disappeared")
        return self.mountpoint

    def dirty(self) -> bool:
        self._require_mount()
        status = self._call("workspace", "status", _SLOT, "--detail")
        if status.get("state") != "ready" or status.get("branch_head") != self._base:
            raise LayerFSError("LayerFS workspace changed or unavailable")
        return bool(status["changes"] or status.get("partial"))

    def commit(self) -> str:
        self._require_mount()
        result = self._call("workspace", "commit", _SLOT, "--expected", self._base)
        self._base = _revision(result["commit"])
        return self._base

    def unmount(self, *, discard: bool = False) -> None:
        path = self._require_mount()
        args = ("--discard",) if discard else ()
        result = self._call("workspace", "unmount", _SLOT, *args)
        if result.get("ok") is not True or path.is_mount():
            raise BoxExecutionOutcomeUnknownError("Cannot confirm LayerFS unmount")
        self.mountpoint = None

    def stop_idle(self) -> None:
        """Wait under the exclusive owner lock before deleting the home.

        The built-in host has no stop command. Its idle exit needs to open
        the guard in the original home, even after unmounting the last guest.
        """
        if self.mountpoint is not None or (self._home / "mount").is_mount():
            raise LayerFSError("LayerFS project is still mounted")
        self.initialize(create=False)
        deadline = time.monotonic() + 85
        listing = self._call("sandbox", "list")
        if listing.get("items") == [] and not listing.get("next_cursor"):
            return
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise LayerFSError("LayerFS daemon is still stopping")
            status = self._call(
                "sandbox", "get", "host", "--detail", timeout=min(30, left)
            )
            daemons = status.get("daemons")
            if (
                status.get("sandbox") != "host"
                or status.get("state") != "ready"
                or status.get("workspaces") != []
                or not isinstance(daemons, list)
                or len(daemons) != 1
                or daemons[0].get("store") != "lb"
                or daemons[0].get("message")
                or daemons[0].get("mounted") not in (None, 0)
            ):
                raise LayerFSError("Cannot confirm idle LayerFS project")
            if daemons[0].get("ended") is True:
                return
            time.sleep(min(2, max(0.0, deadline - time.monotonic())))

    def branches(self) -> dict[str, str]:
        result = self._call("branch", "list", _PROJECT, "--prefix", "work-")
        if result.get("next_cursor"):
            raise LayerFSError("Too many LayerFS branches")
        return {
            row["branch"].removeprefix("work-"): _revision(row["commit"])
            for row in result["items"]
        }

    def history(self, branch: str) -> list[str]:
        result = self._call(
            "commit", "list", _PROJECT, _branch(branch), "--limit", "16"
        )
        commits = [_revision(row["commit"]) for row in result["items"]]
        if result.get("forked_from") and not result.get("next_cursor"):
            commits.append(_revision(result["forked_from"]))
        return commits

    def fork(self, name: str, version: str) -> None:
        new_branch = _branch(name)
        _revision(version)
        # Fast-forward merges can leave a head whose original branch was
        # deleted. Fork from an existing branch that still names that head.
        heads = self.branches()
        current = next(
            (branch for branch, tip in heads.items() if tip == version), None
        )
        if current:
            source = _branch(current)
        else:
            source = self._call("commit", "get", _PROJECT, version)["branch"]
            if source != "main" and not re.fullmatch(
                "work-[a-z][a-z0-9-]{0,31}", source
            ):
                raise LayerFSError("Invalid LayerFS fork source")
        self._call("branch", "fork", _PROJECT, new_branch, source, "--at", version)

    def delete_branch(self, name: str) -> None:
        if name == "main":
            raise LayerFSError("Cannot remove the project main branch")
        self._call("branch", "remove", _PROJECT, _branch(name))

    def merge(self, target: str, source: str, *, expected: str) -> str:
        result = self._call(
            "branch",
            "merge",
            _PROJECT,
            _branch(target),
            _branch(source),
            "--expected",
            _revision(expected),
        )
        return _revision(result["commit"])

    def diff(
        self, before: str, after: str, *, limit: int = 100, cursor: str | None = None
    ) -> dict:
        if not 1 <= limit <= 1000:
            raise LayerFSError("Invalid LayerFS page size")
        result = self._call(
            "commit",
            "diff",
            _PROJECT,
            _revision(after),
            "--from",
            _revision(before),
            "--limit",
            str(limit),
            *_cursor(cursor),
        )
        for row in result["items"]:
            row["path"] = row["path"].removeprefix("/")
        return result

    def size(self, version: str) -> int:
        return self._call("commit", "get", _PROJECT, _revision(version), "--detail")[
            "size"
        ]

    def stat(self, version: str, path: str) -> dict:
        result = self._call(
            "file", "stat", _PROJECT, "main", _path(path), "--at", _revision(version)
        )
        return {"kind": result["type"], "size": result["size"]}

    def tree(self, version: str) -> list[dict]:
        entries: list[dict] = []
        cursor = None
        while True:
            result = self._call(
                "file",
                "glob",
                _PROJECT,
                "main",
                "**",
                "--at",
                _revision(version),
                "--limit",
                "1000",
                "--detail",
                *_cursor(cursor),
            )
            if result.get("skipped_hidden") or result.get("commit") != version:
                raise LayerFSError("Incomplete LayerFS listing")
            entries.extend(
                {"path": row["path"].removeprefix("/"), "kind": row["type"]}
                for row in result["items"]
            )
            if len(entries) > 100_000:
                raise LayerFSError("LayerFS tree exceeds inspection limit")
            cursor = result.get("next_cursor")
            if not cursor:
                return entries
            if not result["items"]:
                raise LayerFSError("Incomplete LayerFS page")

    def read(self, version: str, path: str) -> bytes:
        result = self._call(
            "file", "read", _PROJECT, "main", _path(path), "--at", _revision(version)
        )
        if (
            result.get("binary")
            or result.get("line_truncated")
            or result["size"] > TEXT_LIMIT
        ):
            raise LayerFSError("LayerFS direct reads require small text files")
        data = result["text"].encode()
        validate_text(data)
        if len(data) != result["size"]:
            raise LayerFSError("Incomplete LayerFS read")
        return data

    def write(self, branch: str, path: str, data: bytes, *, expected: str) -> str:
        validate_text(data)
        result = self._call(
            "file",
            "write",
            _PROJECT,
            _branch(branch),
            _path(path),
            "--expected",
            _revision(expected),
            data=data,
        )
        return _revision(result["commit"])
