"""Provider workflow callbacks through the real run-scoped HTTP gateway."""

from __future__ import annotations

import base64
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langbot_plugin.api.proxies.invocation import bind_invocation

from tests.test_plugin_layout import _native_ctx

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("provider", ["coze", "dashscope-agent", "dashscope-workflow"])
@pytest.mark.parametrize(
    "scenario", ["success", "with_text", "truncated", "failed", "disabled", "denied", "bridge_off"]
)
@pytest.mark.asyncio
async def test_vendor_files_require_grant_and_confirmed_completion(monkeypatch, provider, scenario):
    pytest.importorskip("langbot_plugin.api.agent_tools.remote_outputs")
    slug = "coze-agent" if provider == "coze" else "dashscope-agent"
    monkeypatch.syspath_prepend(str(ROOT / slug))
    for name in list(sys.modules):
        if name in ("components", "pkg") or name.startswith(("components.", "pkg.")):
            monkeypatch.delitem(sys.modules, name)
    module = importlib.import_module("components.runner.default")
    runner = object.__new__(module.DefaultRunner)
    handler = object()
    runner._plugin_runtime_handler = handler
    api = SimpleNamespace(register_run_output=AsyncMock(return_value=SimpleNamespace(id="file-1")))
    runner.get_run_api = lambda ctx: api
    if provider == "coze":
        runner._get_user_id = lambda ctx: "test-user"
    config = {
        "api-key": "fixture",
        "bot-id": "fixture",
        "app-id": "fixture",
        "app-type": "workflow" if "workflow" in provider else "agent",
        "langbot-assets-enabled": scenario != "bridge_off",
        "langbot-assets-gateway-host": "127.0.0.1",
        "langbot-assets-gateway-port": 0,
        "output-files-enabled": scenario != "disabled",
    }
    original = _native_ctx(config)
    ctx = SimpleNamespace(**original.__dict__, api=api)
    ctx.delivery.automatic_reply = True
    object.__setattr__(ctx.context.available_apis, "run_outputs", scenario != "denied")
    allowed = scenario in ("success", "with_text", "truncated", "failed")
    called = []
    data = b"workbook contents"

    async def submit(params):
        if scenario == "bridge_off":
            assert not params
            return
        token = params["langbot_asset_run_token"]
        (gateway,) = runner._asset_gateway_pool.values()
        async with httpx.AsyncClient(trust_env=False) as client:

            async def rpc(method, params, headers=None):
                result = await client.post(
                    gateway.endpoint + "/mcp",
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                )
                result.raise_for_status()
                return result.json()

            discovery = await rpc("tools/list", {})
            assert "deliver_output_bytes" in {tool["name"] for tool in discovery["result"]["tools"]}
            listing = await rpc("tools/list", {}, {"Authorization": "Bearer " + token})
            assert ("deliver_output_bytes" in {tool["name"] for tool in listing["result"]["tools"]}) == allowed
            request = {
                "name": "deliver_output_bytes",
                "arguments": {
                    "run_token": token,
                    "filename": "result.xlsx",
                    "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "upload_id": "summaries",
                    "content_base64": base64.b64encode(data).decode(),
                },
            }
            for _ in range(2):
                result = await rpc("tools/call", request)
                assert bool(result["result"].get("isError", False)) != allowed
        called.append(True)

    class FakeCoze:
        def __init__(self, **kwargs):
            pass

        async def close(self):
            pass

        async def chat_messages(self, **kwargs):
            await submit(kwargs["custom_variables"])
            if allowed:
                yield {
                    "event": "conversation.message.completed",
                    "data": {"role": "assistant", "type": "function_call", "content": "private tool arguments"},
                }
            else:
                yield {"event": "conversation.message.delta", "data": {"type": "answer", "content": "text"}}
            if scenario == "with_text":
                for part in "AB":
                    yield {"event": "conversation.message.delta", "data": {"type": "answer", "content": part}}
            if scenario == "failed":
                yield {"event": "conversation.chat.failed", "data": {"last_error": {"code": 42}}}
            elif scenario != "truncated":
                yield {"event": "conversation.chat.completed", "data": {"conversation_id": "c"}}

    class FakeDash:
        references_quote = "Reference"

        def __init__(self, **kwargs):
            pass

        async def iter_agent(self, **kwargs):
            await submit(kwargs["biz_params"])
            if scenario == "with_text":
                yield {"status_code": 200, "output": {"text": "A", "finish_reason": "null"}}
            yield {
                "status_code": 400 if scenario == "failed" else 200,
                "output": {
                    "text": "B" if scenario == "with_text" else "" if allowed else "text",
                    "finish_reason": None if scenario == "truncated" else "stop",
                },
            }

        iter_workflow = iter_agent

    monkeypatch.setattr(
        module,
        "AsyncCozeClient" if provider == "coze" else "DashScopeClient",
        FakeCoze if provider == "coze" else FakeDash,
    )
    with bind_invocation(handler, api, config=config):
        events = [event async for event in runner.run(ctx)]
    assert called == ([] if scenario == "bridge_off" else [True])
    assert api.register_run_output.await_count == int(allowed)
    if allowed:
        assert api.register_run_output.await_args.args == ("result.xlsx", data)
    assert events[-1].type == ("run.failed" if scenario in ("failed", "truncated") else "run.completed")
    assert [e.data["file_ids"] for e in events if e.data.get("file_ids")] == (
        [["file-1"]] if scenario in ("success", "with_text") else []
    )
    if scenario == "with_text":
        (final,) = [e for e in events if e.data.get("file_ids")]
        assert final.data["message"]["content"] == "AB"
    assert all("private tool arguments" not in str(e.data) for e in events)
    assert not getattr(runner, "_asset_gateway_pool", {})
