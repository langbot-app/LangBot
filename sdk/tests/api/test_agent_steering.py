"""Run-scoped steering and checkpoint recovery for native Runners."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot_plugin.api.agent_tools.steering import run_with_steering
from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
from langbot_plugin.api.entities.builtin.runner import AgentInput, RunnerResult


async def _collect(generator):
    return [item async for item in generator]


def _type(result):
    return result.type.value


def _ctx(*, steering):
    return SimpleNamespace(
        run_id="run_steering",
        runtime=SimpleNamespace(metadata={}),
        context=SimpleNamespace(available_apis=SimpleNamespace(steering_pull=steering)),
    )


class _FakeRunApi:
    """Returns queued steering batches, one per ``steering_pull`` call."""

    def __init__(self, batches: list[list[str]]) -> None:
        self._batches = batches
        self.calls = 0

    async def steering_pull(
        self, mode: str = "all", limit: int | None = None
    ) -> SimpleNamespace:
        batch = self._batches[self.calls] if self.calls < len(self._batches) else []
        self.calls += 1
        items = [SimpleNamespace(input=AgentInput(text=text)) for text in batch]
        return SimpleNamespace(items=items)


def test_resume_restores_source_session_and_uses_continuation_prompt():
    ctx = _ctx(steering=False)
    ctx.runtime.metadata["recovery"] = {
        "mode": "resume",
        "events": [
            {
                "type": "state.updated",
                "data": {
                    "key": "external.session",
                    "scope": "conversation",
                    "value": "source-session",
                },
            }
        ],
    }
    calls = []

    async def turn(prompt, session_id):
        calls.append((prompt, session_id))
        yield RunnerResult.run_completed(ctx.run_id)

    results = asyncio.run(
        _collect(
            run_with_steering(
                ctx,
                lambda: None,
                turn,
                initial_prompt="original task",
                initial_resume_session_id="different-session",
                session_state_key="external.session",
            )
        )
    )
    assert calls[0][1] == "source-session"
    assert calls[0][0].startswith("Continue the interrupted task")
    assert [_type(result) for result in results] == ["run.completed"]


def _make_turn_recorder(session_key: str):
    """Build a fake single-turn executor that records its (prompt, resume) calls."""
    calls: list[tuple[str, str]] = []

    async def run_turn(prompt: str, resume_session_id: str):
        calls.append((prompt, resume_session_id))
        if len(calls) == 1:
            # First turn reports a freshly created session id.
            yield RunnerResult.state_updated(
                "run_steering", session_key, "session-xyz", scope="conversation"
            )
        yield RunnerResult.message_delta(
            "run_steering", MessageChunk(role="assistant", content=f"reply:{prompt}")
        )
        yield RunnerResult.run_completed("run_steering", finish_reason="stop")

    return run_turn, calls


def test_steering_loop_drains_followups_and_resumes_session() -> None:
    key = "external.session"
    run_turn, calls = _make_turn_recorder(key)
    api = _FakeRunApi([["follow up one"], ["follow up two"], []])
    ctx = _ctx(steering=True)

    results = asyncio.run(
        _collect(
            run_with_steering(
                ctx,
                lambda: api,
                run_turn,
                initial_prompt="hello",
                initial_resume_session_id="",
                session_state_key=key,
            )
        )
    )

    # Initial turn + two follow-ups; follow-ups resume the captured session id.
    assert calls == [
        ("hello", ""),
        ("follow up one", "session-xyz"),
        ("follow up two", "session-xyz"),
    ]
    # Exactly one terminal run.completed despite three turns.
    assert [_type(r) for r in results].count("run.completed") == 1
    assert _type(results[-1]) == "run.completed"
    # Each turn's assistant message is forwarded.
    assert sum(1 for r in results if _type(r) == "message.delta") == 3


def test_steering_loop_single_turn_when_disabled() -> None:
    key = "external.session"
    run_turn, calls = _make_turn_recorder(key)
    api = _FakeRunApi([["should-not-be-pulled"]])
    ctx = _ctx(steering=False)

    results = asyncio.run(
        _collect(
            run_with_steering(
                ctx,
                lambda: api,
                run_turn,
                initial_prompt="hello",
                initial_resume_session_id="",
                session_state_key=key,
            )
        )
    )

    assert calls == [("hello", "")]
    assert api.calls == 0  # steering_pull never invoked when not authorized
    assert [_type(r) for r in results].count("run.completed") == 1


def test_steering_loop_stops_on_failed_turn_without_draining() -> None:
    key = "external.session"
    api = _FakeRunApi([["never-pulled"]])
    ctx = _ctx(steering=True)

    async def failing_turn(prompt: str, resume_session_id: str):
        yield RunnerResult.message_delta(
            "run_steering", MessageChunk(role="assistant", content="partial")
        )
        yield RunnerResult.run_failed("run_steering", error="boom", code="x.fail")

    results = asyncio.run(
        _collect(
            run_with_steering(
                ctx,
                lambda: api,
                failing_turn,
                initial_prompt="hello",
                initial_resume_session_id="",
                session_state_key=key,
            )
        )
    )

    assert api.calls == 0  # failure short-circuits; no follow-up drain
    assert [_type(r) for r in results] == ["message.delta", "run.failed"]


def test_steering_loop_stops_on_action_request_without_completing() -> None:
    api = _FakeRunApi([["never-pulled"]])
    ctx = _ctx(steering=True)

    async def pausing_turn(prompt: str, resume_session_id: str):
        yield RunnerResult.state_updated(
            "run_steering",
            "external.pending_interaction",
            {"interaction_id": "question-1"},
            scope="conversation",
        )
        yield RunnerResult.action_requested(
            "run_steering",
            "test.action",
            {"interaction_id": "question-1"},
        )

    results = asyncio.run(
        _collect(
            run_with_steering(
                ctx,
                lambda: api,
                pausing_turn,
                initial_prompt="hello",
                initial_resume_session_id="",
                session_state_key="external.session",
            )
        )
    )

    assert api.calls == 0
    assert [_type(r) for r in results] == ["state.updated", "action.requested"]


def test_steering_loop_survives_pull_errors() -> None:
    key = "external.session"
    run_turn, calls = _make_turn_recorder(key)
    ctx = _ctx(steering=True)

    class _RaisingApi:
        async def steering_pull(self, mode: str = "all", limit: int | None = None):
            raise RuntimeError("host unavailable")

    results = asyncio.run(
        _collect(
            run_with_steering(
                ctx,
                lambda: _RaisingApi(),
                run_turn,
                initial_prompt="hello",
                initial_resume_session_id="",
                session_state_key=key,
            )
        )
    )

    # A failing pull must not break the otherwise-successful run.
    assert calls == [("hello", "")]
    assert [_type(r) for r in results].count("run.completed") == 1
    assert _type(results[-1]) == "run.completed"


@pytest.mark.parametrize(
    "outcome", ["completed", "failed", "cancelled", "missing", "unknown_ack"]
)
async def test_only_completed_followups_are_acknowledged_in_turn_order(outcome):
    ctx = _ctx(steering=True)
    ctx.context.available_apis.steering_ack = True
    prompts, acknowledged = [], []
    pending = ["A", "B"]

    class API:
        async def steering_pull(self, *, mode, claim, limit):
            assert claim and limit == 1
            return SimpleNamespace(
                items=[
                    SimpleNamespace(input=AgentInput(text=text), delivery_id=text)
                    for text in pending[:limit]
                ]
            )

        async def steering_ack(self, ids):
            assert ids == [prompts[-1]] == pending[:1]
            if outcome == "unknown_ack":
                return SimpleNamespace(acknowledged=[])
            acknowledged.append(pending.pop(0))
            return SimpleNamespace(acknowledged=ids)

    api = API()
    api.ctx = ctx

    async def turn(prompt, session_id):
        prompts.append(prompt)
        if prompt == "A":
            assert not acknowledged
            if outcome == "failed":
                yield RunnerResult.run_failed(ctx.run_id, error="vendor failed")
                return
            if outcome == "cancelled":
                yield RunnerResult.run_cancelled(ctx.run_id)
                return
            if outcome == "missing":
                return
        if prompt == "B":
            assert acknowledged == ["A"]
        yield RunnerResult.run_completed(ctx.run_id)

    results = await _collect(
        run_with_steering(
            ctx,
            lambda: api,
            turn,
            initial_prompt="initial",
            initial_resume_session_id="",
            session_state_key="external.session",
        )
    )
    if outcome == "completed":
        assert acknowledged == ["A", "B"] and pending == []
        assert [_type(r) for r in results] == ["run.completed"]
    else:
        assert prompts == ["initial", "A"]
        assert not acknowledged and pending == ["A", "B"]
        assert [_type(r) for r in results] == [
            "run.cancelled" if outcome == "cancelled" else "run.failed"
        ]


@pytest.mark.parametrize(
    "outcome", ["submitted", "timeout", "cancelled", "stale", "blank"]
)
async def test_resume_reasks_a_text_question_before_reusing_the_native_session(outcome):
    from langbot_plugin.api.entities.builtin.runner import (
        InteractionResult,
        InteractionSubmission,
    )

    ctx = _ctx(steering=False)
    ctx.runtime.metadata["recovery"] = {
        "mode": "resume",
        "events": [
            {
                "type": "state.updated",
                "data": {"key": "session", "scope": "conversation", "value": "source"},
            }
        ],
        "interrupted_question": {
            "title": "Choose a report",
            "label": "For which month?",
        },
    }
    requests = []

    async def ask(request, **kwargs):
        requests.append(request)
        assert kwargs["responders"] == "actor" and kwargs["on_unsupported"] == "degrade"
        assert request.kind == "form" and not request.actions
        assert request.fields[0].label == "For which month?"
        if outcome in {"timeout", "cancelled"}:
            return InteractionResult(status=outcome)
        return InteractionResult(
            status="submitted",
            submission=InteractionSubmission(
                interaction_id="old" if outcome == "stale" else request.interaction_id,
                values={"answer": " " if outcome == "blank" else "June"},
            ),
        )

    ctx.request_interaction = ask
    turn, calls = _make_turn_recorder("session")
    results = await _collect(
        run_with_steering(
            ctx,
            lambda: None,
            turn,
            initial_prompt="Report",
            initial_resume_session_id="",
            session_state_key="session",
        )
    )
    assert len(requests) == 1 and requests[0].interaction_id != "old"
    if outcome == "submitted":
        assert calls[0][1] == "source" and "User answer: June" in calls[0][0]
        assert _type(results[-1]) == "run.completed"
    else:
        assert not calls
        assert _type(results[-1]) == (
            "run.cancelled" if outcome == "cancelled" else "run.failed"
        )


@pytest.mark.parametrize("first", ["blank", "unreadable", "unknown_ack"])
async def test_claimed_blank_does_not_hide_later_text(first):
    ctx = _ctx(steering=True)
    ctx.context.available_apis.steering_ack = True
    item = AgentInput(text=" \n\t")
    if first == "unreadable":
        item = SimpleNamespace(to_text=Mock(side_effect=ValueError("bad input")))
    api = SimpleNamespace(
        ctx=ctx,
        steering_pull=AsyncMock(
            side_effect=[
                SimpleNamespace(items=[SimpleNamespace(input=item, delivery_id="a")]),
                SimpleNamespace(
                    items=[
                        SimpleNamespace(input=AgentInput(text="next"), delivery_id="b")
                    ]
                ),
                SimpleNamespace(items=[]),
            ]
        ),
        steering_ack=AsyncMock(
            side_effect=[
                SimpleNamespace(acknowledged=[] if first == "unknown_ack" else ["a"]),
                SimpleNamespace(acknowledged=["b"]),
            ]
        ),
    )
    turn, calls = _make_turn_recorder("external.session")
    events = await _collect(
        run_with_steering(
            ctx,
            lambda: api,
            turn,
            initial_prompt="initial",
            initial_resume_session_id="",
            session_state_key="external.session",
        )
    )
    assert _type(events[-1]) == "run.completed"
    assert [text for text, _ in calls] == (
        ["initial", "next"] if first == "blank" else ["initial"]
    )
    expected = {"blank": [["a"], ["b"]], "unknown_ack": [["a"]], "unreadable": []}
    assert [call.args[0] for call in api.steering_ack.await_args_list] == expected[
        first
    ]
    assert api.steering_pull.await_count == (3 if first == "blank" else 1)
