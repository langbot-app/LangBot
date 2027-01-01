"""Run-scoped optional preparation must not consume tools or change their grants."""

from types import SimpleNamespace

import pytest
from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, LLMInvokeResult, Message, ToolCall
from langbot_plugin.api.entities.builtin.runner.resources import KnowledgeBaseResource, ToolResource

from pkg.context_pipeline import ContextBudget, ContextTokenCounterRequiredError
from pkg.request_presentation import CandidateToolPresentation
from tests.test_request_presentation import hints, make_run, run


@pytest.mark.parametrize("share,automatic,expected", [(0, True, 0), (25, False, 0), (25, True, 1)])
async def test_optional_retrieval_work_and_explicit_knowledge_call(monkeypatch, share, automatic, expected):
    monkeypatch.setattr(CandidateToolPresentation, "injection_percent", share)
    ctx, api, _ = make_run(
        hints={"primary": hints(8192, 1024)},
        config={"knowledge-bases": ["selected"], "rerank-model": "reranker", "knowledge-auto-retrieve": automatic},
    )
    ctx.resources.knowledge_bases = api._knowledge_bases = [
        KnowledgeBaseResource(kb_id="selected", operations=["retrieve"])
    ]
    ctx.resources.tools = api._tools = [ToolResource(tool_name="knowledge")]
    api.retrieve_knowledge.return_value = [{"content": [{"type": "text", "text": "retrieved evidence"}]}]
    api.invoke_rerank.return_value = [{"index": 0, "relevance_score": 1.0}]
    api.call_tool.return_value = "manual result"
    calls = []

    async def invoke(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            assert "knowledge" in [f.name for f in kwargs["funcs"]]
            return LLMInvokeResult(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="k",
                            type="function",
                            function=FunctionCall(name="knowledge", arguments='{"action":"list"}'),
                        )
                    ],
                )
            )
        assert any(m.role == "tool" and "manual result" in str(m.content) for m in kwargs["messages"])
        return LLMInvokeResult(message=Message(role="assistant", content="done"))

    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    assert len(calls) == 2
    api.call_tool.assert_awaited_once()
    assert api.retrieve_knowledge.await_count == api.invoke_rerank.await_count == expected


@pytest.mark.parametrize("suppress", [False, True])
def test_automatic_reserve_never_trades_thinking_for_optional_media(suppress):
    model = {**hints(8192, 6144), "min_output_tokens": 4097}
    ctx, _, _ = make_run(config={"context-reserve-tokens": 0, "context-summary-tokens": 128})
    budget = ContextBudget.from_context(ctx, model)
    opts = {}
    presenter = CandidateToolPresentation(ctx, [], [], {"primary": model}, set(), None, opts)
    compactor = SimpleNamespace(budget=budget, token_counter=SimpleNamespace(model_id="primary"))
    assert budget.reserve_tokens == 0 and budget.input_tokens == 4095
    assert budget.summary_tokens == 128
    assert (
        budget.invocation_args(model, output_limit=128)["extra_args"]["_langbot_request_budget"]["max_output_tokens"]
        == 4097
    )
    presenter._finish(compactor, input_tokens=4095, spent=0, suppress_optional=suppress)
    assert opts["primary"]["extra_args"]["_langbot_request_budget"] == {
        "window_tokens": 8192,
        "max_output_tokens": 4097,
        "max_injection_tokens": 0,
    }
    with pytest.raises(ContextTokenCounterRequiredError, match="minimum output"):
        presenter._finish(compactor, input_tokens=4096, spent=0, suppress_optional=suppress)


@pytest.mark.parametrize(
    "primary_cost,expected_order",
    [
        (191, ["primary", "fetch", "fallback"]),
        (64, ["fetch", "primary", "fallback"]),
    ],
)
async def test_effective_zero_grant_does_not_fetch_and_fallback_can_fetch_once(primary_cost, expected_order):
    # W=256, reserve=64 => mandatory input 191 leaves one token. A 25% share is exactly zero,
    # not a reason to query or rerank. The second model has room for the same task.
    ctx, api, _ = make_run(
        hints={"primary": hints(256, 64), "fallback": hints(8192, 4096)},
        fallbacks=["fallback"],
        config={"context-reserve-tokens": 64, "knowledge-bases": ["selected"], "rerank-model": "reranker"},
    )
    ctx.resources.knowledge_bases = api._knowledge_bases = [
        KnowledgeBaseResource(kb_id="selected", operations=["retrieve"])
    ]
    events = []

    async def retrieve(**kwargs):
        events.append("fetch")
        return [{"content": [{"type": "text", "text": "useful fallback evidence"}]}]

    async def count(*, llm_model_uuid, **kwargs):
        if llm_model_uuid == "primary":
            return primary_cost
        return await api._count_tokens(llm_model_uuid=llm_model_uuid, **kwargs)

    async def invoke(**kwargs):
        mid = kwargs["llm_model_uuid"]
        events.append(mid)
        if mid == "primary":
            raise RuntimeError("primary temporarily unavailable")
        assert "useful fallback evidence" in str(kwargs["messages"])
        return LLMInvokeResult(message=Message(role="assistant", content="done"))

    api.retrieve_knowledge.side_effect = retrieve
    api.invoke_rerank.return_value = [{"index": 0, "relevance_score": 1}]
    api.count_tokens.side_effect = count
    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    assert events == expected_order
    assert api.retrieve_knowledge.await_count == api.invoke_rerank.await_count == 1


async def test_reclaimable_history_does_not_prevent_lookup_and_overflow_retry_does_not_refetch():
    ctx, api, _ = make_run(
        hints={"primary": hints(256, 64)},
        config={"context-reserve-tokens": 64, "knowledge-bases": ["selected"], "rerank-model": "reranker"},
    )
    ctx.resources.knowledge_bases = api._knowledge_bases = [
        KnowledgeBaseResource(kb_id="selected", operations=["retrieve"])
    ]
    ctx.context.available_apis.history_page = True
    api.history_page.return_value = {
        "items": [{"role": "assistant", "content": "old answer"}, {"role": "user", "content": "old task"}],
        "has_more": False,
    }
    api.retrieve_knowledge.return_value = [{"content": [{"type": "text", "text": "fresh evidence"}]}]
    api.invoke_rerank.return_value = [{"index": 0, "relevance_score": 1.0}]
    calls = []

    async def count(*, messages, **kwargs):
        # Full view has one token of headroom (25% rounds to 0), but fixed input has 152.
        return 191 if "old task" in str(messages) else 40

    async def invoke(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError("context_length_exceeded: maximum context length reached")
        return LLMInvokeResult(message=Message(role="assistant", content="done"))

    api.count_tokens.side_effect = count
    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    # Recovery may also ask the model for a history summary. Inspect the two
    # actual task requests; a summary invocation is not a retrieval retry.
    calls = [
        call for call in calls if any(m.role == "user" and ctx.input.text in str(m.content) for m in call["messages"])
    ]
    assert len(calls) == 2
    assert "fresh evidence" in str(calls[0]["messages"]) and "old task" in str(calls[0]["messages"])
    assert "fresh evidence" not in str(calls[1]["messages"])
    assert calls[1]["extra_args"]["_langbot_request_budget"]["max_injection_tokens"] == 0
    assert api.retrieve_knowledge.await_count == api.invoke_rerank.await_count == 1


@pytest.mark.parametrize("room", [0, 128])
async def test_real_counted_history_limits_first_retrieval_without_discarding_turns(room):
    from unittest.mock import AsyncMock

    from pkg.context_pipeline import ContextCompactor, HostContextTokenCounter
    from pkg.rag import RagChunk

    ctx, api, _ = make_run()
    counter = HostContextTokenCounter(api, "primary")
    messages = [
        Message(role="system", content="Keep the conversation."),
        Message(role="user", content="old task"),
        Message(role="assistant", content="z" * 1480),
        Message(role="user", content="current task"),
    ]
    # Use the actual message counter, not a constant that charges neither the
    # retrieved chunk nor the prompt. Fit the request exactly against W - R.
    base = await counter.count(messages)
    budget = ContextBudget(window_tokens=base + 64 + room, reserve_tokens=64)
    load = AsyncMock(return_value=[RagChunk("kb", "rag needle", 0)])
    presenter = CandidateToolPresentation(ctx, [], [], {}, set(), None, {}, load_chunks=load)
    presenter.inject_sources["primary"] = ([], [])
    compactor = ContextCompactor(budget, token_counter=counter)
    view = await presenter.render_request(compactor, messages, 0)
    assert await counter.count(view) <= budget.input_tokens
    assert "z" * 1480 in str(view)
    assert ("rag needle" in str(view)) is bool(room)
    assert load.await_count == int(bool(room))
    if not room:
        assert view == messages


async def test_already_admitted_rag_can_replay_with_safely_fitted_checkpoint():
    from unittest.mock import AsyncMock

    from pkg.context_pipeline import ContextCompactor, HostContextTokenCounter, _attach_summary_references
    from pkg.rag import RagChunk

    ctx, api, _ = make_run()
    counter = HostContextTokenCounter(api, "primary")
    narrative = "<conversation_summary>\nv=1 source=llm count=8\nRetain goals and facts.\n</conversation_summary>"
    refs = [f"task_value_sentinel_{i:03d}" for i in range(30)]
    enriched = _attach_summary_references(narrative, [Message(role="user", content=" ".join(refs))], 640)
    summary = Message(role="system", content=enriched)
    original = [
        Message(role="system", content="Required instructions."),
        summary,
        Message(role="user", content="older user"),
        Message(role="assistant", content="older real answer"),
        Message(role="user", content="Current task."),
    ]
    raw = ToolCall(id="k", type="function", function=FunctionCall(name="inspect", arguments="{}"))
    next_turn = [
        *original,
        Message(role="assistant", content="", tool_calls=[raw]),
        Message(role="tool", content="actual receipt" * 25, tool_call_id="k"),
    ]
    # The next turn, without its already-used RAG, exactly fills the input limit.
    # A fresh fetch would be wasteful; a previously retained chunk can be replayed
    # by trimming only surplus complete generated references.
    base = await counter.count(next_turn)
    budget = ContextBudget(window_tokens=base + 64, reserve_tokens=64)
    load = AsyncMock(return_value=[RagChunk("kb", "rag needle", 0)])
    presenter = CandidateToolPresentation(ctx, [], [], {}, set(), None, {}, load_chunks=load)
    presenter.inject_sources["primary"] = ([], [])
    compactor = ContextCompactor(budget, token_counter=counter)
    first = await presenter.render_request(compactor, original, 0)
    assert "rag needle" in str(first)
    second = await presenter.render_request(compactor, next_turn, 1)
    assert load.await_count == 1
    assert await counter.count(second) <= budget.input_tokens
    assert "rag needle" in str(second)
    assert "actual receipt" * 25 in str(second) and "older real answer" in str(second)
    rendered_summary = next(m.content for m in second if "<conversation_summary>" in str(m.content))
    assert rendered_summary != summary.content
    assert "Retain goals and facts." in rendered_summary and refs[0] in rendered_summary
    assert summary.content == enriched
