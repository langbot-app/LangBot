"""Native parity against real Runner/SDK types; provider I/O stays local."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from langbot_plugin.api.entities.builtin.runner import (
    ActorContext,
    AgentEventContext,
    AgentInput,
    AgentResources,
    AgentRunState,
    AgentRuntimeContext,
    AgentTrigger,
    ConversationContext,
    DeliveryContext,
    RunnerContext,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_provider_network(monkeypatch):
    import httpx

    async def denied(*args, **kwargs):
        raise AssertionError("Provider network is forbidden in parity tests")

    original_send = httpx.AsyncClient.send

    async def guarded(client, *args, **kwargs):
        if isinstance(client._transport, httpx.MockTransport):
            return await original_send(client, *args, **kwargs)
        return await denied()

    monkeypatch.setattr(httpx.AsyncClient, "send", guarded)


@contextmanager
def load_runner(plugin):
    saved = {k: v for k, v in sys.modules.items() if k == "pkg" or k.startswith("pkg.")}
    for k in saved:
        del sys.modules[k]
    path = ROOT / plugin
    sys.path.insert(0, str(path))
    try:
        spec = importlib.util.spec_from_file_location(
            "external_parity_" + plugin.replace("-", "_"), path / "components/runner/default.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module, object.__new__(module.DefaultRunner)
    finally:
        sys.path.remove(str(path))
        for k in list(sys.modules):
            if k == "pkg" or k.startswith("pkg."):
                del sys.modules[k]
        sys.modules.update(saved)


def ctx(config=None, state=None, text="hello"):
    return RunnerContext(
        run_id="external-parity-run",
        trigger=AgentTrigger(type="message.received"),
        event=AgentEventContext(event_id="fixture-event", event_type="message.received", source="test"),
        conversation=ConversationContext(conversation_id="local-conversation", session_id="local-session"),
        input=AgentInput(text=text),
        delivery=DeliveryContext(surface="test", supports_streaming=True),
        resources=AgentResources(),
        state=AgentRunState(conversation=state or {}),
        runtime=AgentRuntimeContext(),
        actor=ActorContext(actor_type="user", actor_id="parity-sender"),
        config=config or {},
    )


def collect(generator):
    async def run():
        return [result async for result in generator]

    return asyncio.run(run())


def kind(result):
    return getattr(result.type, "value", str(result.type))


def contents(results):
    messages = [
        r.data.get("message", r.data.get("chunk", {}))
        for r in results
        if kind(r) in {"message.delta", "message.completed"}
    ]
    return [message["content"] for message in messages if message.get("content")]


@pytest.mark.parametrize("value", ["false", 0, 1, None, [], {}])
def test_dify_remove_think_rejects_non_boolean(value):
    with load_runner("dify-agent") as (m, runner):
        with pytest.raises(m.DifyConfigError, match="remove-think must be a boolean"):
            runner._validate_config(ctx({"api-key": "fixture", "remove-think": value}))


@pytest.mark.parametrize("app", ["chat", "chatflow", "agent", "workflow"])
@pytest.mark.parametrize("remove", [False, True])
def test_dify_remove_think_is_applied_by_actual_run(monkeypatch, app, remove):
    with load_runner("dify-agent") as (m, runner):

        class Client:
            def __init__(self, **kwargs):
                pass

            async def chat_messages(self, **kwargs):
                yield {"event": "message", "answer": "<think>private reasoning</think>public answer"}
                yield {"event": "message_end"}

            async def workflow_run(self, **kwargs):
                yield {
                    "event": "workflow_finished",
                    "data": {"outputs": {"summary": "<think>private reasoning</think>public answer"}},
                }

        monkeypatch.setattr(m, "AsyncDifyClient", Client)
        results = collect(runner.run(ctx({"api-key": "fixture", "app-type": app, "remove-think": remove})))
        assert kind(results[-1]) == "run.completed"
        visible = json.dumps(contents(results))
        assert "public answer" in visible
        assert ("private reasoning" in visible) is (not remove)


def test_dify_native_cumulative_chat_chunks_do_not_duplicate():
    with load_runner("dify-agent") as (m, runner):

        class Client:
            async def chat_messages(self, **kwargs):
                for text in ["hel", "hello", " world"]:
                    yield {"event": "message", "answer": text}
                yield {"event": "message_end"}

        results = collect(runner._run_chat_or_agent(ctx(), Client(), {}, "hi", "user", "", [], "chat", False))
        assert contents(results)[-1] == "hello world"


@pytest.mark.parametrize("app_type", ["chat", "agent"])
@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([("agent_message", "23"), ("message", "23")], "23"),
        ([("agent_message", "Thinking"), ("message", "Final"), ("message", " answer")], "Final answer"),
        ([("agent_message", "2"), ("agent_message", "3"), ("message", "23")], "23"),
        ([("agent_message", "ha"), ("agent_message", "ha")], "haha"),
        ([("message", "ha"), ("message", "ha")], "haha"),
        ([("message", "Final"), ("agent_message", "process")], "Final"),
        ([("agent_message", "hel"), ("agent_message", "hello")], "hello"),
    ],
)
def test_dify_agent_process_and_final_answer_are_separate(app_type, events, expected):
    with load_runner("dify-agent") as (_, runner):

        class Client:
            async def chat_messages(self, **kwargs):
                for event_type, answer in events:
                    yield {"event": event_type, "answer": answer, "conversation_id": "external-conversation"}
                yield {"event": "message_end"}

        results = collect(runner._run_chat_or_agent(ctx(), Client(), {}, "hi", "user", "", [], app_type, False))
        assert contents(results) == [expected]
        updates = [result for result in results if kind(result) == "state.updated"]
        assert updates[-1].data["value"] == "external-conversation"


def test_dify_agent_final_replaces_streamed_process_snapshot():
    with load_runner("dify-agent") as (_, runner):

        class Client:
            async def chat_messages(self, **kwargs):
                for _ in range(8):
                    yield {"event": "agent_message", "answer": "process "}
                yield {"event": "message", "answer": "23"}
                yield {"event": "message_end"}

        results = collect(runner._run_chat_or_agent(ctx(), Client(), {}, "hi", "user", "", [], "agent", False))
        messages = [result.data["chunk"] for result in results if kind(result) == "message.delta"]
        assert messages[0]["is_final"] is False
        assert messages[-1]["content"] == "23"
        assert sum(bool(message["is_final"]) for message in messages) == 1


def test_dify_118_live_event_order_does_not_repeat_terminal_answer():
    with load_runner("dify-agent") as (_, runner):

        class Client:
            async def chat_messages(self, **kwargs):
                yield {"event": "agent_thought", "tool": "", "thought": "", "observation": ""}
                yield {"event": "agent_message", "answer": "2"}
                yield {"event": "agent_thought", "tool": "", "thought": "", "observation": ""}
                yield {"event": "agent_message", "answer": "3"}
                yield {"event": "message", "answer": "23"}
                yield {"event": "message_end"}

        results = collect(runner._run_chat_or_agent(ctx(), Client(), {}, "hi", "user", "", [], "agent", False))
        final = [
            result.data["chunk"]["content"]
            for result in results
            if kind(result) == "message.delta" and result.data["chunk"]["is_final"]
        ]
        assert final == ["23"]


def test_dify_unclosed_think_never_visible_on_pause():
    with load_runner("dify-agent") as (m, runner):

        class Client:
            async def chat_messages(self, **kwargs):
                yield {"event": "message", "answer": "safe<think>private reasoning"}
                yield {"event": "message_end"}

        results = collect(runner._run_chat_or_agent(ctx(), Client(), {}, "hi", "user", "", [], "chat", True))
        assert contents(results) == ["safe"]


# HTTPX itself encodes requests and iterates real Response streams. No provider
# socket is opened: every request is intercepted by an in-process MockTransport.
def http_fixture(monkeypatch, module, payload, status=200, headers=None):
    import httpx

    requests = []
    original = httpx.AsyncClient

    class Bytes(httpx.AsyncByteStream):
        async def __aiter__(self):
            for pos in range(0, len(payload), 8192):
                yield payload[pos : pos + 8192]

    def respond(request):
        requests.append(request)
        return httpx.Response(status, stream=Bytes(), request=request, headers=headers)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: original(transport=transport, **kw))
    return requests


def client_module(plugin):
    return sys.modules["pkg." + plugin.removesuffix("-agent") + "_client"]


def streamed_request(plugin, m):
    assert plugin == "dify-agent", plugin
    return m.AsyncDifyClient("fixture").chat_messages({}, "hi", "fixture-user")


@pytest.mark.parametrize("plugin", ["dify-agent"])
@pytest.mark.parametrize("oversize", ["line", "total", "error_body"])
def test_native_client_limits_are_enforced_on_actual_http_stream(monkeypatch, plugin, oversize):
    with load_runner(plugin):
        m = client_module(plugin)
        if oversize == "line":
            payload = b'data: {"content":"' + b"x" * (1024 * 1024) + b'"}\n\n'
        elif oversize == "total":
            keepalive = b": " + b"x" * 8000 + b"\n\n"
            payload = keepalive * (16 * 1024 * 1024 // len(keepalive) + 1)
        else:
            payload = b"x" * (1024 * 1024 + 1)
        http_fixture(monkeypatch, m, payload, status=500 if oversize == "error_body" else 200)
        with pytest.raises(Exception, match="limit"):
            collect(streamed_request(plugin, m))


@pytest.mark.parametrize("status", [200, 201])
@pytest.mark.parametrize("wrapped", [False, True])
def test_dify_upload_native_success_shapes(monkeypatch, status, wrapped):
    with load_runner("dify-agent"):
        m = client_module("dify-agent")
        payload = {"id": "fixture-upload"}
        if wrapped:
            payload = {"data": payload}
        http_fixture(monkeypatch, m, json.dumps(payload).encode(), status)
        result = asyncio.run(m.AsyncDifyClient("fixture").upload_file("file.txt", b"hi", "text/plain", "user"))
        assert result["id"] == "fixture-upload"


@pytest.mark.parametrize("payload", [b"null", b"[]", b'{"data":{}}', b'{"id":5}', b"bad fixture-private"])
def test_dify_invalid_upload_response_is_safe(monkeypatch, payload, caplog):
    with load_runner("dify-agent"):
        m = client_module("dify-agent")
        http_fixture(monkeypatch, m, payload, 201)
        with pytest.raises(m.DifyAPIError) as error:
            asyncio.run(m.AsyncDifyClient("fixture").upload_file("file.txt", b"hi", "text/plain", "user"))
        assert "fixture-private" not in str(error.value) + caplog.text


def test_dify_upload_native_size_limit_prevents_http(monkeypatch):
    with load_runner("dify-agent"):
        m = client_module("dify-agent")
        requests = http_fixture(monkeypatch, m, b'{"id":"file"}', 201)
        with pytest.raises(m.DifyAPIError, match="limit"):
            asyncio.run(
                m.AsyncDifyClient("fixture").upload_file("file", b"x" * (10 * 1024 * 1024 + 1), "text/plain", "user")
            )
        assert not requests


def test_native_nonstream_response_limit(monkeypatch):
    with load_runner("dify-agent"):
        m = client_module("dify-agent")
        payload = b'{"data":{"id":"' + b"x" * (1024 * 1024) + b'"}}'
        http_fixture(monkeypatch, m, payload, 200)
        with pytest.raises(Exception, match="limit"):
            asyncio.run(m.AsyncDifyClient("fixture").upload_file("file", b"hi", "text/plain", "user"))


@pytest.mark.parametrize("method", ["chat_messages", "workflow_run", "workflow_submit"])
def test_dify_sse_done_sentinel_and_object_validation(monkeypatch, method):
    with load_runner("dify-agent"):
        m = client_module("dify-agent")
        payload = b'data: {"event":"message_end"}\n\ndata: [DONE]\n'
        http_fixture(monkeypatch, m, payload)
        client = m.AsyncDifyClient("fixture")
        if method == "chat_messages":
            stream = client.chat_messages({}, "hi", "user")
        elif method == "workflow_run":
            stream = client.workflow_run({}, "user")
        else:
            stream = client.workflow_submit("form", "workflow", {}, "user")
        assert collect(stream) == [{"event": "message_end"}]


def test_bounded_nonstream_keeps_gzip_response_semantics(monkeypatch):
    import gzip

    with load_runner("dify-agent"):
        m = client_module("dify-agent")
        data = {"id": "file", "thread_id": "thread", "data": {"id": "session"}}
        http_fixture(monkeypatch, m, gzip.compress(json.dumps(data).encode()), headers={"Content-Encoding": "gzip"})
        result = asyncio.run(m.AsyncDifyClient("fixture").upload_file("file", b"hi", "text/plain", "user"))
        assert result["id"] == "session"


@pytest.mark.parametrize("payload", [b"null", b"[]", b'"scalar"', b"not-json fixture-private"])
def test_dify_sse_nonobject_or_invalid_json_is_safe(monkeypatch, payload, caplog):
    with load_runner("dify-agent"):
        m = client_module("dify-agent")
        http_fixture(monkeypatch, m, b"data: " + payload + b"\n")
        with pytest.raises(m.DifyAPIError) as error:
            collect(streamed_request("dify-agent", m))
        assert "fixture-private" not in str(error.value) + caplog.text


@pytest.mark.parametrize("sentinel", [False, True], ids=["eof", "done"])
@pytest.mark.parametrize(
    ("app_type", "events", "completed", "finals"),
    [
        ("chat", [{"event": "message", "answer": "draft"}], False, []),
        ("agent", [{"event": "agent_message", "answer": "draft"}], False, []),
        ("chatflow", [{"event": "message", "answer": "direct"}, {"event": "message_end"}], True, ["direct"]),
        (
            "chatflow",
            [{"event": "workflow_started"}, {"event": "message", "answer": "draft"}],
            False,
            [],
        ),
        (
            "chatflow",
            [{"event": "workflow_started"}, {"event": "message", "answer": "answer"}, {"event": "message_end"}],
            False,
            ["answer"],
        ),
        (
            "chatflow",
            [
                {"event": "workflow_started"},
                {"event": "message", "answer": "answer"},
                {"event": "message_end"},
                {"event": "workflow_finished", "data": {}},
            ],
            True,
            ["answer"],
        ),
        ("workflow", [{"event": "text_chunk", "data": {"text": "draft"}}], False, []),
        (
            "workflow",
            [{"event": "node_finished", "data": {"node_type": "answer", "outputs": {"answer": "answer"}}}],
            False,
            ["answer"],
        ),
        (
            "workflow",
            [
                {"event": "node_finished", "data": {"node_type": "answer", "outputs": {"answer": "first"}}},
                {"event": "node_finished", "data": {"node_type": "answer", "outputs": {"answer": "second"}}},
                {"event": "workflow_finished", "data": {"outputs": {}}},
            ],
            True,
            ["first", "second"],
        ),
    ],
)
def test_dify_eof_requires_a_run_terminal_event(monkeypatch, app_type, events, completed, finals, sentinel):
    with load_runner("dify-agent") as (_, runner):
        payload = b"".join(
            b"data: " + json.dumps({"conversation_id": "provider-room", **event}).encode() + b"\n\n" for event in events
        )
        if sentinel:
            payload += b"data: [DONE]\n\n"
        requests = http_fixture(
            monkeypatch, client_module("dify-agent"), payload, headers={"Content-Type": "text/event-stream"}
        )
        results = collect(runner.run(ctx({"api-key": "fixture", "app-type": app_type})))
        assert len(requests) == 1
        assert (
            contents([r for r in results if kind(r) == "message.delta" and r.data["chunk"].get("is_final")]) == finals
        )
        if completed:
            assert kind(results[-1]) == "run.completed"
        else:
            assert kind(results[-1]) == "run.failed"
            assert results[-1].data["code"] == "dify.response_invalid"
            assert not any(kind(result) in {"run.completed", "state.updated"} for result in results)


def test_dify_native_stream_emits_before_message_end():
    with load_runner("dify-agent") as (m, runner):
        reached_end = False

        class Client:
            async def chat_messages(self, **kwargs):
                nonlocal reached_end
                for _ in range(8):
                    yield {"event": "message", "answer": "x"}
                reached_end = True
                yield {"event": "message_end"}

        async def first():
            stream = runner._run_chat_or_agent(ctx(), Client(), {}, "hi", "user", "", [], "chat", False)
            try:
                result = await anext(stream)
                assert not reached_end
                assert contents([result]) == ["xxxxxxxx"]
                assert result.data["chunk"]["is_final"] is False
            finally:
                await stream.aclose()

        asyncio.run(first())


def test_dify_answer_node_has_final_visible_response_without_message_events():
    with load_runner("dify-agent") as (m, runner):

        class Client:
            async def chat_messages(self, **kwargs):
                yield {"event": "node_finished", "data": {"node_type": "answer", "outputs": {"answer": "ok"}}}
                yield {"event": "workflow_finished", "data": {}}

        results = collect(runner._run_chat_or_agent(ctx(), Client(), {}, "hi", "user", "", [], "chatflow", False))
        assert kind(results[-1]) == "run.completed"
        finals = [r for r in results if kind(r) == "message.delta" and r.data["chunk"]["is_final"]]
        assert contents(finals) == ["ok"]


def test_dify_resume_actual_http_preserves_form_action_and_user(monkeypatch):
    with load_runner("dify-agent"):
        m = client_module("dify-agent")
        requests = http_fixture(monkeypatch, m, b'data: {"event":"workflow_finished","data":{}}\n')
        events = collect(
            m.AsyncDifyClient("fixture", "https://example.invalid/prefix/v1").workflow_submit(
                "form-fixture", "workflow-fixture", {"field": " exact "}, "group_fixture", "action-fixture"
            )
        )
        assert len(requests) == 2
        assert requests[0].method == "POST"
        assert requests[0].url.path == "/prefix/v1/form/human_input/form-fixture"
        assert json.loads(requests[0].content) == {
            "inputs": {"field": " exact "},
            "user": "group_fixture",
            "action": "action-fixture",
        }
        assert requests[1].method == "GET"
        assert requests[1].url.path == "/prefix/v1/workflow/workflow-fixture/events"
        assert requests[1].url.params["user"] == "group_fixture"
        assert events == [{"event": "workflow_finished", "data": {}}]


@pytest.mark.parametrize("plugin", ["dify-agent"])
def test_native_sse_line_limit_counts_utf8_bytes(monkeypatch, plugin):
    with load_runner(plugin):
        m = client_module(plugin)
        payload = b'data: {"content":"' + ("中" * (1024 * 1024 // 3 + 1)).encode() + b'"}\n'
        http_fixture(monkeypatch, m, payload)
        with pytest.raises(Exception, match="limit"):
            collect(streamed_request(plugin, m))


def test_dify_native_file_url_is_downloaded_and_uploaded(monkeypatch):
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement

    with load_runner("dify-agent") as (m, runner):
        clientmod = client_module("dify-agent")
        requests = http_fixture(
            monkeypatch, clientmod, b"fixture document", headers={"content-type": "application/pdf"}
        )
        client = m.AsyncDifyClient("fixture")
        uploads = []

        async def upload(name, data, mime, user):
            uploads.append((name, data, mime, user))
            return {"id": "provider-upload"}

        client.upload_file = upload
        context = ctx()
        context.input.contents = [ContentElement.from_file_url("https://example.invalid/file.pdf", "report.pdf")]
        files = asyncio.run(runner._upload_input_files(context, client, "fixture-user"))
        assert len(requests) == 1 and requests[0].method == "GET"
        assert uploads == [("report.pdf", b"fixture document", "application/pdf", "fixture-user")]
        assert files == [{"type": "document", "transfer_method": "local_file", "upload_file_id": "provider-upload"}]


@pytest.mark.parametrize("url", ["file:///private/file", "ftp://example.invalid/file"])
def test_dify_file_url_does_not_gain_local_filesystem_access(url):
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement

    with load_runner("dify-agent") as (m, runner):
        context = ctx()
        context.input.contents = [ContentElement.from_file_url(url, "file")]
        with pytest.raises(m.DifyAPIError, match="HTTP"):
            asyncio.run(runner._upload_input_files(context, m.AsyncDifyClient("fixture"), "user"))


def test_dify_downloaded_file_keeps_native_upload_budget(monkeypatch):
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement

    with load_runner("dify-agent") as (m, runner):
        clientmod = client_module("dify-agent")
        http_fixture(monkeypatch, clientmod, b"x" * (10 * 1024 * 1024 + 1))
        context = ctx()
        context.input.contents = [ContentElement.from_file_url("https://example.invalid/file", "file")]
        with pytest.raises(m.DifyAPIError, match="limit"):
            asyncio.run(runner._upload_input_files(context, m.AsyncDifyClient("fixture"), "user"))
