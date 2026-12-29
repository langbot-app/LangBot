"""LayerFS refusal paths and opt-in Linux tests against the pinned host CLI."""

import os
from pathlib import Path
import subprocess

import pytest

from langbot_plugin.box.errors import BoxExecutionOutcomeUnknownError
from langbot_plugin.box.layerfs_cli import LayerFSCLI, LayerFSError


@pytest.fixture
def cli(tmp_path):
    return LayerFSCLI(tmp_path / "binary", tmp_path)


@pytest.mark.skipif(os.name != "posix", reason="POSIX private directory modes")
def test_fail_closed_without_creating_a_new_project(cli, tmp_path):
    with pytest.raises(LayerFSError, match="Incomplete"):
        cli.initialize(create=False)
    assert not list(tmp_path.iterdir())
    (tmp_path / "root").mkdir()
    with pytest.raises(LayerFSError, match="Incomplete"):
        cli.initialize()
    (tmp_path / "ready").touch()
    with pytest.raises(LayerFSError, match="Missing"):
        cli.initialize()
    tmp_path.chmod(0o755)
    with pytest.raises(LayerFSError, match="private"):
        cli.initialize()


@pytest.mark.parametrize(
    "path", ["", "/", "../file", "foo/../x", "a//b", "a\\b", "file\0"]
)
def test_cli_rejects_untrusted_input_before_dispatch(cli, path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("sent"))
    with pytest.raises(LayerFSError):
        cli.write("main", path, b"x", expected="a" * 66)


def test_invalid_operands_are_rejected_before_dispatch(cli, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("sent"))
    with pytest.raises(LayerFSError):
        cli.fork("--force", "a" * 66)
    with pytest.raises(LayerFSError):
        cli.history("--force")
    with pytest.raises(LayerFSError):
        cli.write("main", "x", b"x", expected="a" * 8)
    with pytest.raises(LayerFSError):
        cli.read("--help", "x")
    for data in (b"\x00", b"\xff", b"x" * 32769, b'"' * 16385):
        with pytest.raises(LayerFSError):
            cli.write("main", "file", data, expected="a" * 66)


def test_unconfirmed_write_has_unknown_outcome(cli, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda a, **kw: subprocess.CompletedProcess(a, 0, b'{"ok":true}'),
    )
    with pytest.raises(BoxExecutionOutcomeUnknownError):
        cli.write("main", "file", b"ok", expected="a" * 66)


def test_stop_idle_preserves_unknown_or_busy_home(cli, monkeypatch):
    monkeypatch.setattr(cli, "initialize", lambda **kw: None)
    for status in (
        {"state": "blocked"},
        {"state": "ready", "workspaces": ["host:guest"]},
    ):
        monkeypatch.setattr(cli, "_call", lambda *args, **kw: status)
        with pytest.raises(LayerFSError, match="Cannot confirm"):
            cli.stop_idle()


def test_timeout_is_unknown_and_does_not_inherit_credentials(cli, monkeypatch):
    calls = []
    monkeypatch.setenv("LAYERFS_NATIVE", "unexpected")

    def run(args, **kw):
        calls.append(args)
        assert "LAYERFS_NATIVE" not in kw["env"]
        assert "LAYERFS_ROOT" in kw["env"]
        assert kw["input"] == b"text"
        raise subprocess.TimeoutExpired(args, timeout=30)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(BoxExecutionOutcomeUnknownError):
        cli.write("main", "x", b"text", expected="a" * 66)
    assert len(calls) == 1


def test_bad_reply_and_cli_refusal_are_not_replayed(cli, monkeypatch):
    for code, exception in [
        (125, LayerFSError),
        (-9, BoxExecutionOutcomeUnknownError),
        (0, BoxExecutionOutcomeUnknownError),
    ]:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda a, **kw: subprocess.CompletedProcess(
                a, code, b"PRIVATE", b"PRIVATE"
            ),
        )
        with pytest.raises(exception) as error:
            cli.branches()
        assert "PRIVATE" not in str(error.value)


@pytest.fixture
def real(tmp_path):
    binary = os.environ.get("LANGBOT_BOX_LAYERFS_TEST_CLI")
    if not binary:
        pytest.skip("set LANGBOT_BOX_LAYERFS_TEST_CLI to a LayerFS 2.0.1 executable")
    client = LayerFSCLI(Path(binary), tmp_path)
    client.initialize()
    return client


def test_native_project_persists_forks_merges_and_refuses_lost_updates(real):
    base = real.branches()["main"]
    assert real.tree(base) == []
    assert real.history("main") == [base]
    head = real.write("main", "hello world", "你好".encode(), expected=base)
    assert real.size(head) == 6
    assert real.stat(head, "hello world") == {"kind": "file", "size": 6}
    assert real.read(head, "hello world") == "你好".encode()
    real.fork("left", head)
    real.fork("right", head)
    left = real.write("left", "a", b"1", expected=head)
    real.write("right", "b", b"2", expected=head)
    merged = real.merge("left", "right", expected=left)
    assert real.read(merged, "b") == b"2"
    assert real.read(merged, "a") == b"1"
    first = real.diff(head, merged, limit=1)
    assert first["items"] == [{"path": "a", "change": "added"}]
    assert (
        real.diff(head, merged, limit=1, cursor=first["next_cursor"])["items"][0][
            "path"
        ]
        == "b"
    )
    with pytest.raises(LayerFSError):
        real.write("main", "late", b"lost", expected=base)
    real.delete_branch("right")
    real.initialize(create=False)
    assert real.branches() == {"main": head, "left": merged}
    assert head in real.history("main")


def test_fork_after_merge_and_text_limit(real):
    before = real.branches()["main"]
    real.fork("source", before)
    content = b'"' * 16384
    real.write("source", "quotes", content, expected=before)
    head = real.merge("main", "source", expected=before)
    real.delete_branch("source")
    real.fork("copy", head)
    assert real.branches()["copy"] == head
    assert real.read(head, "quotes") == content
    text = b"x" * 32768
    updated = real.write("main", "full", text, expected=head)
    assert real.read(updated, "full") == text


def test_linux_mount_round_trip_and_explicit_discard(real):
    before = real.branches()["main"]
    mount = real.mount()
    try:
        assert mount.is_mount() and not real.dirty()
        (mount / "sub").mkdir()
        (mount / "sub" / "item").write_bytes(b"hello")
        (mount / "link").symlink_to("sub/item")
        assert real.dirty()
        head = real.commit()
        assert not real.dirty()
    finally:
        real.unmount()
    assert not mount.is_mount()
    assert head != before
    assert real.read(head, "sub/item") == b"hello"
    assert real.tree(head) == [
        {"path": "link", "kind": "symlink"},
        {"path": "sub", "kind": "dir"},
        {"path": "sub/item", "kind": "file"},
    ]
    mount = real.mount()
    try:
        assert (mount / "sub" / "item").read_bytes() == b"hello"
        (mount / "sub" / "item").write_bytes(b"discard")
    finally:
        real.unmount(discard=True)
    assert real.branches()["main"] == head
    real.stop_idle()


@pytest.mark.parametrize(
    "reply",
    [
        {"binary": True, "size": 1},
        {"line_truncated": True, "size": 5000, "text": "short"},
        {"size": 4, "text": "ab"},
    ],
)
def test_partial_file_is_never_returned_as_complete(cli, monkeypatch, reply):
    monkeypatch.setattr(cli, "_call", lambda *args: reply)
    with pytest.raises(LayerFSError):
        cli.read("a" * 66, "report")


def test_partial_or_different_tree_is_not_a_valid_delta(cli, monkeypatch):
    commit = "a" * 66
    for page in [
        {"commit": commit, "skipped_hidden": True, "items": []},
        {"commit": "b" * 66, "items": []},
        {"commit": commit, "next_cursor": "cursor", "items": []},
    ]:
        monkeypatch.setattr(cli, "_call", lambda *args: page)
        with pytest.raises(LayerFSError, match="Incomplete"):
            cli.tree(commit)


def test_uncertain_mount_cannot_be_treated_as_an_empty_project(cli, monkeypatch):
    monkeypatch.setattr(cli, "_call", lambda *args: {"commit": "a" * 66})
    with pytest.raises(BoxExecutionOutcomeUnknownError):
        cli.mount()
    with pytest.raises(LayerFSError, match="disappeared"):
        cli.dirty()


def test_busy_or_stale_mount_cannot_be_released_as_saved(cli, tmp_path, monkeypatch):
    path = tmp_path / "mount"
    path.mkdir()
    (path / "draft").write_text("unsaved")
    with pytest.raises(LayerFSError, match="in use"):
        cli.mount()
    cli.mountpoint = path
    monkeypatch.setattr(Path, "is_mount", lambda self: self == path)
    monkeypatch.setattr(
        cli,
        "_call",
        lambda *args: {"state": "ready", "branch_head": "newer", "ok": True},
    )
    with pytest.raises(LayerFSError, match="changed"):
        cli.dirty()
    with pytest.raises(BoxExecutionOutcomeUnknownError, match="unmount"):
        cli.unmount()
    with pytest.raises(LayerFSError, match="mounted"):
        cli.stop_idle()
    assert cli.mountpoint == path and (path / "draft").read_text() == "unsaved"
