"""Exercise LocalAgent's public run entry point; Host/model transports are deterministic doubles."""

from contextlib import aclosing
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import LLMInvokeResult, Message, MessageChunk
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources, ModelResource

from components.runner.default import DefaultRunner
from pkg.context_pipeline import ContextAssembler, ContextBudget, HostContextTokenCounter
from pkg.rag import RagChunk
from pkg.request_presentation import CandidateToolPresentation
from pkg.run_assembly import AgentRunAssembler
from tests.test_runner import FakeRunnerAPIProxy, make_context


def make_run(*, ops=(), skills=(), hints=None, config=None, streaming=False, fallbacks=()):
    models = [ModelResource(model_id=model) for model in ("primary", *fallbacks)]
    ctx = make_context(
        config={"model": {"primary": "primary", "fallbacks": list(fallbacks)}, **(config or {})},
        resources=AgentResources(models=models, workspace_operations=list(ops), skills=list(skills)),
        runtime_metadata={"model_contexts": hints or {}},
        input_text="Current question: keep it verbatim.",
        delivery_supports_streaming=streaming,
    )
    api = FakeRunnerAPIProxy(models=models)
    calls = []

    def capture(kwargs):
        calls.append(kwargs)
        if kwargs["llm_model_uuid"] in fallbacks or not fallbacks:
            return
        raise RuntimeError("primary temporarily unavailable")

    async def invoke(**kwargs):
        capture(kwargs)
        return LLMInvokeResult(message=Message(role="assistant", content="ok"))

    async def stream(**kwargs):
        capture(kwargs)
        yield MessageChunk(role="assistant", content="ok", is_final=True)

    api.invoke_llm_with_usage = invoke
    api.invoke_llm_stream_events = stream
    return ctx, api, calls


async def run(ctx, api):
    runner = DefaultRunner()
    runner.get_run_api = lambda _: api
    async with aclosing(runner.run(ctx)) as results:
        return [event.type.value async for event in results]


def op(name, cost=0):
    return {
        "id": name,
        "description": "prefix" + " context" * cost,
        "input_schema": {"type": "object", "properties": {}},
    }


def hints(window, out, supported=True):
    return {"context_window_tokens": window, "max_output_tokens": out, "request_budget_supported": supported}


@pytest.mark.parametrize("streaming", [False, True])
async def test_whole_schema_cost_not_operation_count_and_distinct_fallback_budgets(streaming):
    ctx, api, calls = make_run(
        ops=[op("example.heavy", 2200)],
        fallbacks=["fallback"],
        streaming=streaming,
        hints={"primary": hints(8192, 512), "fallback": hints(128000, 2048)},
    )
    assert (await run(ctx, api))[-1] == "run.completed"
    assert [c["llm_model_uuid"] for c in calls] == ["primary", "fallback"]
    for call, (w, r), direct in zip(calls, [(8192, 512), (128000, 2048)], [False, True], strict=True):
        marker = call["extra_args"]["_langbot_request_budget"]
        assert (marker["window_tokens"], marker["max_output_tokens"]) == (w, r)
        assert [t.name for t in call["funcs"]] == (
            ["ws_example__heavy"] if direct else ["workspace_search", "workspace_describe", "workspace_call"]
        )
        assert ("follow progressive disclosure" in str(call["messages"])) is not direct
        assert call["messages"][-1].content == ctx.input.text
        actual = await api._count_tokens(**call)
        assert actual + marker["max_output_tokens"] <= w


async def test_many_cheap_operations_are_direct_stably_ordered_and_zero_forces_discovery():
    ops = [op(f"x.t{i:02}") for i in reversed(range(12))]
    for config, direct in [({}, True), ({"workspace-direct-threshold": 0}, False)]:
        ctx, api, calls = make_run(ops=ops, config=config, hints={"primary": hints(8192, 300)})
        assert (await run(ctx, api))[-1] == "run.completed"
        names = [t.name for t in calls[0]["funcs"]]
        assert names == (
            sorted(f"ws_x__t{i:02}" for i in range(12))
            if direct
            else ["workspace_search", "workspace_describe", "workspace_call"]
        )


@pytest.mark.parametrize(
    "w,cap,expected",
    [(500000, None, 500000), (500000, 200000, 200000), (None, None, 8192), (None, 1000, 1000), (500000, 0, 0)],
)
def test_known_unknown_and_explicit_window(w, cap, expected):
    # The primary metadata is deliberately very different from the fallback.
    ctx = make_context(
        config={"context-window-tokens": cap} if cap is not None else {},
        runtime_metadata={"context_window_tokens": 999999, "max_output_tokens": 1},
    )
    budget = ContextBudget.from_context(ctx, {"context_window_tokens": w, "max_output_tokens": 256})
    assert budget.window_tokens == expected
    if expected:
        assert budget.reserve_tokens == min(256, expected // 4)


@pytest.mark.parametrize(
    "config,model", [({}, {}), ({}, hints(4096, 512, False)), ({"context-window-tokens": 0}, hints(4096, 512))]
)
async def test_no_private_marker_on_old_disabled_or_unsupported_route(config, model):
    ctx, api, calls = make_run(config=config, hints={"primary": model})
    assert (await run(ctx, api))[-1] == "run.completed"
    assert "extra_args" not in calls[0]


async def test_same_messages_but_different_schema_does_not_reuse_counts():
    ctx, api, _ = make_run()
    counter = HostContextTokenCounter(api, "primary", [{"name": "tool", "description": "small"}])
    messages = [Message(role="user", content="a"), Message(role="user", content="b")]
    small = await counter.count(messages)
    counter.bind_tools([{"name": "tool", "description": "big " * 1000}])
    large = await counter.count(messages)
    counter.bind_tools([{"name": "tool", "description": "small"}])
    assert await counter.count(messages) == small < large
    assert api.count_tokens.await_count == 2
    assert [m.content for m in api.count_tokens.await_args.kwargs["messages"]] == ["a\n\nb"]


async def test_rag_skills_and_host_share_optional_headroom_without_truncating_records(monkeypatch):
    data = ["a few important sentences.", "medium " * 320, "excessive " * 3000]
    chunks = [RagChunk("kb", x, i) for i, x in enumerate(data)]
    monkeypatch.setattr(ContextAssembler, "_retrieve_rag_chunks", AsyncMock(return_value=chunks))
    skills = [{"skill_name": f"s{i}", "description": "optional " * 500} for i in range(4)]
    h = {"primary": hints(4096, 512)}
    captured = []
    for percent in (0, 15, 50):
        monkeypatch.setattr(CandidateToolPresentation, "injection_percent", percent)
        ctx, api, calls = make_run(
            skills=skills,
            hints=h,
            config={
                "prompt": [{"role": "system", "content": "Mandatory: do not round."}],
            },
        )
        assert (await run(ctx, api))[-1] == "run.completed"
        call = calls[0]
        text = "\n".join(m.content for m in call["messages"])
        assert "Mandatory: do not round." in text and ctx.input.text in text
        assert ("<available_skills>" in text) == ("</available_skills>" in text)
        marker = call["extra_args"]["_langbot_request_budget"]
        n = await api._count_tokens(**call)
        if not percent:
            base = n
        spent = n - base
        assert spent + marker["max_injection_tokens"] <= (4096 - 512 - base) * percent // 100
        if "excessive" in text:
            assert data[-1] in text
        captured.append((text, n))
    assert data[0] not in captured[0][0] and data[0] in captured[1][0]
    assert captured[0][1] < captured[1][1] <= captured[2][1]


async def test_required_current_turn_is_not_silently_shortened():
    ctx, api, calls = make_run(hints={"primary": hints(128, 32)})
    ctx.input.text = "must not lose " * 500
    assert (await run(ctx, api))[-1] == "run.failed"
    assert not calls


async def test_summary_negotiates_its_own_ceiling_and_no_late_kb_injections():
    ctx, api, calls = make_run(hints={"primary": hints(8192, 1000)})
    assembly = await AgentRunAssembler(api, ctx).assemble()
    summary = assembly.hooks.compactor.summarizer
    await summary.summarize([Message(role="user", content="earlier question")], 128)
    assert calls[0]["extra_args"]["_langbot_request_budget"] == {
        "window_tokens": 8192,
        "max_output_tokens": 128,
        "max_injection_tokens": 0,
    }


async def test_new_tool_result_shrinks_optional_view_and_retains_every_tool_receipt(monkeypatch):
    from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, ToolCall
    from langbot_plugin.api.entities.builtin.runner.resources import ToolResource

    monkeypatch.setattr(CandidateToolPresentation, "injection_percent", 20)
    chunks = [RagChunk("kb", "retained only when it fits: " + "evidence " * 100, 0)]
    monkeypatch.setattr(ContextAssembler, "_retrieve_rag_chunks", AsyncMock(return_value=chunks))
    ctx, api, _ = make_run(hints={"primary": hints(1800, 256)})
    resource = ToolResource(tool_name="inspect")
    ctx.resources.tools = [resource]
    api._tools = [resource]
    captures = []

    async def invoke(**kwargs):
        captures.append(kwargs)
        if len(captures) == 1:
            return LLMInvokeResult(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[
                        ToolCall(id="original", type="function", function=FunctionCall(name="inspect", arguments="{}"))
                    ],
                )
            )
        return LLMInvokeResult(message=Message(role="assistant", content="done"))

    api.invoke_llm_with_usage = invoke
    api.call_tool.return_value = "VERBATIM " * 430
    assert (await run(ctx, api))[-1] == "run.completed"
    assert len(captures) == 2
    before, after = (c["messages"] for c in captures)
    assert any("retained only when it fits" in str(m.content) for m in before)
    assert not any("retained only when it fits" in str(m.content) for m in after)
    assert [m.role for m in after[-2:]] == ["assistant", "tool"]
    assert after[-2].tool_calls[0].id == after[-1].tool_call_id == "original"
    assert api.call_tool.return_value in after[-1].content
    assert [t.name for t in captures[0]["funcs"]] == [t.name for t in captures[1]["funcs"]]


async def test_tool_incapable_candidate_receives_only_projected_functions():
    from langbot_plugin.api.entities.builtin.runner.resources import ToolResource

    ctx, api, calls = make_run(
        ops=[op("admin.update")],
        hints={"primary": {**hints(2048, 128), "supports_tools": False, "tool_names": ["keep"]}},
    )
    ctx.resources.tools = [ToolResource(tool_name=name) for name in ("keep", "hide")]
    api._tools = ctx.resources.tools
    assert (await run(ctx, api))[-1] == "run.completed"
    assert [t.name for t in calls[0]["funcs"]] == ["keep"]
    assert "follow progressive" not in str(calls[0]["messages"])


async def test_explicit_zero_optional_share_even_when_context_protection_is_disabled(monkeypatch):
    monkeypatch.setattr(CandidateToolPresentation, "injection_percent", 0)
    monkeypatch.setattr(
        ContextAssembler,
        "_retrieve_rag_chunks",
        AsyncMock(return_value=[RagChunk("kb", "Secret recall test sentinel", 0)]),
    )
    ctx, api, calls = make_run(config={"context-window-tokens": 0}, hints={"primary": hints(4096, 128)})
    assert (await run(ctx, api))[-1] == "run.completed"
    assert "Secret recall test sentinel" not in str(calls[0]["messages"])
    assert "extra_args" not in calls[0]


async def test_late_host_usage_cannot_evict_history_that_still_fits():
    from pkg.context_pipeline import ContextCompactor, ContextUsageAnchor

    _, api, _ = make_run()
    counter = HostContextTokenCounter(api, "primary")
    history = [Message(role="user", content="historical question"), Message(role="assistant", content="the answer")]
    current = Message(role="user", content="consider the previous turn")
    summarizer = AsyncMock()
    compactor = ContextCompactor(
        ContextBudget(window_tokens=300, reserve_tokens=50),
        summarizer=summarizer,
        token_counter=counter,
        usage_anchor=ContextUsageAnchor(2, 260),
        protect_fixed=True,
    )
    result = await compactor.compact_messages_async([*history, current])
    assert result.tokens_before > 250 >= result.tokens_after
    assert result.messages == [*history, current]
    assert not result.compacted
    summarizer.summarize.assert_not_awaited()


def test_configured_reasoning_floor_applies_to_summary_native_budget_not_returned_length():
    ctx = make_context()
    model = {**hints(8192, 6144), "min_output_tokens": 4097}
    budget = ContextBudget.from_context(ctx, model)
    assert budget.reserve_tokens == 4097 and budget.input_tokens == 4095
    assert (
        budget.invocation_args(model, output_limit=128)["extra_args"]["_langbot_request_budget"]["max_output_tokens"]
        == 4097
    )


@pytest.mark.parametrize("level,floor", [("provider_default", 4097), ("low", 1537), ("unadvertised", None)])
async def test_model_level_floor_selected_without_changing_requested_reasoning(level, floor):
    ctx, api, calls = make_run(
        hints={
            "primary": {
                **hints(8192, 6144),
                "min_output_tokens": 900,
                "min_output_tokens_by_reasoning_level": {"provider_default": 4097, "low": 1537},
            }
        },
        config={"model": {"primary": "primary", "reasoning": {"primary": level}}},
    )
    assert (await run(ctx, api))[-1] == "run.completed"
    assert calls[0]["reasoning_level"] == level
    if floor:
        assert calls[0]["extra_args"]["_langbot_request_budget"]["max_output_tokens"] == max(2048, floor)
    else:
        assert "extra_args" not in calls[0]


async def test_dynamic_domain_overview_does_not_admit_a_partial_record(monkeypatch):
    from pkg.workspace_tools import format_domains_overview

    monkeypatch.setattr(CandidateToolPresentation, "injection_percent", 5)
    domain = {"domain": "example", "label": {"en_US": "Example"}, "count": 1, "summary": "long " * 400 + "END"}
    assert "END" not in format_domains_overview([domain])  # Compatibility for fixed, unbudgeted callers.
    complete = format_domains_overview([domain], max_chars=None)
    assert domain["summary"] in complete
    ctx, api, calls = make_run(
        ops=[op("example.heavy", 2200)],
        hints={"primary": hints(1800, 256)},
        config={"workspace-direct-threshold": 0},
    )
    ctx.resources.workspace_operations[0].domain_summary = domain["summary"]
    assert (await run(ctx, api))[-1] == "run.completed"
    assert "Available workspace capability domains:" not in str(calls[0]["messages"])


async def test_single_heavy_op_stays_direct_within_headroom_and_defers_when_tight():
    # A single ~2200-token op fits comfortably in 8192 (avoiding search+describe+call overhead)
    # but exceeds the 40% headroom threshold in a tighter 4096 window and defers to discovery.
    single_op = [op("pipeline.list", 1100)]
    ctx_ok, api_ok, calls_ok = make_run(ops=single_op, hints={"primary": hints(8192, 256)})
    assert (await run(ctx_ok, api_ok))[-1] == "run.completed"
    assert [t.name for t in calls_ok[0]["funcs"]] == ["ws_pipeline__list"]

    ctx_tight, api_tight, calls_tight = make_run(ops=single_op, hints={"primary": hints(4096, 256)})
    assert (await run(ctx_tight, api_tight))[-1] == "run.completed"
    assert [t.name for t in calls_tight[0]["funcs"]] == ["workspace_search", "workspace_describe", "workspace_call"]


async def test_pinned_system_optional_context_preserves_prefix_across_tool_turns(monkeypatch):
    from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, ToolCall
    from langbot_plugin.api.entities.builtin.runner.resources import ToolResource

    monkeypatch.setattr(CandidateToolPresentation, "injection_percent", 15)
    skills = [{"skill_name": f"s{i}", "description": "desc " * 25} for i in range(4)]
    ctx, api, _ = make_run(skills=skills, hints={"primary": hints(1600, 200)})
    resource = ToolResource(tool_name="ping")
    ctx.resources.tools = [resource]
    api._tools = [resource]
    captures = []

    async def invoke(**kwargs):
        captures.append(kwargs)
        if len(captures) == 1:
            return LLMInvokeResult(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[ToolCall(id="c1", type="function", function=FunctionCall(name="ping", arguments="{}"))],
                )
            )
        return LLMInvokeResult(message=Message(role="assistant", content="ok"))

    api.invoke_llm_with_usage = invoke
    # Tool result shrinks room enough that the pinned skill exceeds the 15% ceiling,
    # while still fitting comfortably within the 50% hysteresis floor.
    api.call_tool.return_value = "result " * 300
    assert (await run(ctx, api))[-1] == "run.completed"
    assert len(captures) == 2
    sys_turn1 = [m.content for m in captures[0]["messages"] if m.role == "system"]
    sys_turn2 = [m.content for m in captures[1]["messages"] if m.role == "system"]
    assert sys_turn1 == sys_turn2
    assert "<available_skills>" in "\n".join(sys_turn1)
    # Prove hysteresis was actually exercised: without pinning, Turn 2 would drop the skill.
    turn2_without_skills = []
    for m in captures[1]["messages"]:
        if m.role == "system":
            prefix = m.content.split("The following skills")[0].rstrip()
            if prefix:
                turn2_without_skills.append(Message(role="system", content=prefix))
        else:
            turn2_without_skills.append(m)
    base_turn2 = await api._count_tokens(
        llm_model_uuid="primary", messages=turn2_without_skills, funcs=captures[1]["funcs"]
    )
    turn2_tokens = await api._count_tokens(**captures[1])
    assert turn2_tokens > base_turn2 + (1400 - base_turn2) * 15 // 100
    assert turn2_tokens <= base_turn2 + (1400 - base_turn2) // 2


async def test_zero_reserve_still_shares_optional_injection_headroom_with_host():
    ctx, api, calls = make_run(
        hints={"primary": hints(4096, 4096)},
        config={"context-reserve-tokens": 0},
    )
    assert (await run(ctx, api))[-1] == "run.completed"
    marker = calls[0]["extra_args"]["_langbot_request_budget"]
    input_tokens = await api._count_tokens(**calls[0])
    assert marker["max_injection_tokens"] > 0
    assert marker["max_output_tokens"] > 0
    assert input_tokens + marker["max_injection_tokens"] + marker["max_output_tokens"] <= 4096


async def test_context_overflow_recovery_drops_optional_injections_when_no_history(monkeypatch):
    chunks = [RagChunk("kb", "optional context " * 120, 0)]
    monkeypatch.setattr(ContextAssembler, "_retrieve_rag_chunks", AsyncMock(return_value=chunks))
    ctx, api, _ = make_run(hints={"primary": hints(4096, 256)})
    captures = []

    async def invoke(**kwargs):
        captures.append(kwargs)
        if len(captures) == 1:
            raise RuntimeError("context_length_exceeded: maximum context length reached")
        return LLMInvokeResult(message=Message(role="assistant", content="recovered"))

    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    assert len(captures) == 2
    assert any("optional context" in str(m.content) for m in captures[0]["messages"])
    assert not any("optional context" in str(m.content) for m in captures[1]["messages"])
    assert captures[1]["extra_args"]["_langbot_request_budget"]["max_injection_tokens"] == 0


async def test_pinned_system_does_not_lock_empty_selection_and_finish_distinguishes_suppress_error(monkeypatch):
    from types import SimpleNamespace

    from pkg.context_pipeline import ContextTokenCounterRequiredError

    monkeypatch.setattr(CandidateToolPresentation, "injection_percent", 15)
    skills = [{"skill_name": "s0", "description": "desc " * 25}]
    model_hints = {"primary": hints(1600, 200)}
    ctx, api, _ = make_run(skills=skills, hints=model_hints)
    presentation = CandidateToolPresentation(ctx, [], [], model_hints, set(), SimpleNamespace(), {})
    presentation.inject_sources["primary"] = ([], [])

    async def count(messages):
        return await api._count_tokens(llm_model_uuid="primary", messages=messages)

    budget = SimpleNamespace(
        enabled=True,
        input_tokens=1400,
        reserve_tokens=200,
        min_output_tokens=1,
        invocation_args=lambda _ctx: {
            "extra_args": {"_langbot_request_budget": {"window_tokens": 1600, "max_output_tokens": 200}}
        },
    )
    compactor = SimpleNamespace(budget=budget, token_counter=SimpleNamespace(model_id="primary", count=count))

    # Turn 1: large history leaves too little room for any skill -> must not pin (0, 0).
    tight_messages = [Message(role="user", content="pad " * 1300)]
    rendered_tight = await presentation.render_request(compactor, tight_messages, protected_batches=0)
    assert "<available_skills>" not in "\n".join(str(m.content) for m in rendered_tight if m.role == "system")
    assert "primary" not in presentation._pinned_system

    # Turn 2: once room opens up (e.g. after compaction), skills are admitted and pinned.
    roomy_messages = [Message(role="user", content="hi")]
    rendered_roomy = await presentation.render_request(compactor, roomy_messages, protected_batches=0)
    assert "<available_skills>" in "\n".join(str(m.content) for m in rendered_roomy if m.role == "system")
    assert presentation._pinned_system["primary"] == (1, 0)

    # Turn 3: a tight turn evicts the pinned skill and must clear the stale pin,
    # so a subsequent turn between 15% and 50% headroom does not resurrect it.
    rendered_evicted = await presentation.render_request(compactor, tight_messages, protected_batches=0)
    assert "<available_skills>" not in "\n".join(str(m.content) for m in rendered_evicted if m.role == "system")
    assert "primary" not in presentation._pinned_system
    moderate_messages = [Message(role="user", content="pad " * 450)]
    rendered_moderate = await presentation.render_request(compactor, moderate_messages, protected_batches=0)
    assert "<available_skills>" not in "\n".join(str(m.content) for m in rendered_moderate if m.role == "system")

    # _finish() distinguishes suppress_optional=True error message when reserved output is displaced.
    with pytest.raises(ContextTokenCounterRequiredError, match="Prepared input would displace"):
        presentation._finish(compactor, budget.input_tokens + 10, spent=0, suppress_optional=True)
    with pytest.raises(ContextTokenCounterRequiredError, match="Optional context would displace"):
        presentation._finish(compactor, budget.input_tokens + 10, spent=0, suppress_optional=False)


async def test_pinned_system_honors_injection_percent_above_fifty(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(CandidateToolPresentation, "injection_percent", 75)
    skills = [{"skill_name": f"s{i}", "description": "desc " * 25} for i in range(4)]
    model_hints = {"primary": hints(1000, 200)}
    ctx, api, _ = make_run(skills=skills, hints=model_hints)
    presentation = CandidateToolPresentation(ctx, [], [], model_hints, set(), SimpleNamespace(), {})
    presentation.inject_sources["primary"] = ([], [])

    count_calls = 0

    async def count(messages):
        nonlocal count_calls
        count_calls += 1
        return await api._count_tokens(llm_model_uuid="primary", messages=messages)

    budget = SimpleNamespace(
        enabled=True,
        input_tokens=800,
        reserve_tokens=200,
        min_output_tokens=1,
        invocation_args=lambda _ctx: {
            "extra_args": {"_langbot_request_budget": {"window_tokens": 1000, "max_output_tokens": 200}}
        },
    )
    compactor = SimpleNamespace(budget=budget, token_counter=SimpleNamespace(model_id="primary", count=count))

    # Turn 1: skills occupy between 50% and 75% of remaining room and get pinned.
    turn1_messages = [Message(role="user", content="pad " * 250)]
    rendered1 = await presentation.render_request(compactor, turn1_messages, protected_batches=0)
    base1 = await api._count_tokens(llm_model_uuid="primary", messages=turn1_messages)
    cost1 = await api._count_tokens(llm_model_uuid="primary", messages=rendered1)
    assert cost1 > base1 + (800 - base1) // 2
    assert cost1 <= base1 + (800 - base1) * 75 // 100
    pinned = presentation._pinned_system["primary"]
    assert pinned[0] > 0

    # Turn 2: small growth keeps cost between 50% and 75%; pin is reused without binary-search churn.
    turn2_messages = [Message(role="user", content="pad " * 252)]
    count_calls = 0
    rendered2 = await presentation.render_request(compactor, turn2_messages, protected_batches=0)
    assert presentation._pinned_system["primary"] == pinned
    assert [m.content for m in rendered2 if m.role == "system"] == [m.content for m in rendered1 if m.role == "system"]
    # base_cost + candidate_cost + final _inject spent + render_request _finish = 4 counts (no binary search).
    assert count_calls == 4


async def test_context_overflow_recovery_suppresses_host_injection_budget_without_local_injections():
    # No local RAG/skills/domains, so view == messages, but Host was still offered max_injection_tokens > 0.
    ctx, api, _ = make_run(hints={"primary": hints(4096, 256)})
    captures = []

    async def invoke(**kwargs):
        captures.append(kwargs)
        if len(captures) == 1:
            raise RuntimeError("context_length_exceeded: maximum context length reached")
        return LLMInvokeResult(message=Message(role="assistant", content="recovered"))

    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    assert len(captures) == 2
    assert captures[0]["extra_args"]["_langbot_request_budget"]["max_injection_tokens"] > 0
    assert captures[1]["extra_args"]["_langbot_request_budget"]["max_injection_tokens"] == 0


@pytest.mark.parametrize("steered", [False, True])
async def test_retrieved_evidence_stays_with_original_request_across_tool_batches(monkeypatch, steered):
    from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, ToolCall
    from langbot_plugin.api.entities.builtin.runner.resources import ToolResource

    monkeypatch.setattr(
        ContextAssembler, "_retrieve_rag_chunks", AsyncMock(return_value=[RagChunk("kb", "depot-42", 0)])
    )
    ctx, api, _ = make_run(hints={"primary": hints(8192, 512)})
    resource = ToolResource(tool_name="lookup")
    ctx.resources.tools = [resource]
    api._tools = [resource]
    api.call_tool.side_effect = ["receipt-a", "receipt-b"]
    if steered:
        api.steering_pull.side_effect = [
            {"items": [{"input": {"text": "Also check the revision."}}]},
            {"items": []},
            {"items": []},
        ]
    requests = []

    async def invoke(**kwargs):
        requests.append(kwargs["messages"])
        if len(requests) == 3:
            return LLMInvokeResult(message=Message(role="assistant", content="done"))
        call = ToolCall(
            id=f"call-{len(requests)}", type="function", function=FunctionCall(name="lookup", arguments="{}")
        )
        return LLMInvokeResult(message=Message(role="assistant", content="", tool_calls=[call]))

    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    assert len(requests) == 3
    original = requests[0][-1]
    assert original.role == "user" and "depot-42" in original.content and ctx.input.text in original.content
    for earlier, later in zip(requests, requests[1:]):
        assert later[: len(earlier)] == earlier
    assert [m.content for m in requests[-1] if m.role == "user"] == [
        original.content,
        *(["Also check the revision."] if steered else []),
    ]
    assert [(m.tool_call_id, m.content) for m in requests[-1] if m.role == "tool"] == [
        ("call-1", "receipt-a"),
        ("call-2", "receipt-b"),
    ]


async def test_replaying_tight_checkpoint_preserves_instructions_and_complete_records():
    from pkg.context_pipeline import ContextCompactor, ContextFrame, _attach_summary_references
    from tests.test_runner import make_token_counter

    core = "Retain the original goal and two tool receipts."
    narrative = f"<conversation_summary>\nv=1 source=llm count=8\n{core}\n</conversation_summary>"
    ids = [f"task_value_sentinel_{i:03d}" for i in range(30)]
    enriched = _attach_summary_references(narrative, [Message(role="user", content=" ".join(ids))], 135)
    assert core in enriched
    assert "<critical_refs>" in enriched and "</critical_refs>" in enriched
    included = [line[2:] for line in enriched.splitlines() if line.startswith("- ")]
    assert 0 < len(included) < len(ids) and included == ids[: len(included)]
    assert enriched.endswith("</conversation_summary>")

    custom = Message(role="system", content="Policy: explain <conversation_summary>...</conversation_summary>.")
    checkpoint = Message(role="system", content=enriched)
    current = Message(role="user", content="Run the tools and keep both receipts.")
    frame = ContextFrame.from_turn([custom, checkpoint, current])
    assert frame.prompt == [custom] and frame.history == [checkpoint]
    counter = make_token_counter()

    async def replay_at(limit):
        compactor = ContextCompactor(ContextBudget(window_tokens=limit, reserve_tokens=0), token_counter=counter)
        return await compactor.fit_replayed_summaries(frame)

    assert await replay_at(await counter.count(frame.to_messages())) is frame
    two = "\n".join(line for line in enriched.splitlines() if not line.startswith("- ") or line[2:] in ids[:2])
    target = await counter.count([custom, Message(role="system", content=two), current])
    replay = await replay_at(target)
    assert replay.prompt == [custom] and replay.current == [current]
    assert replay.history[0].content == two and two.endswith("</critical_refs>\n</conversation_summary>")
    assert frame.history == [checkpoint] and frame.history[0].content == enriched
    # The replaying caller must give up its optional evidence instead of
    # dropping all existing exact IDs to make the request fit.
    too_tight = await counter.count([custom, Message(role="system", content=narrative), current])
    assert await replay_at(too_tight) is frame


async def test_surviving_tool_chain_excludes_an_older_conversation_after_compaction():
    from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, ToolCall

    from pkg.agent_core.langbot import LangBotContextHooks
    from pkg.agent_core.types import ModelTurnResult, ToolCallRequest

    hooks = LangBotContextHooks(None)

    def batch(key):
        raw = ToolCall(id=key, type="function", function=FunctionCall(name="inspect", arguments="{}"))
        a = Message(role="assistant", content="", tool_calls=[raw])
        return a, Message(role="tool", content=key, tool_call_id=key)

    for key in ("current-first", "current-last"):
        assistant, receipt = batch(key)
        turn = ModelTurnResult(assistant, [ToolCallRequest.from_raw(assistant.tool_calls[0])], "primary")
        await hooks.prepare_next_turn([assistant, receipt], turn, [receipt])

    previous = [Message(role="user", content="Previous task"), *batch("old"), Message(role="assistant", content="done")]
    surviving = [*previous, Message(role="user", content="Current task"), *batch("current-last")]
    assert hooks._retained_tool_batches(surviving) == 1
    assert hooks._retained_tool_batches([*previous, *batch("current-first"), *batch("current-last")]) == 2


async def test_tool_pressure_reuses_the_existing_checkpoint_without_summarizing_it_again():
    from pkg.context_pipeline import ContextCompactor
    from tests.test_runner import make_token_counter

    summary = Message(
        role="system",
        content=(
            "<conversation_summary>\nv=1 source=llm count=12\nRemember the saved task_key_id_01."
            "\n\n<critical_refs>\nCopy matching IDs verbatim.\n"
            + "\n".join(f"- task_key_id_{n:02d}" for n in range(30))
            + "\n</critical_refs>\n</conversation_summary>"
        ),
    )
    current = Message(role="user", content="Continue from the last tool result.")
    system = Message(role="system", content="Never change the user's original task.")
    summarizer = AsyncMock()
    compactor = ContextCompactor(
        ContextBudget(window_tokens=180, reserve_tokens=80),
        token_counter=make_token_counter(),
        summarizer=summarizer,
        protect_fixed=True,
    )
    result = await compactor.compact_messages_async([system, summary, current])
    summarizer.summarize.assert_not_called()
    assert result.summary_message == summary and result.diagnostics.compacted_message_count == 0
    assert result.messages[0] == system and result.messages[-1] == current
    assert any("Remember the saved task_key_id_01." in m.content for m in result.messages)
    assert result.tokens_after <= 100
