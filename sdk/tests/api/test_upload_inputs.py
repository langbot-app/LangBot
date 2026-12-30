"""Source precedence, bounds and per-item failures for provider uploads."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.api.agent_tools import upload_inputs as inputs
from langbot_plugin.api.entities.builtin.runner.input import (
    InputAttachment,
    InputAttachmentData,
)


def context(*items, contents=()):
    return SimpleNamespace(
        input=SimpleNamespace(attachments=items, contents=contents),
        context=SimpleNamespace(available_apis=SimpleNamespace(input_attachments=True)),
        read_input_attachment=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_unauthorized_and_mismatched_refs_never_fall_back_to_content_or_urls(
    caplog,
):
    ctx = context(
        InputAttachment(ref="att-1", content="secret", url="https://test.invalid/a"),
        InputAttachment(ref="att-2"),
        InputAttachment(ref="att-3", type="file"),
        InputAttachment(content="preview"),
        contents=[{"type": "file_url", "file_url": "https://test.invalid/preview"}],
    )
    ctx.read_input_attachment.side_effect = [
        PermissionError("private error"),
        InputAttachmentData(ref="other", data=b"foreign"),
        InputAttachmentData(
            ref="att-3", name="path/book", mime_type="text/plain", data=b"ok"
        ),
    ]
    (item,) = await inputs.upload_inputs(ctx, include_file_urls=True)
    assert (item.name, item.decode(), item.url) == ("att-3_book.txt", b"ok", None)
    assert ctx.read_input_attachment.await_count == 3
    assert "private error" not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_host_read_does_not_continue_to_the_next_file():
    ctx = context(InputAttachment(ref="first"), InputAttachment(ref="second"))
    ctx.read_input_attachment.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await inputs.upload_inputs(ctx)
    assert ctx.read_input_attachment.await_count == 1


@pytest.mark.asyncio
async def test_legacy_merge_only_deduplicates_across_views():
    data = "data:text/csv;base64,YQ=="
    url = "https://files.example/report"
    ctx = context(
        {"type": "file", "name": "a", "content": data},
        InputAttachment(type="file", name="b", content=data),
        contents=[
            {"type": "file_base64", "file_name": "a", "file_base64": data},
            {"type": "image_base64", "image_base64": "Yg=="},
            {"type": "file_url", "file_name": "report", "file_url": url},
        ],
    )
    uploads = await inputs.upload_inputs(ctx)
    assert [(f.kind, f.decode()) for f in uploads] == [
        ("file", b"a"),
        ("file", b"a"),
        ("image_base64", b"b"),
    ]
    assert [f.name for f in uploads[:2]] == ["a", "b"]
    assert uploads[-1].mime_type == "image/jpeg"
    with_urls = await inputs.upload_inputs(ctx, include_file_urls=True)
    assert with_urls[:-1] == uploads
    assert with_urls[-1].url == url and with_urls[-1].decode() is None
    ctx.read_input_attachment.assert_not_called()
