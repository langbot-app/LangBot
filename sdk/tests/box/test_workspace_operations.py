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
