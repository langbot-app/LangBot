"""Portable, content-addressed snapshot of a quiescent private workspace."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import stat
import sys
import tempfile
import uuid
import zipfile

from .errors import BoxSessionConflictError
from .file_io import read_workspace_file

MAX_CHECKPOINT_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 16384


def read_writer(stamp: Path) -> str:
    try:
        return stamp.read_text()
    except FileNotFoundError:
        pass
    # Publish a complete identity in one step. An interrupted first request
    # must never leave an empty owner marker that prevents every future retry.
    fd, tmp_name = tempfile.mkstemp(dir=stamp.parent, prefix=".checkpoint-id-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(uuid.uuid4().hex)
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            os.link(tmp_name, stamp)
        except FileExistsError:
            pass
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    return stamp.read_text()


def validate(entries, *, quota, max_entries):
    if not isinstance(entries, list) or len(entries) > min(max_entries, MAX_ENTRIES):
        raise ValueError("Workspace checkpoint exceeds the entry limit")
    nodes = {}
    total = 0
    for entry in entries:
        path = entry["path"]
        if (
            not isinstance(path, str)
            or not path
            or path.startswith("/")
            or "\\" in path
            or "\x00" in path
            or len(path) > 4096
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or path in nodes
        ):
            raise ValueError("Invalid workspace checkpoint path")
        kind = entry["kind"]
        if kind == "file":
            size = entry["size"]
            if (
                type(size) is not int
                or size < 0
                or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])
            ):
                raise ValueError("Invalid checkpoint file")
            total += size
        elif kind not in {"directory", "link"}:
            raise ValueError("Unsupported checkpoint entry")
        if type(entry["mode"]) is not int or not 0 <= entry["mode"] <= 0o777:
            raise ValueError("Invalid checkpoint mode")
        nodes[path] = kind
    if total > quota:
        raise ValueError("Workspace checkpoint exceeds the workspace quota")
    for entry in entries:
        parent = posixpath.dirname(entry["path"])
        if parent and nodes.get(parent) != "directory":
            raise ValueError("Invalid checkpoint parent")
        if entry["kind"] == "link":
            target = entry["target"]
            # Permit package bin links to captured files. Never traverse a link to resolve one.
            if (
                not isinstance(target, str)
                or target.startswith("/")
                or "\x00" in target
                or "\\" in target
            ):
                raise ValueError("Invalid checkpoint link")
            parts = list(PurePosixPath(parent).parts)
            for part in target.split("/"):
                if part == "..":
                    if not parts or nodes.get("/".join(parts)) != "directory":
                        raise ValueError("Checkpoint link leaves its directory tree")
                    parts.pop()
                elif part not in {"", "."}:
                    if parts and nodes.get("/".join(parts)) != "directory":
                        raise ValueError("Checkpoint link traverses a non-directory")
                    parts.append(part)
            if nodes.get("/".join(parts)) not in {"file", "directory"}:
                raise ValueError(
                    "Checkpoint link must resolve to a captured file or directory"
                )
    return total


def encode(entries, blobs, limit):
    stream = io.BytesIO()
    with zipfile.ZipFile(
        stream, "w", compression=zipfile.ZIP_STORED, allowZip64=False
    ) as archive:
        archive.writestr(
            "manifest.json", json.dumps(entries, separators=(",", ":")).encode()
        )
        for digest, data in blobs.items():
            if stream.tell() + len(data) > limit:
                raise ValueError("Checkpoint transfer exceeds the configured limit")
            archive.writestr(digest, data)
    if stream.tell() > limit:
        raise ValueError("Checkpoint transfer exceeds the configured limit")
    return stream.getvalue()


def decode(payload, limit, quota, max_entries):
    if len(payload) > limit:
        raise ValueError("Checkpoint transfer exceeds the configured limit")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        infos = archive.infolist()
        if not infos or len(infos) > min(MAX_ENTRIES, max_entries) + 1:
            raise ValueError("Invalid checkpoint archive")
        if (
            any(i.compress_type != zipfile.ZIP_STORED for i in infos)
            or sum(i.file_size for i in infos) > limit
        ):
            raise ValueError("Invalid checkpoint archive size")
        names = set(archive.namelist())
        if len(names) != len(infos) or "manifest.json" not in names:
            raise ValueError("Invalid checkpoint archive names")
        entries = json.loads(archive.read("manifest.json"))
        validate(entries, quota=quota, max_entries=max_entries)
        expected = {e["sha256"]: e["size"] for e in entries if e["kind"] == "file"}
        blobs = {}
        for name in names - {"manifest.json"}:
            if name not in expected:
                raise ValueError("Unexpected checkpoint blob")
            data = archive.read(name)
            if len(data) != expected[name] or hashlib.sha256(data).hexdigest() != name:
                raise ValueError("Corrupt checkpoint blob")
            blobs[name] = data
    return entries, blobs


def blob_size(size):
    # A ZIP_STORED entry with a 64-byte ASCII digest name has two headers.
    return size + 76 + 2 * 64


def _identity(info):
    return [
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    ]


def _scan(root: Path, known, limit, max_entries, quota, *, replacing=False):
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Durable workspace is absent")
    entries, blobs = [], {}
    identities = [_identity(root.lstat())]
    transfer_bytes = 0
    total = 0

    def fail(error):
        raise error

    for directory, directories, files in os.walk(root, followlinks=False, onerror=fail):
        directories.sort()
        for name in sorted(directories + files):
            if len(entries) >= min(MAX_ENTRIES, max_entries):
                raise ValueError("Workspace checkpoint exceeds the entry limit")
            path = Path(directory, name)
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            identities.append(_identity(info))
            entry = {"path": relative, "mode": info.st_mode & 0o777}
            if stat.S_ISDIR(info.st_mode):
                if (
                    replacing
                    and os.geteuid() not in (0, info.st_uid)
                    and any(path.iterdir())
                ):
                    raise BoxSessionConflictError(
                        "Cannot replace a non-empty directory owned by another user. Save a checkpoint and restore it on a fresh Runtime"
                    )
                entry["kind"] = "directory"
            elif stat.S_ISLNK(info.st_mode):
                entry.update(kind="link", target=os.readlink(path))
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
                if total > quota:
                    raise ValueError("Workspace checkpoint exceeds the workspace quota")
                data = read_workspace_file(str(root), relative, limit)
                digest = hashlib.sha256(data).hexdigest()
                entry.update(kind="file", size=len(data), sha256=digest)
                if (
                    known is not None
                    and digest not in known
                    and digest not in blobs
                    and transfer_bytes + blob_size(len(data)) <= limit
                ):
                    transfer_bytes += blob_size(len(data))
                    blobs[digest] = data
            else:
                raise ValueError("Workspace contains a special file")
            entries.append(entry)
    return entries, blobs, identities


def capture_page(root, known, limit, quota, max_entries, frozen=None):
    """Read one bounded page. A continuation reuses the first quiescent tree manifest."""
    if frozen is None:
        entries, blobs, identities = _scan(root, known, limit, max_entries, quota)
    else:
        entries, identities = json.loads(frozen)
        blobs = {}
    validate(entries, quota=quota, max_entries=max_entries)
    budget = limit - len(encode(entries, {}, limit))
    max_file_entry = budget
    needed = {e["sha256"] for e in entries if e["kind"] == "file"} - known
    page = {}
    for entry in entries:
        if entry["kind"] != "file":
            continue
        key, size = entry["sha256"], entry["size"]
        cost = blob_size(size)
        if cost > max_file_entry:
            raise ValueError("A single checkpoint file exceeds the page transfer limit")
        if key not in needed or key in page or cost > budget:
            continue
        data = blobs.get(key)
        if data is None:
            data = read_workspace_file(str(root), entry["path"], size)
            if len(data) != size or hashlib.sha256(data).hexdigest() != key:
                raise ValueError("The file changed during checkpoint capture")
        page[key] = data
        budget -= cost
    pending = None
    if needed - page.keys():
        pending = (
            frozen or json.dumps([entries, identities], separators=(",", ":")).encode()
        )
    if frozen is not None:
        # Recheck the recorded directories (including the root) as well as files: an added
        # path, rename, chmod or rewrite between pages invalidates the snapshot. No rehash.
        children = {root: set()}
        paths = [root]
        for entry in entries:
            path = root / entry["path"]
            paths.append(path)
            children[path.parent].add(path.name)
            if entry["kind"] == "directory":
                children[path] = set()
        try:
            for path, expected in zip(paths, identities):
                if _identity(path.lstat()) != expected or (
                    path in children and set(os.listdir(path)) != children[path]
                ):
                    raise ValueError("The workspace changed between checkpoint pages")
        except OSError as exc:
            raise ValueError("The workspace changed between checkpoint pages") from exc
    return encode(entries, page, limit), pending


def capture(root: Path, known, limit, quota, max_entries):
    archive, _ = capture_page(root, set(known), limit, quota, max_entries)
    return archive


def verify_tree(root, entries, limit, quota, max_entries, *, replacing=False):
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Target workspace is absent or invalid")
    actual, _, _ = _scan(root, None, limit, max_entries, quota, replacing=replacing)
    validate(actual, quota=quota, max_entries=max_entries)
    if actual != entries:
        raise ValueError("Target workspace already exists and differs from checkpoint")
    stage = root.with_suffix(".checkpoint-staging")
    if (stage / "publishing").is_file():
        # The final page holds the owner lock through rename. A surviving marker
        # therefore belongs to a completed/interrupted final install, not a live transfer.
        discard_stage(root, None)


def _open_directory(path: Path, info):
    if stat.S_IMODE(info.st_mode) & 0o700 == 0o700:
        return
    try:
        path.chmod(0o700)
    except PermissionError:
        # Root in a container with DAC_OVERRIDE but no FOWNER may not chmod a
        # sandbox-owned directory, yet can still delete it. rmtree decides.
        pass


def remove_private_tree(tree: Path):
    """Delete an exclusively held, stopped tree, including read-only directories."""
    try:
        info = tree.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(tree)
    # Unlink needs write access on the parent. Never chmod a file or link target.
    _open_directory(tree, info)
    for parent, directories, _ in os.walk(tree, followlinks=False):
        for name in directories:
            child = Path(parent, name)
            info = child.lstat()
            # Removing an empty directory only needs write access to its parent.
            if stat.S_ISDIR(info.st_mode) and os.geteuid() in (0, info.st_uid):
                _open_directory(child, info)
    shutil.rmtree(tree)


def discard_stage(root, attempt):
    stage = root.with_suffix(".checkpoint-staging")
    marker = stage / "attempt"
    if attempt is None or (
        not stage.is_symlink() and marker.is_file() and marker.read_text() == attempt
    ):
        remove_private_tree(stage)


def manifest_digest(entries) -> str:
    """Compare content, names, permissions and links independent of JSON key order."""
    canonical = json.dumps(
        sorted(entries, key=lambda item: item["path"]),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def atomic_checkout_available() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    import ctypes

    return hasattr(ctypes.CDLL(None), "renameat2")


def _exchange(left: Path, right: Path) -> None:
    """Atomically swap sibling trees on one filesystem. Never fall back to two renames."""
    import ctypes

    if not atomic_checkout_available():
        raise ValueError("Atomic workspace checkout is unavailable")
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    # AT_FDCWD = -100, RENAME_EXCHANGE = 2. Both names must exist on the same mount.
    if rename(-100, os.fsencode(left), -100, os.fsencode(right), 2):
        error = ctypes.get_errno()
        raise OSError(error, f"Atomic workspace checkout failed: {os.strerror(error)}")


def _staged_file(path, size):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == size


def _rewind_staging(stage, ordered, destinations):
    """Recover moved page files after a failed final install, including a worker restart."""
    staging = stage / "workspace"
    if not os.path.lexists(staging):
        return
    if not stat.S_ISDIR(staging.lstat().st_mode):
        raise ValueError("Invalid checkpoint staging directory")
    # Restore traversal and write access top down before touching the children.
    staging.chmod(0o700)
    for entry in ordered:
        path = staging / entry["path"]
        if not os.path.lexists(path):
            continue
        if entry["kind"] == "directory":
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise ValueError("Invalid checkpoint staging directory")
            path.chmod(0o700)
        elif entry["kind"] == "file":
            digest = entry["sha256"]
            if destinations.get(digest) == entry["path"]:
                if not _staged_file(path, entry["size"]):
                    raise ValueError("Invalid checkpoint staging file")
                path.chmod(0o600)
                os.rename(path, stage / digest)
    shutil.rmtree(staging)


def hydrate(
    root: Path,
    payload,
    limit,
    quota,
    max_entries,
    attempt,
    first,
    last,
    *,
    replace_digest=None,
    owner_uid: int | None = None,
):
    entries, blobs = decode(payload, limit, quota, max_entries)
    stage = root.with_suffix(".checkpoint-staging")
    manifest_hash = hashlib.sha256(
        json.dumps(entries, separators=(",", ":")).encode()
    ).hexdigest()
    if replace_digest is not None:
        if not atomic_checkout_available():
            raise ValueError("Atomic workspace checkout is unavailable")
        if first:
            # The private staging prefix also counts toward the host's byte limit.
            path_max = os.pathconf(root.parent, "PC_PATH_MAX")
            if path_max > 0 and any(
                len(os.fsencode(stage / "workspace" / e["path"])) >= path_max
                for e in entries
            ):
                raise BoxSessionConflictError("The target workspace path is too long")
        manifest_hash += ":" + replace_digest
    if first:
        if stage.exists():
            discard_stage(root, None)
        stage.mkdir(mode=0o700)
        (stage / "attempt").write_text(attempt)
        (stage / "manifest").write_text(manifest_hash)
    if (stage / "attempt").read_text() != attempt or (
        stage / "manifest"
    ).read_text() != manifest_hash:
        raise ValueError("Stale workspace checkpoint restore page")
    if not last:
        for digest, data in blobs.items():
            (stage / digest).write_bytes(data)
        return
    sizes = {e["sha256"]: e["size"] for e in entries if e["kind"] == "file"}
    reusable = {}
    if replace_digest is not None:
        # Under the owner lock, a failed source scan proves this attempt
        # has not swapped the tree. Keep the exchange outside this handler.
        try:
            current, _, _ = _scan(root, None, limit, max_entries, quota, replacing=True)
        except (ValueError, OSError) as exc:
            reason = (
                str(exc)
                if isinstance(exc, ValueError)
                else exc.strerror or type(exc).__name__
            )
            raise BoxSessionConflictError(
                f"Cannot verify the current workspace before checkout ({reason})"
            ) from exc
        current_digest = manifest_digest(current)
        if current_digest == manifest_digest(entries):
            # The last response or the database commit may have been lost.
            discard_stage(root, attempt)
            return
        if current_digest != replace_digest:
            raise BoxSessionConflictError(
                "Workspace has unsaved changes. Save a checkpoint before switching versions"
            )
        # Copy unchanged bytes directly into the private tree, without a second
        # staging copy or a writable link to the previous version.
        reusable = {e["sha256"]: e["path"] for e in current if e["kind"] == "file"}
    if replace_digest is None and os.path.lexists(root):
        verify_tree(root, entries, limit, quota, max_entries)
        discard_stage(root, attempt)
        return
    ordered = sorted(entries, key=lambda e: len(PurePosixPath(e["path"]).parts))
    # The final consumer takes the staged inode. Earlier consumers need independent
    # copies so chmod, edits and cleanup of one path never affect another.
    destinations = {
        entry["sha256"]: entry["path"]
        for entry in ordered
        if entry["kind"] == "file" and entry["sha256"] not in reusable
    }
    _rewind_staging(stage, ordered, destinations)
    for digest, data in blobs.items():
        (stage / digest).write_bytes(data)
    if any(not _staged_file(stage / key, sizes[key]) for key in destinations):
        raise ValueError("Incomplete checkpoint restore")
    staging = stage / "workspace"
    staging.mkdir(mode=0o700)
    for entry in ordered:
        path = staging / entry["path"]
        if entry["kind"] == "directory":
            path.mkdir(mode=0o700)
        elif entry["kind"] == "file":
            digest = entry["sha256"]
            if destinations.get(digest) == entry["path"]:
                if os.path.lexists(path):
                    raise FileExistsError(path)
                os.rename(stage / digest, path)
            else:
                with path.open("xb") as output:
                    if digest in reusable:
                        output.write(
                            read_workspace_file(
                                str(root), reusable[digest], entry["size"]
                            )
                        )
                    else:
                        with (stage / digest).open("rb") as source:
                            shutil.copyfileobj(source, output)
            path.chmod(entry["mode"])
        else:
            path.symlink_to(entry["target"])
    for entry in reversed(ordered):
        if owner_uid is not None:
            os.chown(
                staging / entry["path"], owner_uid, owner_uid, follow_symlinks=False
            )
        if entry["kind"] == "directory":
            (staging / entry["path"]).chmod(entry["mode"])
    if owner_uid is not None:
        os.chown(staging, owner_uid, owner_uid, follow_symlinks=False)
    (stage / "publishing").touch()
    if replace_digest is None:
        os.rename(staging, root)
    else:
        # Check the assembled bytes, including those received on earlier pages.
        verify_tree(staging, entries, limit, quota, max_entries)
        _exchange(staging, root)
    # Publication is complete. Keep the journal for the next cleanup attempt.
    try:
        discard_stage(root, attempt)
    except OSError:
        logging.getLogger(__name__).warning(
            "Published checkpoint but could not remove staging", exc_info=True
        )
