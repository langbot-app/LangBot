from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.runner.input import InputAttachment
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources, ModelResource, ToolResource

from pkg.agent_core import LangBotContextHooks, LangBotToolExecutor, ToolCallRequest
from pkg.messages import build_platform_tools_system_message
from pkg.run_assembly import AgentRunAssembler, NoAuthorizedModelError
from tests.test_runner import FakeRunnerAPIProxy, make_context


@pytest.mark.asyncio
@pytest.mark.parametrize("granted,has_attachment", [(False, True), (True, False), (True, True)])
@pytest.mark.parametrize("box_enabled", [False, True])
async def test_input_reader_is_discovered_from_the_run_grant_and_uses_installed_sdk_contract(
    granted, has_attachment, box_enabled
):
    """The SDK must preserve structured media and keep payloads out of the ledger."""
    tools = [ToolResource(tool_name="exec")]
    api = FakeRunnerAPIProxy(models=[ModelResource(model_id="model-primary")], tools=tools)
    api.get_box_status = AsyncMock(side_effect=AssertionError("unexpected Box contact"))
    api.open_box = AsyncMock()
    api.import_box_attachments = AsyncMock()
    ctx = make_context(
        config={"model": {"primary": "model-primary"}, "box-enabled": box_enabled},
        resources=AgentResources(models=[ModelResource(model_id="model-primary")], tools=tools),
    )
    ctx._api = api
    ctx.context.available_apis.box = True
    ctx.context.available_apis.input_attachments = granted
    ctx.input.attachments = [InputAttachment(ref="att-1", type="image")] if has_attachment else []
    payload = "data:image/png;base64,cHJpdmF0ZQ=="
    api.read_input_attachment_content = AsyncMock(
        return_value=[
            {"type": "text", "text": '{"ref":"att-1"}'},
            {"type": "image_base64", "image_base64": payload},
        ]
    )
    api.read_input_attachment = AsyncMock()
    api._results = asyncio.Queue()
    api._run_id = "input-run"
    assembly = await AgentRunAssembler(api, ctx).assemble()
    names = {tool.name for tool in assembly.tools}
    assert ("prepare_box_attachments" in names) is (box_enabled and has_attachment)
    assert ("langbot_read_input_attachment" in names) is (granted and has_attachment)
    if not (granted and has_attachment):
        api.read_input_attachment.assert_not_awaited()
        api.read_input_attachment_content.assert_not_awaited()
        return
    prepared = assembly.tool_executor.prepare(
        ToolCallRequest.from_raw(
            {
                "id": "call-read",
                "function": {"name": "langbot_read_input_attachment", "arguments": '{"ref":"att-1"}'},
            }
        )
    )
    outcome = await assembly.tool_executor.execute(prepared)
    api.get_box_status.assert_not_awaited()
    api.open_box.assert_not_awaited()
    api.import_box_attachments.assert_not_awaited()
    api.read_input_attachment.assert_not_awaited()
    assert outcome.error is None and outcome.model_only_messages[0].content[0].image_base64 == payload
    api.read_input_attachment_content.assert_awaited_once_with(
        ref="att-1",
        mode="auto",
        offset=0,
        max_chars=8192,
        page_start=1,
        page_end=None,
    )
    assert payload not in outcome.message.content
    started, completed = api._results.get_nowait(), api._results.get_nowait()
    assert started.type.value == "tool.call.started" and completed.type.value == "tool.call.completed"
    assert payload not in json.dumps(completed.data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,entitled,granted,count,planned",
    [
        (False, False, True, 45, False),
        (False, True, True, 20, True),
        (True, True, True, 20, False),
        (True, True, True, 20, True),
        (False, False, False, 45, False),
        (False, False, True, 1, False),
    ],
)
async def test_attachment_pages_are_independent_of_box(enabled, entitled, granted, count, planned):
    from pkg.messages import MAX_ATTACHMENT_REFERENCE_CHARS

    items = [InputAttachment(ref=f"att-{i}", name="x" * 480) for i in range(count)]
    if count > 1:
        items[0].ref = "r" * 512 + "a"
        items[1].ref = "r" * 512 + "b"
        items[2].name = "\x01" * 512
        items[2].id = "\x02" * 512
        items[2].mime_type = "\x03" * 512
    paths = {item.ref: f"/workspace/inbox/{i}/source.txt" for i, item in enumerate(items)}
    plan = {"run_id": "test-run-id", "outbox": "/workspace/outbox/run", "inputs": paths}
    tools = [ToolResource(tool_name="exec")]
    api = FakeRunnerAPIProxy(models=[ModelResource(model_id="primary")], tools=tools)
    ctx = make_context(
        config={"model": {"primary": "primary"}, "box-enabled": enabled},
        resources=AgentResources(models=api.get_allowed_models(), tools=tools),
        input_attachments=items,
        runtime_metadata={"box_files": plan} if planned else {},
    )
    ctx.context.available_apis.box = entitled
    ctx.context.available_apis.input_attachments = granted
    ctx._api = api
    api.get_box_status = AsyncMock()
    api.import_box_attachments = AsyncMock()
    api.read_input_attachment_content = AsyncMock()
    api.open_box = AsyncMock()
    api._results = asyncio.Queue()
    api._run_id = ctx.run_id
    assembly = await AgentRunAssembler(api, ctx).assemble()
    messages = await assembly.hooks.prepare_model_turn([])
    page = json.loads(messages[-1].content[-1].text)
    names = [tool.name for tool in assembly.tools]
    paged = granted and count > 1
    assert names.count("list_input_attachments") == int(paged)
    assert ("next_offset" in page) is paged
    assert ("langbot_read_input_attachment" in names) is granted
    assert ("export_box_files" in names) is (enabled and entitled)
    if not paged:
        assert "more" not in page
        return
    executor = assembly.tool_executor
    seen = []
    while True:
        assert ("outbox" in page) is (enabled and planned)
        for item in page["attachments"]:
            seen.append(item["ref"])
            assert item.get("sandbox_path") == (paths[item["ref"]] if enabled and planned else None)
        if "next_offset" not in page:
            break
        assert page["next_offset"] == len(seen) < count
        request = ToolCallRequest.from_raw(
            {
                "id": str(len(seen)),
                "function": {
                    "name": "list_input_attachments",
                    "arguments": json.dumps({"next_offset": page["next_offset"]}),
                },
            }
        )
        outcome = await executor.execute(executor.prepare(request))
        assert not outcome.error and len(outcome.message.content) <= MAX_ATTACHMENT_REFERENCE_CHARS
        page = json.loads(outcome.message.content)
        assert outcome.event_result["count"] == len(page["attachments"]) > 0
    assert seen == [item.ref for item in items]
    for invalid in (-1, True, count, "1"):
        with pytest.raises(ValueError, match="offset"):
            await executor.local_tools["list_input_attachments"](invalid)
    api.get_box_status.assert_not_awaited()
    api.open_box.assert_not_awaited()
    api.import_box_attachments.assert_not_awaited()
    api.read_input_attachment_content.assert_not_awaited()


@pytest.mark.asyncio
async def test_oversized_ref_does_not_corrupt_offset_or_turn_into_a_partial_ref():
    from pkg.messages import MAX_ATTACHMENT_REFERENCE_CHARS
    from pkg.run_assembly import _attachment_pages

    items = [InputAttachment(ref="\x01" * 7000), InputAttachment(ref="att-2")]
    ctx = make_context(input_attachments=items)
    ctx.context.available_apis.input_attachments = True
    first, pager = _attachment_pages(ctx, None)
    assert len(first) <= MAX_ATTACHMENT_REFERENCE_CHARS
    page = json.loads(first)
    assert page["attachments"] == [{"ref_omitted": True}]
    assert page["next_offset"] == 1
    last = await pager.func(page["next_offset"])
    assert last["attachments"][0]["ref"] == "att-2"
    assert "next_offset" not in last


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "granted,enabled,uploads",
    [(False, True, False), (True, False, False), (True, True, False), (True, False, True), (True, True, True)],
)
@pytest.mark.parametrize("tool_name", [None, "echo", "exec"])
async def test_run_file_reader_requires_a_useful_authorized_source(granted, enabled, uploads, tool_name):
    tools = [ToolResource(tool_name=tool_name)] if tool_name else []
    api = FakeRunnerAPIProxy(models=[ModelResource(model_id="model-primary")], tools=tools)
    ctx = make_context(
        config={"model": {"primary": "model-primary"}, "box-enabled": enabled},
        resources=AgentResources(models=api.get_allowed_models(), tools=tools),
    )
    caps = ctx.context.available_apis
    caps.box = enabled
    caps.run_outputs = uploads
    caps.output_read = granted
    payload = "data:image/png;base64,cHJpdmF0ZQ=="
    api.read_run_file = AsyncMock(
        return_value=[{"type": "text", "text": "output"}, {"type": "image_base64", "image_base64": payload}]
    )
    api._results = asyncio.Queue()
    api._run_id = ctx.run_id
    assembly = await AgentRunAssembler(api, ctx).assemble()
    # Keep explicit reads and uploads without Box. A Box-only export requires an executable sandbox tool.
    available = granted and (uploads or not enabled or tool_name == "exec")
    assert ("langbot_read_run_file" in {tool.name for tool in assembly.tools}) is available
    assert ("langbot_read_run_file" in assembly.tool_executor.allowed_tools) is available
    prepared = assembly.tool_executor.prepare(
        ToolCallRequest.from_raw(
            {"id": "read-output", "function": {"name": "langbot_read_run_file", "arguments": '{"file_id":"file-1"}'}}
        )
    )
    outcome = await assembly.tool_executor.execute(prepared)
    if not available:
        assert outcome.error and "not authorized" in outcome.error
        api.read_run_file.assert_not_awaited()
        return
    assert outcome.error is None and outcome.model_only_messages[0].content[0].image_base64 == payload
    assert api.read_run_file.await_args.kwargs["file_id"] == "file-1"
    assert payload not in outcome.message.content
    started, completed = api._results.get_nowait(), api._results.get_nowait()
    assert started.type.value == "tool.call.started" and completed.type.value == "tool.call.completed"
    assert payload not in json.dumps(completed.data)


@pytest.mark.asyncio
async def test_assembler_builds_authorized_loop_inputs() -> None:
    api = FakeRunnerAPIProxy(
        models=[ModelResource(model_id="model-primary"), ModelResource(model_id="model-fallback")],
        tools=[ToolResource(tool_name="qa_plugin_echo")],
    )
    ctx = make_context(
        config={
            "model": {"primary": "model-primary", "fallbacks": ["model-missing", "model-fallback"]},
            "prompt": [{"role": "system", "content": "Static prompt"}],
            "remove-think": True,
            "max-tool-iterations": 7,
            "max-tool-result-chars": 32,
            "tool-execution-mode": "serial",
        },
        resources=AgentResources(
            models=[ModelResource(model_id="model-primary"), ModelResource(model_id="model-fallback")],
            tools=[ToolResource(tool_name="qa_plugin_echo")],
        ),
        input_text="hello",
        runtime_metadata={"streaming_supported": False},
    )

    assembly = await AgentRunAssembler(api, ctx).assemble()

    assert assembly.model_ids == ["model-primary", "model-fallback"]
    assert [tool.name for tool in assembly.tools] == ["qa_plugin_echo"]
    assert isinstance(assembly.tool_executor, LangBotToolExecutor)
    assert assembly.tool_executor.allowed_tools == {"qa_plugin_echo"}
    assert assembly.tool_executor.max_result_chars == 32
    assert isinstance(assembly.hooks, LangBotContextHooks)
    assert assembly.streaming is False
    assert assembly.max_tool_iterations == 7
    assert assembly.tool_execution_mode == "serial"
    assert assembly.model_adapter.remove_think is True
    messages = await assembly.hooks.prepare_model_turn([])
    assert [message.role for message in messages] == ["system", "user"]
    assert messages[-1].content == "hello"
    api.get_tool_detail.assert_awaited_once_with("qa_plugin_echo")


@pytest.mark.asyncio
async def test_assembler_disables_streaming_when_delivery_does_not_support_it() -> None:
    api = FakeRunnerAPIProxy(
        models=[ModelResource(model_id="model-primary")],
    )
    ctx = make_context(
        config={"model": {"primary": "model-primary", "fallbacks": []}},
        resources=AgentResources(models=[ModelResource(model_id="model-primary")]),
        runtime_metadata={"streaming_supported": True},
        delivery_supports_streaming=False,
    )

    assembly = await AgentRunAssembler(api, ctx).assemble()

    assert assembly.streaming is False


@pytest.mark.asyncio
async def test_assembler_raises_when_configured_models_are_not_authorized() -> None:
    api = FakeRunnerAPIProxy(models=[ModelResource(model_id="authorized-model")])
    api.get_tool_detail = AsyncMock()
    ctx = make_context(
        config={"model": {"primary": "unauthorized-model", "fallbacks": []}},
        resources=AgentResources(models=[ModelResource(model_id="authorized-model")]),
    )

    with pytest.raises(NoAuthorizedModelError):
        await AgentRunAssembler(api, ctx).assemble()

    api.get_tool_detail.assert_not_awaited()


def test_platform_action_tools_add_run_scoped_safety_guidance() -> None:
    ctx = make_context(
        resources=AgentResources(
            tools=[
                ToolResource(
                    tool_name="event_reply",
                    tool_type="platform",
                    description="Reply to the current event",
                )
            ]
        )
    )

    message = build_platform_tools_system_message(ctx)

    assert message is not None
    assert "event_reply" in message.content
    assert "targets frozen by LangBot" in message.content
    assert "never claim an action succeeded" in message.content


@pytest.mark.parametrize("automatic_reply", [False, True])
@pytest.mark.parametrize(
    "tool_name, tool_type",
    [("event_reply", "platform"), ("event_get_actor", "platform"), ("event_reply", "plugin"), (None, None)],
)
def test_explicit_reply_guidance_requires_manual_delivery_and_authorized_platform_tool(
    automatic_reply, tool_name, tool_type
):
    tools = [ToolResource(tool_name=tool_name, tool_type=tool_type)] if tool_name else []
    ctx = make_context(resources=AgentResources(tools=tools))
    ctx.delivery.automatic_reply = automatic_reply

    message = build_platform_tools_system_message(ctx)

    content = message.content if message else ""
    expected = not automatic_reply and tool_name == "event_reply" and tool_type == "platform"
    assert ("Your final output text will not be sent to the user in this run." in content) is expected
    assert ("To reply to the user, you must call `event_reply` with the reply text." in content) is expected
    assert ("You may omit `event_reply` only when no reply is needed" in content) is expected
    assert ("the event requires no response" in content) is expected
    assert ("replying is outside this processor's responsibilities" in content) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic_reply", [False, True])
@pytest.mark.parametrize("workspace_mode", [None, "direct", "progressive"])
async def test_assembler_includes_delivery_guidance_in_model_system_prompt(automatic_reply, workspace_mode):
    tools = [ToolResource(tool_name="event_reply", tool_type="platform")]
    api = FakeRunnerAPIProxy(models=[ModelResource(model_id="primary")], tools=tools)
    ctx = make_context(
        config={
            "model": {"primary": "primary"},
            "prompt": [{"role": "system", "content": "Be helpful."}],
            "workspace-direct-threshold": 0 if workspace_mode == "progressive" else 10,
        },
        resources=AgentResources(models=api.get_allowed_models(), tools=tools),
        input_text="hello",
    )
    # Workspace tools come from the operations LangBot selected for this run.
    ctx.resources = SimpleNamespace(
        **{name: getattr(ctx.resources, name) for name in ("models", "tools", "knowledge_bases", "skills")},
        workspace_operations=[{"id": "bot.list"}] if workspace_mode else [],
    )
    ctx.delivery.automatic_reply = automatic_reply

    assembly = await AgentRunAssembler(api, ctx).assemble()

    messages = await assembly.hooks.prepare_model_turn([])
    assert messages[0].role == "system"
    assert "Be helpful." in messages[0].content
    assert ("you must call `event_reply`" in messages[0].content) is not automatic_reply
    assert messages[-1].content == "hello"
    tool_names = {tool.name for tool in assembly.tools}
    assert "event_reply" in tool_names
    assert ("ws_bot__list" in tool_names) is (workspace_mode == "direct")
    assert ("workspace_call" in tool_names) is (workspace_mode == "progressive")
    assert ("follow progressive disclosure" in messages[0].content) is (workspace_mode == "progressive")


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled, entitled", [(False, True), (True, False), (False, False)])
async def test_sandbox_tools_require_both_config_and_box_capability(enabled, entitled):
    tools = [ToolResource(tool_name=name) for name in ["exec", "read", "write", "edit", "glob", "grep", "echo"]]
    api = FakeRunnerAPIProxy(models=[ModelResource(model_id="primary")], tools=tools)
    ctx = make_context(
        config={"model": {"primary": "primary"}, "box-enabled": enabled},
        resources=AgentResources(models=api.get_allowed_models(), tools=tools),
    )
    ctx.context.available_apis.box = entitled

    assembly = await AgentRunAssembler(api, ctx).assemble()

    assert [tool.name for tool in assembly.tools] == ["echo"]
    assert assembly.tool_executor.allowed_tools == {"echo"}
    api.get_tool_detail.assert_awaited_once_with("echo")


@pytest.mark.asyncio
async def test_build_llm_tools_uses_prefilled_schema_without_fetch() -> None:
    """Host-prefilled ToolResource.parameters avoid a get_tool_detail round-trip."""
    from unittest.mock import Mock

    from pkg.model_calling import build_llm_tools

    api = Mock()
    api.get_tool_detail = AsyncMock(side_effect=AssertionError("must not fetch when prefilled"))
    tool_resources = [
        ToolResource(
            tool_name="echo",
            description="Echo tool",
            parameters={"type": "object", "properties": {}},
        ),
    ]

    tools = await build_llm_tools(api, {"echo"}, tool_resources)

    assert [t.name for t in tools] == ["echo"]
    assert tools[0].parameters == {"type": "object", "properties": {}}
    api.get_tool_detail.assert_not_awaited()


@pytest.mark.asyncio
async def test_mixed_tool_schemas_keep_grants_order_and_empty_parameters():
    from pkg.model_calling import build_llm_tools

    api = FakeRunnerAPIProxy()
    tools = await build_llm_tools(
        api,
        {"alpha", "zulu"},
        [
            ToolResource(tool_name="zulu", description="Inline", parameters={}),
            ToolResource(tool_name="hidden", parameters={"type": "object"}),
        ],
    )
    api.get_tool_detail.assert_awaited_once_with("alpha")
    assert [tool.name for tool in tools] == ["alpha", "zulu"]
    assert tools[1].description == "Inline" and tools[1].parameters == {}


@pytest.mark.parametrize("mock", [True, False])
def test_platform_mock_guidance_is_scoped_to_debug_runs(mock):
    ctx = make_context(resources=AgentResources(tools=[ToolResource(tool_name="event_reply", tool_type="platform")]))
    ctx.delivery.platform_capabilities = {"debug_mock": mock}
    message = build_platform_tools_system_message(ctx)
    assert message is not None
    assert ("A successful mock result fully satisfies" in message.content) is mock
    assert "empty object schema" in message.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type",
    [
        "group.member_joined",
        "group.member_left",
        "friend.request_received",
        "feedback.received",
        "message.edited",
        "message.deleted",
        "message.reaction",
        "custom.probe",
    ],
)
async def test_event_data_reaches_model_context(event_type):
    api = FakeRunnerAPIProxy(models=[ModelResource(model_id="model-primary")])
    ctx = make_context(
        config={"model": {"primary": "model-primary"}},
        resources=AgentResources(models=[ModelResource(model_id="model-primary")]),
        input_text="Read probe",
    )
    ctx.event.event_type = event_type
    ctx.event.data = {"probe": "E2E-42", "nested": {"member_id": "member-1"}}
    assembly = await AgentRunAssembler(api, ctx).assemble()
    messages = await assembly.hooks.prepare_model_turn([])
    facts = messages[-2]
    assert facts.role == "user"
    assert event_type in facts.content
    assert '"probe": "E2E-42"' in facts.content
    assert '"member_id": "member-1"' in facts.content
    assert messages[-1].content == "Read probe"


@pytest.mark.asyncio
async def test_private_box_export_registers_then_explicitly_publishes_selected_file():
    from langbot_plugin.api.entities.builtin.runner.box import BoxFile

    from pkg.box import LocalAgentBox
    from tests.test_box import context

    ctx = context()
    ctx.delivery.automatic_reply = False
    ctx.context.available_apis.output_commit = True
    ctx.context.available_apis.output_reply = False
    files = [BoxFile(id=name, name=name, type="File", size=3) for name in ("draft", "report")]
    ctx.export_selected_box_files.return_value = files
    box = LocalAgentBox(ctx, None)
    box.prepare = AsyncMock()
    receipt = await box.export_files(["/out/draft", "/out/report"])
    assert receipt["status"] == "registered" and not box.file_ids
    assert "langbot_commit_run_files" in box._instructions()
    ctx.reply_files.assert_not_awaited()

    api = FakeRunnerAPIProxy(models=[ModelResource(model_id="model-primary")])
    ctx = make_context(
        config={"model": {"primary": "model-primary"}, "box-enabled": False},
        resources=AgentResources(models=[ModelResource(model_id="model-primary")]),
    )
    ctx.context.available_apis.run_outputs = True
    ctx.context.available_apis.box = False
    api.commit_run_files = AsyncMock(return_value=[files[1]])
    caps = ctx.context.available_apis
    if "output_commit" not in type(caps).model_fields:
        # A released SDK without the new grants must never offer publication.
        loop = await AgentRunAssembler(api, ctx).assemble()
        assert "langbot_commit_run_files" not in {tool.name for tool in loop.tools}
        return
    caps.output_commit = True
    caps.output_reply = False
    loop = await AgentRunAssembler(api, ctx).assemble()
    assert {"langbot_read_run_file", "langbot_commit_run_files"} <= {tool.name for tool in loop.tools}
    request = ToolCallRequest("publish", "langbot_commit_run_files", '{"file_ids":["report"]}')
    result = await loop.tool_executor.execute(loop.tool_executor.prepare(request))
    assert json.loads(result.message.content) == {"status": "published", "file_ids": ["report"]}
    api.commit_run_files.assert_awaited_once_with(["report"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,automatic", [(True, False), (False, False), (True, True)])
async def test_without_box_only_explicit_chat_can_send_registered_files(reply, automatic):
    api = FakeRunnerAPIProxy(
        models=[ModelResource(model_id="primary")],
        tools=[ToolResource(tool_name="event_reply", tool_type="platform", operations=["call"])],
    )
    ctx = make_context(
        config={"model": {"primary": "primary"}, "box-enabled": False},
        resources=AgentResources(models=api.get_allowed_models(), tools=api.get_allowed_tools()),
    )
    ctx.delivery.automatic_reply = automatic
    caps = ctx.context.available_apis
    caps.run_outputs = True
    caps.box = False
    supported = "output_reply" in type(caps).model_fields
    if supported:
        caps.output_reply = reply
        caps.output_commit = not reply
    api.reply_files = AsyncMock(return_value={"status": "delivered"})
    loop = await AgentRunAssembler(api, ctx).assemble()
    names = {tool.name for tool in loop.tools}
    assert ("langbot_reply_files" in names) == (supported and reply and not automatic)
    assert ("langbot_commit_run_files" in names) == (supported and not reply)
    if "langbot_reply_files" in names:
        request = ToolCallRequest("send", "langbot_reply_files", '{"file_ids":["report"]}')
        result = await loop.tool_executor.execute(loop.tool_executor.prepare(request))
        assert result.error is None
        api.reply_files.assert_awaited_once_with(["report"])
    else:
        api.reply_files.assert_not_awaited()
