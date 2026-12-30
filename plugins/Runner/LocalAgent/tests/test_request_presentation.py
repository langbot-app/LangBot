"""Exercise LocalAgent's public run entry point; Host/model transports are deterministic doubles."""

from contextlib import aclosing
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import LLMInvokeResult, Message, MessageChunk
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources, ModelResource

from components.runner.default import DefaultRunner
from pkg.context_pipeline import ContextAssembler, ContextBudget, HostContextTokenCounter
from pkg.rag import RagChunk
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
        ctx, api, calls = make_run(
            skills=skills,
            hints=h,
            config={
                "context-injection-percent": percent,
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

    chunks = [RagChunk("kb", "retained only when it fits: " + "evidence " * 100, 0)]
    monkeypatch.setattr(ContextAssembler, "_retrieve_rag_chunks", AsyncMock(return_value=chunks))
    ctx, api, _ = make_run(hints={"primary": hints(1800, 256)}, config={"context-injection-percent": 20})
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
    monkeypatch.setattr(
        ContextAssembler,
        "_retrieve_rag_chunks",
        AsyncMock(return_value=[RagChunk("kb", "Secret recall test sentinel", 0)]),
    )
    ctx, api, calls = make_run(
        config={"context-injection-percent": 0, "context-window-tokens": 0}, hints={"primary": hints(4096, 128)}
    )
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


async def test_dynamic_domain_overview_does_not_admit_a_partial_record():
    from pkg.workspace_tools import format_domains_overview

    domain = {"domain": "example", "label": {"en_US": "Example"}, "count": 1, "summary": "long " * 400 + "END"}
    assert "END" not in format_domains_overview([domain])  # Compatibility for fixed, unbudgeted callers.
    complete = format_domains_overview([domain], max_chars=None)
    assert domain["summary"] in complete
    ctx, api, calls = make_run(
        ops=[op("example.heavy", 2200)],
        hints={"primary": hints(1800, 256)},
        config={"workspace-direct-threshold": 0, "context-injection-percent": 5},
    )
    ctx.resources.workspace_operations[0].domain_summary = domain["summary"]
    assert (await run(ctx, api))[-1] == "run.completed"
    assert "Available workspace capability domains:" not in str(calls[0]["messages"])
