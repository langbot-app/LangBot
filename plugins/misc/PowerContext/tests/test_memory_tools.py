from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from components.tools.forget import Forget
from components.tools.recall import Recall
from components.tools.remember import Remember
from powercontext_client import PowerContextError


@pytest.mark.asyncio
@pytest.mark.parametrize("atomic", [False, True])
async def test_memory_tools_preserve_server_reference(atomic: bool) -> None:
    text = "A project decision"
    if atomic:
        ref = {"family": "atomic-memory", "artifact_id": "artifact-1", "revision": 1}
        memory = {"text": text, "artifact": ref, "state_version": 0}
        written = {"changed": True, "records": [memory]}
        hit = {"memory": memory, "score": 0.5, "matched_by": ["text"]}
    else:
        citation = {
            "memory_ref": {"family": "memory", "artifact_id": "legacy", "revision": 1},
            "entry_id": "entry-1",
            "entry_version_id": "version-1",
        }
        written = {"entry": {"citation": citation}}
        hit = {"text": text, "citation": citation}

    client = SimpleNamespace(
        remember=AsyncMock(return_value=SimpleNamespace(data=written)),
        search_memory=AsyncMock(return_value=SimpleNamespace(data={"hits": [hit]})),
    )
    plugin = SimpleNamespace(
        settings=lambda: SimpleNamespace(new_client=lambda: client, search_limit=5),
        resolve_query=AsyncMock(return_value=SimpleNamespace(scope_id="scope-1")),
    )
    remember, recall = Remember(), Recall()
    remember.plugin = recall.plugin = plugin
    result = await remember.call({"text": text}, None, 1)
    assert "scope-1" in result
    assert ("artifact-1" if atomic else "version-1") in result
    assert "Citation: None" not in result
    if atomic:
        assert "entry_id" not in result
    response = json.loads(await recall.call({"query": "decision"}, None, 2))
    assert response["hits"] == [hit]
    assert response["scope_id"] == "scope-1"


@pytest.mark.asyncio
async def test_unsupported_legacy_retirement_is_reported_without_retry() -> None:
    retire = AsyncMock(
        side_effect=PowerContextError(
            "Legacy citations are unsupported", error_code="operation_not_supported"
        )
    )
    client = SimpleNamespace(retire_memory=retire)
    tool = Forget()
    tool.plugin = SimpleNamespace(
        settings=lambda: SimpleNamespace(new_client=lambda: client),
        resolve_query=AsyncMock(return_value=SimpleNamespace(scope_id="scope-1")),
    )
    result = await tool.call(
        {
            "memory_artifact_id": "legacy",
            "memory_revision": 1,
            "entry_id": "entry-1",
            "entry_version_id": "version-1",
        },
        None,
        1,
    )
    assert result.startswith("Error:") and "operation_not_supported" in result
    retire.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed, valid", [(False, True), (True, False), (True, True)])
async def test_project_capture_requires_confirmed_change(changed, valid):
    record = {"artifact": {"family": "atomic-memory", "artifact_id": "art-1", "revision": 1}}
    result = {"changed": changed, "records": [record] if valid else []}
    client = SimpleNamespace(
        remember=AsyncMock(return_value=SimpleNamespace(data=result)),
        capture_content=AsyncMock(side_effect=TimeoutError),
    )
    tool = Remember()
    tool.plugin = SimpleNamespace(
        settings=lambda: SimpleNamespace(new_client=lambda: client, capture_project_writes=True),
        resolve_query=AsyncMock(return_value=SimpleNamespace(scope_id="scope-1")),
        source_id=lambda **kw: "source-1",
    )
    session = SimpleNamespace(host_trigger="schedule", schedule_run_uuid="run-1", scheduled_agent_id="member-1")
    reply = await tool.call({"text": "Only the fact"}, session, 1)
    client.remember.assert_awaited_once()
    if valid and changed:
        client.capture_content.assert_awaited_once_with(
            scope_id="scope-1", source_id="source-1", content="Only the fact",
            metadata={"integration": "langbot", "schedule_run": "run-1", "agent_id": "member-1"},
        )
        assert "art-1" in reply and "Do not repeat" in reply
    else:
        client.capture_content.assert_not_awaited()
        assert reply.startswith("Unchanged" if valid else "Error:")
