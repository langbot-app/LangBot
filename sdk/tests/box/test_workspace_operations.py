"""RPC version negotiation and malformed receipt tests independent of the CLI."""

import logging
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box.client import ActionRPCBoxClient, WorkspaceOperation
from langbot_plugin.box.errors import (
    BoxExecutionOutcomeUnknownError,
    BoxRuntimeCompatibilityError,
)
from langbot_plugin.box.models import BoxSpec
from .test_durable_workspace import context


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
