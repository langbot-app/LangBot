"""Remote Runner transfers use only authorized refs and result bytes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from langbot_plugin.api.agent_tools import remote_outputs
from langbot_plugin.api.entities.builtin.runner import RunnerResult
from langbot_plugin.api.entities.builtin.runner.input import (
    InputAttachment,
    InputAttachmentData,
)


def context(*, automatic=True, capability=True):
    return SimpleNamespace(
        run_id="run",
        context=SimpleNamespace(
            available_apis=SimpleNamespace(
                run_outputs=capability, input_attachments=capability
            )
        ),
        input=SimpleNamespace(attachments=[]),
        api=SimpleNamespace(
            register_run_output=AsyncMock(return_value=SimpleNamespace(id="id-1"))
        ),
        read_input_attachment=AsyncMock(),
        resources=SimpleNamespace(tools=[]),
        delivery=SimpleNamespace(automatic_reply=automatic, reply_target={}),
        reply_files=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_only_read_run_inputs_and_retain_distinct_refs():
    ctx = context()
    ctx.input.attachments = [
        InputAttachment(ref="att-1", name="same.txt"),
        InputAttachment(ref="att-2", name="same.txt"),
        InputAttachment(url="https://example.test/document"),
    ]
    ctx.read_input_attachment.side_effect = [
        InputAttachmentData(ref=ref, data=value)
        for ref, value in (("att-1", b"one"), ("att-2", b"two"))
    ]
    files = [item async for item in remote_outputs.iter_remote_inputs(ctx)]
    assert [(item.ref, item.name, item.content) for item in files] == [
        ("att-1", "same.txt", b"one"),
        ("att-2", "same.txt", b"two"),
    ]
    assert ctx.read_input_attachment.await_count == 2
    ctx.context.available_apis.input_attachments = False
    assert not [item async for item in remote_outputs.iter_remote_inputs(ctx)]
    assert ctx.read_input_attachment.await_count == 2


@pytest.mark.asyncio
async def test_replayed_result_delivers_once_and_conflict_is_rejected():
    ctx = context()
    outputs = remote_outputs.RemoteOutputs.for_run(ctx)
    for _ in range(2):
        assert (
            await outputs.add(
                "summary.csv", b"3", mime_type="text/csv", source_id="file-A"
            )
            == "id-1"
        )
    ctx.api.register_run_output.assert_awaited_once()
    with pytest.raises(ValueError, match="changed"):
        await outputs.add("summary.csv", b"4", mime_type="text/csv", source_id="file-A")

    async def success():
        from langbot_plugin.api.entities.builtin.provider.message import Message

        yield RunnerResult.message_completed(
            ctx.run_id, Message(role="assistant", content="Ready"), sequence=2
        )
        yield RunnerResult.state_updated(
            ctx.run_id,
            scope="conversation",
            key="session",
            value="conversation",
            sequence=3,
        )
        yield RunnerResult.run_completed(ctx.run_id, sequence=4)

    frames = [frame async for frame in outputs.finish(ctx, success())]
    assert [frame.type for frame in frames] == [
        "message.completed",
        "state.updated",
        "run.completed",
    ]
    assert frames[0].data["file_ids"] == ["id-1"]
    assert remote_outputs.RemoteOutputs.for_run(ctx, enabled=False) is None
    assert remote_outputs.RemoteOutputs.for_run(context(automatic=False)) is None
    assert remote_outputs.RemoteOutputs.for_run(context(capability=False)) is None


@pytest.mark.asyncio
async def test_bounded_response_with_and_without_length(monkeypatch):
    monkeypatch.setattr(remote_outputs, "MAX_FILE_BYTES", 4)
    request = httpx.Request("GET", "https://upstream.test/files/id")
    assert (
        await remote_outputs.read_output_bytes(
            httpx.Response(200, request=request, content=b"1234")
        )
        == b"1234"
    )
    with pytest.raises(ValueError, match="identity"):
        await remote_outputs.read_output_bytes(
            httpx.Response(200, request=request, headers={"Content-Encoding": "gzip"})
        )
    for supplied_length in ("3", "5"):
        with pytest.raises(ValueError, match="10 MiB"):
            await remote_outputs.read_output_bytes(
                httpx.Response(
                    200,
                    request=request,
                    headers={"Content-Length": supplied_length},
                    content=b"12345",
                )
            )
    with pytest.raises(ValueError, match="HTTP 302"):
        await remote_outputs.read_output_bytes(
            httpx.Response(
                302, request=request, headers={"Location": "https://other.test/"}
            )
        )


@pytest.mark.asyncio
async def test_gateway_submits_only_bytes_for_the_authorized_run():
    ctx = context()
    ctx.context.available_apis.box = False
    ctx.context.available_apis.history_page = False
    ctx.resources.knowledge_bases = []
    ctx.resources.mcp_servers = []
    ctx.resources = SimpleNamespace(**vars(ctx.resources), skills=[])
    outputs = remote_outputs.RemoteOutputs.for_run(ctx)
    tools = remote_outputs.RemoteOutputTools(ctx.api, ctx, outputs)
    fields = {
        "filename": "report.csv",
        "mime_type": "text/csv",
        "content_base64": "NDI=",
        "upload_id": "file-1",
    }
    assert await tools.call_tool("deliver_output_bytes", fields) == {
        "selected": "report.csv"
    }
    assert await tools.call_tool("deliver_output_bytes", fields) == {
        "selected": "report.csv"
    }
    ctx.api.register_run_output.assert_awaited_once()
    assert ctx.api.register_run_output.await_args.args == ("report.csv", b"42")
    assert ctx.reply_files.await_count == 0
    with pytest.raises(ValueError):
        await tools.call_tool(
            "deliver_output_bytes",
            {**fields, "content_base64": "https://example.com/wrong"},
        )
    denied = remote_outputs.RemoteOutputTools(ctx.api, ctx, None)
    with pytest.raises(ValueError, match="Unknown LangBot"):
        await denied.call_tool("deliver_output_bytes", fields)
    assert not any(
        item["name"] == "deliver_output_bytes" for item in denied.mcp_tools()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["success", "failed", "cancelled"])
async def test_first_terminal_frame_ends_file_delivery(first):
    ctx = context(automatic=False)
    ctx.delivery.reply_target = {"target_id": "original"}
    ctx.resources.tools = [
        SimpleNamespace(tool_name="event_reply", operations=["call"])
    ]
    outputs = remote_outputs.RemoteOutputs.for_run(ctx)
    await outputs.add("once.csv", b"42", mime_type="text/csv", source_id="selected")

    async def events():
        if first == "failed":
            yield RunnerResult.run_failed(ctx.run_id, error="failed")
        elif first == "cancelled":
            yield RunnerResult.run_cancelled(ctx.run_id)
        else:
            yield RunnerResult.run_completed(ctx.run_id)
        yield RunnerResult.run_completed(ctx.run_id)

    frames = [frame async for frame in outputs.finish(ctx, events())]
    assert len(frames) == 1
    assert ctx.reply_files.await_count == (1 if first == "success" else 0)
    with pytest.raises(ValueError, match="ended"):
        await outputs.add("late.csv", b"17", mime_type="text/csv", source_id="late")


def _inputs(sizes, *, batches=True):
    ctx = context()
    ctx.context.available_apis.input_attachment_batches = batches
    ctx.input.attachments = [
        InputAttachment(ref=ref, size=size, name="same.txt")
        for ref, size in sizes.items()
    ]

    def read(ref):
        return InputAttachmentData(ref=ref, data=b"x" * (sizes[ref] or 0))

    ctx.api.read_input_attachments = AsyncMock(
        side_effect=lambda refs: [read(ref) for ref in refs]
    )
    ctx.read_input_attachment.side_effect = lambda item: read(item.ref)
    return ctx


async def test_remote_batches_keep_host_order_and_split_on_size_and_unknowns(
    monkeypatch,
):
    monkeypatch.setattr(remote_outputs, "MAX_INPUT_BATCH_BYTES", 4)
    ctx = _inputs(
        {"a": 1, "b": 3, "skip": 1, "c": 2, "d": 1, "e": None, "f": 0, "g": 5}
    )
    selected = [x for x in reversed(ctx.input.attachments) if x.ref != "skip"]
    result = [
        f
        async for f in remote_outputs.iter_remote_inputs(
            ctx, attachments=selected, batch=True
        )
    ]
    assert [(f.ref, len(f.content)) for f in result] == [
        ("a", 1),
        ("b", 3),
        ("c", 2),
        ("d", 1),
        ("e", 0),
        ("f", 0),
        ("g", 5),
    ]
    assert [c.args[0] for c in ctx.api.read_input_attachments.await_args_list] == [
        ["a", "b"],
        ["c", "d"],
    ]
    assert [c.args[0].ref for c in ctx.read_input_attachment.await_args_list] == [
        "e",
        "f",
        "g",
    ]


@pytest.mark.parametrize("opt_in,enabled", [(False, True), (True, False)])
async def test_single_reads_stay_lazy_unless_runner_and_host_opt_in(opt_in, enabled):
    ctx = _inputs({"a": 1, "b": 1}, batches=enabled)
    files = remote_outputs.iter_remote_inputs(ctx, batch=opt_in)
    assert (await anext(files)).ref == "a"
    await files.aclose()
    ctx.api.read_input_attachments.assert_not_called()
    ctx.read_input_attachment.assert_awaited_once_with(ctx.input.attachments[0])


async def test_remote_batches_do_not_prefetch_or_replay_after_revocation(monkeypatch):
    monkeypatch.setattr(remote_outputs, "MAX_INPUT_BATCH_BYTES", 2)
    ctx = _inputs({"a": 1, "b": 1, "c": 1, "d": 1})
    files = remote_outputs.iter_remote_inputs(ctx, batch=True)
    assert (await anext(files)).ref == "a"
    assert (await anext(files)).ref == "b"
    ctx.api.read_input_attachments.assert_awaited_once_with(["a", "b"])
    ctx.api.read_input_attachments.side_effect = PermissionError("revoked")
    with pytest.raises(PermissionError, match="revoked"):
        await anext(files)
    assert ctx.api.read_input_attachments.await_count == 2
    ctx.read_input_attachment.assert_not_called()


async def test_remote_batches_stop_at_run_limit_before_next_rpc():
    chunk = b"x" * (10 * 1024 * 1024)
    ctx = _inputs({str(i): len(chunk) for i in range(5)} | {"a": 1, "b": 1})
    ctx.read_input_attachment.side_effect = lambda item: InputAttachmentData(
        ref=item.ref, data=chunk
    )
    files = remote_outputs.iter_remote_inputs(ctx, batch=True)
    for i in range(5):
        assert (await anext(files)).ref == str(i)
    with pytest.raises(ValueError, match="run byte limit"):
        await anext(files)
    ctx.api.read_input_attachments.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["ok", "failed", "cancelled", "unconfirmed", "revoked"]
)
async def test_remote_publication_requires_opt_in_selection_and_completion(outcome):
    ctx = context(automatic=False)
    caps = ctx.context.available_apis
    caps.output_commit = True
    caps.output_reply = False
    ctx.commit_run_files = AsyncMock(return_value=[SimpleNamespace(id="id-1")])
    assert remote_outputs.RemoteOutputs.for_run(ctx) is None
    outputs = remote_outputs.RemoteOutputs.for_run(
        ctx, publication_names={"report.txt"}
    )
    with pytest.raises(ValueError, match="not selected"):
        await outputs.add(
            "draft.txt", b"draft", mime_type="text/plain", source_id="draft"
        )
    ctx.api.register_run_output.assert_not_awaited()
    await outputs.add("report.txt", b"ok", mime_type="text/plain", source_id="report")
    if outcome == "unconfirmed":
        ctx.commit_run_files.side_effect = TimeoutError("private")
    if outcome == "revoked":
        caps.output_commit = False

    async def events():
        if outcome in {"failed", "cancelled"}:
            yield RunnerResult(type="run." + outcome, run_id=ctx.run_id, data={})
        else:
            yield RunnerResult.run_completed(ctx.run_id)

    frames = [frame async for frame in outputs.finish(ctx, events())]
    ctx.reply_files.assert_not_awaited()
    if outcome in {"ok", "unconfirmed"}:
        ctx.commit_run_files.assert_awaited_once_with(["id-1"])
    else:
        ctx.commit_run_files.assert_not_awaited()
    if outcome in {"unconfirmed", "revoked"}:
        assert frames[-1].type == "run.failed" and "private" not in str(frames[-1].data)
        assert frames[-1].data["code"] == "runner.output_publication_unconfirmed"
    else:
        assert frames[-1].type == (
            "run.completed" if outcome == "ok" else "run." + outcome
        )
