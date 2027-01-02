from __future__ import annotations

import asyncio
import http.client
import json
import os
import time
import urllib.request
from unittest.mock import AsyncMock, MagicMock

import pydantic
import pytest
from langbot_plugin.api.agent_tools import (
    AgentMCPServerConfig,
    AgentRunExternalTools,
    AgentRunMCPAccess,
    AgentRunMCPBridge,
    agent_tool,
)
from langbot_plugin.api.agent_tools.asset_gateway import AgentAssetGateway
from langbot_plugin.api.agent_tools.daemon import (
    AgentRuntimeDaemonClient,
    AgentRuntimeDaemonHub,
    agent_runtime_daemon_config_from_plugin_config,
    handle_agent_runtime_mcp_payload,
)
from langbot_plugin.api.agent_tools.mcp_config import reverse_tunnel_for_endpoint
from langbot_plugin.api.proxies.runner import RunnerAPIProxy
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction
from langbot_plugin.api.entities.builtin.runner import (
    AgentEventContext,
    AgentInput,
    AgentResources,
    RunnerContext,
    AgentRuntimeContext,
    AgentTrigger,
    DeliveryContext,
    HistoryPage,
    TranscriptItem,
)
from langbot_plugin.api.entities.builtin.runner.box import BoxStatus
from langbot_plugin.api.entities.builtin.runner.context_access import (
    ContextAccess,
    ContextAPICapabilities,
)
from langbot_plugin.api.entities.builtin.runner.event import ConversationContext


def _ctx() -> RunnerContext:
    return RunnerContext(
        run_id="run_1",
        trigger=AgentTrigger(type="message.received"),
        event=AgentEventContext(
            event_id="evt_1",
            event_type="message.received",
            source="host_adapter",
        ),
        input=AgentInput(text="hello from im"),
        delivery=DeliveryContext(surface="platform"),
        resources=AgentResources(),
        runtime=AgentRuntimeContext(),
        config={},
    )


def _authorized_ctx() -> RunnerContext:
    ctx = _ctx()
    ctx.resources = AgentResources.model_validate(
        {
            "knowledge_bases": [{"kb_id": "kb_1"}],
            "tools": [
                {"tool_name": "weather"},
                {
                    "tool_name": "event_reply",
                    "tool_type": "platform",
                    "description": "Reply to the current event",
                    "parameters": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                    },
                },
            ],
        }
    )
    ctx.context = ContextAccess(
        available_apis=ContextAPICapabilities(history_page=True)
    )
    return ctx


class FakeRunAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def history_page(self, **kwargs):
        self.calls.append(("history_page", kwargs))
        return HistoryPage(
            items=[
                TranscriptItem(
                    transcript_id="transcript_1",
                    event_id="event_1",
                    role="user",
                    content="older",
                )
            ],
            has_more=False,
        )

    async def retrieve_knowledge(self, **kwargs):
        self.calls.append(("retrieve_knowledge", kwargs))
        return [{"content": f"kb:{kwargs['query_text']}"}]

    async def call_tool(self, **kwargs):
        self.calls.append(("call_tool", kwargs))
        return {"ok": True, "tool_name": kwargs["tool_name"]}

    async def get_tool_detail(self, **kwargs):
        self.calls.append(("get_tool_detail", kwargs))
        return {
            "name": kwargs["tool_name"],
            "description": "Weather lookup",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
            },
        }


class CustomQuestionArgs(pydantic.BaseModel):
    question: str


class CustomExternalTools(AgentRunExternalTools):
    def _available_tool_names(self) -> set[str]:
        return {"ask_user_question"}

    @agent_tool(
        name="ask_user_question",
        description="Ask the user a question.",
        args_model=CustomQuestionArgs,
    )
    async def ask_user_question(self, args: CustomQuestionArgs) -> dict:
        return {"question": args.question}


def test_agent_run_external_tools_are_annotation_backed() -> None:
    api = FakeRunAPI()
    tools = AgentRunExternalTools(api, _authorized_ctx())

    mcp_tools = {tool["name"]: tool for tool in tools.mcp_tools()}

    assert set(mcp_tools) == {
        "langbot_get_current_event",
        "langbot_list_assets",
        "langbot_history_page",
        "langbot_retrieve_knowledge",
        "langbot_get_tool_detail",
        "langbot_call_tool",
    }
    assert (
        mcp_tools["langbot_retrieve_knowledge"]["inputSchema"]["properties"]["kb_id"][
            "type"
        ]
        == "string"
    )
    assert mcp_tools["langbot_get_current_event"]["annotations"]["readOnlyHint"] is True


@pytest.mark.asyncio
async def test_agent_run_external_tools_are_run_authorization_filtered() -> None:
    api = FakeRunAPI()
    tools = AgentRunExternalTools(api, _ctx())

    assert {tool["name"] for tool in tools.mcp_tools()} == {
        "langbot_get_current_event",
        "langbot_list_assets",
    }

    with pytest.raises(ValueError, match="Unknown LangBot external tool"):
        await tools.call_tool("langbot_history_page", {"limit": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,args,forwarded,kwargs",
    [
        ("get_box_status", {}, (), {}),
        ("list_boxes", {}, (), {}),
        ("acquire_box", {"reuse_key": "global"}, ("global",), {"options": {}}),
        ("bind_box", {"box_id": "box"}, ("box",), {}),
        (
            "import_box_attachments",
            {"attachment_ids": ["attachment-0"]},
            (["attachment-0"],),
            {},
        ),
        (
            "export_box_files",
            {"paths": ["/workspace/out/answer.txt"]},
            (["/workspace/out/answer.txt"],),
            {},
        ),
        ("reply_files", {"file_ids": ["file-1"]}, (["file-1"],), {}),
    ],
)
async def test_external_box_tools_use_authorized_run_api(
    method, args, forwarded, kwargs
):
    ctx = _authorized_ctx()
    target = "export_selected_box_files" if method == "export_box_files" else method
    api = MagicMock(spec=[target])
    operation = AsyncMock(return_value={"ok": True})
    setattr(api, target, operation)
    tools = AgentRunExternalTools(api, ctx)
    name = f"langbot_{method}"
    with pytest.raises(ValueError, match="Unknown LangBot external tool"):
        await tools.call_tool(name, args)
    operation.assert_not_called()
    ctx.context.available_apis.box = True
    if method == "reply_files":
        assert name not in {tool["name"] for tool in tools.mcp_tools()}
        ctx.context.available_apis.run_outputs = True
        ctx.context.available_apis.output_reply = True
    assert name in {tool["name"] for tool in tools.mcp_tools()}
    assert await tools.call_tool(name, args) == {"ok": True}
    operation.assert_awaited_once_with(*forwarded, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [[], [{"id": "this-batch"}]])
async def test_external_export_uses_only_the_current_selection(selected):
    ctx = _authorized_ctx()
    api = MagicMock()
    api.export_selected_box_files = AsyncMock(return_value=selected)
    pending = [{"id": "earlier"}, {"id": "this-batch"}]
    api.export_box_files = AsyncMock(return_value=pending)
    tools = AgentRunExternalTools(api, ctx)
    args = {"paths": ["/workspace/a"]}
    with pytest.raises(ValueError, match="Unknown LangBot external tool"):
        await tools.call_tool("langbot_export_box_files", args)
    api.export_selected_box_files.assert_not_called()
    api.export_box_files.assert_not_called()
    ctx.context.available_apis.box = True
    result = await tools.call_tool("langbot_export_box_files", args)
    api.export_selected_box_files.assert_awaited_once_with(args["paths"])
    assert result == selected
    api.export_box_files.assert_not_called()


@pytest.mark.asyncio
async def test_acquire_box_reuses_conversation_key_across_runs():
    first = _authorized_ctx()
    first.context.available_apis.box = True
    first.conversation = ConversationContext(conversation_id="conversation-1")
    second = first.model_copy(update={"run_id": "run_2"})
    third = first.model_copy(
        update={
            "run_id": "run_3",
            "conversation": ConversationContext(conversation_id="conversation-2"),
        }
    )
    api = MagicMock()
    api.get_box_status = AsyncMock(
        return_value=BoxStatus(available=True, enabled=True, required_reuse_key=None)
    )
    api.acquire_box = AsyncMock(return_value={"ok": True})

    await AgentRunExternalTools(api, first).call_tool("langbot_acquire_box", {})
    await AgentRunExternalTools(api, second).call_tool("langbot_acquire_box", {})
    await AgentRunExternalTools(api, third).call_tool("langbot_acquire_box", {})

    assert [call.args[0] for call in api.acquire_box.await_args_list] == [
        "conversation-conversation-1",
        "conversation-conversation-1",
        "conversation-conversation-2",
    ]


@pytest.mark.asyncio
async def test_external_input_attachment_tool_reads_by_ref():
    from langbot_plugin.api.entities.builtin.runner.input import InputAttachment

    ctx = _authorized_ctx()
    ctx.input.attachments = [InputAttachment(ref="att-1", type="file")]
    api = MagicMock()
    contents = [{"type": "text", "text": '{"ref":"att-1","text":"hi"}'}]
    api.read_input_attachment_content = AsyncMock(return_value=contents)
    tools = AgentRunExternalTools(api, ctx)
    assert "langbot_read_input_attachment" not in {
        tool["name"] for tool in tools.mcp_tools()
    }
    ctx.context.available_apis.input_attachments = True
    assert "langbot_read_input_attachment" in {
        tool["name"] for tool in tools.mcp_tools()
    }
    assert (
        await tools.call_tool("langbot_read_input_attachment", {"ref": "att-1"})
        == contents
    )
    api.read_input_attachment_content.assert_awaited_once_with(
        ref="att-1",
        mode="auto",
        offset=0,
        max_chars=8192,
        page_start=1,
        page_end=None,
    )


@pytest.mark.asyncio
async def test_external_run_file_reader_requires_file_grant_and_preserves_mcp_media():
    ctx = _authorized_ctx()
    api = MagicMock()
    contents = [
        {"type": "text", "text": "metadata"},
        {
            "type": "file_base64",
            "file_base64": "data:application/pdf;base64,JVBERg==",
            "file_name": "report.pdf",
        },
    ]
    api.read_run_file = AsyncMock(return_value=contents)
    tools = AgentRunExternalTools(api, ctx)
    with pytest.raises(ValueError, match="Unknown LangBot external tool"):
        await tools.call_tool("langbot_read_run_file", {"file_id": "file-1"})
    api.read_run_file.assert_not_called()
    ctx.context.available_apis.box = True
    assert "langbot_read_run_file" not in {tool["name"] for tool in tools.mcp_tools()}
    ctx.context.available_apis.box = False
    ctx.context.available_apis.output_read = True
    names = {tool["name"] for tool in tools.mcp_tools()}
    assert "langbot_read_run_file" in names
    assert "langbot_commit_run_files" not in names
    assert "langbot_reply_files" not in names
    result = await tools.call_mcp_tool(
        "langbot_read_run_file", {"file_id": "file-1", "mode": "native"}
    )
    assert result == {
        "content": [
            {"type": "text", "text": "metadata"},
            {
                "type": "resource",
                "resource": {
                    "uri": "langbot-artifact:///report.pdf",
                    "mimeType": "application/pdf",
                    "blob": "JVBERg==",
                },
            },
        ]
    }
    api.read_run_file.assert_awaited_once_with(
        file_id="file-1",
        mode="native",
        offset=0,
        max_chars=8192,
        page_start=1,
        page_end=None,
    )
    with pytest.raises(pydantic.ValidationError):
        await tools.call_tool(
            "langbot_read_run_file", {"file_id": "file-1", "workspace_uuid": "forged"}
        )


@pytest.mark.asyncio
async def test_external_input_content_uses_native_mcp_image_and_pdf_blocks():
    from langbot_plugin.api.entities.builtin.runner.input import InputAttachment

    ctx = _authorized_ctx()
    ctx.context.available_apis.input_attachments = True
    ctx.input.attachments = [InputAttachment(ref="att-1", type="file")]
    api = MagicMock()
    api.read_input_attachment_content = AsyncMock(
        return_value=[
            {"type": "text", "text": '{"ref":"att-1"}'},
            {"type": "image_base64", "image_base64": "data:image/png;base64,aW1hZ2U="},
            {
                "type": "file_base64",
                "file_base64": "data:application/pdf;base64,cGRm",
                "file_name": "report.pdf",
            },
        ]
    )
    result = await AgentRunExternalTools(api, ctx).call_mcp_tool(
        "langbot_read_input_attachment", {"ref": "att-1"}
    )
    assert result == {
        "content": [
            {"type": "text", "text": '{"ref":"att-1"}'},
            {"type": "image", "data": "aW1hZ2U=", "mimeType": "image/png"},
            {
                "type": "resource",
                "resource": {
                    "uri": "langbot-artifact:///report.pdf",
                    "mimeType": "application/pdf",
                    "blob": "cGRm",
                },
            },
        ]
    }
    assert all("base64" not in block.get("text", "") for block in result["content"])


def test_external_box_file_reply_requires_reply_permission():
    ctx = _ctx()
    ctx.context.available_apis.box = True
    names = {
        tool["name"] for tool in AgentRunExternalTools(FakeRunAPI(), ctx).mcp_tools()
    }
    assert "langbot_bind_box" in names
    assert "langbot_reply_files" not in names


@pytest.mark.asyncio
async def test_current_event_keeps_interrupted_question_private_to_runner():
    ctx = _authorized_ctx()
    recovery = {"mode": "resume", "interrupted_question": {"label": "private"}}
    ctx.runtime.metadata["recovery"] = recovery
    tools = AgentRunExternalTools(FakeRunAPI(), ctx)
    event = await tools.call_tool("langbot_get_current_event")
    assert event["runtime"]["metadata"]["recovery"] == {"mode": "resume"}
    assert recovery["interrupted_question"]["label"] == "private"


@pytest.mark.asyncio
async def test_asset_schemas_require_detail_and_use_only_prefilled_parameters():
    ctx = _authorized_ctx()
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    ctx.resources.tools[0].parameters = schema
    api = FakeRunAPI()
    tools = AgentRunExternalTools(api, ctx)
    args = {"asset_types": ["tools"]}
    assert (
        "schema" not in (await tools.call_tool("langbot_list_assets", args))["tools"][0]
    )
    args["include_schemas"] = True
    listed = await tools.call_tool("langbot_list_assets", args)
    assert listed["tools"][0]["schema"] == schema
    ctx.resources.tools[0].operations = ["call"]
    listed = await tools.call_tool("langbot_list_assets", args)
    assert "schema" not in listed["tools"][0]
    event = await tools.call_tool("langbot_get_current_event")
    assert "parameters" not in event["resources"]["tools"][0]
    assert ctx.resources.tools[0].parameters == schema
    assert not api.calls


@pytest.mark.asyncio
async def test_skill_activation_requires_selected_skill_and_callable_host_skill_tool():
    ctx = _ctx()
    ctx.resources = AgentResources.model_validate(
        {
            "skills": [{"skill_name": "review"}],
            "tools": [
                {"tool_name": "activate", "tool_type": "skill", "operations": ["call"]}
            ],
        }
    )
    handler = MagicMock()
    activation = {"content": "Read the diff.", "revision": "rev-1"}
    handler.call_action = AsyncMock(return_value={"result": activation})
    bridge = AgentRunExternalTools(RunnerAPIProxy(ctx, handler), ctx)
    name = "langbot_activate_skill"
    assets = await bridge.call_tool(
        "langbot_list_assets", {"asset_types": ["skills", "mcp_tools"]}
    )
    assert [item["skill_name"] for item in assets["skills"]] == ["review"]
    assert name in {item["tool_name"] for item in assets["mcp_tools"]}
    assert (await bridge.call_mcp_tool(name, {"skill_name": "other"}))["isError"]
    handler.call_action.assert_not_called()
    assert (await bridge.call_mcp_tool(name, {"skill_name": "review"}))[
        "structuredContent"
    ] == activation
    assert handler.call_action.await_args.args[:2] == (
        PluginToRuntimeAction.CALL_TOOL,
        {
            "run_id": ctx.run_id,
            "tool_name": "activate",
            "parameters": {"skill_name": "review"},
        },
    )
    ctx.resources.tools[0].tool_type = "plugin"
    assert name not in {spec["name"] for spec in bridge.mcp_tools()}
    ctx.resources.tools[0].tool_type = "skill"
    ctx.resources.tools[0].operations = ["detail"]
    assert (await bridge.call_mcp_tool(name, {"skill_name": "review"}))["isError"]
    ctx.resources.tools[0].operations = ["call"]
    ctx.resources.skills.clear()
    assert name not in {spec["name"] for spec in bridge.mcp_tools()}
    handler.call_action.assert_awaited_once()


@pytest.mark.asyncio
async def test_workspace_tools_use_only_the_selected_run_operations():
    ctx = _ctx()
    ctx.resources = AgentResources.model_validate(
        {
            "workspace_operations": [
                {
                    "id": "bot.get",
                    "summary": "Get bot",
                    "risk": "read",
                    "side_effect": False,
                    "description": "Optional include_secret field.",
                    "input_schema": {
                        "properties": {
                            "bot_uuid": {"type": "string"},
                            "include_secret": {},
                        },
                        "required": ["bot_uuid", "include_secret"],
                    },
                }
            ]
        }
    )
    handler = MagicMock()
    handler.call_action = AsyncMock(return_value={"ok": True, "result": {"name": "A"}})
    bridge = AgentRunExternalTools(RunnerAPIProxy(ctx, handler), ctx)
    name = "langbot_call_workspace_operation"
    assert name in {spec["name"] for spec in bridge.mcp_tools()}
    args = {"asset_types": ["workspace_operations"]}
    compact = await bridge.call_tool("langbot_list_assets", args)
    assert compact["workspace_operations"] == [
        {"id": "bot.get", "summary": "Get bot", "risk": "read", "side_effect": False}
    ]
    detailed = await bridge.call_tool(
        "langbot_list_assets", {**args, "include_schemas": True}
    )
    assert detailed["workspace_operations"][0]["input_schema"] == {
        "properties": {"bot_uuid": {"type": "string"}},
        "required": ["bot_uuid"],
    }
    assert "include_secret" not in json.dumps(
        await bridge.call_tool("langbot_get_current_event")
    )
    assert (
        "include_secret"
        in ctx.resources.workspace_operations[0].input_schema["properties"]
    )
    assert (await bridge.call_mcp_tool(name, {"operation_id": "bot.delete"}))["isError"]
    for field in ("include_secret", "_timeout", "operation_id", "model_selected"):
        assert (
            await bridge.call_mcp_tool(
                name, {"operation_id": "bot.get", "arguments": {field: True}}
            )
        )["isError"]
    handler.call_action.assert_not_called()
    request = {"operation_id": "bot.get", "arguments": {"bot_uuid": "A"}}
    response = await bridge.call_mcp_tool(name, request)
    assert response["structuredContent"]["result"] == {"name": "A"}
    assert handler.call_action.await_args.args[:2] == (
        PluginToRuntimeAction.CALL_APPLICATION_OPERATION,
        {**request, "run_id": ctx.run_id, "model_selected": True},
    )
    handler.call_action.return_value = {
        "ok": False,
        "error": {"code": "permission_denied"},
    }
    rejected = await bridge.call_mcp_tool(name, request)
    assert (
        rejected["isError"]
        and rejected["structuredContent"]["error"]["code"] == "permission_denied"
    )
    unsupported = AgentRunExternalTools(FakeRunAPI(), ctx)
    assert name not in {spec["name"] for spec in unsupported.mcp_tools()}
    assert (await unsupported.call_tool("langbot_list_assets", args))[
        "workspace_operations"
    ] == []
    ctx.resources.workspace_operations.clear()
    assert name not in {spec["name"] for spec in bridge.mcp_tools()}
    assert (await bridge.call_mcp_tool(name, request))["isError"]
    assert handler.call_action.await_count == 2


def test_agent_run_external_tools_call_agent_run_api() -> None:
    api = FakeRunAPI()
    tools = AgentRunExternalTools(api, _authorized_ctx())

    event = asyncio.run(tools.call_tool("langbot_get_current_event"))
    retrieved = asyncio.run(
        tools.call_tool(
            "langbot_retrieve_knowledge",
            {
                "kb_id": "kb_1",
                "query_text": "hello",
                "top_k": 2,
            },
        )
    )
    listed = asyncio.run(
        tools.call_tool(
            "langbot_list_assets",
            {
                "asset_types": ["tools", "mcp_tools"],
                "include_schemas": True,
            },
        )
    )
    platform_assets = asyncio.run(
        tools.call_tool(
            "langbot_list_assets",
            {
                "asset_types": ["platform_tools"],
                "include_schemas": True,
            },
        )
    )
    tool_detail = asyncio.run(
        tools.call_tool(
            "langbot_get_tool_detail",
            {
                "tool_name": "weather",
            },
        )
    )
    tool_result = asyncio.run(
        tools.call_tool(
            "langbot_call_tool",
            {
                "tool_name": "weather",
                "parameters": {"city": "Shanghai"},
            },
        )
    )

    assert event["input"]["text"] == "hello from im"
    assert retrieved == [{"content": "kb:hello"}]
    assert [item["tool_name"] for item in listed["tools"]] == ["weather"]
    assert platform_assets["platform_tools"] == [
        {
            "tool_name": "event_reply",
            "description": "Reply to the current event",
            "operations": [],
            "schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
            },
        }
    ]
    assert "schema" in listed["mcp_tools"][0]
    assert tool_detail["name"] == "weather"
    assert tool_result == {"ok": True, "tool_name": "weather"}
    assert api.calls[0] == (
        "retrieve_knowledge",
        {
            "kb_id": "kb_1",
            "query_text": "hello",
            "top_k": 2,
            "filters": {},
        },
    )
    assert api.calls[1] == (
        "get_tool_detail",
        {
            "tool_name": "weather",
        },
    )
    assert api.calls[2] == (
        "call_tool",
        {
            "tool_name": "weather",
            "parameters": {"city": "Shanghai"},
        },
    )


def test_mcp_stdio_proxy_round_trips_history_rag_and_tool_actions() -> None:
    async def run_probe() -> FakeRunAPI:
        api = FakeRunAPI()
        bridge = AgentRunMCPBridge.from_run_api(api, _authorized_ctx())
        bridge.start()
        try:
            config = bridge.mcp_server_config()
            messages = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/list",
                    "params": {},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "langbot_history_page",
                        "arguments": {"limit": 3, "direction": "backward"},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "langbot_retrieve_knowledge",
                        "arguments": {
                            "kb_id": "kb_1",
                            "query_text": "stdio",
                            "top_k": 2,
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "langbot_call_tool",
                        "arguments": {
                            "tool_name": "weather",
                            "parameters": {"city": "Shanghai"},
                        },
                    },
                },
            ]
            stdin = (
                "\n".join(json.dumps(item, ensure_ascii=False) for item in messages)
                + "\n"
            )
            process = await asyncio.create_subprocess_exec(
                config["command"],
                *config["args"],
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, **config["env"]},
            )
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin.encode("utf-8")), timeout=20
            )
            assert process.returncode == 0, stderr.decode("utf-8", errors="replace")

            responses = [
                json.loads(line)
                for line in stdout.decode("utf-8").splitlines()
                if line.strip()
            ]
            listed_tools = {tool["name"] for tool in responses[1]["result"]["tools"]}
            assert "langbot_history_page" in listed_tools
            assert "langbot_list_assets" in listed_tools
            assert (
                responses[2]["result"]["structuredContent"]["items"][0]["content"]
                == "older"
            )
            assert responses[2]["result"]["content"][0]["text"].startswith('{"items"')
            assert responses[3]["result"]["structuredContent"]["result"] == [
                {"content": "kb:stdio"}
            ]
            assert responses[4]["result"]["structuredContent"] == {
                "ok": True,
                "tool_name": "weather",
            }
            return api
        finally:
            bridge.stop()

    api = asyncio.run(run_probe())

    assert api.calls == [
        (
            "history_page",
            {
                "conversation_id": None,
                "before_cursor": None,
                "after_cursor": None,
                "limit": 3,
                "direction": "backward",
                "include_attachments": False,
            },
        ),
        (
            "retrieve_knowledge",
            {
                "kb_id": "kb_1",
                "query_text": "stdio",
                "top_k": 2,
                "filters": {},
            },
        ),
        (
            "call_tool",
            {
                "tool_name": "weather",
                "parameters": {"city": "Shanghai"},
            },
        ),
    ]


def test_mcp_http_endpoint_round_trips_langbot_actions() -> None:
    async def run_probe() -> FakeRunAPI:
        api = FakeRunAPI()
        bridge = AgentRunMCPBridge.from_run_api(api, _authorized_ctx())
        bridge.start()
        try:
            config = bridge.http_mcp_server_config()

            def call(message: dict) -> dict:
                payload = json.dumps(message).encode("utf-8")
                request = urllib.request.Request(
                    config["url"],
                    data=payload,
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        **config["headers"],
                    },
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    return json.loads(response.read().decode("utf-8"))

            initialized = await asyncio.to_thread(
                call,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                },
            )
            tools = await asyncio.to_thread(
                call,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/list",
                    "params": {},
                },
            )
            history = await asyncio.to_thread(
                call,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "langbot_history_page",
                        "arguments": {"limit": 2},
                    },
                },
            )

            assert initialized["result"]["serverInfo"]["name"] == "langbot-agent"
            assert {tool["name"] for tool in tools["result"]["tools"]} >= {
                "langbot_history_page",
                "langbot_retrieve_knowledge",
                "langbot_call_tool",
            }
            assert (
                history["result"]["structuredContent"]["items"][0]["content"] == "older"
            )
            return api
        finally:
            bridge.stop()

    api = asyncio.run(run_probe())

    assert api.calls == [
        (
            "history_page",
            {
                "conversation_id": None,
                "before_cursor": None,
                "after_cursor": None,
                "limit": 2,
                "direction": "backward",
                "include_attachments": False,
            },
        ),
    ]


def test_neutral_mcp_config_and_reverse_tunnel_helpers() -> None:
    config = AgentMCPServerConfig.http(
        name="langbot_agent",
        url="http://127.0.0.1:8765/mcp",
        headers={"Authorization": "Bearer token"},
    )

    assert config.to_dict() == {
        "name": "langbot_agent",
        "transport": "http",
        "url": "http://127.0.0.1:8765/mcp",
        "headers": {"Authorization": "Bearer token"},
    }
    assert config.to_dict(include_type=True)["type"] == "http"
    assert AgentMCPServerConfig.from_dict(config.to_dict()).url == config.url

    tunnel = reverse_tunnel_for_endpoint(config.url)

    assert tunnel.spec == "127.0.0.1:8765:127.0.0.1:8765"
    assert tunnel.ssh_args() == ["-R", "127.0.0.1:8765:127.0.0.1:8765"]


def test_agent_run_mcp_access_returns_remote_http_config_and_tunnel() -> None:
    async def run_probe() -> None:
        api = FakeRunAPI()
        access = AgentRunMCPAccess(
            api,
            _authorized_ctx(),
            location="remote-ssh",
            transport="auto",
        )
        access.start()
        try:
            server = access.server_config
            tunnel = access.reverse_tunnel

            assert server is not None
            assert server.transport == "http"
            assert server.url.endswith("/mcp/http")
            assert tunnel is not None
            assert tunnel.ssh_args()[0] == "-R"
            assert tunnel.local_port == tunnel.remote_port
        finally:
            access.stop()

    asyncio.run(run_probe())


def test_agent_run_mcp_access_uses_custom_external_tools() -> None:
    async def run_probe() -> None:
        api = FakeRunAPI()
        tools = CustomExternalTools(api, _ctx())
        access = AgentRunMCPAccess(api, _ctx(), tools=tools)
        access.start()
        try:
            bridge = access.handle
            assert isinstance(bridge, AgentRunMCPBridge)
            response = await bridge.handle_http_mcp_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            )
            assert response["result"]["tools"] == tools.mcp_tools()
            assert response["result"]["tools"][0]["name"] == "ask_user_question"
        finally:
            access.stop()

    asyncio.run(run_probe())


def test_gateway_lists_custom_tools_only_for_the_registered_run() -> None:
    async def check() -> None:
        api, ctx = FakeRunAPI(), _ctx()
        with_custom = AgentRunMCPAccess(
            api, ctx, mode="gateway", tools=CustomExternalTools(api, ctx)
        )
        ordinary = AgentRunMCPAccess(api, ctx, mode="gateway")
        with_custom.start()
        ordinary.start()
        try:
            custom, plain = with_custom.handle, ordinary.handle
            gateway = custom.gateway
            listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            for token, expected in (
                (custom.token, True),
                (plain.token, False),
                ("", False),
            ):
                response = gateway.handle_http_mcp_request(listing, header_token=token)
                assert (
                    "ask_user_question"
                    in {tool["name"] for tool in response["result"]["tools"]}
                ) == expected
            with_custom.stop()
            assert (
                gateway.handle_http_mcp_request(listing, header_token=custom.token)[
                    "error"
                ]["code"]
                == -32000
            )
        finally:
            with_custom.stop()
            ordinary.stop()
            gateway.stop()

    asyncio.run(check())


def test_agent_run_mcp_access_disabled_and_gateway_mode() -> None:
    async def run_probe() -> None:
        disabled = AgentRunMCPAccess(FakeRunAPI(), _authorized_ctx(), enabled=False)
        disabled.start()
        assert disabled.server_config is None
        assert disabled.handle is None

        api = FakeRunAPI()
        access = AgentRunMCPAccess(
            api,
            _authorized_ctx(),
            mode="gateway",
            gateway_token_ttl=30,
        )
        access.start()
        try:
            server = access.server_config
            assert server is not None
            assert server.transport == "http"
            assert server.url.endswith("/mcp")
            assert server.headers["Authorization"].startswith("Bearer ")
            assert access.reverse_tunnel is None
        finally:
            access.stop()

        assert access.server_config is None
        assert access.handle is None

    asyncio.run(run_probe())


def test_asset_gateway_uses_run_token_for_stable_mcp_tools() -> None:
    async def run_probe() -> FakeRunAPI:
        api = FakeRunAPI()
        gateway = AgentAssetGateway()
        registration = gateway.register_run(api, _authorized_ctx(), token="token_1")
        try:
            config = registration.http_mcp_server_config(include_token_header=False)

            def call(message: dict, token: str | None = None) -> dict:
                payload = json.dumps(message).encode("utf-8")
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                request = urllib.request.Request(
                    config["url"],
                    data=payload,
                    method="POST",
                    headers=headers,
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    return json.loads(response.read().decode("utf-8"))

            tools = await asyncio.to_thread(
                call,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/list",
                    "params": {},
                },
            )
            listed = await asyncio.to_thread(
                call,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "langbot_list_assets",
                        "arguments": {"run_token": "token_1"},
                    },
                },
            )
            detail = await asyncio.to_thread(
                call,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "langbot_get_tool_detail",
                        "arguments": {"tool_name": "weather"},
                    },
                },
                "token_1",
            )
            rejected = await asyncio.to_thread(
                call,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "langbot_list_assets",
                        "arguments": {"run_token": "bad"},
                    },
                },
            )

            listed_tools = {tool["name"] for tool in tools["result"]["tools"]}
            assert listed_tools >= {
                "langbot_list_assets",
                "langbot_get_tool_detail",
                "langbot_call_tool",
            }
            run_token_schema = next(
                tool
                for tool in tools["result"]["tools"]
                if tool["name"] == "langbot_list_assets"
            )["inputSchema"]["properties"]["run_token"]
            assert run_token_schema["type"] == "string"
            assert (
                listed["result"]["structuredContent"]["tools"][0]["tool_name"]
                == "weather"
            )
            assert detail["result"]["structuredContent"]["name"] == "weather"
            assert rejected["result"]["isError"] is True
            return api
        finally:
            registration.stop()
            gateway.stop()

    api = asyncio.run(run_probe())

    assert api.calls == [
        (
            "get_tool_detail",
            {
                "tool_name": "weather",
            },
        )
    ]


@pytest.mark.asyncio
async def test_asset_gateway_initialize_instructions_are_run_independent() -> None:
    run_ids = ("gateway-run-first", "gateway-run-second")
    gateway = AgentAssetGateway()
    initialize_request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-11-25"},
    }
    instructions = []
    try:
        for run_id in run_ids:
            ctx = _authorized_ctx().model_copy(update={"run_id": run_id})
            registration = gateway.register_run(FakeRunAPI(), ctx)
            response = gateway.handle_http_mcp_request(
                initialize_request, header_token=registration.token
            )
            instructions.append(response["result"]["instructions"])
    finally:
        gateway.stop()

    first, second = instructions
    assert first
    assert first == second
    for run_id in run_ids:
        assert run_id not in first


def test_asset_gateway_guidance_for_knowledge_only_run() -> None:
    async def run_probe() -> None:
        ctx = _ctx()
        ctx.resources = AgentResources.model_validate(
            {"knowledge_bases": [{"kb_id": "kb_1", "operations": ["list", "retrieve"]}]}
        )
        api = FakeRunAPI()
        gateway = AgentAssetGateway()
        registration = gateway.register_run(api, ctx)

        async def request(method: str, params: dict) -> dict:
            response = await asyncio.to_thread(
                gateway.handle_http_mcp_request,
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                header_token=registration.token,
            )
            return response["result"]

        try:
            initialized = await request("initialize", {"protocolVersion": "2025-11-25"})
            instructions = initialized["instructions"]
            assert "langbot_list_assets" in instructions
            assert (
                "Use mcp_tools to check which bridge tools are authorized"
                in instructions
            )
            assert (
                "pass the kb_id from knowledge_bases to langbot_retrieve_knowledge"
                in instructions
            )
            assert (
                "For discovery, tools/list may show the full catalog." in instructions
            )

            discovered = await request(
                "tools/call",
                {
                    "name": "langbot_list_assets",
                    "arguments": {
                        "asset_types": ["knowledge_bases", "mcp_tools", "tools"]
                    },
                },
            )
            assets = discovered["structuredContent"]
            assert assets["tools"] == []
            assert {tool["tool_name"] for tool in assets["mcp_tools"]} == {
                "langbot_get_current_event",
                "langbot_list_assets",
                "langbot_retrieve_knowledge",
            }
            kb_id = assets["knowledge_bases"][0]["kb_id"]
            retrieved = await request(
                "tools/call",
                {
                    "name": "langbot_retrieve_knowledge",
                    "arguments": {"kb_id": kb_id, "query_text": "onboarding"},
                },
            )
            assert retrieved["structuredContent"] == {
                "result": [{"content": "kb:onboarding"}]
            }
            assert api.calls == [
                (
                    "retrieve_knowledge",
                    {
                        "kb_id": "kb_1",
                        "query_text": "onboarding",
                        "top_k": 5,
                        "filters": {},
                    },
                )
            ]
        finally:
            registration.stop()
            gateway.stop()

    asyncio.run(run_probe())


def test_asset_gateway_cleans_expired_registrations() -> None:
    async def run_probe() -> None:
        gateway = AgentAssetGateway()
        registration = gateway.register_run(
            FakeRunAPI(),
            _authorized_ctx(),
            token="expired-token",
            ttl_seconds=30,
        )
        try:
            assert gateway.has_active_registrations() is True
            registration.expires_at = time.monotonic() - 1
            assert gateway.has_active_registrations() is False

            response = gateway.handle_http_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "langbot_list_assets",
                        "arguments": {"run_token": "expired-token"},
                    },
                }
            )
            assert response["result"]["isError"] is True
            assert "run_token" in response["result"]["content"][0]["text"]
        finally:
            gateway.stop()

    asyncio.run(run_probe())


def test_asset_gateway_http_rejects_oversized_and_times_out_slow_requests() -> None:
    async def run_probe() -> None:
        gateway = AgentAssetGateway(request_timeout=0.1)
        registration = gateway.register_run(
            FakeRunAPI(), _authorized_ctx(), token="bounded-token"
        )
        try:
            assert gateway._server is not None
            port = gateway._server.server_address[1]
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            try:
                connection.putrequest("POST", "/mcp")
                connection.putheader("Content-Length", str(1024 * 1024 + 1))
                connection.endheaders()
                assert connection.getresponse().status == 413
            finally:
                connection.close()

            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            try:
                connection.putrequest("POST", "/mcp")
                connection.putheader("Content-Length", "100")
                connection.endheaders()
                connection.send(b"{")
                with pytest.raises(http.client.RemoteDisconnected):
                    connection.getresponse()
            finally:
                connection.close()

            await asyncio.sleep(0.05)
            assert gateway.active_handler_count == 0
        finally:
            registration.stop()
            gateway.stop()

    asyncio.run(run_probe())


def test_daemon_config_and_mcp_payload_edges(monkeypatch) -> None:
    monkeypatch.setenv("LANGBOT_AGENT_RUNTIME_DAEMON_ENABLED", "true")
    monkeypatch.setenv("LANGBOT_AGENT_RUNTIME_DAEMON_HOST", "0.0.0.0")
    monkeypatch.setenv("LANGBOT_AGENT_RUNTIME_DAEMON_PORT", "9001")
    monkeypatch.setenv("LANGBOT_AGENT_RUNTIME_DAEMON_TOKEN", "env-token")

    config = agent_runtime_daemon_config_from_plugin_config(
        {"daemon-port": "9100", "daemon-token": "plugin-token"}
    )

    assert config == {
        "enabled": True,
        "host": "0.0.0.0",
        "port": 9100,
        "token": "plugin-token",
    }

    async def run_probe() -> None:
        tools = AgentRunExternalTools(FakeRunAPI(), _authorized_ctx())
        assert await handle_agent_runtime_mcp_payload(tools, []) == {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid request"},
        }
        assert (
            await handle_agent_runtime_mcp_payload(
                tools,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            is None
        )
        missing = await handle_agent_runtime_mcp_payload(
            tools,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "missing/method",
            },
        )
        assert missing["error"]["code"] == -32601

    asyncio.run(run_probe())


def test_agent_runtime_daemon_relay_round_trips_mcp_tools() -> None:
    class ProbeDaemon(AgentRuntimeDaemonClient):
        async def run_job(self, job_id: str, payload: dict) -> None:
            proxy = self.create_mcp_proxy(job_id, request_timeout=5)
            proxy.start()
            try:
                config = proxy.mcp_server()

                def call(message: dict) -> dict:
                    request = urllib.request.Request(
                        config.url,
                        data=json.dumps(message).encode("utf-8"),
                        method="POST",
                        headers={
                            "Content-Type": "application/json",
                            **config.headers,
                        },
                    )
                    with urllib.request.urlopen(request, timeout=10) as response:
                        return json.loads(response.read().decode("utf-8"))

                tools = await asyncio.to_thread(
                    call,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/list",
                        "params": {},
                    },
                )
                await self.emit_event(job_id, {"type": "probe.tools", "data": tools})
            finally:
                proxy.stop()

    async def run_probe() -> FakeRunAPI:
        api = FakeRunAPI()
        hub = AgentRuntimeDaemonHub()
        await hub.start(host="127.0.0.1", port=0)
        daemon = ProbeDaemon(
            url=hub.endpoint,
            daemon_id="probe",
            reconnect_delay=0.1,
        )
        daemon_task = asyncio.create_task(daemon.run_forever())
        try:
            await hub.wait_for_daemon("probe", timeout=5)
            events = []
            async for event in hub.run_job(
                daemon_id="probe",
                payload={},
                tools=AgentRunExternalTools(api, _authorized_ctx()),
                timeout=10,
            ):
                events.append(event)

            assert events
            listed_tools = {
                tool["name"] for tool in events[0]["data"]["result"]["tools"]
            }
            assert "langbot_history_page" in listed_tools
            assert "langbot_call_tool" in listed_tools
            return api
        finally:
            daemon_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await daemon_task
            await hub.stop()

    asyncio.run(run_probe())


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{}, {"paths": []}])
async def test_external_export_requires_selected_files_before_host_call(arguments):
    import pydantic

    ctx = _authorized_ctx()
    ctx.context.available_apis.box = True
    api = MagicMock()
    api.export_box_files = AsyncMock()
    tools = AgentRunExternalTools(api, ctx)
    with pytest.raises(pydantic.ValidationError):
        await tools.call_tool("langbot_export_box_files", arguments)
    api.export_box_files.assert_not_called()


def test_mcp_initialize_version_negotiation_instructions_and_validation() -> None:
    from langbot_plugin.api.agent_tools import mcp_stdio
    from langbot_plugin.api.agent_tools.asset_gateway import (
        LANGBOT_AGENT_GATEWAY_INSTRUCTIONS,
    )
    from langbot_plugin.api.agent_tools.mcp_protocol import (
        DEFAULT_LANGBOT_MCP_INSTRUCTIONS,
        DEFAULT_MCP_PROTOCOL_VERSION,
    )

    async def run_probe() -> None:
        api = FakeRunAPI()
        ctx = _authorized_ctx()
        tools = AgentRunExternalTools(api, ctx)
        bridge = AgentRunMCPBridge(tools)
        gateway = AgentAssetGateway()
        try:
            init_supported = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            }
            init_unknown = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "1999-01-01-unknown"},
            }

            bridge_supported = await bridge.handle_http_mcp_request(init_supported)
            bridge_unknown = await bridge.handle_http_mcp_request(init_unknown)
            daemon_supported = await handle_agent_runtime_mcp_payload(
                tools, init_supported
            )
            daemon_unknown = await handle_agent_runtime_mcp_payload(tools, init_unknown)
            gateway_supported = gateway.handle_http_mcp_request(init_supported)
            gateway_unknown = gateway.handle_http_mcp_request(init_unknown)
            stdio_supported = mcp_stdio.handle_message(
                init_supported, endpoint="http://127.0.0.1:1", token="t", timeout=1
            )
            stdio_unknown = mcp_stdio.handle_message(
                init_unknown, endpoint="http://127.0.0.1:1", token="t", timeout=1
            )

            for resp in (
                bridge_supported,
                daemon_supported,
                gateway_supported,
                stdio_supported,
            ):
                assert resp["result"]["protocolVersion"] == "2024-11-05"

            for resp in (
                bridge_unknown,
                daemon_unknown,
                gateway_unknown,
                stdio_unknown,
            ):
                assert resp["result"]["protocolVersion"] == DEFAULT_MCP_PROTOCOL_VERSION

            instructions = bridge_supported["result"]["instructions"]
            assert instructions == DEFAULT_LANGBOT_MCP_INSTRUCTIONS
            assert (
                "pass the kb_id from knowledge_bases to langbot_retrieve_knowledge"
                in instructions
            )
            assert "run outbox returned by binding" in instructions
            assert "langbot_export_box_files" in instructions
            assert "langbot_reply_files" in instructions
            assert (
                daemon_supported["result"]["instructions"]
                == DEFAULT_LANGBOT_MCP_INSTRUCTIONS
            )
            assert (
                stdio_supported["result"]["instructions"]
                == DEFAULT_LANGBOT_MCP_INSTRUCTIONS
            )
            assert (
                gateway_supported["result"]["instructions"]
                == LANGBOT_AGENT_GATEWAY_INSTRUCTIONS
            )

            # Notification semantics stay consistent across HTTP and stdio.
            notif = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            assert await bridge.handle_http_mcp_request(notif) is None
            assert gateway.handle_http_mcp_request(notif) is None
            assert (
                mcp_stdio.handle_message(
                    notif, endpoint="http://127.0.0.1:1", token="t", timeout=1
                )
                is None
            )

            # Invalid jsonrpc, method, params, and tool arguments return proper codes.
            bad_version = await bridge.handle_http_mcp_request(
                {"jsonrpc": "1.0", "id": 3, "method": "ping"}
            )
            assert bad_version["error"]["code"] == -32600

            missing_method = await bridge.handle_http_mcp_request(
                {"jsonrpc": "2.0", "id": 4}
            )
            assert missing_method["error"]["code"] == -32600

            non_dict_params = await bridge.handle_http_mcp_request(
                {"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": ["bad"]}
            )
            assert non_dict_params["error"]["code"] == -32602

            non_dict_args = await bridge.handle_http_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "langbot_list_assets", "arguments": ["bad"]},
                }
            )
            assert non_dict_args["error"]["code"] == -32602

            empty_name = gateway.handle_http_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "", "arguments": {}},
                }
            )
            assert empty_name["error"]["code"] == -32602

            stdio_bad_params = mcp_stdio.handle_message(
                {"jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": "bad"},
                endpoint="http://127.0.0.1:1",
                token="t",
                timeout=1,
            )
            assert stdio_bad_params["error"]["code"] == -32602
        finally:
            gateway.stop()

    asyncio.run(run_probe())


def test_asset_gateway_filters_tools_list_by_header_token_and_rejects_invalid_token() -> (
    None
):
    async def run_probe() -> None:
        gateway = AgentAssetGateway()
        restricted = gateway.register_run(
            FakeRunAPI(), _ctx(), token="restricted-token"
        )
        authorized = gateway.register_run(
            FakeRunAPI(), _authorized_ctx(), token="authorized-token"
        )
        try:
            list_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {},
            }
            # Restricted token sees only base discovery tools, not history/KB/box/call_tool.
            restricted_resp = gateway.handle_http_mcp_request(
                list_req, header_token="restricted-token"
            )
            restricted_names = {
                tool["name"] for tool in restricted_resp["result"]["tools"]
            }
            assert restricted_names == {
                "langbot_get_current_event",
                "langbot_list_assets",
            }

            # Authorized token sees its authorized tools, still excluding unauthorized box tools.
            authorized_resp = gateway.handle_http_mcp_request(
                list_req, header_token="authorized-token"
            )
            authorized_names = {
                tool["name"] for tool in authorized_resp["result"]["tools"]
            }
            assert authorized_names == {
                "langbot_get_current_event",
                "langbot_list_assets",
                "langbot_history_page",
                "langbot_retrieve_knowledge",
                "langbot_get_tool_detail",
                "langbot_call_tool",
            }
            assert "langbot_bind_box" not in authorized_names

            # Unauthenticated discovery stays static for Dify-like tool caching.
            static_resp = gateway.handle_http_mcp_request(list_req)
            static_names = {tool["name"] for tool in static_resp["result"]["tools"]}
            assert {
                "langbot_bind_box",
                "langbot_activate_skill",
                "langbot_call_workspace_operation",
            } <= static_names

            # Invalid or expired token is explicitly rejected.
            invalid_resp = gateway.handle_http_mcp_request(
                list_req, header_token="bogus-token"
            )
            assert invalid_resp["error"]["code"] == -32000
            assert "run_token" in invalid_resp["error"]["message"]

            restricted.expires_at = time.monotonic() - 1
            expired_resp = gateway.handle_http_mcp_request(
                list_req, header_token="restricted-token"
            )
            assert expired_resp["error"]["code"] == -32000
        finally:
            restricted.stop()
            authorized.stop()
            gateway.stop()

    asyncio.run(run_probe())


def test_default_asset_gateway_raises_on_active_config_conflict_and_allows_idle_reconfig() -> (
    None
):
    from langbot_plugin.api.agent_tools import asset_gateway as gateway_module

    async def run_probe() -> None:
        # Ensure clean global default gateway state before and after test.
        if gateway_module._default_gateway is not None:
            gateway_module._default_gateway.stop()
            gateway_module._default_gateway = None
        try:
            gw = gateway_module.get_default_agent_asset_gateway(
                host="127.0.0.1",
                port=0,
                request_timeout=30.0,
                server_name="langbot_agent",
            )
            reg = gw.register_run(FakeRunAPI(), _authorized_ctx(), token="active-1")
            try:
                # Changing request_timeout alone is not a listener identity conflict.
                same_gw = gateway_module.get_default_agent_asset_gateway(
                    host="127.0.0.1",
                    port=0,
                    request_timeout=45.0,
                    server_name="langbot_agent",
                )
                assert same_gw is gw
                assert gw.request_timeout == 45.0

                # Different port / server_name while active must fail visibly.
                with pytest.raises(ValueError, match="active registrations"):
                    gateway_module.get_default_agent_asset_gateway(
                        host="127.0.0.1",
                        port=18765,
                        server_name="langbot_agent",
                    )
                with pytest.raises(ValueError, match="active registrations"):
                    gateway_module.get_default_agent_asset_gateway(
                        host="127.0.0.1",
                        port=0,
                        server_name="other_server",
                    )
            finally:
                reg.stop()

            # Once no active registrations remain, reconfiguration succeeds.
            reconfigured = gateway_module.get_default_agent_asset_gateway(
                host="127.0.0.1",
                port=0,
                request_timeout=20.0,
                server_name="other_server",
            )
            assert reconfigured is not gw
            assert reconfigured.server_name == "other_server"
            assert reconfigured.active_handler_count == 0
        finally:
            if gateway_module._default_gateway is not None:
                gateway_module._default_gateway.stop()
                gateway_module._default_gateway = None

    asyncio.run(run_probe())


def test_http_mcp_surfaces_enforce_bounds_chunked_batch_and_response_limits() -> None:
    from langbot_plugin.api.agent_tools.mcp_protocol import MAX_MCP_BATCH_SIZE

    def raw_post(
        port: int,
        path: str,
        *,
        headers: dict[str, str],
        body: bytes = b"",
    ) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.putrequest("POST", path)
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders()
            if body:
                conn.send(body)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    async def run_probe() -> None:
        api = FakeRunAPI()
        bridge = AgentRunMCPBridge.from_run_api(
            api, _authorized_ctx(), max_response_bytes=256
        )
        gateway = AgentAssetGateway(max_response_bytes=256)
        reg = gateway.register_run(api, _authorized_ctx(), token="gw-tok")

        class DummyDaemon(AgentRuntimeDaemonClient):
            async def run_job(self, job_id: str, payload: dict) -> None:
                return None

        daemon = DummyDaemon(url="ws://127.0.0.1:1", daemon_id="d1")
        daemon.loop = asyncio.get_running_loop()
        proxy = daemon.create_mcp_proxy("job-1", request_timeout=2)
        proxy.max_response_bytes = 256
        bridge.start()
        proxy.start()
        try:
            assert bridge._server is not None
            assert gateway._server is not None
            assert proxy._server is not None
            surfaces = [
                (
                    "bridge",
                    bridge._server.server_address[1],
                    "/mcp/http",
                    {"Authorization": f"Bearer {bridge.token}"},
                ),
                (
                    "gateway",
                    gateway._server.server_address[1],
                    "/mcp",
                    {"Authorization": "Bearer gw-tok"},
                ),
                (
                    "proxy",
                    proxy._server.server_address[1],
                    "/mcp",
                    {"Authorization": f"Bearer {proxy.token}"},
                ),
            ]

            for name, port, path, auth in surfaces:
                # > 1 MiB body -> 413
                status, _ = await asyncio.to_thread(
                    raw_post,
                    port,
                    path,
                    headers={**auth, "Content-Length": str(1024 * 1024 + 1)},
                )
                assert status == 413, name

                # Negative Content-Length -> 400 JSON-RPC error object
                status, raw = await asyncio.to_thread(
                    raw_post,
                    port,
                    path,
                    headers={**auth, "Content-Length": "-5"},
                )
                assert status == 400, name
                err = json.loads(raw.decode("utf-8"))
                assert isinstance(err["error"], dict) and err["error"]["code"] == -32700

                # Non-integer Content-Length -> 400
                status, _ = await asyncio.to_thread(
                    raw_post,
                    port,
                    path,
                    headers={**auth, "Content-Length": "abc"},
                )
                assert status == 400, name

                # Transfer-Encoding: chunked -> 400
                status, _ = await asyncio.to_thread(
                    raw_post,
                    port,
                    path,
                    headers={**auth, "Transfer-Encoding": "chunked"},
                    body=b"0\r\n\r\n",
                )
                assert status == 400, name

                # Malformed JSON -> 400 JSON-RPC error object
                bad_json = b"{not-json"
                status, raw = await asyncio.to_thread(
                    raw_post,
                    port,
                    path,
                    headers={
                        **auth,
                        "Content-Type": "application/json",
                        "Content-Length": str(len(bad_json)),
                    },
                    body=bad_json,
                )
                assert status == 400, name
                err = json.loads(raw.decode("utf-8"))
                assert isinstance(err["error"], dict) and err["error"]["code"] == -32700

            # LocalMCPProxy rejects unauthenticated POST with 401.
            ping_bytes = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            ).encode("utf-8")
            status, raw = await asyncio.to_thread(
                raw_post,
                proxy._server.server_address[1],
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(ping_bytes)),
                },
                body=ping_bytes,
            )
            assert status == 401
            assert json.loads(raw.decode("utf-8"))["error"]["code"] == -32000

            # Oversized batch (> MAX_MCP_BATCH_SIZE) -> -32600.
            oversized_batch = [
                {"jsonrpc": "2.0", "id": idx, "method": "ping"}
                for idx in range(MAX_MCP_BATCH_SIZE + 1)
            ]
            batch_resp = await bridge.handle_http_mcp_request(oversized_batch)
            assert batch_resp["error"]["code"] == -32600
            gw_batch_resp = gateway.handle_http_mcp_request(oversized_batch)
            assert gw_batch_resp["error"]["code"] == -32600

            # Oversized response (> max_response_bytes=256) -> 413 on bridge & gateway.
            list_bytes = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            ).encode("utf-8")
            for _name, port, path, auth in surfaces[:2]:
                status, raw = await asyncio.to_thread(
                    raw_post,
                    port,
                    path,
                    headers={
                        **auth,
                        "Content-Type": "application/json",
                        "Content-Length": str(len(list_bytes)),
                    },
                    body=list_bytes,
                )
                assert status == 413
                assert "response body too large" in raw.decode("utf-8")
        finally:
            proxy.stop()
            reg.stop()
            gateway.stop()
            bridge.stop()

    asyncio.run(run_probe())


def test_http_timeout_cancels_underlying_tasks_and_cleans_pending_mcp() -> None:
    async def run_probe() -> None:
        bridge_cancelled = asyncio.Event()
        gateway_cancelled = asyncio.Event()

        class SlowAPI(FakeRunAPI):
            def __init__(self, flag: asyncio.Event) -> None:
                super().__init__()
                self._flag = flag

            async def call_tool(self, **kwargs):
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    self._flag.set()
                    raise

        bridge = AgentRunMCPBridge.from_run_api(
            SlowAPI(bridge_cancelled), _authorized_ctx(), request_timeout=0.15
        )
        gateway = AgentAssetGateway(request_timeout=0.15)
        reg = gateway.register_run(
            SlowAPI(gateway_cancelled), _authorized_ctx(), token="slow-tok"
        )
        bridge.start()
        try:
            call_body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "langbot_call_tool",
                        "arguments": {"tool_name": "weather", "parameters": {}},
                    },
                }
            ).encode("utf-8")

            def post_json(url: str, headers: dict[str, str]) -> int:
                req = urllib.request.Request(
                    url,
                    data=call_body,
                    method="POST",
                    headers={"Content-Type": "application/json", **headers},
                )
                try:
                    with urllib.request.urlopen(req, timeout=2) as resp:
                        return resp.status
                except urllib.error.HTTPError as exc:
                    code = exc.code
                    exc.close()
                    return code

            bridge_cfg = bridge.http_mcp_server_config()
            gw_cfg = reg.http_mcp_server_config()

            bridge_status = await asyncio.to_thread(
                post_json, bridge_cfg["url"], bridge_cfg["headers"]
            )
            assert bridge_status == 500
            await asyncio.wait_for(bridge_cancelled.wait(), timeout=2)

            gw_status = await asyncio.to_thread(
                post_json, gw_cfg["url"], gw_cfg["headers"]
            )
            assert gw_status == 200
            await asyncio.wait_for(gateway_cancelled.wait(), timeout=2)

            # Daemon client request_mcp timeout cleans up _pending_mcp without leaking.
            class StallingDaemon(AgentRuntimeDaemonClient):
                async def _send(self, message: dict) -> None:
                    return None

            daemon = StallingDaemon(url="ws://127.0.0.1:1", daemon_id="stall")
            daemon.loop = asyncio.get_running_loop()
            with pytest.raises((TimeoutError, asyncio.TimeoutError)):
                await asyncio.to_thread(
                    daemon.request_mcp, "job-1", {"jsonrpc": "2.0", "id": 1}, 0.05
                )
            await asyncio.sleep(0.05)
            assert daemon._pending_mcp == {}
        finally:
            reg.stop()
            gateway.stop()
            bridge.stop()

    asyncio.run(run_probe())


def test_mcp_bridge_and_gateway_propagate_and_isolate_contextvars() -> None:
    import contextvars

    marker: contextvars.ContextVar[str | None] = contextvars.ContextVar(
        "mcp_bridge_test_marker", default=None
    )

    class ContextRecordingAPI(FakeRunAPI):
        async def call_tool(self, **kwargs):
            return {"marker": marker.get(), "tool_name": kwargs["tool_name"]}

    async def run_probe() -> None:
        token_bridge = marker.set("bridge-run")
        try:
            bridge = AgentRunMCPBridge.from_run_api(
                ContextRecordingAPI(), _authorized_ctx()
            )
            bridge.start()
        finally:
            marker.reset(token_bridge)

        gateway = AgentAssetGateway()
        token_a = marker.set("gateway-run-a")
        try:
            reg_a = gateway.register_run(
                ContextRecordingAPI(), _authorized_ctx(), token="tok-a"
            )
        finally:
            marker.reset(token_a)

        token_b = marker.set("gateway-run-b")
        try:
            reg_b = gateway.register_run(
                ContextRecordingAPI(), _authorized_ctx(), token="tok-b"
            )
        finally:
            marker.reset(token_b)

        try:
            assert marker.get() is None

            def call_tool(url: str, headers: dict[str, str]) -> dict:
                payload = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "langbot_call_tool",
                            "arguments": {"tool_name": "weather", "parameters": {}},
                        },
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=payload,
                    method="POST",
                    headers={"Content-Type": "application/json", **headers},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            bridge_cfg = bridge.http_mcp_server_config()
            res_bridge = await asyncio.to_thread(
                call_tool, bridge_cfg["url"], bridge_cfg["headers"]
            )
            assert res_bridge["result"]["structuredContent"]["marker"] == "bridge-run"

            cfg_a = reg_a.http_mcp_server_config()
            cfg_b = reg_b.http_mcp_server_config()
            res_a = await asyncio.to_thread(call_tool, cfg_a["url"], cfg_a["headers"])
            res_b = await asyncio.to_thread(call_tool, cfg_b["url"], cfg_b["headers"])
            assert res_a["result"]["structuredContent"]["marker"] == "gateway-run-a"
            assert res_b["result"]["structuredContent"]["marker"] == "gateway-run-b"
        finally:
            reg_a.stop()
            reg_b.stop()
            gateway.stop()
            bridge.stop()

    asyncio.run(run_probe())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,commit", [(False, False), (True, False), (False, True), (True, True)]
)
async def test_run_output_permissions_are_independent_of_box(reply, commit):
    from types import SimpleNamespace

    ctx = _authorized_ctx()
    caps = ContextAPICapabilities(
        run_outputs=True, output_reply=reply, output_commit=commit
    )
    ctx.context.available_apis = caps
    api = MagicMock()
    api.commit_run_files = AsyncMock(
        return_value=[SimpleNamespace(id="r", artifact_id="private")]
    )
    api.reply_files = AsyncMock(return_value={"status": "delivered"})
    api.read_run_file = AsyncMock(return_value=[{"type": "text", "text": "ok"}])
    tools = AgentRunExternalTools(api, ctx)
    names = {item["name"] for item in tools.mcp_tools()}
    assert "langbot_acquire_box" not in names
    assert "langbot_read_run_file" in names
    assert ("langbot_commit_run_files" in names) is commit
    assert ("langbot_reply_files" in names) is reply
    await tools.call_tool("langbot_read_run_file", {"file_id": "r"})
    api.read_run_file.assert_awaited_once()
    if commit:
        with pytest.raises(ValueError):
            await tools.call_tool("langbot_commit_run_files", {"file_ids": ["r", "r"]})
        with pytest.raises(ValueError):
            await tools.call_tool(
                "langbot_commit_run_files", {"file_ids": ["r"], "recipient": "other"}
            )
        receipt = await tools.call_tool("langbot_commit_run_files", {"file_ids": ["r"]})
        assert receipt == {"status": "published", "file_ids": ["r"]}
        api.commit_run_files.assert_awaited_once_with(["r"])
        caps.output_commit = False
    with pytest.raises(ValueError, match="Unknown"):
        await tools.call_tool("langbot_commit_run_files", {"file_ids": ["r"]})
    if not commit:
        api.commit_run_files.assert_not_awaited()
    api.reply_files.assert_not_awaited()
    if reply:
        await tools.call_tool("langbot_reply_files", {"file_ids": ["r"]})
        api.reply_files.assert_awaited_once_with(["r"])
    caps.output_reply = False
    caps.box = True
    with pytest.raises(ValueError, match="Unknown"):
        await tools.call_tool("langbot_reply_files", {"file_ids": ["r"]})


@pytest.mark.asyncio
async def test_uncertain_mcp_file_reply_is_not_retried():
    ctx = _authorized_ctx()
    ctx.context.available_apis = ContextAPICapabilities(
        run_outputs=True, output_reply=True
    )
    api = MagicMock()
    api.reply_files = AsyncMock(side_effect=TimeoutError())
    tools = AgentRunExternalTools(api, ctx)
    with pytest.raises(TimeoutError):
        await tools.call_tool("langbot_reply_files", {"file_ids": ["one"]})
    with pytest.raises(ValueError, match="already attempted"):
        await tools.call_tool("langbot_reply_files", {"file_ids": ["one", "two"]})
    api.reply_files.assert_awaited_once_with(["one"])
