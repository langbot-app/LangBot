"""Portable, content-addressed snapshot of a quiescent private workspace."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import stat
import tempfile
import uuid
import zipfile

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


def _scan(root: Path, known, limit, max_entries, quota):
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
                    digest not in known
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


def verify_tree(root, entries, limit, quota, max_entries):
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Target workspace is absent or invalid")
    known = {e["sha256"] for e in entries if e["kind"] == "file"}
    actual, _, _ = _scan(root, known, limit, max_entries, quota)
    validate(actual, quota=quota, max_entries=max_entries)
    if actual != entries:
        raise ValueError("Target workspace already exists and differs from checkpoint")
    stage = root.with_suffix(".checkpoint-staging")
    if (stage / "publishing").is_file():
        # The final page holds the owner lock through rename. A surviving marker
        # therefore belongs to a completed/interrupted final install, not a live transfer.
        discard_stage(root, None)


def discard_stage(root, attempt):
    stage = root.with_suffix(".checkpoint-staging")
    marker = stage / "attempt"
    if stage.is_dir() and (
        attempt is None or (marker.is_file() and marker.read_text() == attempt)
    ):
        shutil.rmtree(stage)


def hydrate(root: Path, payload, limit, quota, max_entries, attempt, first, last):
    entries, blobs = decode(payload, limit, quota, max_entries)
    stage = root.with_suffix(".checkpoint-staging")
    manifest_hash = hashlib.sha256(
        json.dumps(entries, separators=(",", ":")).encode()
    ).hexdigest()
    if first:
        if stage.exists():
            shutil.rmtree(stage)
        stage.mkdir(mode=0o700)
        (stage / "attempt").write_text(attempt)
        (stage / "manifest").write_text(manifest_hash)
    if (stage / "attempt").read_text() != attempt or (
        stage / "manifest"
    ).read_text() != manifest_hash:
        raise ValueError("Stale workspace checkpoint restore page")
    for digest, data in blobs.items():
        (stage / digest).write_bytes(data)
    if not last:
        return
    sizes = {e["sha256"]: e["size"] for e in entries if e["kind"] == "file"}
    if any(
        not (stage / key).is_file() or (stage / key).stat().st_size != size
        for key, size in sizes.items()
    ):
        raise ValueError("Incomplete checkpoint restore")
    if os.path.lexists(root):
        verify_tree(root, entries, limit, quota, max_entries)
        discard_stage(root, attempt)
        return
    with tempfile.TemporaryDirectory(prefix=".hydrate-", dir=root.parent) as temporary:
        staging = Path(temporary, "workspace")
        staging.mkdir(mode=0o700)
        for entry in sorted(entries, key=lambda e: len(PurePosixPath(e["path"]).parts)):
            path = staging / entry["path"]
            if entry["kind"] == "directory":
                path.mkdir(mode=0o700)
            elif entry["kind"] == "file":
                with path.open("xb") as output:
                    with (stage / entry["sha256"]).open("rb") as source:
                        shutil.copyfileobj(source, output)
                path.chmod(entry["mode"])
            else:
                path.symlink_to(entry["target"])
        for entry in reversed(
            sorted(entries, key=lambda e: len(PurePosixPath(e["path"]).parts))
        ):
            if entry["kind"] == "directory":
                (staging / entry["path"]).chmod(entry["mode"])
        (stage / "publishing").touch()
        os.rename(staging, root)
    discard_stage(root, attempt)
