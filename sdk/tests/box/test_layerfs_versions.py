"""The provider's native operations never start a session or use a host path from the caller."""

import base64
import os
import sys
from uuid import uuid4

import pytest

from langbot_plugin.box.errors import (
    BoxError,
    BoxExecutionOutcomeUnknownError,
    BoxValidationError,
)
from langbot_plugin.box.layerfs_cli import LayerFSError, TEXT_LIMIT
from langbot_plugin.box.layerfs_versions import operate
from langbot_plugin.box.workspace_operations import WorkspaceOperation


class _Project:
    """Model native commit IDs and an active branch, independent of the API IDs."""

    def __init__(self, root):
        self.version_stamp = root / "stamp"
        self.generation = 1
        self.quota_mb = 1
        self.max_entries = 5
        self.branch = "main"
        self.cli = self
        self.trees = {"a" * 66: {"hello": b"ok"}}
        self.lines = {"main": list(self.trees)}
        self.writes = 0

    def set_branch(self, name):
        self.branch = name

    def advance_stamp(self):
        self.version_stamp.write_text(uuid4().hex)

    def branches(self):
        return {name: commits[-1] for name, commits in self.lines.items()}

    def history(self, branch):
        return list(reversed(self.lines[branch]))

    def tree(self, commit):
        return [
            {"path": path, "kind": "file" if value is not None else "symlink"}
            for path, value in self.trees[commit].items()
        ]

    def size(self, commit):
        return sum(len(v) for v in self.trees[commit].values() if v is not None)

    def read(self, commit, path):
        return self.trees[commit][path]

    def stat(self, commit, path):
        value = self.read(commit, path)
        if value is None:
            return {"kind": "symlink", "size": 1}
        return {"kind": "file", "size": len(value)}

    def write(self, branch, path, data, *, expected):
        assert expected == self.lines[branch][-1]
        self.writes += 1
        commit = uuid4().hex
        self.trees[commit] = {**self.trees[expected], path: data}
        self.lines[branch].append(commit)
        return commit

    def fork(self, name, version):
        self.lines[name] = [version]

    def delete_branch(self, name):
        del self.lines[name]

    def merge(self, target, source, *, expected):
        assert expected == self.lines[target][-1]
        self.lines[target].append(self.lines[source][-1])
        return self.lines[target][-1]

    def diff(self, before, after, *, limit, cursor):
        assert before != after
        start = int(cursor or 0)
        page = [
            {"path": str(i), "change": "removed"}
            for i in range(start, min(102, start + min(60, limit)))
        ]
        return {
            "items": page,
            "next_cursor": str(start + len(page)) if start + len(page) < 102 else None,
        }


def _contract(call):
    def write(state, text):
        return call(
            "write",
            expected_revision=state["revision"],
            path="file.txt",
            content_base64=base64.b64encode(text.encode()).decode(),
        )

    original = write(call("list"), "你好\n")
    version = original["branches"]["main"]
    forked = call(
        "fork", branch="draft", version=version, expected_revision=original["revision"]
    )
    draft = call("switch", branch="draft", expected_revision=forked["revision"])
    main = call("switch", branch="main", expected_revision=draft["revision"])
    assert main["branches"] == forked["branches"]
    assert main["revision"] != forked["revision"]
    with pytest.raises(BoxValidationError, match="changed"):
        write(forked, "stale")
    draft = call("switch", branch="draft", expected_revision=main["revision"])
    saved = write(draft, "new")
    assert saved["branches"]["main"] == version
    assert saved["branches"]["draft"] != version
    assert call("diff", version=version)["entries"]
    assert any(
        entry["path"] == "file.txt"
        for entry in call("files", version=version)["entries"]
    )
    old = call("read", path="file.txt", version=version)
    assert base64.b64decode(old["content_base64"]).decode() == "你好\n"
    main = call("switch", branch="main", expected_revision=saved["revision"])
    merged = call("merge", branch="draft", expected_revision=main["revision"])
    updated = merged["branches"]["main"]
    assert updated != version
    assert (
        base64.b64decode(
            call("read", path="file.txt", version=updated)["content_base64"]
        )
        == b"new"
    )
    dropped = call("drop", branch="draft", expected_revision=merged["revision"])
    assert dropped["branches"] == {"main": updated}
    assert dropped["revision"] == call("list")["revision"]
    with pytest.raises(BoxValidationError, match="Unknown"):
        call("files", version="f" * 32)


def test_native_versions(tmp_path):
    project = _Project(tmp_path)
    _contract(lambda action, **kw: operate(project, {"action": action, **kw}))
    assert project.writes == 2


@pytest.mark.parametrize("size", [TEXT_LIMIT - 1, TEXT_LIMIT])
def test_base64_padding_does_not_reduce_text_limit(tmp_path, size):
    project = _Project(tmp_path)
    state = operate(project, {"action": "list"})
    encoded = base64.b64encode(b"x" * size).decode()
    saved = operate(
        project,
        {
            "action": "write",
            "expected_revision": state["revision"],
            "path": "note",
            "content_base64": encoded,
        },
    )
    version = saved["branches"]["main"]
    result = operate(project, {"action": "read", "path": "note", "version": version})
    assert result["content_base64"] == encoded


def test_no_unconfirmed_replay(tmp_path, monkeypatch):
    project = _Project(tmp_path)
    current = operate(project, {"action": "list"})
    original = project.branches
    request = {
        "action": "write",
        "path": "p",
        "content_base64": "YQ==",
        "expected_revision": current["revision"],
    }

    def fail_after_write():
        if project.writes:
            raise BoxError("receipt unavailable")
        return original()

    monkeypatch.setattr(project, "branches", fail_after_write)
    with pytest.raises(BoxExecutionOutcomeUnknownError):
        operate(project, request)
    monkeypatch.setattr(project, "branches", original)
    with pytest.raises(BoxValidationError, match="changed"):
        operate(project, request)
    assert project.writes == 1


def test_branch_and_quota_boundaries(tmp_path):
    project = _Project(tmp_path)
    old = operate(project, {"action": "list"})
    request = {
        "action": "write",
        "path": "p",
        "content_base64": "YQ==",
        "expected_revision": old["revision"],
    }
    project.max_entries = 1
    with pytest.raises(BoxValidationError, match="quota"):
        operate(project, request)
    project.max_entries = 5
    project.trees["a" * 66]["symlink"] = None
    for path in (
        "symlink",
        "symlink/doc",
        "../doc",
        "/root",
        "dir//x",
        ".skills/doc",
        "outbox/doc",
    ):
        with pytest.raises(BoxValidationError):
            operate(project, {**request, "path": path})
    for data in (b"\0", b"\xff", b"x" * (TEXT_LIMIT + 1), b"\n" * TEXT_LIMIT):
        with pytest.raises(BoxValidationError):
            operate(
                project, {**request, "content_base64": base64.b64encode(data).decode()}
            )
    project.trees["a" * 66]["big"] = b"z" * 1024**2
    with pytest.raises(BoxValidationError, match="quota"):
        operate(project, request)
    assert project.writes == 0
    project.generation += 1
    with pytest.raises(BoxValidationError, match="changed"):
        operate(project, request)


def test_pagination_and_merge_policy(tmp_path):
    project = _Project(tmp_path)
    initial = operate(project, {"action": "list"})
    version = initial["branches"]["main"]
    project.fork("topic", "a" * 66)
    project.write("main", ".lww", b"*", expected="a" * 66)
    first = operate(project, {"action": "diff", "version": version})
    assert first["next_offset"] == len(first["entries"]) == 100
    assert first["entries"][0] == {"path": "0", "change": "deleted"}
    second = operate(project, {"action": "diff", "version": version, "offset": 100})
    assert second["next_offset"] is None and len(second["entries"]) == 2
    current = operate(project, {"action": "list"})
    with pytest.raises(BoxValidationError, match="lww"):
        operate(
            project,
            {
                "action": "merge",
                "branch": "topic",
                "expected_revision": current["revision"],
            },
        )
    assert operate(project, {"action": "list"}) == current


@pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or not os.getenv("LANGBOT_BOX_LAYERFS_TEST_CLI"),
    reason="requires the operator-selected Linux LayerFS binary",
)
def test_real_layerfs_without_sandbox(tmp_path, monkeypatch):
    from langbot_plugin.box.layerfs_workspace import LayerFSWorkspace

    monkeypatch.setenv(
        "LANGBOT_BOX_LAYERFS_BIN", os.environ["LANGBOT_BOX_LAYERFS_TEST_CLI"]
    )

    def call(action, **kwargs):
        validated = WorkspaceOperation(action=action, **kwargs)
        # Reopen for every call to catch in-memory-only branch and stamp state.
        volume = LayerFSWorkspace(tmp_path / "project.layerfs", 1)
        return volume.operate(
            validated.model_dump(exclude_none=True), quota_mb=2, max_entries=1024
        )

    _contract(call)
    current = call("list")
    # A real conflicting merge must preserve both revisions. Its failed
    # request still retires the ticket, so callers have to read back first.
    fork = call(
        "fork",
        version=current["branches"]["main"],
        branch="topic",
        expected_revision=current["revision"],
    )
    topic = call("switch", branch="topic", expected_revision=fork["revision"])
    saved = call(
        "write",
        path="file.txt",
        content_base64="YWJj",
        expected_revision=topic["revision"],
    )
    main = call("switch", branch="main", expected_revision=saved["revision"])
    updated = call(
        "write",
        path="file.txt",
        content_base64="eHl6",
        expected_revision=main["revision"],
    )
    with pytest.raises(LayerFSError):
        call("merge", branch="topic", expected_revision=updated["revision"])
    result = call("list")
    assert result["branches"] == updated["branches"]
    assert result["revision"] != updated["revision"]
    encoded = base64.b64encode(b"x" * TEXT_LIMIT).decode()
    boundary = call(
        "write",
        path="boundary.txt",
        expected_revision=result["revision"],
        content_base64=encoded,
    )
    current = call("read", path="boundary.txt", version=boundary["branches"]["main"])
    assert current["content_base64"] == encoded
