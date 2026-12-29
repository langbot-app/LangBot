"""Public workspace request contracts, independent of a live storage backend."""

import base64
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box.client import (
    ActionRPCBoxClient,
    WorkspaceOperation,
    workspace_profiles,
)
from langbot_plugin.box.errors import (
    BoxExecutionOutcomeUnknownError,
    BoxRuntimeCompatibilityError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxSpec
from .test_durable_workspace import context


def test_operation_validation():
    revision = "c" * 32
    for path in ["../outside", "/etc/hosts", "a//b", "a/./b", "a\\b", "bad\0"]:
        with pytest.raises(ValueError):
            WorkspaceOperation(
                action="write", expected_revision=revision, path=path, content_base64=""
            )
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


def test_merge_requires_a_revision():
    with pytest.raises(ValueError):
        WorkspaceOperation(action="merge", branch="other")


@pytest.mark.parametrize(
    "result",
    [
        None,
        {},
        {
            "revision": "a" * 32,
            "active": "main",
            "branches": {"main": "b" * 32},
            "versions": ["b" * 32],
        },
    ],
)
async def test_workspace_mutation_unknown_receipt_does_not_retry(result, monkeypatch):
    client = ActionRPCBoxClient(logging.getLogger(__name__))
    call = AsyncMock(return_value={"action": "write", "result": result})
    monkeypatch.setattr(client, "_call", call)
    request = WorkspaceOperation(
        action="write", path="note", content_base64="", expected_revision="a" * 32
    )
    spec = BoxSpec(session_id="assistant", durable_workspace="assistant")
    with pytest.raises(BoxRuntimeCompatibilityError):
        await client.workspace_operation(spec, context(), request)
    call.assert_not_awaited()
    client.capabilities = frozenset({"workspace_operations"})
    with pytest.raises(BoxExecutionOutcomeUnknownError):
        await client.workspace_operation(spec, context(), request)
    call.assert_awaited_once()


async def test_native_access_requires_a_standalone_assistant():
    from langbot_plugin.box.durable_workspaces import DurableWorkspaceManager

    runtime = SimpleNamespace(
        admission_required=False,
        _can_cleanup_orphans=True,
        _box_config={"assistant_workspace_checkpoints": True},
        _storage=SimpleNamespace(version_actions=("list",)),
        _get_backend=AsyncMock(),
    )
    manager = DurableWorkspaceManager(runtime)
    spec = BoxSpec(session_id="assistant", durable_workspace="assistant")
    for override in (
        {"managed_assistant": True},
        {"durable_workspace": "another"},
        {"session_id": "another"},
    ):
        with pytest.raises(BoxValidationError):
            await manager.workspace_operation(
                spec.model_copy(update=override), context(), {"action": "list"}
            )
    runtime.admission_required = True
    with pytest.raises(BoxValidationError):
        await manager.workspace_operation(spec, context(), {"action": "list"})
    runtime._get_backend.assert_not_awaited()
