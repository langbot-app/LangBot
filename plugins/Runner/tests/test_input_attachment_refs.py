"""Runners consume older inline inputs and Host-served attachment references."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import ContentElement
from langbot_plugin.api.entities.builtin.runner.input import InputAttachment

from tests.test_native_parity_external import ctx, load_runner

IMAGE = b"\x89PNG image bytes"
REPORT = b"%PDF report bytes"


class HostContext:
    """A RunnerContext from a Host with ``input_attachments`` and a newer SDK."""

    def __init__(self, base, files):
        self._base = base
        self.files = files
        self.reads = []
        self.context = SimpleNamespace(available_apis=SimpleNamespace(input_attachments=True))

    def __getattr__(self, name):
        return getattr(self._base, name)

    async def read_input_attachment(self, attachment):
        self.reads.append(attachment.ref)
        if attachment.ref not in self.files:
            raise RuntimeError("cannot be read")
        name, mime_type, data = self.files[attachment.ref]
        return SimpleNamespace(ref=attachment.ref, name=name, mime_type=mime_type, data=data)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["dify", "coze", "tbox"])
@pytest.mark.parametrize("host", ["inline", "by-ref"])
async def test_host_image_upload(provider, host):
    # #2850: the Host keeps an image in contents but strips its duplicate attachment payload.
    context = ctx(text="describe")
    data_url = "data:image/png;base64," + base64.b64encode(IMAGE).decode()
    context.input.contents = [ContentElement.from_image_base64(data_url)]
    context.input.attachments = [InputAttachment(ref="att-1", type="image", source="base64", content=None)]
    expected = IMAGE
    if host == "by-ref":
        # Distinguish the original returned by the Host from the inline preview.
        expected = b"original-" + IMAGE
        context = HostContext(context, {"att-1": (None, "image/png", expected)})

    file_id = "provider-upload"
    upload = AsyncMock(return_value={"id": file_id} if provider == "dify" else file_id)
    client = SimpleNamespace(upload_file=upload)
    with load_runner(provider + "-agent") as (_, runner):
        if provider == "dify":
            files = await runner._upload_input_files(context, client, "user")
            # Dify determines the image format from the extension.
            filename = "att-1_image.png" if host == "by-ref" else "image.png"
            upload.assert_awaited_once_with(filename, expected, "image/png", "user")
            assert files == [{"type": "image", "transfer_method": "local_file", "upload_file_id": file_id}]
        else:
            if provider == "coze":
                (message,) = await runner._build_additional_messages(context, client)
                files = [part for part in json.loads(message["content"]) if part["type"] != "text"]
            else:
                files = await runner._upload_input_files(context, client)
            upload.assert_awaited_once()
            assert upload.await_args.args[0] == expected
            assert files == [{"type": "image", "file_id": file_id}]
    if host == "by-ref":
        assert context.reads == ["att-1"]


def host_context():
    base = ctx(text="look [attachment att-1: image] and [attachment att-2: file report.pdf]")
    image_data_url = "data:image/png;base64," + base64.b64encode(IMAGE).decode()
    # Contents still carry the image for the model; attachments are metadata only.
    base.input.contents = [ContentElement.from_text("look"), ContentElement.from_image_base64(image_data_url)]
    base.input.attachments = [
        InputAttachment(ref="att-1", type="image", source="message", mime_type="image/png"),
        InputAttachment(ref="att-2", type="file", source="message", name="report.pdf"),
        InputAttachment(ref="att-3", type="image", source="quote"),
    ]
    files = {
        "att-1": (None, "image/png", IMAGE),
        "att-2": ("report.pdf", "application/pdf", REPORT),
    }
    return HostContext(base, files)


def test_dify_uploads_each_attachment_once_named_by_ref():
    with load_runner("dify-agent") as (m, runner):
        client = object.__new__(m.AsyncDifyClient)
        uploads = []

        async def upload(name, data, mime, user):
            uploads.append((name, data, mime))
            return {"id": f"upload-{len(uploads)}"}

        client.upload_file = upload
        context = host_context()
        files = asyncio.run(runner._upload_input_files(context, client, "user"))

    # The unreadable quoted image is skipped instead of failing the run.
    assert context.reads == ["att-1", "att-2", "att-3"]
    assert uploads == [
        ("att-1_image.png", IMAGE, "image/png"),
        ("att-2_report.pdf", REPORT, "application/pdf"),
    ]
    assert [item["type"] for item in files] == ["image", "document"]


def test_n8n_payload_describes_attachments_by_ref():
    with load_runner("n8n-agent") as (_, runner):
        context = host_context()
        payload = runner._build_payload(context, context.input.to_text(), "conversation", "session")

    assert payload["attachments"] == [
        {"ref": "att-1", "type": "image", "source": "message", "mime_type": "image/png"},
        {"ref": "att-2", "type": "file", "source": "message", "name": "report.pdf"},
        {"ref": "att-3", "type": "image", "source": "quote"},
    ]
    assert "[attachment att-2: file report.pdf]" in payload["chatInput"]


def test_acp_hydrates_attachment_content_from_host():
    with load_runner("acp-agent-runner") as (m, _):
        context = host_context()
        asyncio.run(m._hydrate_input_attachments(context))

    image, report, quoted = context.input.attachments
    assert image.content == "data:image/png;base64," + base64.b64encode(IMAGE).decode()
    assert report.content == "data:application/pdf;base64," + base64.b64encode(REPORT).decode()
    assert report.mime_type == "application/pdf"
    assert quoted.content is None


@pytest.mark.parametrize("provider", ["coze", "tbox", "dify"])
@pytest.mark.asyncio
async def test_upload_skips_unreadable_ref_without_trusting_inline_copy(provider):
    context = host_context()
    context.input.attachments[2].content = "aWdub3Jl"
    context.input.attachments[2].url = "https://example.invalid/preview"
    client = SimpleNamespace(
        upload_file=AsyncMock(return_value={"id": "ok"} if provider == "dify" else "ok"),
        download_file=AsyncMock(),
    )
    with load_runner(provider + "-agent") as (_, runner):
        if provider == "coze":
            await runner._build_additional_messages(context, client)
        elif provider == "tbox":
            await runner._upload_input_files(context, client)
        else:
            await runner._upload_input_files(context, client, "user")
    assert context.reads == ["att-1", "att-2", "att-3"]
    assert [call.args[int(provider == "dify")] for call in client.upload_file.await_args_list] == [IMAGE, REPORT]
    client.download_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["dify", "coze", "tbox"])
@pytest.mark.parametrize("source", ["anonymous", "host-no-mime"])
async def test_provider_filename_and_mime_fallbacks(provider, source):
    context = ctx(text="view")
    photo = InputAttachment(type="image", content=base64.b64encode(IMAGE).decode(), mime_type="image/png")
    context.input.attachments = [photo]
    if source == "host-no-mime":
        photo.ref = "att-1"
        context = HostContext(context, {"att-1": ("photo", None, IMAGE)})
    client = SimpleNamespace(upload_file=AsyncMock(return_value={"id": "ok"} if provider == "dify" else "ok"))
    with load_runner(provider + "-agent") as (_, runner):
        if provider == "coze":
            await runner._build_additional_messages(context, client)
        elif provider == "tbox":
            await runner._upload_input_files(context, client)
        else:
            await runner._upload_input_files(context, client, "user")
    if source == "anonymous":
        if provider == "dify":
            client.upload_file.assert_awaited_once_with("file.png", IMAGE, "image/png", "user")
        else:
            client.upload_file.assert_awaited_once_with(IMAGE, "image.png" if provider == "coze" else "file")
    elif provider == "dify":
        client.upload_file.assert_awaited_once_with("att-1_photo.bin", IMAGE, "application/octet-stream", "user")
    else:
        client.upload_file.assert_awaited_once_with(IMAGE, "att-1_photo.png")
