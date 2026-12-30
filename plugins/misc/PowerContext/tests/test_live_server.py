from __future__ import annotations

import json
import os
from types import SimpleNamespace
import uuid

import pytest
from langbot_plugin.api.entities import context, events

from components.event_listener.context_bridge import ContextBridge
from components.tools.recall import Recall
from components.tools.remember import Remember
from main import PowerContextPlugin
from powercontext_client import PowerContextClient
from scope import LangBotIdentity, binding_key


@pytest.mark.asyncio
async def test_live_powercontext_contract_round_trip() -> None:
    server_url = os.environ.get("POWERCONTEXT_TEST_SERVER_URL")
    if not server_url:
        pytest.skip("POWERCONTEXT_TEST_SERVER_URL is not set")

    client = PowerContextClient(server_url=server_url)
    unique = uuid.uuid4().hex
    created = await client.request(
        "POST",
        "/v1/scopes",
        payload={
            "title": f"LangBot plugin test {unique[:8]}",
            "summary": "Temporary Scope for LangBot PowerContext plugin contract verification.",
            "idempotency_key": f"langbot-plugin-test-{unique}",
        },
        expected_statuses=(201,),
    )
    scope_id = created.data["scope_id"]
    key = binding_key(
        LangBotIdentity(bot_uuid="test-bot", session_name=f"person_{unique}"),
        "session",
    )

    bound = await client.set_scope_binding(key=key, scope_id=scope_id)
    assert bound.data["scope_id"] == scope_id
    resolved = await client.resolve_scope(
        explicit_scope_id=None,
        binding_keys=[key],
        allow_default=False,
    )
    assert resolved.data["scope_id"] == scope_id

    remembered = await client.remember(
        scope_id=scope_id,
        kind="decision",
        text="Validate refund eligibility before offering a refund action.",
        reason="LangBot integration contract test",
    )
    searched = await client.search_memory(
        scope_id=scope_id,
        query="refund eligibility",
        limit=5,
        mode="fts",
    )
    hits = searched.data["hits"]
    if "records" in remembered.data:
        artifact = remembered.data["records"][0]["artifact"]
        assert artifact["artifact_id"] and artifact["revision"] > 0
        assert any(
            hit["memory"]["artifact"] == artifact
            and "refund eligibility" in hit["memory"]["text"]
            for hit in hits
        )
    else:
        assert remembered.data["entry"]["citation"]["entry_id"]
        assert any("refund eligibility" in hit["text"] for hit in hits)

    prepared = await client.prepare_context(
        scope_id=scope_id,
        query="refund eligibility",
        max_bytes=4000,
    )
    assert prepared.data["status"] == "ready"
    assert "refund eligibility" in prepared.data["content"]

    captured = await client.capture_content(
        scope_id=scope_id,
        source_id=f"langbot-test-{unique}",
        content="LangBot user message from test-user:\nPlease check refund eligibility.",
        metadata={"integration": "langbot", "test": True},
    )
    assert captured.data["status"] == "accepted"

    # Scheduled tools have a Host-marked session, but no live chat Query.
    plugin = PowerContextPlugin()
    plugin.plugin_runtime_handler = SimpleNamespace()
    plugin.config = {"server_url": server_url, "scope_id": scope_id}
    writer, reader = Remember(), Recall()
    writer.plugin = reader.plugin = plugin
    project = "project-" + uuid.uuid4().hex * 2
    note = "The release checklist requires a smoke test."
    saved = await writer.call(
        {"text": note},
        SimpleNamespace(host_trigger="schedule", project_scope_id=project, scheduled_agent_id="writer"),
        1,
    )
    assert scope_id not in saved and "Remembered" in saved
    recalled = await reader.call(
        {"query": "release checklist", "mode": "fts"},
        SimpleNamespace(host_trigger="schedule", project_scope_id=project, scheduled_agent_id="reviewer"),
        2,
    )
    result = json.loads(recalled)
    assert result["scope_id"] != scope_id and result["scope_id"] in saved
    assert any(hit.get("memory", hit)["text"] == note for hit in result["hits"])

    missing = await reader.call(
        {"query": "release checklist", "scope_id": result["scope_id"]},
        SimpleNamespace(host_trigger="schedule", scheduled_agent_id="reader",
                        project_scope_id="project-" + uuid.uuid4().hex * 2), 3,
    )
    assert missing == "No relevant PowerContext memories found."
    event_type = getattr(events, "AgentContextRequested", None)
    if event_type and "query_text" in event_type.model_fields:
        bridge = ContextBridge()
        bridge.plugin = plugin
        event = event_type(
            agent_id="reviewer",
            trigger="schedule.triggered",
            project_scope_id=project,
            tools=["powercontext_recall"],
            query_text="release checklist",
        )
        (handler,) = bridge.registered_handlers[event_type]
        await handler(context.EventContext.from_event(event))
        assert note in event.context_text
        assert len(event.context_text.encode("utf-8")) <= 1200
