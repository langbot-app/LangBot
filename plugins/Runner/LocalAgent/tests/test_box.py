from types import SimpleNamespace as SimpleContext
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import ContentElement
from langbot_plugin.api.entities.builtin.runner.box import BoxBinding, BoxFile, BoxSession, BoxStatus
from langbot_plugin.api.entities.builtin.runner.input import AgentInput, InputAttachment

from pkg.box import LocalAgentBox, resolve_reuse_key


def context():
    return SimpleContext(
        run_id="run-1",
        variables={"project": "demo"},
        config={},
        conversation=SimpleContext(
            launcher_type="group", launcher_id="room", sender_id="alice", bot_id="bot", conversation_id="conversation-1"
        ),
        actor=None,
        event=SimpleContext(event_id="event", event_type="message.received", data={}),
        delivery=SimpleContext(reply_target={}, automatic_reply=True),
        context=SimpleContext(available_apis=SimpleContext(box=True)),
        input=AgentInput(),
        bind_box=AsyncMock(),
        open_box=AsyncMock(return_value=BoxBinding(box_id="box", inbox="/in/run-1", outbox="/out/run-1")),
        import_box_attachments=AsyncMock(return_value=[]),
        export_box_files=AsyncMock(),
        export_selected_box_files=AsyncMock(return_value=[]),
        reply_files=AsyncMock(),
    )


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{global}", "global"),
        ("{launcher_type}_{launcher_id}", "group_room"),
        ("{sender_id}", "alice"),
        ("{bot_id}_{project}", "bot_demo"),
        ("{run_id}", "run-1"),
        ("{launcher_type}_{launcher_id}_{sender_id}", "group_room_alice"),
        ("{launcher_type}_{launcher_id}_{conversation_id}", "group_room_conversation-1"),
        ("{query_id}", "run-1"),
    ],
)
def test_reuse_template(template, expected):
    assert resolve_reuse_key(context(), template) == expected


@pytest.mark.parametrize("template", ["{missing}", "{sender_id.__class__}", "{sender_id!r}", "", "{"])
def test_invalid_template_is_not_silently_shared(template):
    with pytest.raises(ValueError):
        resolve_reuse_key(context(), template)


@pytest.mark.asyncio
async def test_zero_remaining_still_attempts_reuse_and_imports_explicitly():
    ctx = context()
    ctx.input.attachments = [InputAttachment(ref="attachment-0", name="input.txt")]
    ctx.import_box_attachments.return_value = [
        BoxFile(
            id="attachment-0",
            name="input.txt",
            type="File",
            size=3,
            path="/in/run-1/input.txt",
        )
    ]
    api = SimpleContext(
        get_allowed_tools=lambda: [SimpleContext(tool_name="exec")],
        get_box_status=AsyncMock(return_value=BoxStatus(enabled=True, available=True, remaining=0)),
        acquire_box=AsyncMock(return_value=BoxSession(id="box", status="ready")),
    )
    box = LocalAgentBox(ctx, api)
    assert box.needed({"exec"})
    receipt = await box.prepare_attachments()
    ctx.open_box.assert_awaited_once_with("group_room")
    api.acquire_box.assert_not_awaited()
    ctx.bind_box.assert_not_awaited()
    assert ctx.input.attachments[0].path == "/in/run-1/input.txt"
    assert "/out/run-1/" in receipt["sandbox_instructions"]
    ctx.reply_files.assert_not_called()


@pytest.mark.asyncio
async def test_attachment_import_failure_does_not_abort_preparation():
    # Telemetry LANG-924: "BoxValidationError: Failed to import input attachment att-1"
    # used to fail the whole run (mostly WeCom Bot media that Core could not read).
    ctx = context()
    ctx.input.attachments = [InputAttachment(ref="att-1", name="photo.png")]
    ctx.input.contents = [ContentElement.from_image_url("https://example.invalid/photo.png")]
    ctx.import_box_attachments.side_effect = RuntimeError(
        "ActionCallError: BoxValidationError: Failed to import input attachment att-1"
    )
    api = SimpleContext(
        get_allowed_tools=lambda: [SimpleContext(tool_name="exec")],
        get_box_status=AsyncMock(return_value=BoxStatus(enabled=True, available=True, remaining=1)),
        acquire_box=AsyncMock(return_value=BoxSession(id="box", status="ready")),
    )
    box = LocalAgentBox(ctx, api)
    receipt = await box.prepare_attachments()
    assert box.binding is not None
    assert ctx.input.attachments[0].path is None
    # The original media stays in the model input and the model is told why.
    assert ctx.input.contents[0].type == "image_url"
    assert "sandbox_attachments" not in receipt
    assert "could not be copied into the sandbox" in receipt["sandbox_import_error"]
    assert "att-1" in receipt["sandbox_import_error"]
    await box.prepare()
    ctx.import_box_attachments.assert_awaited_once()

    ctx.import_box_attachments.side_effect = None
    ctx.import_box_attachments.return_value = [
        BoxFile(id="att-1", name="photo.png", type="Image", size=1, path="/in/retry.png")
    ]
    retry = await box.prepare_attachments()
    assert "sandbox_import_error" not in retry
    assert retry["sandbox_attachments"] == [{"ref": "att-1", "path": "/in/retry.png"}]
    assert await box.prepare_attachments() == retry
    assert ctx.import_box_attachments.await_count == 2
    ctx.open_box.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic_reply,output_reply", [(True, None), (False, None), (True, False), (False, True)])
async def test_completion_returns_files_for_pipeline_or_explicitly_replies(automatic_reply, output_reply):
    ctx = context()
    if output_reply is not None:
        ctx.context.available_apis.output_reply = output_reply
    ctx.delivery.automatic_reply = automatic_reply
    ctx.export_selected_box_files.return_value = [BoxFile(id="file", name="a.txt", type="File", size=1)]
    box = LocalAgentBox(ctx, None)
    box.prepare = AsyncMock()
    box.binding = ctx.open_box.return_value
    assert (await box.export_files(["/workspace/a.txt"]))["status"] == "accepted"
    assert box.file_ids == (["file"] if automatic_reply else [])
    ctx.export_selected_box_files.assert_awaited_once_with(["/workspace/a.txt"])
    if automatic_reply:
        ctx.reply_files.assert_not_called()
    else:
        ctx.reply_files.assert_awaited_once_with(["file"])


def test_disabled_box_never_prepares():
    ctx = context()
    ctx.config["box-enabled"] = False
    box = LocalAgentBox(ctx, SimpleContext())
    assert not box.needed({"exec"})


@pytest.mark.asyncio
async def test_legacy_box_local_mounts_fails_explicitly():
    ctx = context()
    ctx.config["box-local-mounts"] = "dataset-a, dataset-b"
    api = SimpleContext(
        get_allowed_tools=lambda: [SimpleContext(tool_name="exec")],
        get_box_status=AsyncMock(return_value=BoxStatus(enabled=True, available=True, remaining=1)),
        acquire_box=AsyncMock(return_value=BoxSession(id="box", status="ready")),
    )
    box = LocalAgentBox(ctx, api)
    with pytest.raises(RuntimeError, match="box-local-mounts.*no longer supported"):
        await box.prepare()
    api.acquire_box.assert_not_awaited()
