"""Guarded, sleeping local workspace replacement uses only the existing file codec."""

import hashlib

import pytest

from langbot_plugin.box import workspace_checkpoint as codec
from langbot_plugin.box.errors import BoxSessionConflictError

LIMIT = 64 * 1024


def packet(root, known=()):
    return codec.capture(root, set(known), LIMIT, LIMIT, 100)


def install(root, payload, digest):
    codec.hydrate(
        root, payload, LIMIT, LIMIT, 100, "swap", True, True, replace_digest=digest
    )


@pytest.mark.skipif(not codec.atomic_checkout_available(), reason="Linux renameat2")
def test_foreign_directory_can_be_saved_but_rejects_exchange(tmp_path, monkeypatch):
    root = tmp_path / "current"
    folder = root / "existing"
    folder.mkdir(parents=True)
    (folder / "note").write_text("keep")
    entries, _ = codec.decode(packet(root), LIMIT, LIMIT, 100)
    monkeypatch.setattr(codec.os, "geteuid", lambda: folder.stat().st_uid + 1)
    codec.verify_tree(root, entries, LIMIT, LIMIT, 100)
    with pytest.raises(BoxSessionConflictError, match="owned by another user"):
        codec.verify_tree(root, entries, LIMIT, LIMIT, 100, replacing=True)
    assert (folder / "note").read_text() == "keep"


def test_unsupported_exchange_never_publishes(tmp_path, monkeypatch):
    source = tmp_path / "target"
    source.mkdir()
    (source / "note").write_text("new")
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note").write_text("existing")
    monkeypatch.setattr(codec, "atomic_checkout_available", lambda: False)
    with pytest.raises(ValueError, match="unavailable"):
        install(root, packet(source), "a" * 64)
    assert (root / "note").read_text() == "existing"
    assert not root.with_suffix(".checkpoint-staging").exists()


@pytest.mark.skipif(not codec.atomic_checkout_available(), reason="Linux renameat2")
def test_exchange_rejects_dirty_workspace_and_partial_publication(
    tmp_path, monkeypatch
):
    original, next_tree = tmp_path / "current", tmp_path / "next"
    for path in (original, next_tree):
        path.mkdir()
        (path / "same").write_bytes(b"shared")
        (path / "empty").touch()
    (original / "deleted").write_bytes(b"prior")
    (next_tree / "note").write_text("branch")
    digest = codec.manifest_digest(codec.decode(packet(original), LIMIT, LIMIT, 100)[0])
    delta = packet(
        next_tree, [hashlib.sha256(data).hexdigest() for data in (b"shared", b"")]
    )
    with monkeypatch.context() as short_path:
        short_path.setattr(codec.os, "pathconf", lambda *args: 32)
        with pytest.raises(BoxSessionConflictError, match="path is too long"):
            install(original, delta, digest)
    assert not original.with_suffix(".checkpoint-staging").exists()
    (original / "alias").hardlink_to(original / "same")
    with pytest.raises(BoxSessionConflictError, match="one link"):
        install(original, delta, digest)
    (original / "alias").unlink()

    def unreadable(*args):
        raise PermissionError("cannot read workspace")

    with monkeypatch.context() as blocked:
        blocked.setattr(codec, "read_workspace_file", unreadable)
        with pytest.raises(BoxSessionConflictError) as error:
            install(original, delta, digest)
        assert isinstance(error.value.__cause__, PermissionError)
    assert not (original / "note").exists()
    (original / "deleted").write_bytes(b"dirty")
    with pytest.raises(BoxSessionConflictError, match="unsaved"):
        install(original, delta, digest)
    assert (original / "deleted").read_bytes() == b"dirty"
    (original / "deleted").write_bytes(b"prior")

    def fail(*args):
        raise OSError("filesystem rejected exchange")

    with monkeypatch.context() as fault:
        fault.setattr(codec, "_exchange", fail)
        with pytest.raises(OSError, match="rejected"):
            install(original, delta, digest)
    assert (original / "deleted").read_bytes() == b"prior"
    assert not (original / "note").exists()
    # An error retiring the old tree cannot undo a completed exchange.
    with monkeypatch.context() as fault:
        remove = codec.remove_private_tree

        def refuse_after_swap(tree):
            if (original / "note").exists():
                raise PermissionError("cleanup unavailable")
            remove(tree)

        fault.setattr(codec, "remove_private_tree", refuse_after_swap)
        install(original, delta, digest)
    assert original.with_suffix(".checkpoint-staging").is_dir()
    assert (original / "same").read_bytes() == b"shared"
    assert (original / "empty").read_bytes() == b""
    assert (original / "note").read_text() == "branch"
    assert not (original / "deleted").exists()
    before = original.stat().st_ino
    install(original, delta, digest)
    assert original.stat().st_ino == before
    assert not original.with_suffix(".checkpoint-staging").exists()
