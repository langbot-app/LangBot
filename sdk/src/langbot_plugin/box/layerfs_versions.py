"""LayerFS operations on a sleeping, exclusively held, single-owner project."""

from __future__ import annotations

import base64
import hashlib
import json
import re

from .errors import BoxError, BoxExecutionOutcomeUnknownError, BoxValidationError
from .layerfs_cli import LayerFSError, TEXT_LIMIT, validate_text
from .workspace_checkpoint import read_writer

VERSION_ACTIONS = (
    "list",
    "files",
    "read",
    "diff",
    "fork",
    "switch",
    "drop",
    "write",
    "merge",
)
_MAX_BRANCHES = 8
_HISTORY_WINDOW = 16
_PAGE = 100


def _token(value) -> str:
    raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def _branch(value) -> str:
    if not isinstance(value, str) or not re.fullmatch("[a-z][a-z0-9-]{0,31}", value):
        raise BoxValidationError("Invalid project branch")
    return value


def _state(volume):
    """Resolve opaque API IDs only against this project's visible revisions."""
    cli, active = volume.cli, volume.branch
    heads = cli.branches()
    if active not in heads or "main" not in heads or len(heads) > _MAX_BRANCHES:
        raise BoxValidationError("Inconsistent project branches")
    branches = {_branch(name): _token(commit) for name, commit in heads.items()}
    # A freshly forked branch may have no commits of its own yet.
    history = cli.history(active)[:_HISTORY_WINDOW]
    refs = {_token(commit): commit for commit in [*reversed(history), *heads.values()]}
    stamp = read_writer(volume.version_stamp)
    if not re.fullmatch("[a-f0-9]{32}", stamp):
        raise BoxValidationError("Invalid project writer stamp")
    result = {
        "revision": _token([volume.generation, stamp, active, branches]),
        "branches": branches,
        "active": active,
        "versions": list(refs),
        "atomic_checkout": True,
        "checkout": None,
        "roots": [],
        "unsaved_changes": False,
    }
    return result, heads, refs


def _path(value) -> str:
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= 4096
        or "\\" in value
        or "\0" in value
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise BoxValidationError("Expected a relative project file path")
    return value


def _tree(cli, commit):
    entries = {}
    kinds = {"file": "file", "dir": "directory", "symlink": "link"}
    for entry in cli.tree(commit):
        path = _path(entry["path"])
        if path in entries or entry["kind"] not in kinds:
            raise BoxValidationError("Invalid LayerFS tree entry")
        entries[path] = kinds[entry["kind"]]
    return entries


def _page(entries, offset):
    page = entries[offset : offset + _PAGE]
    end = offset + len(page)
    return {"entries": page, "next_offset": end if end < len(entries) else None}


def _diff(cli, before, after, offset):
    # Public offsets are local to the two revisions. Never pass a user-supplied
    # cursor to LayerFS. Normalize its cursor pages into the public page size.
    changes = {
        "added": "added",
        "removed": "deleted",
        "modified": "modified",
        "identity": "modified",
        "mtime": "modified",
    }
    cursor, skipped = None, 0
    entries = []
    while True:
        result = cli.diff(before, after, limit=1000, cursor=cursor)
        for change in result["items"]:
            if skipped < offset:
                skipped += 1
                continue
            if len(entries) == _PAGE:
                return {"entries": entries, "next_offset": offset + _PAGE}
            if change["change"] not in changes:
                raise BoxValidationError("Unknown LayerFS change")
            entries.append(
                {"path": _path(change["path"]), "change": changes[change["change"]]}
            )
        if not result.get("next_cursor"):
            return {"entries": entries, "next_offset": None}
        if not result["items"] or result["next_cursor"] == cursor:
            raise BoxValidationError("Invalid LayerFS diff continuation")
        cursor = result["next_cursor"]


def _read(cli, commit, path):
    path = _path(path)
    parts = path.split("/")
    # Avoid unbounded process creation for deeply nested names. The common
    # case looks up only the file and its parents, without a project scan.
    tree = _tree(cli, commit) if len(parts) > 8 else None
    for i in range(1, len(parts)):
        parent = "/".join(parts[:i])
        is_dir = (
            tree.get(parent) == "directory"
            if tree is not None
            else cli.stat(commit, parent)["kind"] == "dir"
        )
        if not is_dir:
            raise BoxValidationError("Invalid project file parent")
    info = cli.stat(commit, path)
    if info["kind"] != "file" or not 0 <= info["size"] <= TEXT_LIMIT:
        raise BoxValidationError(
            f"Select a regular text file up to {TEXT_LIMIT // 1024} KiB"
        )
    data = cli.read(commit, path)
    if len(data) != info["size"]:
        raise BoxValidationError("LayerFS returned an incomplete file")
    entry = {
        "path": path,
        "kind": "file",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    return {"entry": entry, "content_base64": base64.b64encode(data).decode("ascii")}


def _check_size(volume, count, size):
    if count > volume.max_entries or (
        volume.quota_mb and size > volume.quota_mb * 1024**2
    ):
        raise BoxValidationError("Project would exceed its workspace quota")


def _bytes(volume, commit, entries):
    # commit.get excludes symbolic links. Account for the same bytes as the
    # mounted directory scan without launching one CLI process per unbounded link.
    if not volume.quota_mb:
        return 0
    links = [p for p, kind in entries.items() if kind == "link"]
    if len(links) > 32:
        raise BoxValidationError("Too many links for direct workspace quota inspection")
    return volume.cli.size(commit) + sum(
        volume.cli.stat(commit, p)["size"] for p in links
    )


def _prepare_write(volume, head, path, encoded):
    cli = volume.cli
    if not isinstance(encoded, str) or len(encoded) > 4 * ((TEXT_LIMIT + 2) // 3):
        raise BoxValidationError("Invalid LayerFS write size")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise BoxValidationError("Invalid file encoding") from None
    try:
        validate_text(data)
    except LayerFSError as exc:
        raise BoxValidationError(str(exc)) from exc
    entries = _tree(cli, head)
    parts = path.split("/")
    if (
        parts[0] in {".skills", ".langbot-snapshots", "inbox", "outbox"}
        or entries.get(path, "file") != "file"
        or any(
            entries.get("/".join(parts[:i])) != "directory"
            for i in range(1, len(parts))
        )
    ):
        raise BoxValidationError(
            "Select a writable file in an existing project directory"
        )
    old = cli.stat(head, path)["size"] if path in entries else 0
    _check_size(
        volume,
        len(entries) + int(path not in entries),
        _bytes(volume, head, entries) - old + len(data),
    )
    return data


def operate(volume, request: dict) -> dict:
    """Only the provider owns the branch files and store, under its owner lock."""
    action = request.get("action")
    if action not in VERSION_ACTIONS:
        raise BoxValidationError("Unsupported LayerFS workspace operation")
    state, heads, refs = _state(volume)
    if action == "list":
        return state
    cli, active = volume.cli, state["active"]
    head = heads[active]
    if action in ("files", "read", "diff", "fork"):
        commit = refs.get(request.get("version"))
        if commit is None:
            raise BoxValidationError("Unknown checkpoint version")
        if action == "read":
            return _read(cli, commit, request["path"])
        offset = request.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= 200_000:
            raise BoxValidationError("Invalid workspace offset")
        if action == "diff":
            return _diff(cli, commit, head, offset)
        if action == "files":
            rows = _tree(cli, commit)
            return _page(
                [{"path": path, "kind": rows[path]} for path in sorted(rows)], offset
            )

    if request.get("expected_revision") != state["revision"]:
        raise BoxValidationError("Checkpoint changed. Refresh the version list")

    if action == "write":
        path = _path(request.get("path"))
        data = _prepare_write(volume, head, path, request.get("content_base64"))
    else:
        branch = _branch(request.get("branch"))
        if action == "fork":
            if branch in heads or len(heads) >= _MAX_BRANCHES:
                raise BoxValidationError(
                    "Branch already exists or the branch limit was reached"
                )
        elif (
            branch not in heads
            or branch == active
            or (action == "drop" and branch == "main")
        ):
            raise BoxValidationError("Select a different existing project branch")
        if action in ("switch", "merge"):
            source = heads[branch]
            entries = _tree(cli, source)
            size = _bytes(volume, source, entries)
            if action == "merge":
                # Conservatively reserve both inputs. Reject newer-write-wins
                # policies that would silently resolve application conflicts.
                current = _tree(cli, head)
                if ".lww" in entries or ".lww" in current:
                    raise BoxValidationError(
                        "Merge requires a project without .lww rules"
                    )
                entries.update(current)
                size += _bytes(volume, head, current)
            _check_size(volume, len(entries), size)

    # Advance before dispatch so a lost response, including an A -> B -> A
    # branch rotation, never makes a previous mutation ticket usable again.
    volume.advance_stamp()
    expected_heads = dict(heads)
    if action == "write":
        expected_heads[active] = cli.write(active, path, data, expected=head)
    elif action == "fork":
        cli.fork(branch, commit)
        expected_heads[branch] = commit
    elif action == "drop":
        cli.delete_branch(branch)
        del expected_heads[branch]
    elif action == "switch":
        volume.set_branch(branch)
        active = branch
    elif action == "merge":
        expected_heads[active] = cli.merge(active, branch, expected=head)
    try:
        current, actual, _ = _state(volume)
        if actual != expected_heads or active != current["active"]:
            raise BoxValidationError("Unexpected project state")
        return current
    except (OSError, BoxError) as exc:
        raise BoxExecutionOutcomeUnknownError(
            "Project changed but its receipt is unavailable. Refresh before proceeding"
        ) from exc
