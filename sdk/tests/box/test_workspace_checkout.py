"""Guarded, sleeping local workspace replacement uses only the existing file codec."""

import hashlib

import pytest

from langbot_plugin.box import workspace_checkpoint as codec

LIMIT = 64 * 1024


def packet(root, known=()):
    return codec.capture(root, set(known), LIMIT, LIMIT, 100)


def install(root, payload, digest):
    codec.hydrate(
        root, payload, LIMIT, LIMIT, 100, "swap", True, True, replace_digest=digest
    )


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
    (original / "deleted").write_bytes(b"dirty")
    with pytest.raises(ValueError, match="unsaved"):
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
    install(original, delta, digest)
    assert (original / "same").read_bytes() == b"shared"
    assert (original / "empty").read_bytes() == b""
    assert (original / "note").read_text() == "branch"
    assert not (original / "deleted").exists()
    before = original.stat().st_ino
    install(original, delta, digest)
    assert original.stat().st_ino == before
    assert not original.with_suffix(".checkpoint-staging").exists()
