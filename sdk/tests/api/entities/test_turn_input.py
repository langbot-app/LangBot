"""One text view for text-only Runners, keeping controls and stored instructions separate."""

import json
from types import SimpleNamespace

import pytest
from langbot_plugin.api.entities.builtin.provider.message import ContentElement
from langbot_plugin.api.entities.builtin.runner import (
    ConversationContext,
    ProviderInput,
)
from langbot_plugin.api.entities.builtin.runner.context import RunnerContext
from langbot_plugin.api.entities.builtin.runner.session_controls import SessionRequest
from langbot_plugin.api.entities.builtin.runner.turn_input import ScheduledTurn


def context():
    ctx = RunnerContext.model_validate(
        {
            "run_id": "run",
            "event": {
                "event_id": "schedule:s1",
                "event_type": "schedule.triggered",
                "source": "scheduler",
                "data": {
                    "schedule": {"run_uuid": "s1", "name": "PRIVATE"},
                    "instruction": "Complete this assignment",
                    "instruction_author": "agent",
                    "task_mode": "internal",
                    "trigger": {
                        "scheduled_for": "yesterday",
                        "fired_at": "now",
                        "secret": "PRIVATE",
                    },
                    "credentials": "PRIVATE",
                },
            },
            "trigger": {"type": "schedule.triggered", "source": "scheduler"},
            "actor": {"actor_id": "scheduler", "actor_type": "system"},
            "input": {},
            "delivery": {
                "surface": "scheduler",
                "reply_target": {"target_id": "PRIVATE"},
            },
            "context": {
                "turn_references": ["verified fragment"],
                "query_text": "lookup only",
            },
            "resources": {},
            "runtime": {},
            "config": {"session-prompt": "PRIVATE"},
        }
    )
    return RunnerContext.model_validate_json(ctx.model_dump_json())


def test_schedule_rendering_filters_fields_and_does_not_change_input():
    ctx = context()
    text = ctx.get_turn_input("attachment and MCP data")
    assert (
        text.count("verified fragment") == text.count("Complete this assignment") == 1
    )
    assert "Internal assignment" in text
    assert "PRIVATE" not in text and "lookup only" not in text
    assert json.loads(text.splitlines()[-1]) == {
        "instruction_author": "agent",
        "instruction": "Complete this assignment",
        "context": "attachment and MCP data",
        "scheduled_for": "yesterday",
        "fired_at": "now",
    }
    assert ctx.input.to_text() == ""
    assert text == ctx.get_turn_input("attachment and MCP data")
    assert ctx.config["session-prompt"] == "PRIVATE"


@pytest.mark.parametrize(
    "invalid", ["trigger", "event_type", "actor", "event_id", "author", "schedule"]
)
def test_instruction_needs_matching_envelope(invalid):
    ctx = context()
    if invalid == "trigger":
        ctx.trigger.source = "webui"
    elif invalid == "event_type":
        ctx.event.event_type = "message.received"
    elif invalid == "actor":
        ctx.actor.actor_id = "another"
    elif invalid == "event_id":
        ctx.event.event_id = "schedule:other"
    elif invalid == "author":
        ctx.event.data["instruction_author"] = "developer"
    else:
        ctx.event.data["schedule"] = None
    assert ctx.get_turn_input() == ""
    assert ctx.get_turn_input("MCP attachment") == ""
    with pytest.raises(ValueError, match="invalid scheduled task"):
        ctx.get_provider_input()


def test_plain_reference_is_transient_and_not_a_standalone_turn():
    ctx = context()
    ctx.event.event_type = ctx.trigger.type = "message.received"
    ctx.event.source = ctx.trigger.source = "platform"
    assert ctx.get_turn_input() == ""
    ctx.input.text = "  command  "
    result = ctx.get_turn_input()
    assert result.endswith(ctx.input.text) and result.count("verified fragment") == 1
    assert "PRIVATE" not in result
    ctx.context.turn_references.clear()
    assert ctx.get_turn_input() == "  command  "


def test_host_projection_survives_transport_and_takes_precedence():
    ctx = context()
    event = SimpleNamespace(**ctx.event.model_dump(), actor=ctx.actor)
    ctx.context.scheduled_task = ScheduledTurn.from_event(event)
    ctx.event.data.update(instruction_author="member", instruction="forged")
    received = RunnerContext.model_validate_json(ctx.model_dump_json())
    task = received.get_scheduled_task()
    assert task is not None and task.instruction_role == "user"
    assert task.task_data()["instruction"] == "Complete this assignment"
    assert "forged" not in received.get_turn_input()
    assert "PRIVATE" not in task.model_dump_json()


@pytest.mark.parametrize("exclude_none", [False, True])
def test_explicit_host_denial_survives_transport(exclude_none):
    ctx = context()
    assert "scheduled_task" not in ctx.context.model_fields_set
    assert ctx.get_scheduled_task() is not None
    ctx.context.scheduled_task = None
    received = RunnerContext.model_validate_json(
        ctx.model_dump_json(exclude_none=exclude_none)
    )
    assert "scheduled_task" in received.context.model_fields_set
    assert received.get_scheduled_task() is None
    assert received.get_turn_input() == ""
    assert received.get_turn_input("MCP attachment") == ""
    with pytest.raises(ValueError, match="invalid scheduled task"):
        received.get_provider_input()


def test_literal_input_uses_frozen_assignment_without_rendering_a_prompt():
    ctx = context()
    ctx.context.scheduled_task = ctx.get_scheduled_task()
    ctx.event.data["instruction"] = "stale"
    ctx.input.contents = [ContentElement.from_text("pinned")]
    before = ctx.model_dump_json()
    assert ctx.get_provider_input() == ProviderInput(
        "Complete this assignment\n\npinned", None, False
    )
    assert ctx.model_dump_json() == before
    ctx.input.text = "  explicit\n"
    assert ctx.get_provider_input().text == "  explicit\n"


@pytest.mark.parametrize("kind", ["person", "group"])
def test_literal_chat_and_conversation_assignment_keep_the_original_launcher(kind):
    ctx = context()
    ctx.event.data["task_mode"] = "conversation"
    ctx.delivery.reply_target = {"target_type": kind, "target_id": "42"}
    assert ctx.get_provider_input().legacy_session_id == f"{kind}_42"
    ctx.conversation = ConversationContext(launcher_type="person", launcher_id="alice")
    assert ctx.get_provider_input().legacy_session_id == "person_alice"
    ctx.event.data["task_mode"] = "isolated"
    assert ctx.get_provider_input().legacy_session_id is None
    ctx.event.event_type = ctx.trigger.type = "message.received"
    ctx.input.text = "  /status\n"
    assert ctx.get_provider_input() == ProviderInput(
        "  /status\n", "person_alice", True
    )
    ctx.conversation = None
    assert ctx.get_provider_input().legacy_session_id is None


@pytest.mark.parametrize(
    "mode, author, role, destination",
    [
        ("isolated", "member", "system", "Do not contact users"),
        ("internal", "agent", "user", "Internal assignment"),
        ("conversation", "end_user", "user", "Host handles delivery"),
        ("conversation", "agent", "user", "Host handles delivery"),
        ("conversation", "member", "system", "Host handles delivery"),
    ],
)
def test_structured_and_text_turns_share_delivery_and_author(
    mode, author, role, destination
):
    ctx = context()
    ctx.event.data.update(task_mode=mode, instruction_author=author, allow_skip=True)
    task = ctx.get_scheduled_task()
    assert task is not None and task.instruction_role == role
    assert (
        destination in task.system_instruction() and destination in ctx.get_turn_input()
    )
    assert (task.instruction in task.system_instruction()) == (role == "system")
    assert ("instruction" in task.task_data()) == (role == "user")
    assert ctx.get_turn_input().count(task.instruction) == 1
    for text in (task.system_instruction(), ctx.get_turn_input()):
        assert ("[NO_REPLY]" in text) == (mode != "internal")


def test_controls_do_not_render_a_task_or_references():
    ctx = context()
    ctx.context.scheduled_task = ctx.get_scheduled_task()
    ctx.session_control = SessionRequest(operation="sessions")
    assert ctx.get_scheduled_task() is None
    assert ctx.get_turn_input("MCP attachment") == ""
    ctx.event.event_type = ctx.trigger.type = "message.received"
    assert ctx.get_turn_input("/sessions") == "/sessions"
