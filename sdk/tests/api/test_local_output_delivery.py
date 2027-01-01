"""Contracts for SDK consumers that select local files and deliver them at completion."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.api.agent_tools.local_outputs import LocalOutputTools, LocalOutputs
from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk
from langbot_plugin.api.entities.builtin.runner import AgentResources, RunnerResult
from langbot_plugin.api.entities.builtin.runner.context_access import (
    ContextAPICapabilities,
)


def context(run_id="r", *, automatic=True, capability=True, grant=True):
    return SimpleNamespace(
        run_id=run_id,
        context=SimpleNamespace(
            available_apis=ContextAPICapabilities(run_outputs=capability)
        ),
        input=SimpleNamespace(attachments=[]),
        resources=AgentResources.model_validate(
            {
                "tools": [{"tool_name": "event_reply", "operations": ["call"]}]
                if grant
                else []
            }
        ),
        delivery=SimpleNamespace(
            automatic_reply=automatic, reply_target={"target_id": "current"}
        ),
        reply_files=AsyncMock(),
    )


def host():
    return SimpleNamespace(
        register_run_output=AsyncMock(return_value=SimpleNamespace(id="file-1"))
    )


async def frames(*values):
    for value in values:
        yield value


def completed(ctx):
    return RunnerResult.run_completed(ctx.run_id, finish_reason="stop", sequence=9)


def state(ctx):
    return RunnerResult.state_updated(
        ctx.run_id, "external.session", "chat", "conversation", sequence=8
    )


@pytest.mark.asyncio
async def test_files_are_selected_by_run_tool_and_retried_by_stable_upload_id(tmp_path):
    ctx = context()
    api = host()
    async with (
        LocalOutputs.for_run(ctx, tmp_path) as first,
        LocalOutputs.for_run(context("other"), tmp_path) as second,
    ):
        assert first.path != second.path
        path_in_prompt = json.loads(
            first.instructions().split("LangBot output directory: ")[1]
        )
        assert path_in_prompt == str(first.path)
        (first.path / "order.xlsx").write_bytes(b"approved order")
        (second.path / "order.xlsx").write_bytes(b"different order")
        tools = LocalOutputTools(api, ctx, first)
        assert "deliver_output_file" in {spec["name"] for spec in tools.mcp_tools()}
        api.register_run_output.side_effect = [
            TimeoutError(),
            SimpleNamespace(id="first"),
            SimpleNamespace(id="second"),
        ]
        error = await tools.call_mcp_tool(
            "deliver_output_file", {"filename": "order.xlsx"}
        )
        assert error["isError"] and not first.file_ids
        results = await asyncio.gather(
            *(
                tools.call_mcp_tool("deliver_output_file", {"filename": "order.xlsx"})
                for _ in range(2)
            )
        )
        assert all(
            result["structuredContent"] == {"selected": "order.xlsx"}
            for result in results
        )
        assert first.file_ids == ["first"] and second.file_ids == []
        assert await second.register(api, "other", "order.xlsx") == "second"
        original, retry, other = api.register_run_output.await_args_list
        assert original == retry and original.args == ("order.xlsx", b"approved order")
        assert (
            original.kwargs["mime_type"]
            == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        assert (
            other.args == ("order.xlsx", b"different order")
            and retry.kwargs["upload_id"] != other.kwargs["upload_id"]
        )
        (first.path / "order.xlsx").write_bytes(b"changed")
        with pytest.raises(ValueError, match="changed"):
            await first.register(api, ctx.run_id, "order.xlsx")
    assert not first.path.exists() and not second.path.exists()
    with pytest.raises(ValueError, match="ended"):
        await first.register(api, ctx.run_id, "order.xlsx")


@pytest.mark.asyncio
async def test_workspace_and_run_reply_capabilities_gate_staging(tmp_path):
    for ctx, enabled in [
        (context(), False),
        (context(capability=False), True),
        (context(automatic=False, grant=False), True),
    ]:
        async with LocalOutputs.for_run(ctx, tmp_path, enabled=enabled) as output:
            assert output is None
    ctx = context(automatic=False)
    ctx.delivery.reply_target = None
    async with LocalOutputs.for_run(ctx, tmp_path) as output:
        assert output is None
    async with LocalOutputs.for_run(context(), tmp_path / "missing") as output:
        assert output is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_registration_rejects_ineligible_files_before_calling_host(tmp_path):
    ctx, api = context(), host()
    async with LocalOutputs.for_run(ctx, tmp_path) as output:
        (output.path / "nested").mkdir()
        with (output.path / "oversize.bin").open("wb") as f:
            f.truncate(10 * 1024 * 1024 + 1)
        for name in (
            "",
            "nested/file",
            "NUL",
            "a\x00b",
            "name.",
            "oversize.bin",
            "nested",
        ):
            with pytest.raises((ValueError, OSError)):
                await output.register(api, ctx.run_id, name)
        api.register_run_output.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [True, False])
async def test_automatic_delivery_preserves_state_and_the_exact_final_text(
    tmp_path, streamed
):
    ctx, api = context(), host()
    async with LocalOutputs.for_run(ctx, tmp_path) as output:
        (output.path / "result.txt").write_text("result")
        await output.register(api, ctx.run_id, "result.txt")
        if streamed:
            messages = [
                RunnerResult.message_delta(
                    ctx.run_id, MessageChunk(role="assistant", content="first ")
                ),
                RunnerResult.message_delta(
                    ctx.run_id,
                    MessageChunk(
                        role="assistant",
                        content="second",
                        all_content="first second",
                        is_final=True,
                    ),
                ),
            ]
        else:
            messages = [
                RunnerResult.message_completed(
                    ctx.run_id, Message(role="assistant", content="first second")
                )
            ]
        result = [
            event
            async for event in output.finish(
                ctx, frames(*messages, state(ctx), completed(ctx))
            )
        ]
        (file_message,) = [event for event in result if event.data.get("file_ids")]
        assert (
            file_message.data["file_ids"] == ["file-1"]
            and file_message.data["message"]["content"] == "first second"
        )
        if streamed:
            assert [event.type for event in result] == [
                "message.delta",
                "message.delta",
                "state.updated",
                "message.completed",
                "run.completed",
            ]
            assert [event.sequence for event in result[-2:]] == [9, 10]
        else:
            assert [event.type for event in result] == [
                "message.completed",
                "state.updated",
                "run.completed",
            ]
        ctx.reply_files.assert_not_awaited()
        with pytest.raises(ValueError, match="ended"):
            await output.register(api, ctx.run_id, "result.txt")


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["success", "failed", "registration", "reply"])
async def test_explicit_delivery_uses_one_reply_only_after_success(tmp_path, finish):
    ctx, api = context(automatic=False), host()
    async with LocalOutputs.for_run(ctx, tmp_path) as output:
        (output.path / "result.txt").write_bytes(b"first")
        await output.register(api, ctx.run_id, "result.txt")
        terminal = completed(ctx)
        if finish == "failed":
            terminal = RunnerResult.run_failed(
                ctx.run_id, error="interrupted", code="interrupted"
            )
        if finish == "registration":
            (output.path / "unregistered.txt").write_bytes(b"second")
            api.register_run_output.side_effect = RuntimeError("unavailable")
            with pytest.raises(RuntimeError):
                await output.register(api, ctx.run_id, "unregistered.txt")
        if finish == "reply":
            ctx.reply_files.side_effect = TimeoutError()
        (last,) = [
            event
            async for event in output.finish(
                ctx, frames(terminal), error_prefix="example"
            )
        ]
        if finish in ("success", "reply"):
            ctx.reply_files.assert_awaited_once_with(["file-1"])
        else:
            ctx.reply_files.assert_not_awaited()
        assert last.type == ("run.completed" if finish == "success" else "run.failed")
        if finish in ("registration", "reply"):
            assert (
                last.data["code"]
                == {
                    "registration": "example.output_registration_failed",
                    "reply": "example.output_delivery_unconfirmed",
                }[finish]
            )
        assert "file_ids" not in last.data


@pytest.mark.asyncio
async def test_teardown_waits_for_an_admitted_host_registration(tmp_path):
    ctx, api = context(), host()
    reached, release = asyncio.Event(), asyncio.Event()

    async def registering(*args, **kwargs):
        reached.set()
        await release.wait()
        return SimpleNamespace(id="file-1")

    api.register_run_output.side_effect = registering
    manager = LocalOutputs.for_run(ctx, tmp_path)
    output = await manager.__aenter__()
    (output.path / "result.txt").write_bytes(b"file")
    registration = asyncio.create_task(output.register(api, ctx.run_id, "result.txt"))
    await asyncio.wait_for(reached.wait(), 5)
    closing = asyncio.create_task(manager.__aexit__(None, None, None))
    try:
        await asyncio.sleep(0)
        assert not closing.done() and output.path.exists()
        assert not registration.done()
    finally:
        release.set()
        await asyncio.gather(registration, closing)
    assert registration.result() == "file-1" and not output.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "size"), [(100, 0), (5, 10 * 1024 * 1024)])
async def test_run_limits_refuse_one_extra_file_without_forgetting_previous_selections(
    tmp_path, count, size
):
    ctx = context()
    calls = []

    async def record(filename, content, **kwargs):
        calls.append((filename, len(content)))
        return SimpleNamespace(id=filename)

    api = SimpleNamespace(register_run_output=record)
    async with LocalOutputs.for_run(ctx, tmp_path) as output:
        for number in range(count):
            name = f"{number}.bin"
            with (output.path / name).open("wb") as file:
                file.truncate(size)
            await output.register(api, ctx.run_id, name)
        (output.path / "extra.bin").write_bytes(b"x")
        with pytest.raises(ValueError, match="Run output limit"):
            await output.register(api, ctx.run_id, "extra.bin")
        assert len(calls) == count
        assert output.file_ids == [name for name, _ in calls]


@pytest.mark.asyncio
async def test_interrupted_selection_keeps_state_and_discards_buffered_completion(
    tmp_path,
):
    ctx, api = context(), host()
    async with LocalOutputs.for_run(ctx, tmp_path) as output:
        (output.path / "file.txt").write_text("text")
        await output.register(api, ctx.run_id, "file.txt")
        message = RunnerResult.message_completed(
            ctx.run_id, Message(role="assistant", content="partial")
        )
        failure = RunnerResult.run_failed(
            ctx.run_id, error="upstream interrupted", code="interrupted"
        )
        collected = [
            e async for e in output.finish(ctx, frames(message, state(ctx), failure))
        ]
        # A buffered completion may claim that a file was sent. Only the state survives failure.
        assert [e.type for e in collected] == ["state.updated", "run.failed"]
        assert collected[-1] is failure and not message.data["file_ids"]
        assert all(not e.data.get("file_ids") for e in collected)
        ctx.reply_files.assert_not_awaited()
    async with LocalOutputs.for_run(ctx, tmp_path) as empty:
        ordinary = [e async for e in empty.finish(ctx, frames(message, completed(ctx)))]
        assert [e.type for e in ordinary] == [
            "message.completed",
            "run.completed",
        ] and not ordinary[0].data.get("file_ids")


@pytest.mark.asyncio
async def test_private_delivery_publishes_only_selected_file_without_box_or_chat(
    tmp_path,
):
    ctx = context(automatic=False, grant=False)
    ctx.delivery.reply_target = None
    caps = ctx.context.available_apis
    caps.output_reply = False
    caps.output_commit = True
    ctx.commit_run_files = AsyncMock(return_value=[SimpleNamespace(id="file-1")])
    api = host()
    async with LocalOutputs.for_run(ctx, tmp_path) as output:
        assert "no chat reply" in output.instructions()
        (output.path / "private.txt").write_bytes(b"private")
        (output.path / "report.txt").write_bytes(b"ok")
        tools = LocalOutputTools(api, ctx, output)
        await tools.call_tool("deliver_output_file", {"filename": "report.txt"})
        ctx.commit_run_files.assert_not_awaited()
        result = [event async for event in output.finish(ctx, frames(completed(ctx)))]
        assert [event.type for event in result] == ["run.completed"]
    assert api.register_run_output.await_count == 1
    assert api.register_run_output.await_args.args == ("report.txt", b"ok")
    ctx.commit_run_files.assert_awaited_once_with(["file-1"])
    ctx.reply_files.assert_not_awaited()
    assert not output.path.exists()
