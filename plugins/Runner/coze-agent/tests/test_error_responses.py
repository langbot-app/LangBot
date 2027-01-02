"""Coze request errors must reach the user instead of "returned no response"."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from components.runner import default as runner_module  # noqa: E402
from pkg.coze_client import AsyncCozeClient, CozeAPIError  # noqa: E402


async def _serve(handler):
    app = web.Application()
    app.router.add_post("/v3/chat", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


async def _collect(api_base):
    client = AsyncCozeClient(api_key="pat_test", api_base=api_base, timeout=10)
    try:
        return [
            event
            async for event in client.chat_messages(
                bot_id="bot-1",
                user_id="user-1",
                additional_messages=[{"role": "user", "content": "hi", "content_type": "text"}],
            )
        ]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_json_error_body_with_http_200_raises_coze_message():
    # Shape captured from the real api.coze.cn for an unknown bot_id.
    async def handler(request):
        return web.json_response(
            {
                "code": 4200,
                "msg": "Requested resource bot_id=bot-1 does not exist.",
                "detail": {"logid": "LOG123"},
            }
        )

    server, base = await _serve(handler)
    try:
        with pytest.raises(CozeAPIError) as info:
            await _collect(base)
    finally:
        await server.cleanup()
    assert info.value.code == "coze.api_error"
    assert "4200" in info.value.message
    assert "does not exist" in info.value.message
    assert "LOG123" in info.value.message


@pytest.mark.asyncio
async def test_event_stream_is_still_parsed():
    body = (
        'event:conversation.message.delta\ndata:{"content":"hello","type":"answer"}\n\n'
        'event:conversation.chat.failed\ndata:{"last_error":{"code":4011,"msg":"quota exhausted"}}\n\n'
    )

    async def handler(request):
        return web.Response(text=body, content_type="text/event-stream")

    server, base = await _serve(handler)
    try:
        events = await _collect(base)
    finally:
        await server.cleanup()
    assert [event["event"] for event in events] == [
        "conversation.message.delta",
        "conversation.chat.failed",
    ]


@pytest.mark.asyncio
async def test_chat_failed_event_fails_run_with_coze_error(monkeypatch):
    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def chat_messages(self, **kwargs):
            yield {"event": "conversation.chat.created", "data": {"conversation_id": "c1"}}
            yield {
                "event": "conversation.chat.failed",
                "data": {"last_error": {"code": 4011, "msg": "The balance is insufficient"}},
            }

        async def close(self):
            pass

    monkeypatch.setattr(runner_module, "AsyncCozeClient", FakeClient)
    runner = runner_module.DefaultRunner.__new__(runner_module.DefaultRunner)
    config = {
        "api_key": "pat_test",
        "api_base": "https://api.coze.cn",
        "timeout": 10,
        "auto_save_history": True,
        "bot_id": "bot-1",
        "remove_think": False,
        "langbot_assets_enabled": False,
    }
    monkeypatch.setattr(runner, "_validate_config", lambda ctx: config, raising=False)
    monkeypatch.setattr(runner, "_get_user_id", lambda ctx: "user-1", raising=False)
    monkeypatch.setattr(runner, "_get_external_conversation_id", lambda ctx: None, raising=False)

    async def build(ctx, client):
        return [{"role": "user", "content": "hi", "content_type": "text"}]

    monkeypatch.setattr(runner, "_build_additional_messages", build, raising=False)

    results = [result async for result in runner.run(SimpleNamespace(run_id="run-1"))]
    failed = [r for r in results if getattr(r, "type", None) == "run.failed" or "fail" in str(getattr(r, "type", ""))]
    assert failed, results
    data = failed[-1].data
    assert data["code"] == "coze.chat_failed"
    assert "4011" in data["error"] and "balance is insufficient" in data["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_coze_close_failure_always_revokes_gateway_without_returning_files(monkeypatch, failure):
    ctx = runner_module.RunnerContext(
        run_id="run-1",
        trigger={"type": "message.received"},
        event={"event_id": "test", "event_type": "message.received", "source": "test"},
        actor={"actor_type": "user", "actor_id": "fixture"},
        config={"bot-id": "bot", "api-key": "fixture", "langbot-assets-enabled": True},
        context={"available_apis": {"run_outputs": True, "output_reply": True}},
        input={"text": "report"},
        delivery={"surface": "test", "automatic_reply": True},
        resources={},
        runtime={},
    )
    runner = runner_module.DefaultRunner()
    gateway = SimpleNamespace(token="fixture", stop=AsyncMock())
    api = SimpleNamespace(register_run_output=AsyncMock(return_value=SimpleNamespace(id="selected")))

    async def register(ctx, config):
        from langbot_plugin.api.agent_tools.run_files import remote_outputs

        gateway.outputs = remote_outputs(ctx, error_prefix="coze")
        await gateway.outputs.add("sales.csv", b"42", mime_type="text/csv", source_id="gateway:sales")
        return gateway

    async def chat(**kwargs):
        yield {"event": "conversation.chat.completed", "data": {}}

    client = SimpleNamespace(chat_messages=chat, close=AsyncMock(side_effect=failure("closing")))
    monkeypatch.setattr(runner_module, "AsyncCozeClient", lambda **kwargs: client)
    monkeypatch.setattr(runner, "get_run_api", lambda ctx: api)
    monkeypatch.setattr(runner, "_create_asset_gateway_registration", register)
    frames = []
    with pytest.raises(failure, match="closing"):
        async for event in runner.invoke(ctx):
            frames.append(event)
    api.register_run_output.assert_awaited_once()
    gateway.stop.assert_awaited_once()
    assert not any(frame.data.get("file_ids") or frame.type == "run.completed" for frame in frames)
