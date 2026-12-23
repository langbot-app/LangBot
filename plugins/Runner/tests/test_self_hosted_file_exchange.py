"""Self-hosted Runner file contracts through the real Runner and SDK with in-memory HTTP providers."""

import base64
import importlib.util
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langbot_plugin.api.entities.builtin.runner import InputAttachment

from tests.test_native_parity_external import ctx, load_runner

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("langbot_plugin.api.agent_tools.remote_outputs") is None,
    reason="Run-scoped transfer requires the in-tree SDK",
)
BASE = "https://vendor.example"
SESSION = "session-1"
FLOW = "flow-1"
AGENT = "eeb08fff-2de7-4b49-8630-90aff9000001"
ASSISTANT = "eeb08fff-2de7-4b49-8630-90aff9000002"
FILE = "eeb08fff-2de7-4b49-8630-90aff9000003"
REPLY = "summary"
INPUT = b"order,24\n"
OUTPUT = b"total,24\n"


def sse(events):
    return httpx.Response(200, text="".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events))


class Vendor:
    def __init__(self, provider, mode):
        self.provider = provider
        self.mode = mode
        self.uploads = 0
        self.downloads = []
        self.read_inputs = mode != "no_input"
        self.outputs = mode not in {"off", "no_output"}

    def handle(self, req):
        assert req.url.host == "vendor.example"
        path = req.url.path
        if b"multipart/form-data" in req.headers.get("content-type", "").encode():
            assert self.read_inputs and INPUT in req.content
            self.uploads += 1
            if self.provider == "deerflow":
                assert path == f"/api/threads/{SESSION}/uploads"
                return httpx.Response(
                    200, json={"success": True, "files": [{"virtual_path": "/mnt/user-data/uploads/in.csv"}]}
                )
            if self.provider == "langflow":
                assert path == f"/api/v1/files/upload/{FLOW}"
                return httpx.Response(201, json={"flow_id": FLOW, "file_path": f"flow-{FLOW}/in.csv"})
            assert path == "/api/upload-file" and SESSION.encode() in req.content
            return httpx.Response(201, json={"id": FILE, "chat_session_id": SESSION})
        if req.method == "GET" and not path.endswith("/page"):
            assert self.outputs
            assert req.headers["Accept-Encoding"] == "identity"
            self.downloads.append(path)
            if self.mode == "bad_download":
                return httpx.Response(302, headers={"Location": "https://other.invalid/private"})
            return httpx.Response(200, headers={"content-type": "text/csv"}, content=OUTPUT)
        return getattr(self, self.provider)(path, json.loads(req.content) if req.content else {})

    def deerflow(self, path, data):
        assert path == f"/api/langgraph/threads/{SESSION}/runs/stream"
        assert ("/mnt/user-data/uploads/in.csv" in str(data["input"])) == self.read_inputs
        assert ("updates" in data["stream_mode"]) == self.outputs
        final = {"type": "ai", "id": "answer", "content": REPLY}
        ack = {"type": "tool", "name": "present_files", "tool_call_id": "t", "content": "Successfully presented files"}
        events = [
            ("values", {"messages": [final], "artifacts": ["/mnt/user-data/outputs/old.csv"]}),
            (
                "updates",
                {
                    "tools": {
                        "artifacts": ["/mnt/user-data/outputs/rejected.csv"],
                        "messages": [{**ack, "content": "Error: rejected"}],
                    }
                },
            ),
            ("updates", {"tools": {"artifacts": ["/mnt/user-data/outputs/report.csv"], "messages": [ack]}}),
            ("end", {}),
        ]
        return sse(events)

    def weknora(self, path, data):
        assert path == f"/api/v1/agent-chat/{SESSION}"
        if self.read_inputs:
            assert base64.b64decode(data["attachment_uploads"][0]["data"]) == INPUT
            assert data["attachment_uploads"][0]["file_name"] == "in.csv"
            self.uploads += 1
        else:
            assert "attachment_uploads" not in data
        return sse(
            [
                ("message", item)
                for item in [
                    {
                        "id": "req",
                        "response_type": "agent_query",
                        "session_id": SESSION,
                        "assistant_message_id": ASSISTANT,
                    },
                    {"id": "req", "response_type": "references", "data": {"url": "https://other.invalid/reference"}},
                    {"id": "req", "response_type": "answer", "done": True, "content": REPLY},
                    {"id": "req", "response_type": "artifacts_pending", "data": {"count": 1}},
                    {
                        "id": "req",
                        "response_type": "complete",
                        "done": True,
                        "data": {
                            "artifacts": [{"index": 0, "file_name": "report.csv", "source_path": "/internal/no-fetch"}]
                        },
                    },
                ]
            ]
        )

    def langflow(self, path, data):
        assert path == "/api/v1/run/" + FLOW
        assert (
            (data["tweaks"]["File-csv"]["path"] == [f"flow-{FLOW}/in.csv"])
            if self.read_inputs
            else not data.get("tweaks")
        )
        msg = {
            "sender": "Machine",
            "flow_id": FLOW,
            "session_id": SESSION,
            "text": REPLY,
            "files": [f"flow-{FLOW}/report.csv", "https://other.invalid/private", "other/x.csv"],
        }
        if self.read_inputs:
            msg["files"].append(f"flow-{FLOW}/in.csv")  # an echoed input is not a generated output
        result = {
            "session_id": SESSION,
            "outputs": [
                {
                    "outputs": [
                        {"results": {"message": msg}},
                        {"results": {"message": {**msg, "sender": "User", "files": [f"{FLOW}/input.csv"]}}},
                        {"results": {"message": {**msg, "session_id": "other", "files": [f"{FLOW}/old.csv"]}}},
                    ]
                }
            ],
        }
        if self.mode == "stream":
            return httpx.Response(200, text=json.dumps({"event": "end", "data": {"result": result}}) + "\n")
        return httpx.Response(200, json=result)

    def multica(self, path, data):
        if path.endswith("/messages"):
            assert data.get("attachment_ids", []) == ([FILE] if self.read_inputs else [])
            return httpx.Response(201, json={"task_id": "task", "attachment_ids": data.get("attachment_ids")})
        assert path == f"/api/chat/sessions/{SESSION}/messages/page"
        attachment = {
            "id": FILE,
            "uploader_type": "agent",
            "uploader_id": AGENT,
            "workspace_id": "ws",
            "chat_message_id": ASSISTANT,
            "chat_session_id": SESSION,
            "filename": "report.csv",
            "content_type": "text/csv",
            "download_url": "https://other.invalid/private",
        }
        reply = {
            "id": ASSISTANT,
            "task_id": "task",
            "chat_session_id": SESSION,
            "role": "assistant",
            "content": REPLY,
            "attachments": [{**attachment, "chat_message_id": "old"}, attachment],
        }
        return httpx.Response(200, json={"messages": [{**reply, "task_id": "previous"}, reply]})


CONFIG = {
    "multica": {
        "server-url": BASE,
        "workspace-id": "ws",
        "agent-id": AGENT,
        "api-token": "fixture",
        "progress-mode": "off",
        "expand-issues": False,
    },
    "weknora": {"base-url": BASE + "/api/v1", "api-key": "fixture", "streaming": False},
    "langflow": {
        "base-url": BASE,
        "api-key": "fixture",
        "flow-id": FLOW,
        "input-file-component": "File-csv",
        "streaming": False,
    },
    "deerflow": {"api-base": BASE, "streaming": False},
}
EXPECTED_DOWNLOAD = {
    "multica": f"/api/attachments/{FILE}/download",
    "weknora": f"/api/v1/sessions/{SESSION}/messages/{ASSISTANT}/artifacts/0/download",
    "langflow": f"/api/v1/files/download/{FLOW}/report.csv",
    "deerflow": f"/api/threads/{SESSION}/artifacts/mnt/user-data/outputs/report.csv",
}


@pytest.mark.parametrize("provider", CONFIG)
@pytest.mark.parametrize("mode", ["default", "off", "no_input", "no_output", "bad_download", "stream"])
@pytest.mark.asyncio
async def test_file_exchange_from_run(monkeypatch, provider, mode):
    vendor = Vendor(provider, mode)
    transport = httpx.MockTransport(vendor.handle)
    original = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    config = dict(CONFIG[provider])
    if mode == "off":
        config["output-files-enabled"] = False
    if mode == "stream":
        config["streaming"] = True
        if provider == "multica":
            config["progress-mode"] = "stream"
    context = ctx(
        config,
        state={
            "external.thread_id": SESSION,
            "external.session_id": SESSION,
            "multica.session_id": SESSION,
            "multica.session_agent_id": AGENT,
        },
    )
    context.input.attachments = [InputAttachment(ref="att-1", name="in.csv", type="file", mime_type="text/csv")]
    context.context.available_apis.input_attachments = vendor.read_inputs
    context.context.available_apis.run_outputs = mode != "no_output"
    context.delivery.automatic_reply = True
    api = SimpleNamespace(
        read_input_attachment=AsyncMock(
            return_value=SimpleNamespace(ref="att-1", name="in.csv", mime_type="text/csv", data=INPUT)
        ),
        register_run_output=AsyncMock(return_value=SimpleNamespace(id="output-1")),
    )
    context._api = api
    with load_runner(provider + "-agent") as (_, runner):
        runner.bind_runtime(plugin_runtime_handler=None)
        events = [event async for event in runner.run(context)]
    assert api.read_input_attachment.await_count == int(vendor.read_inputs)
    assert vendor.uploads == int(vendor.read_inputs)
    assert vendor.downloads == ([EXPECTED_DOWNLOAD[provider]] if vendor.outputs else [])
    if mode == "bad_download":
        assert events[-1].type == "run.failed"
        api.register_run_output.assert_not_awaited()
        return
    assert events[-1].type == "run.completed", events[-1]
    messages = [e for e in events if e.type == "message.completed"]
    if vendor.outputs:
        assert len(messages) == 1 and messages[0].data.get("file_ids") == ["output-1"]
        final_text = messages[0].data["message"]["content"].strip()
        assert final_text.endswith(REPLY) and final_text.count(REPLY) == 1
        assert api.register_run_output.await_args.args == ("report.csv", OUTPUT)
    else:
        api.register_run_output.assert_not_awaited()
        assert all(not e.data.get("file_ids") for e in events)


@pytest.mark.asyncio
async def test_multica_configured_storage_origin_receives_no_multica_credentials():
    from sys import modules

    with load_runner("multica-agent"):
        module = modules["pkg.multica_client"]
        calls = []

        def cdn(request):
            calls.append(request.url.host)
            assert request.headers["Accept-Encoding"] == "identity"
            if request.url.host == "multica.example.com":
                assert request.headers["Authorization"] == "Bearer test"
                return httpx.Response(
                    302,
                    headers={
                        "location": "https://cdn.example.com/ticket",
                        "set-cookie": "session=private; Domain=.example.com; Path=/; Secure",
                    },
                )
            assert set(request.headers).isdisjoint({"authorization", "x-workspace-id", "cookie"})
            return httpx.Response(200, content=OUTPUT)

        client = module.AsyncMulticaClient(
            "https://multica.example.com", "test", "ws", transport=httpx.MockTransport(cdn)
        )
        record = {
            "id": FILE,
            "workspace_id": "ws",
            "chat_session_id": SESSION,
            "chat_message_id": ASSISTANT,
            "uploader_type": "agent",
            "uploader_id": AGENT,
            "filename": "report.csv",
        }
        reply = {
            "id": ASSISTANT,
            "role": "assistant",
            "task_id": "task",
            "chat_session_id": SESSION,
            "attachments": [record],
        }
        output = SimpleNamespace(add=AsyncMock())
        await client.collect_chat_reply(output, reply, SESSION, "task", AGENT, "https://cdn.example.com")
        assert calls == ["multica.example.com", "cdn.example.com"] and output.add.await_args.args == (
            "report.csv",
            OUTPUT,
        )


@pytest.mark.parametrize("app_type", ["chat", "agent"])
@pytest.mark.asyncio
async def test_weknora_image_attaches_to_current_request_with_no_output_grant(monkeypatch, app_type):
    original = httpx.AsyncClient
    received = []

    def upstream(req):
        received.append(req.url.path)
        payload = json.loads(req.content)
        assert payload["images"] == [{"data": "data:image/png;base64,aW1hZ2U="}]
        assert "attachment_uploads" not in payload
        return sse([("message", {"response_type": "answer", "done": True, "content": "read"})])

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(upstream), **kw))
    context = ctx({**CONFIG["weknora"], "app-type": app_type}, state={"external.session_id": SESSION})
    context.input.attachments = [InputAttachment(ref="att-1", type="image", name="image.png")]
    context.context.available_apis.input_attachments = True
    context._api = SimpleNamespace(
        read_input_attachment=AsyncMock(
            return_value=SimpleNamespace(ref="att-1", name="image.png", mime_type="image/png", data=b"image")
        )
    )
    with load_runner("weknora-agent") as (_, runner):
        runner.bind_runtime(plugin_runtime_handler=None)
        results = [ev async for ev in runner.run(context)]
    assert received == [f"/api/v1/{'agent-chat' if app_type == 'agent' else 'knowledge-chat'}/{SESSION}"]
    assert results[-1].type == "run.completed"


@pytest.mark.parametrize(
    ("provider", "operation"),
    [
        ("deerflow", "download"),
        ("langflow", "download"),
        ("multica", "download"),
        ("weknora", "download"),
        ("deerflow", "upload"),
        ("langflow", "upload"),
        ("multica", "upload"),
    ],
)
@pytest.mark.asyncio
async def test_each_file_request_has_a_total_deadline(monkeypatch, provider, operation):
    import asyncio
    import sys

    class Trickle(httpx.AsyncByteStream):
        sent = 0
        closed = False

        async def __aiter__(self):
            for _ in range(60):
                self.sent += 1
                yield b"x" * 8192
                await asyncio.sleep(0.01)

        async def aclose(self):
            self.closed = True

    body = Trickle()
    original = httpx.AsyncClient

    def http_client(**kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda request: httpx.Response(200, stream=body))
        return original(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", http_client)
    timeout = 0.08
    output = SimpleNamespace(add=AsyncMock())
    item = SimpleNamespace(name="in.csv", mime_type="text/csv", content=INPUT)
    # The response provides bytes faster than the per-read timeout for longer than the file budget.
    with load_runner(provider + "-agent"):
        module = sys.modules["pkg." + provider + "_client"]
        if provider == "weknora":
            client = module.AsyncWeKnoraClient("test", BASE)
            request = client.collect_artifacts(
                output, SESSION, ASSISTANT, [{"index": 0, "file_name": "out.csv"}], timeout
            )
        elif provider == "langflow":
            client = module.AsyncLangflowClient("test", BASE, timeout=timeout)
            final = Vendor("langflow", "no_input").langflow("/api/v1/run/" + FLOW, {}).json()
            request = (
                client.upload_input(FLOW, item)
                if operation == "upload"
                else client.collect_files(output, final, FLOW, SESSION, [])
            )
        elif provider == "multica":
            client = module.AsyncMulticaClient(BASE, "test", "ws", timeout=timeout)
            response = Vendor("multica", "default").multica(f"/api/chat/sessions/{SESSION}/messages/page", {}).json()
            request = (
                client.upload_chat_input(SESSION, item)
                if operation == "upload"
                else client.collect_chat_reply(output, response["messages"][-1], SESSION, "task", AGENT, None)
            )
        else:
            client = module.AsyncDeerFlowClient(BASE)
            update = {
                "tools": {
                    "messages": [{"type": "tool", "tool_call_id": "task", "content": "Successfully presented files"}],
                    "artifacts": ["/mnt/user-data/outputs/report.csv"],
                }
            }
            request = (
                client.upload_input(SESSION, item, timeout)
                if operation == "upload"
                else client.collect_presented(output, SESSION, update, timeout)
            )
        with pytest.raises(TimeoutError):
            await request
    assert 0 < body.sent < 60 and body.closed
    output.add.assert_not_awaited()
