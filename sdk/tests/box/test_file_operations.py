"""The same records must survive the wire and execution in a standalone guest."""

import base64
import json
import os
import subprocess
import signal

import pytest

from langbot_plugin.box import file_operations as operations
from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.box.file_operations import (
    build_command,
    parse_request,
    validate_mounts,
    validate_result,
)
from langbot_plugin.box.models import BoxArtifactMountSpec

ROOT = "/workspace"


@pytest.mark.parametrize(
    "request_data",
    [
        {},
        {"op": "exec"},
        {"op": "read", "cmd": "ignored"},
        {"op": "write", "content": "x", "mode": "replace"},
        {"op": "write", "content": "x", "mutates": False},
        {"op": "write", "content": "x", "allowed_root": ROOT},
        {"op": "edit", "old_string": "", "new_string": "x"},
        {"op": "read", "max_lines": True},
        {"op": "read", "max_bytes": 2049},
        {"op": "read", "byte_offset": -1},
        {"op": "list", "limit": 0},
        {"op": "list", "offset": 100_000},
        {"op": "stat", "offset": 1},
        {"op": "glob", "pattern": "../*.md"},
        {"op": "grep", "pattern": "x", "include": "/a"},
        {"op": "grep", "pattern": "x" * 1025},
        {"op": "stat", "path": "/workspace-other"},
        {"op": "read", "path": "/workspace/../other"},
        {"op": "stat", "path": "/workspace//file"},
        {"op": "read", "path": "/workspace/a\0b"},
        {"op": "write", "path": "/workspace/.skills/demo/x", "content": "x"},
        {
            "op": "edit",
            "path": "/workspace/.skills/demo/x",
            "old_string": "a",
            "new_string": "b",
        },
        {"op": "read", "allowed_root": "/workspace/other"},
    ],
)
def test_strict_operation_contract(request_data):
    with pytest.raises(BoxValidationError):
        parse_request({"path": "/workspace/x", **request_data})


def test_file_mutation_policy_covers_the_request_union():
    from pydantic import TypeAdapter

    from langbot_plugin.box.client import FILE_MUTATIONS, FileRequest

    variants = TypeAdapter(FileRequest).json_schema()["discriminator"]["mapping"]
    assert FILE_MUTATIONS == {"write", "edit"}
    assert variants.keys() == FILE_MUTATIONS | {"stat", "list", "read", "glob", "grep"}


@pytest.fixture(params=["worker", "command"])
def guest(tmp_path, request, capsys):
    """Run the same contract against the worker entrypoint and command adapter."""
    from langbot_plugin.box import _file_guest

    mode = request.param
    if mode == "command" and os.name != "posix":
        pytest.skip("the command adapter requires a POSIX shell")

    def execute(op, path=ROOT, **params):
        operation = parse_request({"op": op, "path": path, **params})
        root = params.get("allowed_root", ROOT)
        if mode == "command":
            script = build_command(operation).replace(root, str(tmp_path))
            stdout = subprocess.check_output(["/bin/sh", "-c", script], timeout=10)
        else:
            data = operations.worker_input(operation, mount=(root, str(tmp_path)))
            _file_guest.run(*json.loads(data))
            stdout = capsys.readouterr().out
        return validate_result(operation, json.loads(stdout))

    previous = (
        signal.getsignal(signal.SIGALRM) if hasattr(signal, "setitimer") else None
    )
    try:
        yield execute
    finally:
        if previous is not None:
            signal.signal(signal.SIGALRM, previous)


def test_pinned_artifact_read_and_no_mutations(tmp_path, guest):
    mount = BoxArtifactMountSpec(content_digest="sha256:" + "a" * 64)
    other = BoxArtifactMountSpec(content_digest="sha256:" + "b" * 64)
    path = mount.mount_path + "/guide.txt"
    request = parse_request(
        {"op": "read", "path": path, "allowed_root": mount.mount_path}
    )
    with pytest.raises(BoxValidationError, match="pinned"):
        validate_mounts(request, [other])
    validate_mounts(request, [mount])
    (tmp_path / "guide.txt").write_text("Read me")
    assert guest("read", path, allowed_root=mount.mount_path)["content"] == "Read me"
    with pytest.raises(BoxValidationError):
        parse_request({"op": "write", "path": path, "content": "removed"})


def test_text_and_binary_roundtrip_unicode_and_page_boundaries(guest, tmp_path):
    path = ROOT + "/文件/📔.txt"
    content = "/workspace/字\nPY\n😃"
    assert guest("write", path, content=content) == dict(ok=True, path=path)
    assert (tmp_path / "文件/📔.txt").read_text() == content
    result = guest("read", path, max_lines=1)
    assert result["next_offset"] == 2 and result["truncated_by"] == "lines"
    assert guest("read", path, offset=result["next_offset"])["content"] == "PY\n😃"
    assert guest("read", path, offset=3, max_bytes=3)["truncated_by"] == "bytes"
    assert guest("read", path, offset=3, max_bytes=4)["content"] == "😃"
    assert guest("read", path, offset=4)["content"] == ""
    assert guest("edit", path, old_string="PY", new_string="📚")["ok"]
    assert not guest("edit", path, old_string="PY", new_string="book")["ok"]
    assert guest("write", path, mode="append", encoding="base64", content="AP8=")["ok"]
    data = (tmp_path / "文件/📔.txt").read_bytes()
    assert data == content.replace("PY", "📚").encode() + b"\x00\xff"
    assert not guest("write", path, encoding="base64", content="*")["ok"]
    stat = guest("stat", path)
    assert stat["kind"] == "file" and stat["size_bytes"] == len(data)
    offset = 0
    chunks = []
    while offset is not None:
        reply = guest("read", path, encoding="base64", byte_offset=offset, max_bytes=8)
        chunks.append(base64.b64decode(reply["content"]))
        offset = reply["next_byte_offset"]
    assert b"".join(chunks) == data


def test_directory_sorted_continuation_and_bounds(tmp_path, guest, monkeypatch):
    for name in ("汉字", "c", "a", "b", "📋"):
        (tmp_path / name).touch()
    legacy = guest("read")
    assert legacy["is_directory"] and legacy["content"] == "a\nb\nc\n汉字\n📋"
    assert guest("stat")["kind"] == "directory"
    seen = []
    offset = 0
    while offset is not None:
        page = guest("list", offset=offset, limit=2)
        assert page["has_more"] == (page["next_offset"] is not None)
        seen.extend(page["entries"])
        offset = page["next_offset"]
    assert seen == ["a", "b", "c", "汉字", "📋"]
    assert guest("list", offset=7)["entries"] == []
    monkeypatch.setattr(operations, "FILE_WALK_MAX_ENTRIES", 4)
    assert guest("list")["ok"] is False
    assert guest("glob", pattern="nomatch")["truncated_by"] == "scan"


def test_search_nested_files_and_ignored_subtrees(tmp_path, guest):
    (tmp_path / "folder").mkdir()
    (tmp_path / ".git").mkdir()
    for f in ("a.md", "folder/b.md", ".git/hidden.md", "c.txt"):
        (tmp_path / f).write_text("first\nNEEDLE\n")
    paths = {ROOT + "/a.md", ROOT + "/folder/b.md"}
    glob = guest("glob", pattern="**/*.md")
    assert set(glob["matches"]) == paths
    grep = guest("grep", pattern="^NEEDLE", include="*.md")
    assert {m["file"] for m in grep["matches"]} == paths
    assert {m["line"] for m in grep["matches"]} == {2}
    assert guest("grep", pattern="[")["ok"] is False


def test_no_follow_links_and_bounded_edits(tmp_path, guest, monkeypatch):
    (tmp_path / "target").write_text("word")
    (tmp_path / "link").symlink_to("target")
    link = ROOT + "/link"
    assert not guest("read", link)["ok"]
    assert not guest("write", link, content="changed")["ok"]
    (tmp_path / "duplicate").write_text("old old")
    assert not guest("edit", ROOT + "/duplicate", old_string="old", new_string="new")[
        "ok"
    ]
    assert (tmp_path / "duplicate").read_text() == "old old"
    (tmp_path / "bad").write_bytes(b"\xff")
    assert not guest("edit", ROOT + "/bad", old_string="a", new_string="b")["ok"]
    assert (tmp_path / "bad").read_bytes() == b"\xff"
    assert not guest("stat", ROOT + "/missing")["ok"]
    assert not guest("list", ROOT + "/target")["ok"]
    monkeypatch.setattr(operations, "EDIT_MAX_BYTES", 4)
    assert not guest("edit", ROOT + "/target", old_string="word", new_string="longer")[
        "ok"
    ]
    assert (tmp_path / "target").read_text() == "word"


@pytest.mark.parametrize(
    ("params", "result"),
    [
        ({"op": "read"}, {"ok": 1}),
        ({"op": "read"}, {"ok": True, "content": "partial"}),
        ({"op": "write", "content": "x"}, {"ok": True, "path": ROOT + "/other"}),
        (
            {"op": "write", "content": "x"},
            {"ok": False, "error": "failed", "script": "extra"},
        ),
        (
            {"op": "list"},
            {
                "ok": True,
                "offset": 0,
                "entries": [],
                "has_more": True,
                "next_offset": 0,
            },
        ),
        (
            {"op": "glob", "pattern": "*"},
            {
                "ok": True,
                "matches": ["/other"],
                "preview": "/other",
                "total": 1,
                "truncated": False,
                "truncated_by": None,
            },
        ),
        (
            {"op": "read", "encoding": "base64"},
            {
                "ok": True,
                "encoding": "base64",
                "byte_offset": 0,
                "content": "!",
                "length": 1,
                "size_bytes": 1,
                "has_more": False,
                "next_byte_offset": None,
                "max_bytes": 2048,
            },
        ),
    ],
)
def test_reject_malformed_or_mismatched_results(params, result):
    request = parse_request({"path": ROOT + "/a", **params})
    with pytest.raises(BoxValidationError, match="result"):
        validate_result(request, result)


def test_command_adapter_reports_payload_above_its_transport_limit():
    request = parse_request(
        {"op": "write", "path": ROOT + "/large", "content": "字" * 50000}
    )
    with pytest.raises(BoxValidationError, match="120 KiB"):
        build_command(request)


@pytest.mark.parametrize("readonly", [True, False])
async def test_host_worker_maps_execution_mounts_without_invoking_shell(
    tmp_path, readonly, monkeypatch
):
    import logging

    from langbot_plugin.box.host_backend import HostProcessBackend
    from langbot_plugin.box.models import BoxMountSpec, BoxSpec

    home = tmp_path / "root with spaces"
    extra = tmp_path / "mounted files"
    extra.mkdir()
    (extra / "note.txt").write_text("mounted")
    spec = BoxSpec(
        session_id="file-worker",
        host_path=str(home),
        host_path_mode="ro" if readonly else "rw",
    )
    backend = HostProcessBackend(logging.getLogger(__name__))
    session = await backend.start_session(spec)
    try:
        monkeypatch.setattr(backend, "_shell", None)
        read = parse_request({"op": "read", "path": ROOT + "/docs/note.txt"})
        mounted = spec.model_copy(
            update={
                "extra_mounts": [
                    BoxMountSpec(
                        host_path=str(extra), mount_path=ROOT + "/docs", mode="ro"
                    )
                ]
            }
        )
        result = await backend.execute_file_operation(session, read, mounted)
        assert validate_result(read, json.loads(result.stdout))["content"] == "mounted"
        write = parse_request(
            {"op": "write", "path": read.path, "content": "keep /workspace unchanged"}
        )
        edit = parse_request(
            {
                "op": "edit",
                "path": read.path,
                "old_string": "mounted",
                "new_string": "changed",
            }
        )
        for mutation in (write, edit):
            with pytest.raises(BoxValidationError, match="writable mount"):
                await backend.execute_file_operation(session, mutation, mounted)
        if readonly:
            with pytest.raises(BoxValidationError, match="writable mount"):
                await backend.execute_file_operation(session, write, spec)
        else:
            result = await backend.execute_file_operation(session, write, spec)
            assert (
                validate_result(write, json.loads(result.stdout))["path"] == read.path
            )
            assert (home / "docs/note.txt").read_text() == write.content
        assert (extra / "note.txt").read_text() == "mounted"
    finally:
        await backend.stop_session(session)


@pytest.mark.parametrize("outcome", ["success", "timeout", "missing"])
async def test_docker_stdin_worker_uses_fixed_argv_and_retains_timeout_session(
    monkeypatch, outcome
):
    import logging
    from types import SimpleNamespace

    from langbot_plugin.box.backend import DockerBackend, _CommandResult
    from langbot_plugin.box.models import BoxExecutionStatus, BoxSpec

    backend = DockerBackend(logging.getLogger(__name__))
    session = SimpleNamespace(session_id="s1", backend_session_id="container")
    request = parse_request(
        {
            "op": "write",
            "path": ROOT + "/data.txt",
            "content": "private contents" * 13000,
        }
    )
    spec = BoxSpec(session_id=session.session_id, timeout_sec=17)

    async def run(args, *, input_data, timeout_sec, check, timeout_session):
        assert args[:8] == [
            "docker",
            "exec",
            "-i",
            "container",
            "python3",
            "-I",
            "-S",
            "-c",
        ]
        assert "private contents" not in repr(args) and request.path not in repr(args)
        assert json.loads(input_data)[0]["content"] == request.content
        assert timeout_session is session and timeout_sec == 17 and not check
        if outcome == "timeout":
            return _CommandResult(-9, "", "", True)
        if outcome == "missing":
            return _CommandResult(
                127, "", 'exec: "python3": executable file not found in $PATH'
            )
        return _CommandResult(0, json.dumps({"ok": True, "path": request.path}), "")

    monkeypatch.setattr(backend, "_run_command", run)
    result = await backend.execute_file_operation(session, request, spec)
    if outcome == "timeout":
        assert (
            result.status == BoxExecutionStatus.TIMED_OUT and result.exit_code is None
        )
    elif outcome == "missing":
        assert not result.ok and "python3 required" in result.stderr
        assert "executable file not found in $PATH" in result.stderr
    else:
        assert result.ok and json.loads(result.stdout)["path"] == request.path


@pytest.mark.parametrize(
    ("declared_size", "has_more"),
    [(3, False), (2, True), (1, False)],
)
def test_binary_page_must_agree_with_file_size(declared_size, has_more):
    request = parse_request(
        {"op": "read", "path": ROOT + "/a", "encoding": "base64", "max_bytes": 2}
    )
    reply = dict(
        ok=True,
        encoding="base64",
        byte_offset=0,
        content="QUI=",
        length=2,
        size_bytes=declared_size,
        has_more=has_more,
        next_byte_offset=2 if has_more else None,
        max_bytes=2,
    )
    with pytest.raises(BoxValidationError, match="result"):
        validate_result(request, reply)


def test_pagination_rejects_impossible_continuation():
    request = parse_request({"op": "list", "path": ROOT, "offset": 99_999})
    with pytest.raises(BoxValidationError, match="result"):
        validate_result(
            request,
            dict(
                ok=True,
                entries=["a"],
                offset=99_999,
                has_more=True,
                next_offset=100_000,
            ),
        )


@pytest.mark.parametrize("content", ["one\ntwo", "wrong page"])
def test_text_page_must_agree_with_line_range(content):
    request = parse_request({"op": "read", "path": ROOT + "/a", "offset": 3})
    end = 3 if "\n" in content else 2
    with pytest.raises(BoxValidationError, match="result"):
        validate_result(
            request,
            dict(
                ok=True,
                content=content,
                start_line=3,
                end_line=end,
                next_offset=end + 1,
                truncated=True,
                truncated_by="bytes",
                max_lines=2000,
                max_bytes=2048,
            ),
        )


def test_last_directory_entry_is_a_valid_terminal_page():
    request = parse_request({"op": "list", "path": ROOT, "offset": 99_999})
    reply = dict(
        ok=True, entries=["end"], offset=99_999, has_more=False, next_offset=None
    )
    assert validate_result(request, reply) == reply


def test_binary_read_past_eof_is_empty_and_terminal(tmp_path, guest):
    (tmp_path / "file").write_bytes(b"x")
    reply = guest("read", ROOT + "/file", encoding="base64", byte_offset=10)
    assert reply["content"] == "" and reply["length"] == 0
    assert reply["size_bytes"] == 1 and reply["next_byte_offset"] is None


def test_empty_text_line_is_not_the_end_of_file(tmp_path, guest):
    (tmp_path / "file").write_bytes(b"\nrest")
    reply = guest("read", ROOT + "/file", max_lines=1)
    assert (
        reply["content"] == "" and reply["end_line"] == 1 and reply["next_offset"] == 2
    )
    assert guest("read", ROOT + "/file", offset=2)["content"] == "rest"
