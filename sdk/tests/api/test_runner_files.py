"""Third-party Runner file exchange through the public invocation entry point."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot_plugin.api.agent_tools.run_files import local_outputs, remote_outputs
from langbot_plugin.api.definition.components.runner import Runner, RunnerResult
from langbot_plugin.api.entities.builtin.provider.message import (
    ContentElement,
    Message,
    MessageChunk,
)
from langbot_plugin.api.entities.builtin.runner import RunnerContext, RunFile
from langbot_plugin.api.entities.builtin.runner.input import InputAttachmentData
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.entities.io.errors import ActionCallError


def invocation(run, *, channel="chat", refs=()):
    ctx = RunnerContext.model_validate(
        {
            "run_id": "run",
            "trigger": {"type": "message.received"},
            "event": {
                "event_id": "event",
                "event_type": "message.received",
                "source": "test",
            },
            "input": {
                "attachments": [{"ref": ref, "name": "orders.csv"} for ref in refs],
            },
            "delivery": {
                "surface": "test",
                "automatic_reply": channel == "chat",
                "reply_target": {"target_id": "here"} if channel != "private" else None,
            },
            "context": {
                "available_apis": {
                    "input_attachments": True,
                    "run_outputs": True,
                    "output_reply": channel != "private",
                    "output_commit": channel == "private",
                }
            },
            "resources": {
                "tools": [{"tool_name": "event_reply", "tool_type": "platform"}]
            },
            "runtime": {},
        }
    )
    file = RunFile(id="f1", name="sum.csv", type="file", size=2)
    api = SimpleNamespace(
        read_input_attachment=AsyncMock(
            side_effect=lambda ref: InputAttachmentData(
                ref=ref, data=ref.encode(), mime_type="text/csv"
            )
        ),
        register_run_output=AsyncMock(return_value=file),
        reply_files=AsyncMock(),
        commit_run_files=AsyncMock(return_value=[file]),
    )
    runner = Runner()
    runner.get_run_api = Mock(return_value=api)
    runner.run = run
    return runner, ctx, api


async def collect(runner, ctx):
    return [frame async for frame in runner.invoke(ctx)]


async def test_chat_reads_lazily_and_emits_terminal_message_once_with_files():
    observed = []

    async def run(ctx):
        async for f in ctx.files.inputs():
            observed.append((f.ref, f.name, f.mime_type, f.content))
            assert api.read_input_attachment.await_count == len(observed)
        for _ in range(2):
            await ctx.files.add("sum.csv", b"42", mime_type="text/csv")
        yield RunnerResult.run_completed(
            ctx.run_id,
            Message(role="assistant", content="Ready"),
            usage={"total_tokens": 5},
            sequence=7,
        )

    runner, ctx, api = invocation(run, refs=["a", "b"])
    frames = await collect(runner, ctx)
    assert observed == [
        (ref, "orders.csv", "text/csv", ref.encode()) for ref in ("a", "b")
    ]
    api.register_run_output.assert_awaited_once()
    assert api.register_run_output.await_args.args == ("sum.csv", b"42")
    assert [(f.type, f.sequence) for f in frames] == [
        ("message.completed", 7),
        ("run.completed", 8),
    ]
    assert frames[0].data["file_ids"] == ["f1"]
    assert frames[0].data["message"]["content"] == "Ready"
    assert "message" not in frames[-1].data
    assert frames[-1].usage.total_tokens == 5
    api.reply_files.assert_not_awaited()
    api.commit_run_files.assert_not_awaited()


@pytest.mark.parametrize("channel", ["private", "agent", "chat"])
async def test_coroutine_success_routes_only_selected_files(channel):
    handles = []

    async def run(ctx):
        handles.append(ctx.files)
        await ctx.files.add("sum.csv", b"42", source_id="stable")
        api.reply_files.assert_not_awaited()
        api.commit_run_files.assert_not_awaited()

    runner, ctx, api = invocation(run, channel=channel)
    frames = await collect(runner, ctx)
    assert frames[-1].type == "run.completed"
    assert [f.data["file_ids"] for f in frames[:-1]] == (
        [["f1"]] if channel == "chat" else []
    )
    assert api.reply_files.await_count == int(channel == "agent")
    assert api.commit_run_files.await_count == int(channel == "private")
    with pytest.raises(RuntimeError, match="ended"):
        await handles[0].add("sum.csv", b"42")
    with pytest.raises(RuntimeError, match="active"):
        _ = ctx.files


@pytest.mark.parametrize(
    "outcome", ["failed", "cancelled", "bad-id", "cleanup", "changed"]
)
async def test_no_reply_on_invalid_or_unsuccessful_execution(outcome):
    async def run(ctx):
        await ctx.files.add("sum.csv", b"42")
        if outcome == "failed":
            yield RunnerResult.run_failed(ctx.run_id, "failed")
        elif outcome == "cancelled":
            yield RunnerResult.run_cancelled(ctx.run_id)
        elif outcome == "bad-id":
            yield RunnerResult.run_completed("different-run")
        elif outcome == "changed":
            await ctx.files.add("sum.csv", b"12")
        else:
            try:
                yield RunnerResult.run_completed(ctx.run_id)
            finally:
                raise ValueError("cleanup failure")

    runner, ctx, api = invocation(run, channel="agent")
    if outcome in {"failed", "cancelled"}:
        frames = await collect(runner, ctx)
        assert [f.type for f in frames] == ["run." + outcome]
    else:
        with pytest.raises(
            ValueError, match="different invocation|cleanup failure|changed"
        ):
            await collect(runner, ctx)
    api.register_run_output.assert_awaited_once()
    api.reply_files.assert_not_awaited()
    api.commit_run_files.assert_not_awaited()


async def test_closing_an_active_invocation_never_delivers_selected_files():
    async def run(ctx):
        await ctx.files.add("sum.csv", b"42")
        yield RunnerResult.run_progress(ctx.run_id, stage="working")
        await asyncio.Event().wait()

    runner, ctx, api = invocation(run, channel="private")
    stream = runner.invoke(ctx)
    assert (await anext(stream)).type == "run.progress"
    await stream.aclose()
    api.commit_run_files.assert_not_awaited()
    api.reply_files.assert_not_awaited()


@pytest.mark.parametrize("channel", ["agent", "private"])
async def test_unconfirmed_selection_is_terminal_and_never_falls_back(channel):
    async def run(ctx):
        await ctx.files.add("sum.csv", b"42")

    runner, ctx, api = invocation(run, channel=channel)
    api.commit_run_files.return_value = []
    api.reply_files.side_effect = TimeoutError()
    frames = await collect(runner, ctx)
    assert [f.type for f in frames] == ["run.failed"]
    assert frames[0].data["code"].endswith("_unconfirmed")
    assert not frames[0].data["retryable"]
    assert api.reply_files.await_count == int(channel == "agent")
    assert api.commit_run_files.await_count == int(channel == "private")


@pytest.mark.parametrize("channel", ["agent", "private", "chat"])
async def test_box_cannot_grant_missing_delivery_capability(channel):
    async def run(ctx):
        await ctx.files.add("sum.csv", b"42")

    runner, ctx, api = invocation(run, channel=channel)
    caps = ctx.context.available_apis
    caps.box = True
    caps.output_commit = caps.output_reply = False
    with pytest.raises(PermissionError):
        await collect(runner, ctx)
    api.register_run_output.assert_not_awaited()
    api.commit_run_files.assert_not_awaited()
    api.reply_files.assert_not_awaited()


async def test_missing_input_never_silently_becomes_a_partial_report():
    async def run(ctx):
        rows = [item.content async for item in ctx.files.inputs()]
        await ctx.files.add("sum.csv", b"".join(rows))

    runner, ctx, api = invocation(run, refs=["a", "b", "c"])
    api.read_input_attachment.side_effect = [
        InputAttachmentData(ref="a", data=b"a"),
        PermissionError("revoked"),
    ]
    with pytest.raises(PermissionError, match="revoked"):
        await collect(runner, ctx)
    assert api.read_input_attachment.await_count == 2
    api.register_run_output.assert_not_awaited()


async def test_registration_failure_cannot_yield_an_incomplete_success():
    async def run(ctx):
        await ctx.files.add("sum.csv", b"42")
        with pytest.raises(TimeoutError):
            await ctx.files.add("other.csv", b"3")

    runner, ctx, api = invocation(run, channel="agent")
    api.register_run_output.side_effect = [
        api.register_run_output.return_value,
        TimeoutError(),
    ]
    frames = await collect(runner, ctx)
    assert [f.type for f in frames] == ["run.failed"]
    assert frames[0].data["code"] == "runner.output_registration_failed"
    api.reply_files.assert_not_awaited()


async def test_reading_inputs_does_not_take_over_explicit_delivery():
    async def run(ctx):
        assert [f.ref async for f in ctx.files.inputs()] == ["ref"]
        file = await ctx.register_run_output(
            "sum.csv", b"42", mime_type="text/csv", upload_id="stable"
        )
        await ctx.reply_files([file.id])

    runner, ctx, api = invocation(run, channel="agent", refs=["ref"])
    assert [f.type for f in await collect(runner, ctx)] == ["run.completed"]
    api.reply_files.assert_awaited_once_with(["f1"])


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "rpc", "invalid"])
async def test_pending_success_never_escapes_a_failed_or_cancelled_selection(outcome):
    async def run(ctx):
        await ctx.files.add("sum.csv", b"42")
        yield RunnerResult.message_completed(
            ctx.run_id, Message(role="assistant", content="Done")
        )
        yield RunnerResult.state_updated(ctx.run_id, "key", "value", "conversation")
        if outcome == "failed":
            yield RunnerResult.run_failed(ctx.run_id, "stopped")
        elif outcome == "cancelled":
            yield RunnerResult.run_cancelled(ctx.run_id)
        elif outcome == "rpc":
            api.register_run_output.side_effect = TimeoutError()
            with pytest.raises(TimeoutError):
                await ctx.files.add("extra.csv", b"12")
        else:
            with pytest.raises(ValueError, match="changed"):
                await ctx.files.add("sum.csv", b"13")

    runner, ctx, api = invocation(run)
    frames = await collect(runner, ctx)
    terminal = "run.cancelled" if outcome == "cancelled" else "run.failed"
    assert [f.type for f in frames] == ["state.updated", terminal]
    assert not any(f.data.get("file_ids") for f in frames)
    api.reply_files.assert_not_awaited()


async def test_initial_deltas_are_kept_when_files_are_only_selected_at_the_end():
    async def run(ctx):
        yield RunnerResult.message_delta(
            ctx.run_id, MessageChunk(role="assistant", content="Part ")
        )
        yield RunnerResult.message_delta(
            ctx.run_id,
            MessageChunk(
                role="assistant",
                content=[
                    ContentElement.from_text("two"),
                    ContentElement.from_file_base64("aGk=", "a"),
                ],
            ),
        )
        await ctx.files.add("sum.csv", b"42")

    runner, ctx, _ = invocation(run)
    frames = await collect(runner, ctx)
    assert [f.type for f in frames] == [
        "message.delta",
        "message.delta",
        "message.completed",
        "run.completed",
    ]
    assert frames[2].data["message"]["content"] == "Part two"
    assert frames[2].data["file_ids"] == ["f1"]


async def test_input_only_helper_does_not_rewrite_manual_chat_frames():
    events = [
        RunnerResult.message_delta(
            "run",
            MessageChunk(role="assistant", content=[ContentElement.from_text("done")]),
        ),
        RunnerResult.message_completed(
            "run", Message(role="assistant", content="done"), file_ids=["selected"]
        ),
        RunnerResult.run_completed("run"),
    ]

    async def run(ctx):
        assert [f.content async for f in ctx.files.inputs()] == [b"ref"]
        for event in events:
            yield event

    runner, ctx, api = invocation(run, refs=["ref"])
    assert await collect(runner, ctx) == events
    api.register_run_output.assert_not_awaited()
    api.reply_files.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["denied", "unconfirmed"])
async def test_host_receipt_reaches_runner_through_the_real_proxy(outcome):
    async def run(ctx):
        await ctx.files.add("sum.csv", b"42")

    _, ctx, _ = invocation(run, channel="agent")
    actions = []

    async def call_action(action, data, timeout, **options):
        actions.append(action)
        assert data["run_id"] == ctx.run_id
        if action == Action.REGISTER_RUN_OUTPUT:
            return {"file": {"id": "f1", "name": "sum.csv", "size": 2, "type": "file"}}
        assert action == Action.CALL_PLATFORM_API and data["file_ids"] == ["f1"]
        raise ActionCallError(
            "Host reply failed",
            {
                "error": {
                    "code": f"file_delivery_{outcome}",
                    "message": "Private policy details",
                    "retryable": False,
                }
            },
        )

    runner = Runner()
    runner.run = run
    runner.bind_runtime(plugin_runtime_handler=SimpleNamespace(call_action=call_action))
    (terminal,) = await collect(runner, ctx)
    assert terminal.type == "run.failed"
    assert terminal.data["code"] == f"runner.output_delivery_{outcome}"
    assert terminal.data["retryable"] is False
    assert "Private policy details" not in terminal.data["error"]
    assert actions == [Action.REGISTER_RUN_OUTPUT, Action.CALL_PLATFORM_API]


@pytest.mark.parametrize("channel", ["chat", "agent", "private"])
async def test_provider_and_explicit_bytes_share_a_single_terminal_selection(channel):
    async def run(ctx):
        # The provider can start streaming before it learns there are any files.
        yield RunnerResult.message_delta(
            ctx.run_id, MessageChunk(role="assistant", content="Ready")
        )
        source = remote_outputs(
            ctx, publication_names={"report.csv"}, error_prefix="provider"
        )
        assert source is not None
        await source.add("report.csv", b"1", mime_type="text/csv", source_id="record")
        await source.add("report.csv", b"1", mime_type="text/csv", source_id="record")
        await ctx.files.add("notes.txt", b"notes")
        assert source.file_ids == ["one", "two"]
        with pytest.raises(RuntimeError, match="owns delivery"):
            source.finish(ctx, None)
        api.reply_files.assert_not_awaited()
        api.commit_run_files.assert_not_awaited()
        yield RunnerResult.run_completed(ctx.run_id)

    runner, ctx, api = invocation(run, channel=channel)
    handles = [SimpleNamespace(id="one"), SimpleNamespace(id="two")]
    api.register_run_output.side_effect = handles
    api.commit_run_files.return_value = handles
    frames = await collect(runner, ctx)
    assert frames[-1].type == "run.completed"
    assert api.register_run_output.await_count == 2
    assert [f.data["file_ids"] for f in frames if f.data.get("file_ids")] == (
        [["one", "two"]] if channel == "chat" else []
    )
    for name, endpoint in (
        ("agent", api.reply_files),
        ("private", api.commit_run_files),
    ):
        if channel == name:
            endpoint.assert_awaited_once_with(["one", "two"])
        else:
            endpoint.assert_not_awaited()


async def test_retained_remote_source_cannot_reach_a_reused_context():
    old = []

    async def run(ctx):
        if not old:
            old.append(remote_outputs(ctx))
            raise RuntimeError("upstream stopped")
        with pytest.raises(ValueError, match="ended"):
            await old[0].add(
                "late.csv", b"late", mime_type="text/csv", source_id="late"
            )

    runner, ctx, api = invocation(run, channel="agent")
    with pytest.raises(RuntimeError, match="upstream stopped"):
        await collect(runner, ctx)
    assert (await collect(runner, ctx))[-1].type == "run.completed"
    api.register_run_output.assert_not_awaited()
    api.reply_files.assert_not_awaited()


async def test_local_directory_is_closed_before_delivery_and_denial_keeps_the_provider_prefix(
    tmp_path,
):
    from langbot_plugin.api.entities.builtin.runner import (
        AgentAPIError,
        AgentAPIException,
    )

    async def run(ctx):
        async with local_outputs(ctx, tmp_path, error_prefix="coding") as source:
            (source.path / "report.csv").write_bytes(b"42")
            await source.register(ctx.api, ctx.run_id, "report.csv")
            yield RunnerResult.run_completed(ctx.run_id)

    runner, ctx, api = invocation(run, channel="agent")

    async def refuse(ids):
        assert ids == ["f1"] and not list(tmp_path.iterdir())
        raise AgentAPIException(
            AgentAPIError(code="file_delivery_denied", message="policy")
        )

    api.reply_files.side_effect = refuse
    (terminal,) = await collect(runner, ctx)
    assert terminal.type == "run.failed"
    assert terminal.data["code"] == "coding.output_delivery_denied"
    api.reply_files.assert_awaited_once()


async def test_private_provider_needs_a_matching_name_even_with_a_publication_grant():
    async def run(ctx):
        assert remote_outputs(ctx) is None
        source = remote_outputs(ctx, publication_names={"final.csv"})
        with pytest.raises(ValueError, match="not selected"):
            await source.add(
                "draft.csv", b"draft", mime_type="text/csv", source_id="draft"
            )
        await source.add(
            "final.csv", b"42", mime_type="text/csv", source_id="upstream-id"
        )

    runner, ctx, api = invocation(run, channel="private")
    assert (await collect(runner, ctx))[-1].type == "run.completed"
    assert api.register_run_output.await_count == 1
    assert api.register_run_output.await_args.args == ("final.csv", b"42")
    api.commit_run_files.assert_awaited_once_with(["f1"])
    api.reply_files.assert_not_awaited()


@pytest.mark.parametrize("channel", ["chat", "agent", "private"])
@pytest.mark.parametrize("retry", [False, True])
async def test_cancelled_callback_cannot_deliver_a_partial_selection(channel, retry):
    # A gateway callback can time out independently of the upstream run.
    waiting = asyncio.Event()
    attempts = []

    async def register(filename, content, *, mime_type, upload_id):
        attempts.append(upload_id)
        if len(attempts) == 2:
            waiting.set()
            await asyncio.Future()
        return SimpleNamespace(id=filename)

    async def run(ctx):
        source = remote_outputs(
            ctx, publication_names={"a", "b"}, error_prefix="provider"
        )

        async def submit(name):
            await source.add(
                name, name.encode(), mime_type="text/plain", source_id=name
            )

        await submit("a")
        task = asyncio.create_task(submit("b"))
        await asyncio.wait_for(waiting.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if retry:
            await submit("b")
        await source.seal()
        yield RunnerResult.run_completed(ctx.run_id)

    runner, ctx, api = invocation(run, channel=channel)
    api.register_run_output.side_effect = register
    api.commit_run_files.return_value = [
        SimpleNamespace(id="a"),
        SimpleNamespace(id="b"),
    ]
    events = await collect(runner, ctx)
    if retry:
        assert attempts[1] == attempts[2] != attempts[0]
        assert events[-1].type == "run.completed"
    else:
        assert len(attempts) == 2
        assert events[-1].type == "run.failed"
        assert events[-1].data["code"] == "provider.output_registration_failed"
    assert [f.data["file_ids"] for f in events if f.data.get("file_ids")] == (
        [["a", "b"]] if retry and channel == "chat" else []
    )
    for mode, method in (("agent", api.reply_files), ("private", api.commit_run_files)):
        if retry and mode == channel:
            method.assert_awaited_once_with(["a", "b"])
        else:
            method.assert_not_awaited()
