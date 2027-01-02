"""Tbox chat selects generated images by current message and uploads original files."""

from __future__ import annotations

import base64
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langbot_plugin.api.entities.builtin.runner import RunnerContext

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

from components.runner.default import DefaultRunner  # noqa: E402
from pkg import output_images  # noqa: E402
from pkg.output_images import TboxImages  # noqa: E402
from pkg.output_records import current_image_urls  # noqa: E402


def test_history_selection_checks_run_identifiers_role_and_status():
    query = dict(app_id="app", conversation_id="c", message_id="m", lanes=["map"])
    image = {"lane": "map", "mediaType": "image", "url": ["https://api.tbox.cn/map.png"]}
    answer = dict(
        appId="app",
        conversationId="c",
        messageId="m",
        status="SUCCESS",
        files=[{"url": "input"}],
        answers=[
            {"lane": "map", "mediaType": "text", "text": "https://api.tbox.cn/no"},
            {**image, "lane": "other", "url": ["unselected"]},
            image,
            image,
        ],
    )
    rows = [
        {"errorCode": "0", "data": {"messages": [{**answer, key: value}]}}
        for key, value in (
            ("appId", "other"),
            ("conversationId", "other"),
            ("messageId", "other"),
            ("status", "PENDING"),
        )
    ]
    assert all(current_image_urls(page, query) == [] for page in rows)
    assert current_image_urls({"errorCode": "0", "data": {"messages": [answer]}}, query) == image["url"]


@pytest.mark.asyncio
async def test_original_input_uploads_preserve_file_and_media_types():
    runner = object.__new__(DefaultRunner)
    read = AsyncMock(
        side_effect=lambda item: SimpleNamespace(
            ref=item.ref, data=b"original-" + item.ref.encode(), name=item.name, mime_type=item.mime_type
        )
    )
    files = [
        SimpleNamespace(ref=str(i), name=f"fixture.{ext}", mime_type=mime, type="file")
        for i, (ext, mime) in enumerate(
            [
                ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                ("png", "image/png"),
                ("mp3", "audio/mpeg"),
                ("mp4", "video/mp4"),
            ]
        )
    ]
    ctx = SimpleNamespace(
        input=SimpleNamespace(attachments=files),
        context=SimpleNamespace(available_apis=SimpleNamespace(input_attachments=True)),
        read_input_attachment=read,
    )
    client = SimpleNamespace(upload_file=AsyncMock(side_effect=["f", "i", "a", "v"]))
    result = await runner._upload_input_files(ctx, client)
    assert result == [
        dict(file_id=id, type=t) for id, t in zip("fiav", ("file", "image", "audio", "video"), strict=True)
    ]
    assert [(call.args[0], call.args[1]) for call in client.upload_file.await_args_list] == [
        (b"original-" + str(i).encode(), f"{i}_{item.name}") for i, item in enumerate(files)
    ]


@pytest.mark.asyncio
async def test_streaming_image_uses_registered_bytes_and_single_delivery(monkeypatch):
    pytest.importorskip("langbot_plugin.api.agent_tools.remote_outputs")
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+c6pEAAAAASUVORK5CYII="
    )
    original_client = httpx.AsyncClient
    seen = []

    def respond(request):
        assert request.url == httpx.URL("https://files.example.test/map")
        assert "Authorization" not in request.headers
        seen.append(request.url)
        return httpx.Response(200, headers={"content-type": "image/png"}, content=png)

    monkeypatch.setattr(
        output_images.httpx, "AsyncClient", lambda **kw: original_client(transport=httpx.MockTransport(respond), **kw)
    )
    outputs = SimpleNamespace(add=AsyncMock())
    images = TboxImages(outputs)
    images.observe(dict(type="header", lane="map", payload={"mediaType": "image"}))
    images.observe(dict(type="chunk", lane="map", payload=dict(conversationId="c", messageId="m")))
    upstream = SimpleNamespace(timeout=2.0, image_answers=AsyncMock(return_value=["https://files.example.test/map"]))
    await images.register(upstream, "app", "files.example.test")
    upstream.image_answers.assert_awaited_once_with("app", "c", "m", ["map"])
    outputs.add.assert_awaited_once_with("tbox-image-1.png", png, mime_type="image/png", source_id="tbox:c:m:1")
    for target in ("https://unconfigured.example.test/map", "http://files.example.test/map"):
        upstream.image_answers.return_value = [target]
        with pytest.raises(Exception, match="Could not return"):
            await images.register(upstream, "app", "files.example.test")
    assert len(seen) == 1
    images.observe(dict(type="chunk", lane="map", payload={"messageId": "different"}))
    with pytest.raises(Exception, match="identify the current"):
        await images.register(upstream, "app", "files.example.test")
    images.observe(dict(type="revoke", lane="map", payload=""))
    assert not images.lanes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "capability, fails, prior, expected",
    [
        (True, False, "", True),
        (False, False, "", False),
        (True, True, "", False),
        (True, False, "different-chat", False),
    ],
)
async def test_runner_only_publishes_a_successful_scoped_image(monkeypatch, capability, fails, prior, expected):
    from components.runner import default as module

    ctx = RunnerContext(
        run_id="run",
        trigger={"type": "message.received"},
        event={"event_id": "image", "event_type": "message.received", "source": "test"},
        config={"app-id": "fixture", "api-key": "fixture", "streaming": True},
        input={"text": "draw"},
        context={"available_apis": {"run_outputs": capability, "output_reply": capability}},
        delivery={"surface": "test", "automatic_reply": True},
        state={"conversation": {"external.conversation_id": prior}},
        actor={"actor_type": "user", "actor_id": "fixture"},
        resources={},
        runtime={},
    )
    api = SimpleNamespace(register_run_output=AsyncMock(return_value=SimpleNamespace(id="f-id")))
    runner = DefaultRunner()
    monkeypatch.setattr(runner, "get_run_api", lambda ctx: api)
    monkeypatch.setattr(runner, "_get_user_id", lambda ctx: "fixture-user")
    called = []

    async def chat(**kwargs):
        yield {"lane": "default", "type": "header", "payload": {"mediaType": "image"}}
        for part in "123456789":
            yield {
                "lane": "default",
                "type": "chunk",
                "payload": {"messageId": "mine", "conversationId": "chat", "text": part},
            }
        if fails:
            yield {"type": "error"}

    async def register(self, client, app_id, extra_hosts):
        called.append(self.message_id)
        await self.outputs.add("image.png", b"png", mime_type="image/png", source_id="mine")

    monkeypatch.setattr(module, "AsyncTboxClient", lambda **kwargs: SimpleNamespace(chat=chat, timeout=3))
    monkeypatch.setattr(TboxImages, "register", register)
    frames = [f async for f in runner.invoke(ctx)]
    assert api.register_run_output.await_count == int(expected)
    assert frames[-1].type == ("run.failed" if fails or prior else "run.completed")
    assert called == (["mine"] if expected else [])
    if expected:
        (message,) = [f for f in frames if f.data.get("file_ids")]
        assert message.data["message"]["content"] == "123456789"
    assert [f.data["file_ids"] for f in frames if f.data.get("file_ids")] == ([["f-id"]] if expected else [])


@pytest.mark.asyncio
async def test_sdk_worker_filters_provider_rows_before_returning_them(tmp_path, monkeypatch):
    from pkg.tbox_client import AsyncTboxClient

    vendor = tmp_path / "tboxsdk"
    vendor.mkdir()
    (vendor / "__init__.py").touch()
    (vendor / "tbox.py").write_text(
        "class TboxClient:\n"
        "    def __init__(self,authorization): pass\n"
        "    def get_messages(self,conversation_id,page_num,page_size,sort_order):\n"
        "        assert (conversation_id,page_num,page_size,sort_order)==('c',1,50,'DESC')\n"
        "        def image(mid):\n"
        "            return dict(conversationId='c',appId='app',messageId=mid,status='SUCCESS',answers=[dict(lane='map',mediaType='image',url=['https://api.tbox.cn/'+mid])])\n"
        "        return dict(errorCode='0',data=dict(messages=[image('other'),image('mine')]))\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    client = AsyncTboxClient("fixture", timeout=8)
    assert await client.image_answers("app", "c", "mine", ["map"]) == ["https://api.tbox.cn/mine"]
