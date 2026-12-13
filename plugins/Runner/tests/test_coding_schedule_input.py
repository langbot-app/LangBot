"""Drive installed Runner entry points with SDK envelopes and no provider process."""

from __future__ import annotations

import json
import sys
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.runner import ActorContext, AgentEventContext, AgentTrigger, RunnerResult

from tests.test_native_parity_external import ctx, kind, load_runner

RUNNERS = ("codex-agent", "claude-code-agent", "acp-agent-runner")


def scheduled(tmp_path):
    context = ctx(
        {
            "workspace": str(tmp_path),
            "provider": "opencode",
            "langbot-assets-enabled": False,
            "local-output-files-enabled": False,
        },
        text="",
    )
    context.trigger = AgentTrigger(type="schedule.triggered", source="scheduler")
    context.actor = ActorContext(actor_type="system", actor_id="scheduler")
    context.event = AgentEventContext(
        event_id="schedule:job",
        event_type="schedule.triggered",
        source="scheduler",
        source_event_type="schedule.triggered",
        data={
            "schedule": {"task_uuid": "private-task-id", "run_uuid": "job"},
            "instruction": 'Review the diff.\nReturn {"result":"ok"} in JSON.  ',
            "instruction_author": "agent",
            "task_mode": "internal",
            "allow_skip": False,
            "trigger": {"scheduled_for": "2026-08-11T08:00:00+00:00", "other": "private-value"},
            "extra": "private-value",
        },
    )
    context.delivery.surface = "scheduler"
    return context


@pytest.fixture(params=RUNNERS)
def coding(request, monkeypatch):
    with load_runner(request.param) as (_, runner):
        runner.bind_runtime(plugin_runtime_handler=None)
        calls = []

        async def capture(context, config, prompt, *args):
            calls.append((prompt, config))
            yield RunnerResult.run_completed(context.run_id, finish_reason="stop")

        if request.param == "acp-agent-runner":
            monkeypatch.setattr(runner, "_managed_session_id", AsyncMock(return_value=""))
            monkeypatch.setattr(runner, "_run_acp_turn", capture)
        else:
            monkeypatch.setattr(runner, "_run_local_or_ssh", capture)
            monkeypatch.setattr(runner, "_run_daemon", capture)
        yield runner, calls


@pytest.mark.asyncio
async def test_internal_scheduled_turn_preserves_format_and_grants(coding, tmp_path):
    runner, calls = coding
    context = scheduled(tmp_path)
    before = context.resources.model_dump()
    results = [event async for event in runner.run(context)]
    assert kind(results[-1]) == "run.completed", results[-1].data
    ((prompt, config),) = calls
    assert "Internal assignment" in prompt and "[NO_REPLY]" not in prompt
    assert "private-" not in prompt
    assert json.loads(prompt.split("\n", 1)[1]) == {
        "instruction": context.event.data["instruction"],
        "instruction_author": "agent",
        "scheduled_for": "2026-08-11T08:00:00+00:00",
    }
    assert not config.get("session_prompt") and context.resources.model_dump() == before
    assert context.input.to_text() == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("author,skip", [("member", False), ("end_user", True), ("agent", "true")])
async def test_schedule_respects_skip_and_keeps_author_as_data(coding, tmp_path, author, skip):
    runner, calls = coding
    context = scheduled(tmp_path)
    context.event.data.pop("task_mode")
    context.event.data.update(instruction_author=author, allow_skip=skip)
    context.input.text = "already authorized run context"
    results = [event async for event in runner.run(context)]
    assert kind(results[-1]) == "run.completed"
    ((prompt, _),) = calls
    assert "Internal assignment" not in prompt
    assert ("[NO_REPLY]" in prompt) is (skip is True)
    data = json.loads(prompt.split("\n", 1)[1])
    assert data["instruction_author"] == author and data["context"] == context.input.text
    assert data["instruction"] == context.event.data["instruction"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("event.source", "webui"),
        ("trigger.source", "platform"),
        ("event.event_type", "message.received"),
        ("trigger.type", "message.received"),
        ("actor.actor_type", "user"),
        ("actor.actor_id", "other"),
        ("event.event_id", "schedule:other"),
        ("data.instruction_author", "system"),
        ("data.instruction", " "),
        ("data.instruction", {"text": "unexpected"}),
        ("data.schedule", {}),
    ],
)
async def test_untrusted_or_incomplete_envelope_is_not_a_task(coding, tmp_path, field, value):
    runner, calls = coding
    context = scheduled(tmp_path)
    part, key = field.split(".")
    if part == "data":
        context.event.data[key] = value
    else:
        setattr(getattr(context, part), key, value)
    results = [event async for event in runner.run(context)]
    assert kind(results[-1]) == "run.failed" and results[-1].data["code"].endswith(".empty_input")
    assert not calls


@pytest.mark.asyncio
async def test_regular_chat_preserves_text_and_empty_input(coding, tmp_path):
    runner, calls = coding
    example = scheduled(tmp_path)
    context = ctx(example.config, text="")
    context.event.data = example.event.data
    results = [event async for event in runner.run(context)]
    assert results[-1].data["code"].endswith(".empty_input") and not calls
    context.input.text = "Hello"
    results = [event async for event in runner.run(context)]
    assert kind(results[-1]) == "run.completed"
    assert calls[0][0] == "Hello"


@pytest.mark.asyncio
async def test_scheduler_cannot_control_private_codex_threads(tmp_path, monkeypatch):
    with load_runner("codex-agent") as (_, runner):
        runner.bind_runtime(plugin_runtime_handler=None)
        context = scheduled(tmp_path)
        context.config.update({"desktop-owners-json": '{"bot":"scheduler"}', "approval-policy": "inherit"})
        context.event.data["instruction"] = "/sessions"
        monkeypatch.setattr(sys.modules["pkg.desktop"], "parse", lambda _: pytest.fail("parsed a desktop command"))
        results = [event async for event in runner.run(context)]
        assert kind(results[-1]) == "run.failed" and results[-1].data["code"] == "codex.desktop"
