"""Shared run output registration, retry and terminal delivery semantics."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.api.agent_tools.remote_outputs import RemoteOutputs
from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk
from langbot_plugin.api.entities.builtin.runner import AgentResources, RunnerResult
from langbot_plugin.api.entities.builtin.runner.context_access import (
    ContextAPICapabilities,
)


def context(run_id="r", *, automatic=True, capability=True, grant=True):
    return SimpleNamespace(
        run_id=run_id,
        api=SimpleNamespace(
            register_run_output=AsyncMock(return_value=SimpleNamespace(id="file-1"))
        ),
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


async def register(output, name="result.txt", data=b"result"):
    return await output.add(name, data, mime_type="text/plain", source_id=name)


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
async def test_retries_preserve_upload_identity_and_isolate_runs():
    ctx = context()
    other = context("other")
    other.api = ctx.api
    first = RemoteOutputs.for_run(ctx)
    second = RemoteOutputs.for_run(other)
    ctx.api.register_run_output.side_effect = [
        TimeoutError(),
        SimpleNamespace(id="first"),
        SimpleNamespace(id="second"),
    ]
    with pytest.raises(TimeoutError):
        await register(first)
    assert not first.file_ids
    assert await asyncio.gather(register(first), register(first)) == ["first", "first"]
    assert first.file_ids == ["first"] and not second.file_ids
    assert not first.failed_names
    assert await register(second, data=b"other") == "second"
    original, retry, other_call = ctx.api.register_run_output.await_args_list
    assert original == retry and original.args == ("result.txt", b"result")
    assert retry.kwargs["mime_type"] == "text/plain"
    assert (
        other_call.args == ("result.txt", b"other")
        and retry.kwargs["upload_id"] != other_call.kwargs["upload_id"]
    )
    with pytest.raises(ValueError, match="changed"):
        await register(first, data=b"changed")


def test_run_reply_capabilities_gate_delivery():
    assert RemoteOutputs.for_run(context(), enabled=False) is None
    assert RemoteOutputs.for_run(context(capability=False)) is None
    assert RemoteOutputs.for_run(context(automatic=False, grant=False)) is None
    ctx = context(automatic=False)
    ctx.delivery.reply_target = None
    assert RemoteOutputs.for_run(ctx) is None


@pytest.mark.asyncio
async def test_registration_rejects_ineligible_bytes_before_calling_host():
    ctx = context()
    output = RemoteOutputs.for_run(ctx)
    for data in (b"x" * (10 * 1024 * 1024 + 1), "not bytes"):
        with pytest.raises(ValueError, match="10 MiB"):
            await register(output, data=data)
    ctx.api.register_run_output.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [True, False])
async def test_automatic_delivery_preserves_state_and_the_exact_final_text(streamed):
    ctx = context()
    output = RemoteOutputs.for_run(ctx)
    await register(output)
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
        await register(output)


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["success", "failed", "registration", "reply"])
async def test_explicit_delivery_uses_one_reply_only_after_success(finish):
    ctx = context(automatic=False)
    output = RemoteOutputs.for_run(ctx)
    await register(output)
    terminal = completed(ctx)
    if finish == "failed":
        terminal = RunnerResult.run_failed(
            ctx.run_id, error="interrupted", code="interrupted"
        )
    if finish == "registration":
        ctx.api.register_run_output.side_effect = RuntimeError("unavailable")
        with pytest.raises(RuntimeError):
            await register(output, "unregistered.txt", b"second")
    if finish == "reply":
        ctx.reply_files.side_effect = TimeoutError()
    (last,) = [
        event
        async for event in output.finish(ctx, frames(terminal), error_prefix="example")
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
async def test_teardown_waits_for_an_admitted_host_registration():
    ctx = context()
    reached, release = asyncio.Event(), asyncio.Event()

    async def registering(*args, **kwargs):
        reached.set()
        await release.wait()
        return SimpleNamespace(id="file-1")

    ctx.api.register_run_output.side_effect = registering
    output = RemoteOutputs.for_run(ctx)
    registration = asyncio.create_task(register(output))
    await asyncio.wait_for(reached.wait(), 5)
    closing = asyncio.create_task(output.seal())
    try:
        await asyncio.sleep(0)
        assert not closing.done() and not output.closed
        assert not registration.done()
    finally:
        release.set()
        await asyncio.gather(registration, closing)
    assert registration.result() == "file-1" and output.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "size"), [(100, 0), (5, 10 * 1024 * 1024)])
async def test_run_limits_refuse_one_extra_file_without_forgetting_previous_selections(
    count, size
):
    ctx = context()
    calls = []

    async def record(filename, content, **kwargs):
        calls.append((filename, len(content)))
        return SimpleNamespace(id=filename)

    ctx.api.register_run_output = record
    output = RemoteOutputs.for_run(ctx)
    for number in range(count):
        name = f"{number}.bin"
        await register(output, name, bytes(size))
    with pytest.raises(ValueError, match="Run output limit"):
        await register(output, "extra.bin", b"x")
    assert len(calls) == count
    assert output.file_ids == [name for name, _ in calls]


@pytest.mark.asyncio
async def test_interrupted_message_keeps_state_without_attachments():
    ctx = context()
    output = RemoteOutputs.for_run(ctx)
    await register(output)
    message = RunnerResult.message_completed(
        ctx.run_id, Message(role="assistant", content="partial")
    )
    failure = RunnerResult.run_failed(
        ctx.run_id, error="upstream interrupted", code="interrupted"
    )
    collected = [
        e async for e in output.finish(ctx, frames(message, state(ctx), failure))
    ]
    assert [e.type for e in collected] == [
        "message.completed",
        "state.updated",
        "run.failed",
    ]
    assert all(not e.data.get("file_ids") for e in collected)
    ctx.reply_files.assert_not_awaited()
    empty = RemoteOutputs.for_run(ctx)
    ordinary = [e async for e in empty.finish(ctx, frames(message, completed(ctx)))]
    assert [e.type for e in ordinary] == [
        "message.completed",
        "run.completed",
    ] and not ordinary[0].data.get("file_ids")
