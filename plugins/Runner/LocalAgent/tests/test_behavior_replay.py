"""Run identical synthetic Host inputs through the real LocalAgent runner.

Use the same SDK, interpreter and copy of this file in both plugin directories:
    python -m tests.test_behavior_replay --record /tmp/before.json
    python -m tests.test_behavior_replay --record /tmp/after.json --compare /tmp/before.json

Both runs preserve observations even when independent expectations fail.
A historical failure is useful evidence, never an expectation for the candidate.
"""

import argparse
import asyncio
import json
from contextlib import aclosing
from difflib import unified_diff
from pathlib import Path
from types import SimpleNamespace

import pytest
from langbot_plugin.api.entities.builtin.provider.message import (
    FunctionCall,
    LLMInvokeResult,
    Message,
    MessageChunk,
    ToolCall,
)
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources, ModelResource, ToolResource

from components.runner.default import DefaultRunner
from pkg.context_pipeline import SUMMARIZATION_SYSTEM_PROMPT
from tests.test_runner import FakeRunnerAPIProxy, make_context

CASES = ("compact_history", "tool_batch", "accepted_follow_up", "empty_follow_up", "cancel_at_delivery")
USAGE = (
    {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11},
)


def _history():
    # The Host returns newest first, including the event that triggered the run.
    return [
        {"event_id": "evt-replay", "role": "user", "content": "Current request"},
        {"event_id": "recent-a", "role": "assistant", "content": "Recent answer"},
        {"event_id": "recent-u", "role": "user", "content": "Recent question"},
        {"event_id": "old-a", "role": "assistant", "content": "Old answer. " * 100},
        {"event_id": "old-u", "role": "user", "content": "Old question. " * 100},
    ]


async def replay(case, streaming):
    with_tools = case in {"tool_batch", "accepted_follow_up", "empty_follow_up"}
    follow_up = case in {"accepted_follow_up", "empty_follow_up"}
    resources = AgentResources(
        models=[ModelResource(model_id="model")],
        tools=[ToolResource(tool_name="echo")] if with_tools else [],
    )
    config = {
        "model": {"primary": "model"},
        "prompt": [{"role": "system", "content": "Be concise."}],
        "date-grounding": False,
        "tool-execution-mode": "serial",
        "max-tool-result-chars": 8,
    }
    if case == "compact_history":
        config.update(
            {
                "context-window-tokens": 200,
                "context-reserve-tokens": 20,
                "context-keep-recent-tokens": 40,
                "context-summary-tokens": 70,
            }
        )
    ctx = make_context(
        run_id="replay",
        config=config,
        input_text="Current request",
        resources=resources,
        history_available=case == "compact_history",
        delivery_supports_streaming=streaming,
    )
    api = FakeRunnerAPIProxy(models=resources.models, tools=resources.tools)
    api.history_page.return_value = {"items": _history(), "has_more": False}
    api.get_tool_detail.side_effect = None
    api.get_tool_detail.return_value = {
        "name": "echo",
        "description": "Look up a number",
        "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
    }
    # A fixed counter independent of the implementation under test.
    api.count_tokens.side_effect = lambda messages, **kw: sum(8 + len(m.content or "") // 4 for m in messages)
    actions = []
    turns = []
    if with_tools:
        calls = [
            ToolCall(id=name, type="function", function=FunctionCall(name="echo", arguments=json.dumps({"n": n})))
            for n, name in enumerate(("first", "second"), 1)
        ]
        turns.append(Message(role="assistant", content="", tool_calls=calls))
    if case == "empty_follow_up":
        turns.append(Message(role="assistant", content="", provider_specific_fields={"finish_reason": "stop"}))
    else:
        turns.append(Message(role="assistant", content="Done"))
    replies = zip(turns, USAGE)

    def request(kind, messages, funcs, **options):
        actions.append(
            {
                "op": kind,
                "messages": [m.model_dump(mode="json", exclude_none=True) for m in messages],
                "tools": [tool.model_dump(mode="json") for tool in funcs],
                **options,
            }
        )

    async def summarize(**kwargs):
        request("summary", **kwargs)
        return Message(role="assistant", content="Earlier decision")

    def next_turn(kind, kwargs):
        request(kind, **kwargs)
        message, usage = next(replies)
        return message, dict(usage)

    async def invoke(**kwargs):
        if kwargs["messages"][0].content == SUMMARIZATION_SYSTEM_PROMPT:
            return LLMInvokeResult(message=await summarize(**kwargs))
        message, usage = next_turn("invoke", kwargs)
        return {"message": message, "usage": usage}

    async def stream(**kwargs):
        message, usage = next_turn("stream", kwargs)
        yield MessageChunk(**message.model_dump(), is_final=True)
        yield {"usage": usage}

    async def tool(tool_name, parameters):
        actions.append({"op": "tool", "name": tool_name, "parameters": dict(parameters)})
        return {1: "abcdefgh-hidden", 2: "short"}[parameters["n"]]

    async def pull(**kwargs):
        actions.append({"op": "pull", **kwargs})
        if follow_up and api.steering_pull.await_count == 1:
            return {
                "items": [
                    {"delivery_id": "d1", "input": {"text": "First addition"}},
                    {"delivery_id": "d2", "input": {"text": "Second addition"}},
                ]
            }
        return {"items": []}

    async def ack(ids):
        actions.append({"op": "ack", "ids": list(ids)})
        return SimpleNamespace(acknowledged=ids)

    api.invoke_llm.side_effect = summarize
    api.invoke_llm_with_usage = invoke
    api.invoke_llm_stream_events = stream
    api.call_tool.side_effect = tool
    api.ctx = SimpleNamespace(
        context=SimpleNamespace(available_apis=SimpleNamespace(steering_pull=True, steering_ack=True))
    )
    api.steering_pull.side_effect = pull
    api.steering_ack = ack
    if case == "cancel_at_delivery":
        # Cancellation becomes visible to the Host after model output and before final delivery.
        ctx.context.available_apis.run_get = True
        api.run_get.side_effect = lambda _: {"status": "cancelled" if api.steering_pull.await_count else "running"}
    runner = DefaultRunner()
    runner.get_run_api = lambda _: api
    async with asyncio.timeout(5), aclosing(runner.run(ctx)) as results:
        events = [event.model_dump(mode="json", exclude_none=True, exclude={"timestamp"}) async for event in results]
    return {"actions": actions, "events": events}


def expect_behavior(case, streaming, trace):
    actions, events = trace["actions"], trace["events"]
    model = "stream" if streaming else "invoke"
    # These are business expectations, independent of the baseline recording.
    expected_ops = {
        "compact_history": ["summary", model, "pull"],
        "tool_batch": [model, "tool", "tool", "pull", model, "pull"],
        "accepted_follow_up": [model, "tool", "tool", "pull", model, "ack", "pull"],
        "empty_follow_up": [model, "tool", "tool", "pull", model],
        "cancel_at_delivery": [model, "pull"],
    }[case]
    assert [action["op"] for action in actions] == expected_ops
    tool_case = "tool" in expected_ops
    expected_events = ["tool.call.started", "tool.call.completed"] * 2 if tool_case else []
    if streaming and case != "empty_follow_up":
        expected_events.append("message.delta")
    if case in {"empty_follow_up", "cancel_at_delivery"}:
        expected_events.append("run.failed")
    else:
        expected_events.extend(["message.completed", "run.completed"])
    assert [event["type"] for event in events] == expected_events
    assert all(event["run_id"] == "replay" for event in events)
    if case == "compact_history":
        prompt = actions[0]["messages"][-1]["content"]
        assert "Old question" in prompt and "Old answer" in prompt
        assert "Recent question" not in prompt and "Current request" not in prompt
        messages = actions[1]["messages"]
        assert messages[0]["role"] == "system"
        assert messages[0]["content"].startswith("Be concise.\n\n<conversation_summary>")
        assert "Earlier decision" in messages[0]["content"] and "Old answer" not in messages[0]["content"]
        assert [(m["role"], m["content"]) for m in messages[1:]] == [
            ("user", "Recent question"),
            ("assistant", "Recent answer"),
            ("user", "Current request"),
        ]
    else:
        assert [(m["role"], m["content"]) for m in actions[0]["messages"]] == [
            ("system", "Be concise."),
            ("user", "Current request"),
        ]
    if tool_case:
        if case == "accepted_follow_up":
            assert actions[5]["ids"] == ["d1", "d2"]
        assert actions[3] == {"op": "pull", "mode": "all", "claim": True}
        assert actions[1:3] == [
            {"op": "tool", "name": "echo", "parameters": {"n": 1}},
            {"op": "tool", "name": "echo", "parameters": {"n": 2}},
        ]
        messages = actions[4]["messages"]
        assert messages[:2] == actions[0]["messages"]
        assert [m["role"] for m in messages[2:5]] == ["assistant", "tool", "tool"]
        assert [
            (call["id"], call["function"]["name"], json.loads(call["function"]["arguments"]))
            for call in messages[2]["tool_calls"]
        ] == [("first", "echo", {"n": 1}), ("second", "echo", {"n": 2})]
        assert [m["tool_call_id"] for m in messages[3:5]] == ["first", "second"]
        assert messages[3]["content"].startswith("abcdefgh\n\n[tool result truncated:")
        assert "hidden" not in messages[3]["content"] and messages[4]["content"] == "short"
        tail = [] if case == "tool_batch" else [("user", "First addition\n\nSecond addition")]
        assert [(m["role"], m["content"]) for m in messages[5:]] == tail
        assert [event["data"]["tool_call_id"] for event in events[:4]] == ["first", "first", "second", "second"]
        assert [event["data"]["parameters"] for event in events[:4:2]] == [{"n": 1}, {"n": 2}]
        assert events[1]["data"]["result"]["preview"] == "abcdefgh"
        assert events[3]["data"]["result"] == {"value": "short"}
    for action in actions:
        if action["op"] in {model, "summary"}:
            assert action["llm_model_uuid"] == "model"
            assert [t["name"] for t in action["tools"]] == (["echo"] if tool_case else [])
    if "message.delta" in expected_events:
        assert events[expected_events.index("message.delta")]["data"]["chunk"]["content"] == "Done"
    if case in {"empty_follow_up", "cancel_at_delivery"}:
        assert events[-1]["data"]["code"] == ("cancelled" if case == "cancel_at_delivery" else "runner.empty_response")
    else:
        assert events[-2]["data"]["message"]["content"] == "Done"
        assert events[-1]["data"]["finish_reason"] == "stop"
    usage = events[-1]["usage"]
    assert usage["model_calls"] == (2 if tool_case else 1)
    assert usage["turns"] == list(USAGE[: usage["model_calls"]])
    assert (usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"]) == (
        (10, 6, 16) if tool_case else (3, 2, 5)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_behavior(case, streaming):
    expect_behavior(case, streaming, await replay(case, streaming))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Independent expectations require Python assertions")
    if args.compare and args.record.resolve() == args.compare.resolve():
        parser.error("Use separate baseline and candidate paths")
    before = None
    if args.compare:
        baseline = json.loads(args.compare.read_text(encoding="utf-8"))
        before = json.dumps(baseline, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    records, failed = {}, []
    for case in CASES:
        for streaming in (False, True):
            key = f"{case}/{'stream' if streaming else 'invoke'}"
            records[key] = await replay(case, streaming)
            try:
                expect_behavior(case, streaming, records[key])
            except (AssertionError, KeyError, IndexError, TypeError):
                failed.append(key)
    text = json.dumps(records, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    args.record.write_text(text, encoding="utf-8")
    print(f"Recorded {len(records)} scenarios. Independent expectation failures: {failed}")
    if before is not None and before != text:
        diff = unified_diff(before.splitlines(True), text.splitlines(True), str(args.compare), str(args.record))
        print("".join(diff))
        return 1
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
