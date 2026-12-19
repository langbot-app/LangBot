"""Round trip the versioned event without exposing the Host query."""

import pytest
from pydantic import ValidationError

from langbot_plugin.api.entities.context import EventContext
from langbot_plugin.api.entities.events import AgentContextRequested
from langbot_plugin.api.entities.permissions import PluginPermissions
from langbot_plugin.api.entities.builtin.provider.session import Session


def test_context_event_round_trip():
    raw = AgentContextRequested(
        agent_id="agent",
        trigger="message.received",
        tools=["lookup"],
        workspace_uuid="workspace",
    )
    context = EventContext.from_event(raw)
    ctx = EventContext.model_validate(context.model_dump(serialize_as_any=False))
    assert isinstance(ctx.event, AgentContextRequested)
    assert ctx.event.tools == ["lookup"]
    assert ctx.event.query_text == "" and ctx.event.knowledge_base_ids == []
    assert not (ctx.event.bot_uuid or ctx.event.session_name or ctx.event.sender_id)
    assert "query" not in ctx.event.model_dump()
    assert ctx.event.workspace_uuid == "workspace"
    with pytest.raises(ValidationError):
        AgentContextRequested.model_validate(
            dict(raw.model_dump(), context_text="x" * 1201)
        )
    assert PluginPermissions(capabilities=["agent.context"]).capabilities == [
        "agent.context"
    ]
    allowed = raw.model_copy(
        update={"query_text": "goal", "knowledge_base_ids": ["one"]}
    )
    assert (
        AgentContextRequested.model_validate_json(allowed.model_dump_json()) == allowed
    )
    with pytest.raises(ValidationError):
        AgentContextRequested.model_validate(
            dict(raw.model_dump(), query_text="x" * 4097)
        )


def test_session_origin_is_optional_and_explicit():
    data = {"launcher_type": "group", "launcher_id": "room", "sender_id": "person"}
    assert Session.model_validate(data).host_trigger is None
    with pytest.raises(ValidationError):
        Session.model_validate(dict(data, host_trigger="unknown"))
    session = Session.model_validate(dict(data, host_trigger="bot_message"))
    assert (
        Session.model_validate(session.model_dump(mode="json")).host_trigger
        == "bot_message"
    )


def test_member_schedule_origin_retains_host_identifiers_on_tool_transport():
    session = Session(
        launcher_type="person",
        launcher_id="schedule_id",
        sender_id="scheduler",
        host_trigger="member_schedule",
        schedule_task_uuid="id",
        schedule_run_uuid="run",
        schedule_occurrence_key="first",
        scheduled_agent_id="agent",
    )
    restored = Session.model_validate_json(session.model_dump_json())
    assert restored.host_trigger == "member_schedule"
    assert restored.scheduled_agent_id == "agent"
    assert restored.schedule_task_uuid == "id"
    assert restored.schedule_run_uuid == "run"
    assert restored.schedule_occurrence_key == "first"
