"""Regression witnesses at the Runner's model and tool-execution boundaries."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, LLMInvokeResult, Message, ToolCall
from langbot_plugin.api.entities.builtin.runner.resources import ToolResource

from pkg.context_pipeline import ContextAssembler
from pkg.rag import RagChunk, prune_redundant_memory_records
from pkg.workspace_tools import PROGRESSIVE_GUIDANCE
from tests.test_request_presentation import hints, make_run, op, run


async def test_memory_dedup_preserves_instructions_on_the_model_request(monkeypatch):
    memory = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    ctx, api, requests = make_run(
        ops=[op("bot.list")],
        config={
            "workspace-direct-threshold": 0,
            "date-grounding": False,
            "prompt": [
                {"role": "system", "content": "Only answer in Chinese."},
                {"role": "system", "content": f"<memory-records>\n[1] <mem>{memory}</mem>\n</memory-records>"},
            ],
        },
        hints={"primary": hints(8192, 300)},
    )
    monkeypatch.setattr(ContextAssembler, "_retrieve_rag_chunks", AsyncMock(return_value=[RagChunk("kb", memory, 0)]))
    assert (await run(ctx, api))[-1] == "run.completed"
    (request,) = requests
    (system,) = [m.content for m in request["messages"] if m.role == "system"]
    assert "Only answer in Chinese." in system and PROGRESSIVE_GUIDANCE in system
    assert memory not in system and "<memory-records>" not in system
    assert sum(str(m.content).count(memory) for m in request["messages"]) == 1


def test_dedup_edits_only_matched_blocks_and_leaves_other_bytes_unchanged():
    quote = "An exact quote long enough to deduplicate."
    chunks = [RagChunk("kb", quote, 0)]
    dup = f"<memory-records>\n[1] <mem>{quote}</mem>\n</memory-records>"
    untouched = "<memory-records>\n[2]   <mem>Untouched record.</mem>\n</memory-records>"
    prefix, between, suffix = "  Keep\n\n", "\nPolicy in between.\n", "\n  End."
    source = Message(role="system", name="policy", content=prefix + dup + between + untouched + suffix)
    (after,) = prune_redundant_memory_records([source], chunks)
    assert after.content == prefix + between + untouched + suffix
    assert after.name == source.name and dup in source.content
    assert prune_redundant_memory_records([after], chunks)[0].content == after.content


async def test_authorized_alias_collision_routes_both_tools_and_denies_unknown_operation():
    ordinary = "ws_bot__list"
    ctx, api, _ = make_run(
        ops=[op("bot.list"), *(op(f"x.op{i}") for i in range(8))],
        hints={"primary": hints(8192, 300)},
    )
    ctx.resources.tools = [ToolResource(tool_name=ordinary)]
    api._tools = ctx.resources.tools
    api.call_tool.return_value = {"source": "ordinary"}
    api.workspace = SimpleNamespace(call=AsyncMock(return_value={"source": "workspace"}))
    requests = []
    calls = [
        ("ordinary", ordinary, {}),
        ("workspace", "workspace_call", {"operation_id": "bot.list", "arguments": {}}),
        ("ungranted", "workspace_call", {"operation_id": "private.read", "arguments": {}}),
    ]

    async def invoke(**kwargs):
        requests.append(kwargs)
        if len(requests) == 1:
            message = Message(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(id=cid, type="function", function=FunctionCall(name=name, arguments=json.dumps(args)))
                    for cid, name, args in calls
                ],
            )
        else:
            message = Message(role="assistant", content="done")
        return LLMInvokeResult(message=message)

    api.invoke_llm_with_usage = invoke
    assert (await run(ctx, api))[-1] == "run.completed"
    first, final = requests
    assert sorted(tool.name for tool in first["funcs"]) == sorted(
        [ordinary, "workspace_search", "workspace_describe", "workspace_call"]
    )
    api.call_tool.assert_awaited_once_with(tool_name=ordinary, parameters={})
    api.workspace.call.assert_awaited_once_with("bot.list")
    receipts = {m.tool_call_id: m.content for m in final["messages"] if m.role == "tool"}
    assert "ordinary" in receipts["ordinary"] and "workspace" in receipts["workspace"]
    assert "not_authorized" in receipts["ungranted"]


async def test_workspace_coverage_uses_model_projected_routes_not_only_run_grants():
    trio = ["workspace_search", "workspace_describe", "workspace_call"]
    ops = [op("bot.list"), op("bot.get")]
    for visible, expected in [
        (["ws_bot__list", *trio], trio),
        (["ws_bot__list", "workspace_search"], ["ws_bot__list"]),
    ]:
        ctx, api, requests = make_run(
            ops=ops,
            hints={"primary": {**hints(8192, 300), "supports_tools": False, "tool_names": visible}},
        )
        assert (await run(ctx, api))[-1] == "run.completed"
        (request,) = requests
        assert [tool.name for tool in request["funcs"]] == expected
        assert (PROGRESSIVE_GUIDANCE in str(request["messages"])) == (expected == trio)


async def test_memory_dedup_preserves_multiline_quotes_in_actual_model_request(monkeypatch):
    duplicate = "This duplicate is long enough to deduplicate."
    unique = "  Only paragraph one.\n\nUnrelated paragraph two.\n\n[3] Literal text, not another memory entry.  "
    ctx, api, requests = make_run(
        ops=[op("bot.list")],
        config={
            "workspace-direct-threshold": 0,
            "date-grounding": False,
            "prompt": [
                {"role": "system", "content": "Only answer in Chinese."},
                {
                    "role": "system",
                    "content": (
                        "<memory-records>\n"
                        f"[1] <mem>{duplicate}</mem>\n\n"
                        f"[2] [2026-11-29T00:00:00Z] (importance:2) <mem>{unique}</mem>\n"
                        "</memory-records>"
                    ),
                },
            ],
        },
        hints={"primary": hints(8192, 300)},
    )
    monkeypatch.setattr(
        ContextAssembler, "_retrieve_rag_chunks", AsyncMock(return_value=[RagChunk("kb", duplicate, 0)])
    )
    assert (await run(ctx, api))[-1] == "run.completed"
    (request,) = requests
    (system,) = [m.content for m in request["messages"] if m.role == "system"]
    assert "Only answer in Chinese." in system and PROGRESSIVE_GUIDANCE in system
    assert f"[1] [2026-11-29T00:00:00Z] (importance:2) <mem>{unique}</mem>" in system
    assert duplicate not in system
    assert sum(str(m.content).count(duplicate) for m in request["messages"]) == 1


@pytest.mark.parametrize(
    "suffix",
    [
        "[2] <mem>Unclosed entry",
        "A standalone instruction outside a record.",
        "[2] <mem>Unique.</mem> Keep this trailing instruction.",
        "<mem>Unnumbered entry.</mem>",
        "[2] <mem>The raw content contains an unescaped <mem> marker.</mem>",
    ],
)
def test_memory_dedup_leaves_unparseable_blocks_entirely_unchanged(suffix):
    duplicate = "This duplicate is long enough to deduplicate."
    source = Message(
        role="system",
        content=f"Keep these instructions.\n\n<memory-records>\n[1] <mem>{duplicate}</mem>\n\n{suffix}\n</memory-records>",
    )
    assert prune_redundant_memory_records([source], [RagChunk("kb", duplicate, 0)]) == [source]


def test_dedup_can_remove_complete_multiline_duplicate_without_altering_other_records():
    duplicate = "Paragraph one has evidence.\n\nParagraph two has evidence too."
    unique = " Exact formatting is important.\n\n  Indented paragraph. "
    source = Message(
        role="system",
        content=f"Policy\n<memory-records>\n[1] <mem>{duplicate}</mem>\n\n[2]   <mem>{unique}</mem>\n</memory-records>\nGuidance",
    )
    (after,) = prune_redundant_memory_records([source], [RagChunk("kb", duplicate, 0)])
    assert after.content == f"Policy\n<memory-records>\n[1]   <mem>{unique}</mem>\n</memory-records>\nGuidance"
