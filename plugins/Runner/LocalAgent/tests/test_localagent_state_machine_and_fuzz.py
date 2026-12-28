"""Seeded LocalAgent lifecycle cases and event-gated Host races."""

import asyncio
import json
import random
import tempfile
from collections import Counter
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message, MessageChunk
from langbot_plugin.api.entities.builtin.runner.box import BoxFile
from langbot_plugin.api.entities.builtin.runner.input import InputAttachment
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources, ModelResource, ToolResource

from components.runner.default import DefaultRunner
from pkg.agent_core import (
    AgentLoop,
    AgentLoopEventType,
    LangBotToolExecutor,
    ModelTurnEvent,
    ModelTurnResult,
    ToolCallRequest,
)
from pkg.agent_core.loop import TOOL_LOOP_LIMIT_TOOL_RESULT
from pkg.box import LocalAgentBox
from pkg.context_pipeline import HostContextTokenCounter
from tests.test_box import context as box_context
from tests.test_box_lazy import api as box_api
from tests.test_runner import FakeRunnerAPIProxy, make_context


async def collect(stream):
    async with asyncio.timeout(5), aclosing(stream):
        return [item async for item in stream]


@pytest.mark.parametrize("seed,limit", [(3438, 1), (7007, 3)])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("mode", ["serial", "parallel"])
async def test_seeded_batches_preserve_source_order_and_stop_at_limit(seed, limit, streaming, mode):
    rng = random.Random(seed)
    outputs = ["", "雪🙂", "\ud800", "x" * 65536, "\ud800" + "雪" * 1024]
    batches = []
    expected_results = []
    expected_dispatch = []
    for turn in range(limit + 1):
        cases = [("echo", json.dumps({"index": i}), output) for i, output in enumerate(outputs)]
        cases += [
            ("echo", rng.choice(["{", "[1,", "true!"]), "Invalid JSON"),
            ("echo", rng.choice(["null", "42", "[]"]), "expected object"),
            ("unknown", "{}", "not authorized"),
        ]
        rng.shuffle(cases)
        batch = []
        for index, (name, arguments, expected) in enumerate(cases):
            call = ToolCallRequest(id=f"{turn}-{index // 2}", name=name, arguments=arguments)
            batch.append(call)
            if turn == limit:
                expected = TOOL_LOOP_LIMIT_TOOL_RESULT
            elif name == "echo" and arguments.startswith('{"index"'):
                expected_dispatch.append(json.loads(arguments)["index"])
            expected_results.append((call.id, expected))
        batches.append(batch)

    class Model:
        turns = 0

        async def invoke_turn(self, **kwargs):
            calls = batches[self.turns]
            self.turns += 1
            message = Message(role="assistant", content="", tool_calls=[call.to_tool_call() for call in calls])
            return ModelTurnResult(message=message, tool_calls=calls, committed_model_id="model")

        invoke_committed_turn = invoke_turn

        async def stream_turn(self, **kwargs):
            yield ModelTurnEvent.message_end(await self.invoke_turn())

    model = Model()
    api = SimpleNamespace(
        call_tool=AsyncMock(side_effect=lambda *, tool_name, parameters: outputs[parameters["index"]])
    )
    loop = AgentLoop(
        model_adapter=model,
        tool_executor=LangBotToolExecutor(api, {"echo"}, max_result_chars=64),
        model_ids=["model"],
        messages=[],
        tools=[],
        streaming=streaming,
        max_tool_iterations=limit,
        tool_execution_mode=mode,
    )
    events = await collect(loop.run())
    assert [e.type for e in events if e.type in {"agent_end", "run_failed"}] == [AgentLoopEventType.AGENT_END]
    assert events[-1].type == AgentLoopEventType.AGENT_END
    assert model.turns == limit + 1
    assert sorted(c.kwargs["parameters"]["index"] for c in api.call_tool.await_args_list) == sorted(expected_dispatch)
    in_flight = Counter()
    for event in events:
        call = (event.tool_call_id, event.tool_name)
        if event.type == AgentLoopEventType.TOOL_EXECUTION_START:
            in_flight[call] += 1
        elif event.type == AgentLoopEventType.TOOL_EXECUTION_END:
            assert in_flight[call] > 0
            in_flight[call] -= 1
        elif event.type in {AgentLoopEventType.TURN_END, AgentLoopEventType.AGENT_END}:
            assert not any(in_flight.values())
    ends = [e for e in events if e.type == AgentLoopEventType.TOOL_EXECUTION_END]
    assert len(ends) == sum(map(len, batches[:-1]))
    assert sum(e.error is not None for e in ends) == 3 * limit
    actual = [m for m in events[-1].messages if m.role == "tool"]
    assert [m.tool_call_id for m in actual] == [call_id for call_id, _ in expected_results]
    for message, (_, expected) in zip(actual, expected_results, strict=True):
        if expected != TOOL_LOOP_LIMIT_TOOL_RESULT and len(expected) > 64:
            assert message.content.startswith(expected[:64].replace("\ud800", "\ufffd"))
            assert "tool result truncated" in message.content
            assert len(message.content) < 512
            message.model_dump_json()
        elif expected in ("Invalid JSON", "expected object", "not authorized"):
            assert expected in message.content
        else:
            assert message.content == expected.replace("\ud800", "\ufffd")
            message.model_dump_json()


def setup_runner(monkeypatch):
    resources = AgentResources(models=[ModelResource(model_id="model")], tools=[ToolResource(tool_name="echo")])
    api = FakeRunnerAPIProxy(models=resources.models, tools=resources.tools)
    runner = DefaultRunner()
    monkeypatch.setattr(runner, "get_run_api", lambda ctx: api)
    ctx = make_context(config={"model": {"primary": "model"}, "stream": True}, resources=resources)
    return runner, ctx, api


def call_chunk(*ids):
    calls = [ToolCallRequest(id=id_, name="echo", arguments=json.dumps({"id": id_})).to_tool_call() for id_ in ids]
    return MessageChunk(role="assistant", content="", tool_calls=calls, is_final=True)


@pytest.mark.parametrize("disconnect", ["eof", "exception"])
async def test_committed_partial_stream_failure_discards_pending_calls(monkeypatch, disconnect):
    runner, ctx, api = setup_runner(monkeypatch)
    closed = []
    invoked = []

    async def stream(**kwargs):
        invoked.append(kwargs["llm_model_uuid"])
        try:
            chunk = call_chunk("partial")
            chunk.content = "working"
            chunk.is_final = False
            yield chunk
            if disconnect == "exception":
                raise ConnectionError("connection lost")
        finally:
            closed.append(True)

    api.invoke_llm_stream = stream
    results = await collect(runner.run(ctx))
    assert [r.type for r in results] == ["message.delta", "run.failed"]
    assert results[-1].data["code"] == "runner.llm_error"
    assert invoked == ["model"] and closed == [True]
    api.call_tool.assert_not_awaited()


@pytest.mark.parametrize("phase", ["stream", "batch"])
@pytest.mark.parametrize("reason", ["cancelled", "runner.timeout"])
async def test_interrupt_while_work_is_blocked(monkeypatch, phase, reason):
    runner, ctx, api = setup_runner(monkeypatch)
    ctx.context.available_apis.run_get = True
    ctx.runtime.deadline_at = 10000
    active = asyncio.Event()
    stopped = []
    streams = []
    started = []

    async def stream(**kwargs):
        streams.append("start")
        try:
            if phase == "batch":
                yield call_chunk("a", "b")
            else:
                yield MessageChunk(role="assistant", content="working")
                active.set()
                await asyncio.Event().wait()
        finally:
            streams.append("closed")

    async def tool(*, tool_name, parameters):
        started.append(parameters["id"])
        if len(started) == 2:
            active.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(parameters["id"])

    api.invoke_llm_stream = stream
    api.call_tool.side_effect = tool
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        run = group.create_task(collect(runner.run(ctx)))
        await active.wait()
        if reason == "cancelled":
            api.run_get.return_value = {"status": "cancelled"}
        else:
            ctx.runtime.deadline_at -= 10000
    results = run.result()
    assert [r.type for r in results if r.type in {"run.completed", "run.failed"}] == ["run.failed"]
    assert results[-1].data["code"] == reason
    assert streams == ["start", "closed"]
    assert sorted(stopped) == sorted(started) == (["a", "b"] if phase == "batch" else [])


async def test_steering_during_tool_and_final_pull_reaches_next_turn_once(monkeypatch):
    runner, ctx, api = setup_runner(monkeypatch)
    in_tool, release_tool = asyncio.Event(), asyncio.Event()
    in_final_pull, release_pull = asyncio.Event(), asyncio.Event()
    pending = []
    user_turns = []

    async def stream(*, messages, **kwargs):
        user_turns.append([m.content for m in messages if m.role == "user"])
        if len(user_turns) == 1:
            yield call_chunk("call")
        else:
            yield MessageChunk(role="assistant", content="done", is_final=True)

    async def tool(**kwargs):
        in_tool.set()
        await release_tool.wait()
        return "ok"

    async def pull(*, mode, claim):
        assert not claim
        assert mode == "all"
        if len(user_turns) == 2:
            in_final_pull.set()
            await release_pull.wait()
        items = [{"input": {"text": text}} for text in pending]
        pending.clear()
        return {"items": items}

    api.invoke_llm_stream = stream
    api.call_tool.side_effect = tool
    api.steering_pull.side_effect = pull
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        run = group.create_task(collect(runner.run(ctx)))
        await in_tool.wait()
        pending.append("during tool")
        release_tool.set()
        await in_final_pull.wait()
        pending.append("during final pull")
        release_pull.set()
    assert user_turns == [
        ["test input"],
        ["test input", "during tool"],
        ["test input", "during tool", "during final pull"],
    ]
    assert run.result()[-1].type == "run.completed"
    api.call_tool.assert_awaited_once()


@pytest.mark.parametrize("stage_error", [False, True])
async def test_box_waiter_recovers_cancelled_attachment_stage(monkeypatch, tmp_path, stage_error):
    ctx, api = box_context(), box_api()
    ctx.input.attachments = [InputAttachment(ref="ref", name="sample")]
    original = ContentElement.from_file_url("https://example.invalid/sample", "sample")
    ctx.input.contents = [original]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    box = LocalAgentBox(ctx, api)
    started, closed = asyncio.Event(), asyncio.Event()

    async def stage(refs):
        if not started.is_set():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        if stage_error:
            raise OSError("source expired")
        return [BoxFile(id="ref", name="sample", type="File", size=1, path="/in/sample")]

    ctx.import_box_attachments.side_effect = stage
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        first = group.create_task(box.prepare())
        await started.wait()
        waiter = group.create_task(box.call_tool("read", {}))
        first.cancel()
    assert first.cancelled() and closed.is_set()
    assert waiter.result()["output"] == "done"
    assert ctx.import_box_attachments.await_count == 2
    assert ctx.input.attachments[0].path == (None if stage_error else "/in/sample")
    ctx.open_box.assert_awaited_once()
    assert ctx.input.contents == [original]
    assert ("source expired" in waiter.result().get("sandbox_import_error", "")) == stage_error
    api.call_tool.assert_awaited_once()
    assert list(tmp_path.iterdir()) == []


async def test_seeded_token_fallback_on_irregular_text_histories():
    rng = random.Random(343870)
    api = SimpleNamespace(count_tokens=AsyncMock(return_value=-1))
    counter = HostContextTokenCounter(api, "model")
    for _ in range(40):
        messages = [
            Message(
                role=rng.choice(["tool", "assistant", "user"]),
                content="".join(rng.choices("字🙂\udfff\x00{}", k=rng.randrange(40))),
                provider_specific_fields={"unfinished": ['{"', None]},
            )
            for _ in range(rng.randrange(8))
        ]
        tokens = await counter.count(messages)
        assert tokens >= sum(len(m.content) for m in messages)
        assert await counter.count(messages) == tokens
    api.count_tokens.assert_awaited_once()


@pytest.mark.parametrize("seed", [3438, 7007, 9701])
async def test_fragmented_stream_dispatches_only_complete_arguments(monkeypatch, seed):
    runner, ctx, api = setup_runner(monkeypatch)
    rng = random.Random(seed)
    arguments = {name: json.dumps({"text": name * 4 + "雪🙂"}, ensure_ascii=False) for name in ("one", "two")}
    turns = []

    async def stream(**kwargs):
        turns.append(kwargs["messages"])
        if len(turns) > 1:
            yield MessageChunk(role="assistant", content="done", is_final=True)
            return
        remaining = dict(arguments)
        while remaining:
            name = rng.choice(sorted(remaining))
            width = rng.randint(1, 6)
            fragment, tail = remaining[name][:width], remaining[name][width:]
            if tail:
                remaining[name] = tail
            else:
                del remaining[name]
            call = ToolCallRequest(id=name, name="echo", arguments=fragment)
            yield MessageChunk(role="assistant", content="", tool_calls=[call.to_tool_call()], is_final=not remaining)

    api.invoke_llm_stream = stream
    api.call_tool.side_effect = lambda *, tool_name, parameters: parameters["text"]
    results = await collect(runner.run(ctx))
    assert results[-1].type == "run.completed"
    assert len(turns) == 2
    tool_messages = [m for m in turns[-1] if m.role == "tool"]
    assert sorted((m.tool_call_id, m.content) for m in tool_messages) == [
        (name, json.loads(arguments[name])["text"]) for name in sorted(arguments)
    ]
    assert api.call_tool.await_count == 2


@pytest.mark.parametrize("progress", ["", "Checking"], ids=["tool-only", "with-progress"])
async def test_stream_adopts_late_id_on_next_turn(monkeypatch, progress):
    runner, ctx, api = setup_runner(monkeypatch)
    turns = []

    async def stream(**kwargs):
        turns.append(kwargs["messages"])
        if len(turns) == 1:
            for call_id, part in [("", '{"text":"北'), ("provider-id", '京"}')]:
                call = ToolCallRequest(id=call_id, name="echo", arguments=part)
                yield MessageChunk(
                    role="assistant",
                    content="" if call_id else progress,
                    tool_calls=[call.to_tool_call()],
                    is_final=bool(call_id),
                )
        else:
            yield MessageChunk(role="assistant", content="done", is_final=True)

    api.invoke_llm_stream = stream
    api.call_tool.side_effect = lambda *, tool_name, parameters: parameters["text"]
    results = await collect(runner.run(ctx))
    assert results[-1].type == "run.completed"
    assert api.call_tool.await_count == 1 and len(turns) == 2
    calls = [call.id for msg in turns[1] for call in msg.tool_calls or []]
    assert calls == ["provider-id"], "final tool call lost the provider ID"
    assert [(msg.tool_call_id, msg.content) for msg in turns[1] if msg.role == "tool"] == [("provider-id", "北京")]
    # Progress can reach the host before the provider ID and arguments are complete.
    chunks = [r.data["chunk"] for r in results if r.type == "message.delta"]
    partial = [chunk for chunk in chunks if not chunk["is_final"]]
    assert [chunk["content"] for chunk in partial] == ([progress] if progress else [])
    assert not any(chunk.get("tool_calls") for chunk in partial), "progress exposed incomplete tool arguments"


async def test_stream_final_delta_matches_completed_assistant_when_role_is_blank(monkeypatch):
    runner, ctx, api = setup_runner(monkeypatch)

    async def stream(**kwargs):
        yield MessageChunk(role="", content="done", is_final=True)

    api.invoke_llm_stream = stream
    results = await collect(runner.run(ctx))

    assert results[-1].type == "run.completed"
    (delta,) = [r.data["chunk"] for r in results if r.type == "message.delta"]
    (completed,) = [r.data["message"] for r in results if r.type == "message.completed"]
    # The Host pairs a terminal delta with the completed message by role and content.
    assert delta["is_final"] and delta["content"] == completed["content"] == "done"
    assert delta["role"] == completed["role"] == "assistant", "terminal delta lost the assistant role"


async def test_stream_function_type_matches_next_turn_when_provider_type_is_blank(monkeypatch):
    runner, ctx, api = setup_runner(monkeypatch)
    turns = []

    async def stream(**kwargs):
        turns.append(kwargs["messages"])
        if len(turns) == 1:
            call = ToolCallRequest(id="call-1", name="echo", arguments='{"text":"ok"}', type="")
            yield MessageChunk(role="assistant", content="Checking", tool_calls=[call.to_tool_call()], is_final=True)
        else:
            yield MessageChunk(role="assistant", content="done", is_final=True)

    api.invoke_llm_stream = stream
    api.call_tool.side_effect = lambda *, tool_name, parameters: parameters["text"]
    results = await collect(runner.run(ctx))

    assert results[-1].type == "run.completed"
    assert len(turns) == 2 and api.call_tool.await_count == 1
    (delta,) = [r.data["chunk"] for r in results if r.type == "message.delta" and r.data["chunk"].get("tool_calls")]
    (call,) = delta["tool_calls"]
    (next_call,) = [tc for msg in turns[1] for tc in msg.tool_calls or []]
    assert call["id"] == next_call.id == "call-1"
    assert call["type"] == next_call.type == "function", "streamed function call lost its type"
