"""Box file contract as seen by an authorized Runner and external tools."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from langbot_plugin.api.agent_tools.external_tools import (
    AgentRunExternalTools,
    ExportBoxArgs,
)
from langbot_plugin.api.entities.builtin.runner.box import (
    BoxFile,
    box_export_error,
    box_export_frame,
)
from langbot_plugin.api.entities.builtin.runner.errors import (
    AgentAPIError,
    AgentAPIException,
)
from langbot_plugin.api.entities.builtin.runner.input import AgentInput, InputAttachment
from langbot_plugin.api.proxies.runner import RunnerAPIProxy
from langbot_plugin.entities.io.errors import ActionCallError
from tests.api.proxies.test_agent_run_api_proxy import create_mock_context


def authorized(handler):
    ctx = create_mock_context()
    ctx.context.available_apis.box = True
    ctx._api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=handler)
    return ctx


@pytest.mark.asyncio
async def test_file_plan_requires_current_run_and_coalesces_open_without_any_import():
    handler = MagicMock(call_action=AsyncMock())
    ctx = authorized(handler)
    assert ctx.planned_box_files() is None
    ctx.input.attachments = [InputAttachment(ref="att-1", name="notes.txt")]
    details = ctx.runtime.metadata["box_files"] = {
        "run_id": ctx.run_id,
        "outbox": "/workspace/outbox/run",
        "inputs": {"att-1": "/workspace/inbox/file/notes.txt"},
    }
    plan = ctx.planned_box_files()
    handler.call_action.assert_not_awaited()
    handler.call_action.side_effect = [
        {"enabled": True, "available": True, "required_reuse_key": "host"},
        {"box_id": "box", "outbox": details["outbox"]},
    ]
    first, second = await asyncio.gather(
        plan.open(ctx, lambda: "other"), plan.open(ctx, lambda: "other")
    )
    assert first is second
    assert handler.call_action.await_count == 2
    params = handler.call_action.await_args.args[1]
    assert params == {
        "reuse_key": "host",
        "run_id": ctx.run_id,
        "options": {"run_files": True},
    }
    ctx.context.available_apis.box = False
    assert ctx.planned_box_files() is None
    with pytest.raises(PermissionError):
        await plan.open(ctx, lambda: "other")
    ctx.context.available_apis.box = True
    details["inputs"]["foreign"] = "/workspace/unrelated"
    with pytest.raises(ValueError, match="does not belong"):
        ctx.planned_box_files()


@pytest.mark.asyncio
async def test_file_plan_rejects_other_outbox_before_dispatch():
    handler = MagicMock(call_action=AsyncMock())
    ctx = authorized(handler)
    ctx.runtime.metadata["box_files"] = {
        "run_id": ctx.run_id,
        "outbox": "/workspace/outbox/expected",
        "inputs": {},
    }
    handler.call_action.side_effect = [
        {"enabled": True, "available": True},
        {"box_id": "box", "outbox": "/workspace/outbox/other"},
    ]
    with pytest.raises(ValueError, match="binding"):
        await ctx.planned_box_files().open(ctx, lambda: "current")
    assert handler.call_action.await_count == 2


def test_imports_match_only_confirmed_refs_and_do_not_rewrite_content():
    current = AgentInput(
        attachments=[
            InputAttachment(ref="one", name="same"),
            InputAttachment(ref="two", name="same"),
            InputAttachment(name="same", id="two"),
        ],
        contents=[{"type": "file_url", "file_url": "https://example.invalid/original"}],
    )
    original = current.model_copy(deep=True)
    current.apply_box_imports(
        [
            BoxFile(id="two", name="same", type="File", path="/in/2", size=0),
            BoxFile(id="missing", name="same", type="File", path="/in/3", size=3),
        ]
    )
    assert [(a.path, a.size) for a in current.attachments] == [
        (None, None),
        ("/in/2", 0),
        (None, None),
    ]
    assert current.contents == original.contents


def test_tool_advertises_selection_limit_without_tightening_legacy_arguments():
    paths = ExportBoxArgs.model_json_schema()["properties"]["paths"]
    assert (paths["minItems"], paths["maxItems"]) == (1, 20)
    assert ExportBoxArgs.model_validate({"paths": ["/a"], "extra": True}).paths == [
        "/a"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [False, True])
async def test_export_repair_details_reach_runner_and_text_tool(structured):
    diagnostic = AgentAPIError(
        code="box.export.limit_exceeded",
        message="Split the file",
        retryable=True,
        details={"limit": 20, "files_retained": True, "suggested_action": "retry"},
    )
    frame = box_export_frame(diagnostic)
    relay = "ActionCallError: BoxValidationError: BoxExportError: " + frame
    err = (
        ActionCallError("limit", {"error": diagnostic.model_dump()})
        if structured
        else ActionCallError(relay)
    )
    handler = MagicMock(call_action=AsyncMock(side_effect=err))
    ctx = authorized(handler)
    with pytest.raises(AgentAPIException) as failure:
        await ctx.export_selected_box_files(["/out/a"])
    assert failure.value.error == diagnostic
    assert str(failure.value) == (frame if structured else relay)
    assert handler.call_action.await_count == 1
    handler.call_action.reset_mock()
    tools = AgentRunExternalTools(ctx.api, ctx)
    result = await tools.call_mcp_tool(
        "langbot_export_box_files", {"paths": ["/out/a"]}
    )
    assert result["isError"]
    assert result["content"][0]["text"] == str(failure.value)
    assert handler.call_action.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        '"message":"invalid attachment data","retryable":false',
        '"message":null',
        '"details":null',
        '"future":true',
    ],
)
async def test_invalid_receipt_is_terminal_even_when_other_fields_are_lost(fields):
    frame = (
        'ActionCallError: LANGBOT_EXPORT_V1:{"code":"box.export.invalid_response",'
        + fields
        + "}"
    )
    handler = MagicMock(call_action=AsyncMock(side_effect=ActionCallError(frame)))
    ctx = authorized(handler)
    with pytest.raises(AgentAPIException) as failure:
        await ctx.export_selected_box_files(["/out/a"])
    assert failure.value.error.code == "box.export.invalid_response"
    assert not failure.value.error.retryable
    assert str(failure.value) == frame
    assert handler.call_action.await_count == 1


@pytest.mark.parametrize(
    "text",
    [
        "LANGBOT_EXPORT_V1:{bad}",
        'LANGBOT_EXPORT_V1:{"code":"other","message":"error"}',
        'noise: LANGBOT_EXPORT_V1:{"code":"box.export.invalid_response"}',
        'LANGBOT_EXPORT_V1:{"code":"box.export.invalid_response","message":"'
        + "X" * 16384
        + '"}',
    ],
    ids=["not-json", "different-code", "prefix", "too-long"],
)
def test_unknown_and_unbounded_diagnostics_are_not_decoded(text):
    assert box_export_error(RuntimeError(text)) is None
