"""Stage only the current Runner invocation's selected Host attachment refs."""

import asyncio
import json
import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from langbot_plugin.api.agent_tools import local_inputs
from langbot_plugin.api.entities.builtin.runner.input import (
    AgentInput,
    InputAttachment,
    InputAttachmentChunk,
    InputAttachmentData,
)


def context(*attachments, **capabilities):
    return SimpleNamespace(
        input=AgentInput(attachments=list(attachments)),
        context=SimpleNamespace(available_apis=SimpleNamespace(**capabilities)),
    )


def local(workspace):
    return {"location": "local", "workspace": str(workspace)}


async def test_chunked_selection_reads_only_requested_ref(tmp_path):
    doc = InputAttachment(ref="att-2", name="../报告.csv", type="file", source="quote")
    photo = InputAttachment(ref="att-1", name="photo.jpg", type="image")
    ctx = context(photo, doc, input_attachment_chunks=True, input_attachments=True)
    api = SimpleNamespace(
        read_input_attachment_chunk=AsyncMock(
            side_effect=[
                InputAttachmentChunk(ref=doc.ref, offset=0, size=5, data=b"a\x00b"),
                InputAttachmentChunk(ref=doc.ref, offset=3, size=5, data=b"cd"),
            ]
        ),
        read_input_attachment=AsyncMock(),
    )
    (entry,) = await local_inputs.local_attachment_entries(
        ctx, lambda: api, local(tmp_path), attachments=(doc,)
    )
    path = Path(entry["path"])
    assert entry == {
        "ref": doc.ref,
        "type": "file",
        "name": "../报告.csv",
        "source": "quote",
        "size": 5,
        "path": str(path),
    }
    assert path.parent.parent == tmp_path / local_inputs.ROOT_NAME
    assert path.name == "att-2-报告.csv" and path.read_bytes() == b"a\x00bcd"
    assert api.read_input_attachment_chunk.await_args_list == [
        call("att-2", 0),
        call("att-2", 3),
    ]
    api.read_input_attachment.assert_not_awaited()
    assert ctx.input.attachments == [photo, doc]


async def test_old_host_reads_once_and_per_file_failures_do_not_hide_an_empty_file(
    tmp_path,
):
    missing = InputAttachment(type="file", name="no-ref.bin")
    denied = InputAttachment(ref="att-1", type="file", name="denied.bin")
    empty = InputAttachment(ref="att-2", type="file", name="empty.bin")
    ctx = context(
        missing, denied, empty, input_attachments=True
    )  # No chunk capability or method.
    api = SimpleNamespace(
        read_input_attachment=AsyncMock(
            side_effect=[
                RuntimeError("permission denied"),
                InputAttachmentData(ref=empty.ref, data=b""),
            ]
        )
    )
    prompt = await local_inputs.deliver_attachments(ctx, lambda: api, local(tmp_path))
    no_ref, forbidden, ok = json.loads(prompt.rsplit("\n", 1)[-1])
    assert "reference" in no_ref["unavailable"] and "path" not in no_ref
    assert "permission denied" in forbidden["unavailable"] and "path" not in forbidden
    path = Path(ok["path"])
    assert path.is_file() and path.read_bytes() == b"" and ok["size"] == 0
    assert list(path.parent.iterdir()) == [path]
    assert api.read_input_attachment.await_args_list == [call("att-1"), call("att-2")]


async def test_unsupported_or_unselected_inputs_do_not_read_originals(tmp_path):
    attachment = InputAttachment(ref="att-1", type="file", name="a.bin")
    ctx = context(attachment, input_attachments=False)
    config = local(tmp_path)
    never = Mock(side_effect=AssertionError("unexpected API acquisition"))
    assert (
        await local_inputs.local_attachment_entries(ctx, never, config, attachments=[])
        == []
    )
    assert await local_inputs.deliver_attachments(context(), never, config) == ""
    (remote,) = await local_inputs.local_attachment_entries(
        ctx, never, {**config, "location": "remote-ssh"}
    )
    assert "remote-ssh" in remote["unavailable"] and "path" not in remote
    assert not list(tmp_path.iterdir())
    never.assert_not_called()

    api = SimpleNamespace(read_input_attachment=AsyncMock())
    (denied,) = await local_inputs.local_attachment_entries(ctx, lambda: api, config)
    assert "unavailable" in denied and "path" not in denied
    api.read_input_attachment.assert_not_awaited()


async def test_cancellation_closes_the_stream_and_removes_only_the_partial_file(
    tmp_path,
):
    first = InputAttachment(ref="att-1", type="file", name="done.bin")
    second = InputAttachment(ref="att-2", type="file", name="partial.bin")
    waiting = asyncio.Event()

    async def read(ref, offset):
        if ref == first.ref:
            return InputAttachmentChunk(ref=ref, offset=0, data=b"saved", size=5)
        if offset:
            waiting.set()
            await asyncio.Event().wait()
        return InputAttachmentChunk(ref=ref, offset=0, data=b"part", size=9)

    task = asyncio.create_task(
        local_inputs.local_attachment_entries(
            context(first, second, input_attachment_chunks=True),
            lambda: SimpleNamespace(read_input_attachment_chunk=read),
            local(tmp_path),
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), 5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    (saved,) = (tmp_path / local_inputs.ROOT_NAME).glob("run-*/*")
    assert saved.name == "att-1-done.bin" and saved.read_bytes() == b"saved"


async def test_same_names_have_private_run_directories_and_old_managed_inputs_expire(
    tmp_path,
):
    doc = InputAttachment(ref="att-1", type="file", name="same.txt")
    ctx = context(doc, input_attachments=True)

    async def stage(content):
        api = SimpleNamespace(
            read_input_attachment=AsyncMock(
                return_value=InputAttachmentData(ref=doc.ref, data=content)
            )
        )
        (entry,) = await local_inputs.local_attachment_entries(
            ctx, lambda: api, local(tmp_path)
        )
        return Path(entry["path"])

    first = await stage(b"first")
    second = await stage(b"second")
    assert first.parent != second.parent and first.name == second.name
    assert first.read_bytes() == b"first" and second.read_bytes() == b"second"
    if os.name == "posix":
        for path, mode in (
            (first.parent.parent, 0o700),
            (first.parent, 0o700),
            (first, 0o600),
        ):
            assert stat.S_IMODE(path.stat().st_mode) == mode

    mine = first.parent.parent / "my-folder"
    mine.mkdir()
    (mine / "keep").write_bytes(b"mine")
    expired = time.time() - local_inputs.RETENTION_SECONDS - 60
    for path in (first.parent, mine):
        os.utime(path, (expired, expired))
    assert (await stage(b"third")).read_bytes() == b"third"
    assert not first.parent.exists() and second.read_bytes() == b"second"
    assert (mine / "keep").read_bytes() == b"mine"


async def test_repeated_selection_keeps_the_first_completed_file(tmp_path):
    item = InputAttachment(ref="att-1", name="order.xlsx", type="file")
    ctx = context(item, input_attachments=True)
    api = SimpleNamespace(
        read_input_attachment=AsyncMock(
            return_value=SimpleNamespace(data=b"original order")
        )
    )
    original, duplicate = await local_inputs.local_attachment_entries(
        ctx, lambda: api, local(tmp_path), attachments=[item, item]
    )
    assert "unavailable" in duplicate and "path" not in duplicate
    assert Path(original["path"]).read_bytes() == b"original order"
    api.read_input_attachment.assert_awaited_once_with(item.ref)
