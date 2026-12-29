"""Public workspace request contracts, independent of a live storage backend."""

import base64

import pytest

from langbot_plugin.box.client import WorkspaceOperation, workspace_profiles


def test_operation_validation():
    revision = "c" * 32
    for path in ["../outside", "/etc/hosts", "a//b", "a/./b", "a\\b", "bad\0"]:
        with pytest.raises(ValueError):
            WorkspaceOperation(
                action="write", expected_revision=revision, path=path, content_base64=""
            )
    WorkspaceOperation(
        action="write", expected_revision=revision, path="文" * 85, content_base64=""
    )
    with pytest.raises(ValueError, match="255"):
        WorkspaceOperation(
            action="edit",
            expected_revision=revision,
            path="文" * 86,
            text="a",
            replacement="",
        )
    with pytest.raises(ValueError):
        WorkspaceOperation(action="diff", version=revision, offset=100)
    for bad in ["%", base64.b64encode(b"a" * (1024 * 1024 + 1)).decode()]:
        with pytest.raises(ValueError):
            WorkspaceOperation(
                action="write", expected_revision=revision, path="a", content_base64=bad
            )
    with pytest.raises(ValueError):
        WorkspaceOperation(action="list", version=revision)
    with pytest.raises(ValueError):
        WorkspaceOperation(action="edit", path="note", text="a", replacement="b")


def test_validated_write_reuses_bytes_without_changing_the_wire_request():
    fields = dict(
        action="write", expected_revision="c" * 32, path="a", content_base64="/wA="
    )
    request = WorkspaceOperation.model_validate(fields)
    assert request.content_bytes == b"\xff\x00"
    assert request.content_bytes is request.content_bytes
    assert request.model_dump(mode="json", exclude_none=True) == fields
    changed = request.model_copy(update={"content_base64": "YQ=="})
    with pytest.raises(ValueError):
        _ = changed.content_bytes
    assert WorkspaceOperation.model_validate(changed).content_bytes == b"a"


def test_public_profiles_follow_the_runtime_registry(monkeypatch):
    from langbot_plugin.box import workspace_storage

    class Example(workspace_storage.MountedWorkspace):
        provider = "example"
        label = "Example"
        feature = "example_workspace"

    monkeypatch.setattr(workspace_storage, "_providers", lambda: (Example,))
    assert set(workspace_profiles()) == {"example"}
    profile = workspace_profiles()["example"]
    assert profile["feature"] == Example.feature
    assert profile["mounted"] and not profile["portable_snapshots"]
