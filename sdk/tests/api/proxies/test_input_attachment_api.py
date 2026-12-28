"""Tests for reading current-event input attachments by ref."""

from __future__ import annotations

import base64
from unittest.mock import AsyncMock, MagicMock

import pytest

from langbot_plugin.api.entities.builtin.runner.context import RunnerContext
from langbot_plugin.api.entities.builtin.runner.context_access import (
    ContextAccess,
    ContextAPICapabilities,
)
from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
from langbot_plugin.api.entities.builtin.runner.event import AgentEventContext
from langbot_plugin.api.entities.builtin.runner.input import (
    AgentInput,
    InputAttachment,
)
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources
from langbot_plugin.api.entities.builtin.runner.runtime import AgentRuntimeContext
from langbot_plugin.api.entities.builtin.runner.trigger import AgentTrigger
from langbot_plugin.api.proxies.runner import RunnerAPIProxy
from langbot_plugin.api.proxies.runner.common import PermissionDeniedError
from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIException
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

PAYLOAD = b"%PDF-1.7 test"


def _context(*, enabled: bool) -> RunnerContext:
    return RunnerContext(
        run_id="run-1",
        trigger=AgentTrigger(type="message.received"),
        event=AgentEventContext(
            event_id="event-1", event_type="message.received", source="test"
        ),
        input=AgentInput(
            text="see [attachment att-1: file report.pdf]",
            attachments=[
                InputAttachment(
                    ref="att-1", type="file", source="message", name="report.pdf"
                )
            ],
        ),
        delivery=DeliveryContext(surface="test"),
        context=ContextAccess(
            available_apis=ContextAPICapabilities(input_attachments=enabled)
        ),
        runtime=AgentRuntimeContext(deadline_at=None),
        resources=AgentResources(),
    )


def _handler():
    handler = MagicMock()
    handler.call_action = AsyncMock(
        return_value={
            "ref": "att-1",
            "name": "report.pdf",
            "mime_type": "application/pdf",
            "size": len(PAYLOAD),
            "content": base64.b64encode(PAYLOAD).decode(),
        }
    )
    return handler


@pytest.mark.anyio
async def test_proxy_reads_bytes_for_the_current_run():
    handler = _handler()
    proxy = RunnerAPIProxy(ctx=_context(enabled=True), plugin_runtime_handler=handler)

    data = await proxy.read_input_attachment("att-1")

    assert data.data == PAYLOAD
    assert data.size == len(PAYLOAD)
    assert (data.ref, data.name, data.mime_type) == (
        "att-1",
        "report.pdf",
        "application/pdf",
    )
    action, request, _ = handler.call_action.call_args[0]
    assert action == PluginToRuntimeAction.READ_INPUT_ATTACHMENT
    assert request == {"run_id": "run-1", "ref": "att-1"}


@pytest.mark.anyio
async def test_proxy_refuses_when_host_does_not_offer_the_api():
    handler = _handler()
    proxy = RunnerAPIProxy(ctx=_context(enabled=False), plugin_runtime_handler=handler)

    with pytest.raises(PermissionDeniedError):
        await proxy.read_input_attachment("att-1")
    handler.call_action.assert_not_called()


@pytest.mark.anyio
async def test_context_helper_returns_none_so_runners_can_fall_back():
    ctx = _context(enabled=False)
    ctx._api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=_handler())

    assert await ctx.read_input_attachment(ctx.input.attachments[0]) is None
    assert await ctx.read_input_attachment(InputAttachment(type="image")) is None


@pytest.mark.anyio
async def test_context_helper_reads_attachment_or_ref():
    ctx = _context(enabled=True)
    ctx._api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=_handler())

    assert (await ctx.read_input_attachment(ctx.input.attachments[0])).data == PAYLOAD
    assert (await ctx.read_input_attachment("att-1")).data == PAYLOAD


def test_older_host_context_without_the_flag_disables_the_api():
    access = ContextAccess.model_validate({"available_apis": {"box": True}})

    assert access.available_apis.input_attachments is False


@pytest.mark.anyio
async def test_content_proxy_preserves_structured_output_and_run_scope():
    contents = [
        {"type": "text", "text": "metadata"},
        {"type": "image_base64", "image_base64": "data:image/png;base64,aGk="},
    ]
    handler = _handler()
    handler.call_action.return_value = {"contents": contents}
    ctx = _context(enabled=True)
    ctx._api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=handler)
    assert (
        await ctx.read_input_attachment_content(
            "att-1", mode="native", page_start=2, page_end=3
        )
        == contents
    )
    action, data, timeout = handler.call_action.call_args.args
    assert action == PluginToRuntimeAction.READ_INPUT_ATTACHMENT_CONTENT
    assert data == {
        "run_id": "run-1",
        "ref": "att-1",
        "mode": "native",
        "offset": 0,
        "max_chars": 8192,
        "page_start": 2,
        "page_end": 3,
    }
    assert timeout > 0
    assert handler.call_action.call_args.kwargs["cancel_peer_on_cancel"] is True


@pytest.mark.anyio
async def test_content_proxy_rejects_missing_capability_and_malformed_response():
    handler = _handler()
    proxy = RunnerAPIProxy(ctx=_context(enabled=False), plugin_runtime_handler=handler)
    with pytest.raises(PermissionDeniedError):
        await proxy.read_input_attachment_content("att-1")
    handler.call_action.assert_not_called()
    proxy = RunnerAPIProxy(ctx=_context(enabled=True), plugin_runtime_handler=handler)
    with pytest.raises(AgentAPIException) as failure:
        await proxy.read_input_attachment_content("att-1")
    assert failure.value.error.code == "host.malformed_response"


def _chunk_proxy(response, *, chunks=True):
    context = _context(enabled=True)
    context.context.available_apis.input_attachment_chunks = chunks
    handler = _handler()
    handler.call_action.return_value = response
    return RunnerAPIProxy(ctx=context, plugin_runtime_handler=handler), handler


def _chunk_response(**changes):
    return {
        "ref": "att-1",
        "name": "clip.mp4",
        "mime_type": "video/mp4",
        "size": 10,
        "offset": 4,
        "content": base64.b64encode(b"abc").decode(),
        **changes,
    }


@pytest.mark.anyio
async def test_read_chunk_sends_the_range_and_reports_progress():
    api, handler = _chunk_proxy(_chunk_response())
    chunk = await api.read_input_attachment_chunk("att-1", 4, 3)
    assert (chunk.data, chunk.size, chunk.is_last) == (b"abc", 10, False)
    action, data, _ = handler.call_action.await_args.args
    assert action == PluginToRuntimeAction.READ_INPUT_ATTACHMENT
    assert data == {"run_id": "run-1", "ref": "att-1", "offset": 4, "length": 3}

    api, _ = _chunk_proxy(_chunk_response(size=7))
    assert (await api.read_input_attachment_chunk("att-1", 4)).is_last
    api, _ = _chunk_proxy(_chunk_response(size=0, offset=0, content=""))
    assert (await api.read_input_attachment_chunk("att-1")).is_last


@pytest.mark.anyio
async def test_read_chunk_is_never_sent_to_an_older_host():
    api, handler = _chunk_proxy(_chunk_response(), chunks=False)
    with pytest.raises(PermissionDeniedError):
        await api.read_input_attachment_chunk("att-1")
    handler.call_action.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "changes",
    [{"offset": 0}, {"size": 5}, {"content": ""}, {"content": "!"}, {"size": None}],
)
async def test_read_chunk_rejects_inconsistent_responses(changes):
    api, _ = _chunk_proxy(_chunk_response(**changes))
    with pytest.raises(AgentAPIException):
        await api.read_input_attachment_chunk("att-1", 4)


def _batch_proxy(response, *, enabled=True, batches=True):
    ctx = _context(enabled=enabled)
    ctx.context.available_apis.input_attachment_batches = batches
    handler = _handler()
    handler.call_action.return_value = response
    ctx._api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=handler)
    return ctx.api, handler.call_action


def _item(ref, data=b"one"):
    return {"ref": ref, "content": base64.b64encode(data).decode(), "size": len(data)}


async def test_batch_uses_one_scoped_read_and_preserves_selection_order():
    refs = ["att-2", "att-1"]
    api, call = _batch_proxy({"items": [_item(refs[0], b"two"), _item(refs[1])]})
    result = await api.read_input_attachments(refs)
    assert [(item.ref, item.data) for item in result] == [
        ("att-2", b"two"),
        ("att-1", b"one"),
    ]
    call.assert_awaited_once()
    action, data, timeout = call.await_args.args
    assert action == PluginToRuntimeAction.READ_INPUT_ATTACHMENT
    assert data == {"run_id": "run-1", "refs": refs} and timeout > 0
    assert call.await_args.kwargs["cancel_peer_on_cancel"] is True


@pytest.mark.parametrize("enabled,batches", [(True, False), (False, True)])
async def test_batch_needs_both_grants(enabled, batches):
    api, call = _batch_proxy({}, enabled=enabled, batches=batches)
    with pytest.raises(PermissionDeniedError):
        await api.read_input_attachments(["a", "b"])
    call.assert_not_called()


@pytest.mark.parametrize(
    "refs",
    [None, "a", [], [""], [" "], ["a", 3], ["a", "a"], [str(n) for n in range(21)]],
)
async def test_batch_ref_validation_precedes_rpc(refs):
    api, call = _batch_proxy({})
    with pytest.raises(ValueError):
        await api.read_input_attachments(refs)
    call.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"items": {}},
        {"items": [_item("a")]},
        {"items": [_item("a"), _item("b"), _item("c")]},
        {"items": [_item("b"), _item("a")]},
        {"items": [_item("a"), _item("a")]},
        *[
            {"items": [_item("a"), bad]}
            for bad in (
                None,
                {"ref": "b", "content": "QQ=="},
                {"size": 1, "content": "QQ=="},
                {**_item("b", b"b"), "size": True},
                {**_item("b"), "size": -1},
                {**_item("b"), "size": 2},
                {**_item("b"), "content": None},
                {**_item("b"), "content": "%%%!"},
                {**_item("b"), "content": "YmJiYmJi"},
            )
        ],
    ],
)
async def test_batch_rejects_malformed_responses_without_replay(response):
    api, call = _batch_proxy(response)
    with pytest.raises(AgentAPIException) as error:
        await api.read_input_attachments(["a", "b"])
    assert error.value.error.code == "host.malformed_response"
    assert not error.value.error.retryable
    call.assert_awaited_once()


async def test_batch_accepts_exact_limits_and_rejects_extra_byte():
    refs = [f"att-{i}" for i in range(20)]
    items = [_item(ref, b"x") for ref in refs]
    items[0] = _item(refs[0], b"x" * (4 * 1024 * 1024 - 19))
    api, call = _batch_proxy({"items": items})
    assert (
        sum(a.size for a in await api.read_input_attachments(refs)) == 4 * 1024 * 1024
    )
    items[-1] = _item(refs[-1], b"xx")
    with pytest.raises(AgentAPIException):
        await api.read_input_attachments(refs)
    assert call.await_count == 2


async def test_old_host_omits_batch_capability_and_single_read_metadata():
    ctx = _context(enabled=True)
    assert ctx.context.available_apis.input_attachment_batches is False
    handler = _handler()
    handler.call_action.return_value = {"content": "eA=="}
    api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=handler)
    item = await api.read_input_attachment("legacy")
    assert item.ref == "legacy" and item.data == b"x"
