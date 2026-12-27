"""Native resource limits through real runners/clients; offline transports only."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.test_native_parity_external import collect, ctx, kind, load_runner

MEDIA_LIMIT = 10 * 1024 * 1024


@pytest.mark.parametrize("input_kind", ["encoded", "data-uri", "decoded", "bytes", "bytearray", "utf8"])
def test_base64_runner_rejects_before_upload(monkeypatch, input_kind):
    with load_runner("dify-agent") as (module, runner):
        calls = []
        decode = base64.b64decode

        def tracked_decode(*args, **kwargs):
            calls.append("decode")
            return decode(*args, **kwargs)

        monkeypatch.setattr(base64, "b64decode", tracked_decode)
        if input_kind in {"encoded", "data-uri"}:
            value = "A" * (4 * ((MEDIA_LIMIT + 2) // 3) + 8)
            if input_kind == "data-uri":
                value = "data:image/png;base64," + value
        elif input_kind == "decoded":
            value = base64.b64encode(b"x" * (MEDIA_LIMIT + 1)).decode()
        elif input_kind == "utf8":
            value = "界" * (MEDIA_LIMIT // 3 + 1)
        else:
            value = b"x" * (MEDIA_LIMIT + 1)
            if input_kind == "bytearray":
                value = bytearray(value)

        async def upload(*args, **kwargs):
            calls.append("upload")
            raise AssertionError("oversized input reached upload")

        monkeypatch.setattr(module.AsyncDifyClient, "upload_file", upload)
        context = ctx({"api-key": "fixture", "app-id": "app", "base-url": "https://fixture.invalid/v1"})
        # Validated SDK input shape, with an attachment object for bytes compatibility.
        context.input.attachments = [
            SimpleNamespace(type="image", content=value, name="fixture.png", content_type="image/png")
        ]
        events = collect(runner.run(context))
    assert kind(events[-1]) == "run.failed"
    assert events[-1].data["code"] == "dify.input_error"
    assert "upload" not in calls
    if input_kind in {"encoded", "data-uri"}:
        assert "decode" not in calls


@pytest.mark.parametrize(
    "value,expected",
    [
        ("aGVsbG8=", b"hello"),
        ("data:text/plain;base64,aGVsbG8=", b"hello"),
        ("plain text!", b"plain text!"),
        ("界", "界".encode()),
        (b"file", b"file"),
        (bytearray(b"file"), b"file"),
    ],
)
@pytest.mark.asyncio
async def test_bounded_decoder_keeps_normal_inputs(value, expected):
    with load_runner("dify-agent") as (_, runner):
        context = ctx()
        context.input.attachments = [SimpleNamespace(type="file", name="test.txt", content=value)]
        client = SimpleNamespace(upload_file=AsyncMock(return_value={"id": "ok"}))
        await runner._upload_input_files(context, client, "user")
        client.upload_file.assert_awaited_once_with("test.txt", expected, "application/octet-stream", "user")
