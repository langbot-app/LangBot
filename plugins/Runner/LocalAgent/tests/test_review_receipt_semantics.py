"""Business fields must survive tool-turn cropping and durable cursor advancement."""

import json
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, LLMInvokeResult, Message, ToolCall
from langbot_plugin.api.entities.builtin.runner.resources import ToolResource

from pkg.context_pipeline import ContextAssembler, ContextBudget, message_to_text
from tests.test_request_presentation import hints, make_run, run
from tests.test_runner import FakeRunnerAPIProxy, make_context, make_token_counter

FACTS = {"ok": False, "error": "failed", "artifact_id": "art_" + "b" * 32, "next_cursor": "p2", "ticket": "ABC-123"}


def call(step):
    return ToolCall(
        id=f"lookup-{step}", type="function", function=FunctionCall(name="lookup", arguments=json.dumps({"step": step}))
    )


@pytest.mark.parametrize("again", [False, True])
async def test_paid_followup_preserves_typed_receipt_and_does_not_repeat_tools(again):
    window = 1350 if again else 1200
    ctx, api, _ = make_run(hints={"primary": hints(window, 200)}, config={"context-reserve-tokens": 200})
    ctx.input.text = "Report the first result and continuation cursor after running two lookups."
    ctx.resources.tools = api._tools = [
        ToolResource(tool_name="lookup", parameters={"type": "object", "properties": {"step": {"type": "integer"}}})
    ]
    receipts = [json.dumps({"rows": "x" * 975, **FACTS, "tail": "y" * 975}), "b" * 2000]
    facts = FACTS
    if again:
        facts = FACTS | {"batch_id": 0, "has_more": True}
        receipts = [json.dumps({"rows": "x" * 1200, **facts, "tail": "y" * 1200}), "b" * 2800, "c" * 3500]
    api.call_tool.side_effect = receipts
    paid = []

    async def invoke(**kwargs):
        assert (await api._count_tokens(**kwargs)) <= window - 200
        paid.append(kwargs["messages"])
        n = len(paid)
        if n <= len(receipts):
            return LLMInvokeResult(message=Message(role="assistant", content="", tool_calls=[call(n)]))
        return LLMInvokeResult(message=Message(role="assistant", content="finished"))

    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    assert len(paid) == len(receipts) + 1
    assert [c.kwargs for c in api.call_tool.await_args_list] == [
        {"tool_name": "lookup", "parameters": {"step": n}} for n in range(1, len(receipts) + 1)
    ]
    assert next(m.content for m in paid[1] if m.role == "tool") == receipts[0]
    first, second = [m for m in paid[2] if m.role == "tool"]
    assert (first.tool_call_id, second.tool_call_id) == ("lookup-1", "lookup-2")
    assert first.content != receipts[0] and second.content == receipts[1]
    excerpts = [next(m.content for m in request if m.tool_call_id == "lookup-1") for request in paid[2:]]
    for excerpt in excerpts:
        assert excerpt.count("[Tool output excerpt]") == 1
        records = json.loads(excerpt.splitlines()[1].removeprefix("Refs: "))
        decoded = {k: v for record in records for k, v in record.items()}
        # Compare JSON, not Python equality: 0 == False and 1 == True.
        assert json.dumps(decoded, sort_keys=True) == json.dumps(facts, sort_keys=True)
    if again:
        assert len(excerpts[1]) < len(excerpts[0])


@pytest.mark.parametrize(
    "case",
    ["receipt", "constraint", "unfit", "oversize", "many", "fallback24", "fallback48", "fallback160", "fallbackfit"],
)
async def test_checkpoint_reload_retains_original_evidence_or_replays_source(case):
    ctx = make_context(history_available=True, input_text="继续")
    ctx.context.available_apis.state = True
    api = FakeRunnerAPIProxy()
    prose = "检查结果" if case == "receipt" else "不要退款，只查订单"
    fields = FACTS | ({"error": {"message": "E" * 5000}} if case == "oversize" else {})
    if case == "many":
        fields.update({f"item_{i}_id": i for i in range(41)})
    if case == "unfit":
        prose = "每笔订单都必须先复核，不得向原付款人退款，只能查看订单和过去的退款进度，不能改变任何状态。"
    fallback = case.startswith("fallback")
    if fallback:
        constraint = "不要退款，只查订单。"
        text = "订单概要：" + "历史" * 400 + "。" + constraint
        if case == "fallbackfit":
            ctx.input.text = "x" * 2400  # force source into the independent 160-token summary
            text = constraint
        msgs = [Message(role="user", content=text)]
    elif case in ("receipt", "oversize", "many"):
        msgs = [
            Message(role="assistant", content="", tool_calls=[call(1)]),
            Message(role="tool", tool_call_id="lookup-1", content=json.dumps({"detail": "x" * 3200, **fields})),
        ]
    else:
        ids = ["task_key_id_00", "task_key_id_01", "task_key_id_02"]
        msgs = [Message(role="user", content=prose + " " + " ".join(ids) + " " + "历史" * 400)]
    rows = [
        {"seq": seq, "event_id": "prior", "content_json": m.model_dump()} for seq, m in enumerate(msgs, 18 - len(msgs))
    ]
    state = {}

    async def set_state(scope, key, value):
        state[key] = value

    api.history_page.side_effect = lambda direction, after_cursor=None, **_: {
        "items": rows[::-1] if direction == "backward" else [r for r in rows if r["seq"] > int(after_cursor)]
    }
    api.state_set.side_effect = set_state
    api.state_get.side_effect = lambda scope, key: {"value": state.get(key)}
    summary = AsyncMock()
    summary.summarize.return_value = f"<conversation_summary>\nv=1 source=llm count=1\n{prose}\n</conversation_summary>"
    if fallback:
        summary.summarize.return_value = None
    budget = ContextBudget(
        window_tokens=512,
        reserve_tokens=100,
        keep_recent_tokens=32,
        summary_tokens=int(case[8:])
        if fallback and case[8:].isdigit()
        else (160 if case in ("receipt", "fallbackfit") else 48),
    )

    def fresh(budget=budget):
        return ContextAssembler(api, ctx, budget=budget, summarizer=summary, token_counter=make_token_counter(api))

    assert (await fresh().assemble()).compacted
    frame = await fresh().load_frame()
    restored = "\n".join(message_to_text(m) for m in frame.history)
    if case == "fallbackfit":
        assert next(iter(state.values()))["covers_until"] == "17"
        assert constraint in restored and api.history_page.await_args.kwargs["after_cursor"] == "17"
        return
    if fallback:
        assert not state
        # A later invocation with sufficient headroom must read the original,
        # not reuse yesterday's truncated but apparently successful checkpoint.
        later = await fresh(ContextBudget(window_tokens=4096, reserve_tokens=100)).assemble()
        assert any(m.role == "user" and constraint in m.content for m in later.messages)
        return
    if case in ("receipt", "oversize", "many"):
        for field, value in fields.items():
            record = json.dumps(field) + ":" + json.dumps(value, separators=(",", ":"))
            assert record in restored.replace(" ", ""), field
    else:
        assert prose in restored and all(key in restored for key in ids)
    if case in ("unfit", "oversize", "many"):
        assert not state
    else:
        assert state
    if state:
        assert next(iter(state.values()))["covers_until"] == "17"
        assert api.history_page.await_args.kwargs["after_cursor"] == "17"
    else:
        assert api.history_page.await_args.kwargs.get("after_cursor") is None


def test_nested_typed_refs_survive_repeated_extraction_without_reclassifying_user_json():
    from pkg.context_pipeline import RECEIPT_EXCERPT, RECEIPT_REFS, _summary_references

    payload = {"items": [{"status": "ready", "nextCursor": None}, {"status": "failed", "error": {"code": 42}}]}
    refs, _, complete = _summary_references([Message(role="tool", tool_call_id="t", content=json.dumps(payload))])
    decoded = [json.loads(line[2:]) for line in refs]
    assert complete and decoded == [
        {"/items/0/status": "ready"},
        {"/items/0/nextCursor": None},
        {"/items/1/status": "failed"},
        {"/items/1/error": {"code": 42}},
    ]
    excerpt = RECEIPT_EXCERPT + RECEIPT_REFS + json.dumps(decoded) + "\ntrimmed"
    assert _summary_references([Message(role="tool", tool_call_id="t", content=excerpt)]) == (refs, [], True)
    assert _summary_references([Message(role="user", content=json.dumps(payload))]) == ([], [], True)


def test_swapped_business_ids_retain_the_association_with_each_jobs_status():
    from pkg.context_pipeline import _summary_references

    ids = ["task_key_001", "task_key_002"]
    for first, second in (ids, reversed(ids)):
        payload = {"requested": ids, "jobs": [{"id": first, "status": "failed"}, {"id": second, "status": "succeeded"}]}
        refs, _, complete = _summary_references([Message(role="tool", content=json.dumps(payload))])
        fields = {k: v for line in refs if line.startswith("- {") for k, v in json.loads(line[2:]).items()}
        assert complete and fields == {
            "/jobs/0/id": first,
            "/jobs/0/status": "failed",
            "/jobs/1/id": second,
            "/jobs/1/status": "succeeded",
        }


async def test_optional_rag_replay_cannot_evict_checkpoint_receipt_fields():
    from pkg.context_pipeline import ContextCompactor, ContextFrame, _attach_summary_references
    from pkg.rag import RagChunk
    from pkg.request_presentation import CandidateToolPresentation

    ctx, _, _ = make_run()
    presenter = CandidateToolPresentation(ctx, [], [], {}, set(), None, {})
    counter = make_token_counter()
    compactor = ContextCompactor(ContextBudget(window_tokens=408, reserve_tokens=0), token_counter=counter)
    source = [Message(role="tool", tool_call_id="lookup-1", content=json.dumps(FACTS))]
    prose = "Kept all files. " * 70
    packet = _attach_summary_references(
        f"<conversation_summary>\nv=1 source=llm count=1\n{prose}\n</conversation_summary>", source, 1000
    )

    def turn(extra):
        return ContextFrame.from_turn(
            [
                Message(role="system", content=packet),
                Message(role="user", content="What was the result?" + extra),
            ]
        )

    chunks = [RagChunk("kb", "earlier evidence", 0)]
    first, _ = await presenter._inject(turn(""), chunks, [], compactor)
    assert first.rag
    second, _ = await presenter._inject(turn("Y" * 8), chunks, [], compactor)
    assert await counter.count(second.to_messages()) <= 408
    assert second.history[0].content == packet
    assert not second.rag
