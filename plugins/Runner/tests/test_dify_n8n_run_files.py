"""Service-protocol file records, Host authorization and terminal delivery."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langbot_plugin.api.entities.builtin.runner import InputAttachment
from langbot_plugin.api.proxies.runner import RunnerAPIProxy
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

from tests.test_native_parity_external import ctx, kind, load_runner

FILE_URL = "/files/5d840d0f-951d-463d-8acc-281e4a99c603/file-preview?timestamp=1&nonce=n&sign=s"
FILE = b"generated workbook"
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def context(config, *, grant=True):
    value = ctx(config)
    flags = value.context.available_apis.model_copy(update={"input_attachments": True, "run_outputs": grant})
    value.context = value.context.model_copy(update={"available_apis": flags})
    value.delivery = value.delivery.model_copy(
        update={"automatic_reply": True, "reply_target": {"target_type": "group", "target_id": "current"}}
    )
    value._api = SimpleNamespace(
        register_run_output=AsyncMock(return_value=SimpleNamespace(id="owned-output")),
        read_input_attachment=AsyncMock(
            return_value=SimpleNamespace(ref="att-1", name="orders.xlsx", mime_type=MIME, data=b"current source")
        ),
    )
    return value


def transport(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: original(transport=httpx.MockTransport(handler), **opts))


def selected(events):
    return [f for e in events for f in e.data.get("file_ids", [])]


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["sse", "blocking", "workflow"])
async def test_dify_file_protocols_keep_inputs_and_service_credentials_separate(monkeypatch, form):
    with load_runner("dify-agent") as (module, runner):
        value = context(
            {
                "api-key": "fixture-secret",
                "base-url": "https://configured.test/v1",
                "app-type": "workflow" if form == "workflow" else "chat",
                "response-mode": "blocking" if form == "blocking" else "streaming",
            }
        )
        item = {
            "url": FILE_URL,
            "type": "document",
            "belongs_to": "assistant",
            "filename": "summary.xlsx",
            "mime_type": MIME,
        }
        downloads = []

        def endpoint(req):
            if req.method == "GET":
                assert req.url.host == "configured.test" and req.url.path == FILE_URL.split("?")[0]
                assert "authorization" not in req.headers
                assert req.headers["accept-encoding"] == "identity"
                downloads.append(str(req.url))
                return httpx.Response(200, content=FILE, headers={"content-type": MIME})
            assert req.headers["authorization"] == "Bearer fixture-secret"
            request = json.loads(req.content)
            expected = request["response_mode"]
            if form == "blocking":
                assert expected == "blocking"
                return httpx.Response(200, json={"event": "message", "answer": "done", "message_files": [item]})
            assert expected == "streaming"
            if form == "workflow":
                stream = [
                    {
                        "event": "workflow_finished",
                        "data": {
                            "status": "succeeded",
                            "outputs": {"report": {**item, "dify_model_identity": "__dify__file__"}, "answer": "done"},
                        },
                    }
                ]
            else:
                stream = [
                    {"event": "message_file", **item},
                    {"event": "message", "answer": "done"},
                    {
                        "event": "message_end",
                        "files": [item, {**item, "belongs_to": "user", "url": "/files/never-get-this"}],
                    },
                ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join("data: " + json.dumps(e) + "\n\n" for e in stream).encode(),
            )

        transport(monkeypatch, endpoint)
        events = [event async for event in runner.run(value)]
        assert kind(events[-1]) == "run.completed", events
        if module.RemoteOutputs is None:
            assert not downloads and not selected(events)
        else:
            assert len(downloads) == 1 and selected(events) == ["owned-output"]
            value._api.register_run_output.assert_awaited_once()
            assert value._api.register_run_output.await_args.args == ("summary.xlsx", FILE)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["foreign", "redirect", "interrupted", "user_only", "plain_url", "disabled"])
async def test_dify_files_need_explicit_source_and_completed_turn(monkeypatch, failure):
    with load_runner("dify-agent") as (module, runner):
        value = context(
            {"api-key": "test", "base-url": "https://configured.test/v1", "output-files-enabled": failure != "disabled"}
        )
        reads = []

        def endpoint(req):
            if req.method == "GET":
                reads.append(req.url.host)
                return httpx.Response(302, headers={"location": "https://other.test/else"})
            item = {"type": "document", "belongs_to": "assistant", "url": FILE_URL}
            if failure == "foreign":
                item["url"] = "https://other.test" + FILE_URL
            if failure == "user_only":
                item["belongs_to"] = "user"
            stream = [{"event": "message", "answer": "https://other.test/plain"}]
            if failure != "plain_url":
                stream += [{"event": "message_file", **item}]
            if failure != "interrupted":
                stream += [{"event": "message_end", "files": []}]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join("data: " + json.dumps(e) + "\n\n" for e in stream).encode(),
            )

        transport(monkeypatch, endpoint)
        events = [e async for e in runner.run(value)]
        assert not selected(events)
        value._api.register_run_output.assert_not_awaited()
        if module.RemoteOutputs is not None and failure in {"foreign", "redirect", "interrupted"}:
            assert kind(events[-1]) == "run.failed"
        assert reads == (["configured.test"] if module.RemoteOutputs is not None and failure == "redirect" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "returned_url", "end_url", "end_owned", "expected_name"),
    [
        ("https://configured.test/dify/v1", FILE_URL, FILE_URL, True, "summary.xlsx"),
        ("https://configured.test/dify/v1", "/dify" + FILE_URL, "/dify" + FILE_URL, True, "summary.xlsx"),
        (
            "https://configured.test/dify/v1",
            "https://configured.test:443/dify" + FILE_URL,
            "https://configured.test/dify" + FILE_URL,
            True,
            "summary.xlsx",
        ),
        (
            "https://configured.test/dify/v1",
            FILE_URL,
            "/dify" + FILE_URL.split("?", 1)[0],
            False,
            "summary.xlsx",
        ),
        (
            "https://configured.test/tools/dify/v1",
            "/files/5d840d0f-951d-463d-8acc-281e4a99c603/image-preview?timestamp=1&nonce=n&sign=s",
            "/tools/dify/files/5d840d0f-951d-463d-8acc-281e4a99c603/image-preview",
            False,
            "output.png",
        ),
    ],
)
async def test_dify_subpath_base_url_preserves_prefix_and_deduplicates(
    monkeypatch, base_url, returned_url, end_url, end_owned, expected_name
):
    with load_runner("dify-agent") as (module, runner):
        value = context(
            {
                "api-key": "fixture-secret",
                "base-url": base_url,
                "app-type": "chat",
                "response-mode": "streaming",
            }
        )
        prefix = "/tools/dify" if "/tools/dify/" in base_url else "/dify"
        item = {
            "url": returned_url,
            "type": "image" if expected_name == "output.png" else "document",
            "belongs_to": "assistant",
            **({"filename": "summary.xlsx", "mime_type": MIME} if expected_name == "summary.xlsx" else {}),
        }
        end_item = {
            "url": end_url,
            "type": item["type"],
            **({"belongs_to": "assistant"} if end_owned else {}),
        }
        downloads = []

        def endpoint(req):
            if req.method == "GET":
                assert req.url.host == "configured.test"
                expected_suffix = returned_url.split("?", 1)[0]
                if expected_suffix.startswith("https://"):
                    expected_suffix = "/files/" + expected_suffix.split("/files/", 1)[1]
                elif expected_suffix.startswith(prefix + "/files/"):
                    expected_suffix = expected_suffix[len(prefix) :]
                assert req.url.path == prefix + expected_suffix
                assert req.url.query.decode("ascii") == returned_url.split("?", 1)[1]
                assert "authorization" not in req.headers
                downloads.append(str(req.url))
                return httpx.Response(
                    200,
                    content=FILE,
                    headers={"content-type": "image/png" if expected_name == "output.png" else MIME},
                )
            stream = [
                {"event": "message_file", **item},
                {"event": "message", "answer": "done"},
                {
                    "event": "message_end",
                    "files": [end_item, {"url": "https://[::1"}],
                },
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join("data: " + json.dumps(e) + "\n\n" for e in stream).encode(),
            )

        transport(monkeypatch, endpoint)
        events = [event async for event in runner.run(value)]
        assert kind(events[-1]) == "run.completed", events
        if module.RemoteOutputs is None:
            assert not downloads and not selected(events)
        else:
            assert len(downloads) == 1
            assert selected(events) == ["owned-output"]
            value._api.register_run_output.assert_awaited_once()
            assert value._api.register_run_output.await_args.args == (expected_name, FILE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "/other" + FILE_URL,
        "//configured.test/dify" + FILE_URL,
        "/dify/files/../secret",
        "/files/tools/../../../etc/passwd",
        "/files/probe.png",
        "/dify" + FILE_URL + "#frag",
        "/dify" + FILE_URL + "#",
        "https://user@configured.test/dify" + FILE_URL,
        "https://configured.test:8443/dify" + FILE_URL,
        "https://configured.test:bad/dify" + FILE_URL,
    ],
)
async def test_dify_subpath_rejects_unsafe_or_out_of_scope_file_urls(monkeypatch, bad_url):
    with load_runner("dify-agent") as (module, runner):
        value = context({"api-key": "test", "base-url": "https://configured.test/dify/v1"})
        if module.RemoteOutputs is None:
            pytest.skip("Requires RemoteOutputs")
        reads = []

        def endpoint(req):
            if req.method == "GET":
                reads.append(str(req.url))
                return httpx.Response(200, content=FILE)
            stream = [
                {"event": "message_file", "type": "document", "belongs_to": "assistant", "url": bad_url},
                {"event": "message", "answer": "done"},
                {"event": "message_end", "files": []},
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join("data: " + json.dumps(e) + "\n\n" for e in stream).encode(),
            )

        transport(monkeypatch, endpoint)
        events = [e async for e in runner.run(value)]
        assert kind(events[-1]) == "run.failed"
        assert events[-1].data["code"] == "dify.output_file_origin"
        assert reads == []
        value._api.register_run_output.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["body", "json", "ignore", "disabled"])
async def test_n8n_transmits_authorized_bytes_and_registers_only_binary_response(monkeypatch, form):
    with load_runner("n8n-agent") as (module, runner):
        value = context(
            {
                "webhook-url": "https://configured.test/webhook/qa",
                "response-handling": "ignore" if form == "ignore" else "reply",
                "output-files-enabled": form != "disabled",
            }
        )
        value.input.attachments = [InputAttachment(ref="att-1", type="file", name="orders.xlsx")]
        requests = []

        class Unread(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise AssertionError("ignored webhook body was read")
                yield b""

        def endpoint(req):
            assert req.url.host == "configured.test"
            if module.RemoteOutputs is not None and form in {"json", "body"}:
                assert req.headers["accept-encoding"] == "identity"
            requests.append(json.loads(req.content))
            if form == "ignore":
                return httpx.Response(202, stream=Unread(), headers={"content-type": MIME})
            if form in {"json", "disabled"}:
                return httpx.Response(
                    200,
                    json={
                        "json": {"response": "finished"},
                        "binary": {
                            "out": {
                                "fileName": "summary.xlsx",
                                "mimeType": MIME,
                                "data": base64.b64encode(FILE).decode(),
                            }
                        },
                    },
                )
            return httpx.Response(
                200,
                headers={"content-type": MIME, "content-disposition": 'attachment; filename="summary.xlsx"'},
                content=FILE,
            )

        transport(monkeypatch, endpoint)
        events = [e async for e in runner.run(value)]
        (payload,) = requests
        if module.RemoteOutputs is None:
            assert "binary" not in payload and not selected(events)
            return
        assert kind(events[-1]) == "run.completed", events
        assert payload["binary"] == {
            "att-1": {"fileName": "orders.xlsx", "mimeType": MIME, "data": base64.b64encode(b"current source").decode()}
        }
        assert payload["attachments"][0]["ref"] == "att-1"
        if form in {"ignore", "disabled"}:
            value._api.register_run_output.assert_not_awaited()
        else:
            assert selected(events) == ["owned-output"]
            assert value._api.register_run_output.await_args.args == ("summary.xlsx", FILE)
        assert base64.b64encode(FILE).decode() not in str([e.data for e in events])


@pytest.mark.asyncio
@pytest.mark.parametrize("in_history", [True, False])
async def test_dify_blocking_resolves_only_this_message(monkeypatch, in_history):
    with load_runner("dify-agent") as (module, runner):
        value = context({"api-key": "test", "base-url": "https://configured.test/v1", "response-mode": "blocking"})
        conv = "2dc0a7fb-c31c-45ae-ab05-42c0062751d0"
        msg = "a493675f-b828-422a-b28f-06abbb1f30e7"
        user = None
        path = []

        def endpoint(req):
            nonlocal user
            path.append(req.url.path)
            if req.url.path == "/v1/chat-messages":
                user = json.loads(req.content)["user"]
                return httpx.Response(200, json={"answer": "ready", "message_id": msg, "conversation_id": conv})
            if req.url.path == "/v1/messages":
                assert req.headers["authorization"] == "Bearer test"
                assert req.url.params["conversation_id"] == conv and req.url.params["user"] == user
                item = {"belongs_to": "assistant", "filename": "summary.xlsx", "url": FILE_URL}
                other = {"id": "6f443c49-4880-49e6-9dc0-721f74f8b4f9", "message_files": [{**item, "url": "/never"}]}
                rows = [other, {"id": msg, "conversation_id": conv, "message_files": [item]}] if in_history else [other]
                return httpx.Response(200, json={"data": rows})
            assert req.url.path == FILE_URL.split("?")[0] and "authorization" not in req.headers
            return httpx.Response(200, content=FILE, headers={"Content-Type": MIME})

        transport(monkeypatch, endpoint)
        events = [e async for e in runner.run(value)]
        assert kind(events[-1]) == "run.completed", events
        if module.RemoteOutputs is None:
            assert path == ["/v1/chat-messages"]
        else:
            assert path == ["/v1/chat-messages", "/v1/messages"] + ([FILE_URL.split("?")[0]] if in_history else [])
            assert selected(events) == (["owned-output"] if in_history else [])


@pytest.mark.asyncio
async def test_disabled_workflow_preserves_text_without_exposing_structured_file(monkeypatch):
    with load_runner("dify-agent") as (_, runner):
        value = context(
            {
                "api-key": "test",
                "base-url": "https://configured.test/v1",
                "app-type": "workflow",
                "output-files-enabled": False,
            }
        )

        def endpoint(req):
            assert req.method == "POST"
            doc = {"dify_model_identity": "__dify__file__", "url": FILE_URL}
            return httpx.Response(
                200, json={"data": {"status": "succeeded", "outputs": {"report": doc, "answer": "done"}}}
            )

        transport(monkeypatch, endpoint)
        events = [e async for e in runner.run(value)]
        assert kind(events[-1]) == "run.completed" and "done" in str(events)
        assert FILE_URL not in str(events) and not selected(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("inline", [True, False])
async def test_n8n_item_list_requires_inline_binary_bytes(monkeypatch, inline):
    with load_runner("n8n-agent") as (module, runner):
        value = context({"webhook-url": "https://configured.test/webhook/qa"})
        entry = {
            "mimeType": MIME,
            "fileName": "summary.xlsx",
            **({"data": base64.b64encode(FILE).decode()} if inline else {"id": "private-store-id"}),
        }
        transport(monkeypatch, lambda _: httpx.Response(200, json=[{"json": {}, "binary": {"result": entry}}]))
        events = [e async for e in runner.run(value)]
        if module.RemoteOutputs is not None and inline:
            assert kind(events[-1]) == "run.completed" and selected(events) == ["owned-output"]
        else:
            assert kind(events[-1]) == "run.failed" and not selected(events)
            value._api.register_run_output.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["dify", "n8n"])
async def test_file_reply_preserves_each_text_segment_once(monkeypatch, provider):
    with load_runner(provider + "-agent") as (module, runner):
        value = context(
            {
                "api-key": "test",
                "base-url": "https://configured.test/v1",
                "webhook-url": "https://configured.test/webhook/qa",
            }
        )
        segments = ["a", "b", "c", "d", "e", "f", "g", "h", "i"]
        if provider == "dify":
            expected = "".join(segments)
            item = {"url": FILE_URL, "filename": "summary.xlsx", "belongs_to": "assistant"}
            events = [{"event": "message", "answer": s} for s in segments]
            events += [{"event": "message_file", **item}, {"event": "message_end", "files": [item]}]
            reply = httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content="".join("data: " + json.dumps(e) + "\n\n" for e in events),
            )
        else:
            expected = "first\nsecond"
            reply = httpx.Response(
                200,
                json=[
                    {"json": {"response": "first"}},
                    {
                        "json": {"response": "second"},
                        "binary": {
                            "report": {
                                "fileName": "summary.xlsx",
                                "mimeType": MIME,
                                "data": base64.b64encode(FILE).decode(),
                            }
                        },
                    },
                ],
            )
        transport(monkeypatch, lambda req: httpx.Response(200, content=FILE) if req.method == "GET" else reply)
        result = [event async for event in runner.run(value)]
        if module.RemoteOutputs is None:
            assert not selected(result)
            return
        assert selected(result) == ["owned-output"]
        chunks = [e.data["chunk"] for e in result if kind(e) == "message.delta"]
        assert len(chunks) >= 2 and chunks[-1]["all_content"] == expected
        (final,) = [e for e in result if kind(e) == "message.completed"]
        assert final.data["message"]["content"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", [True, False])
async def test_n8n_incomplete_json_never_replies_with_encoded_envelope(monkeypatch, grant):
    with load_runner("n8n-agent") as (_, runner):
        value = context({"webhook-url": "https://configured.test/webhook/qa"}, grant=grant)
        transport(
            monkeypatch,
            lambda req: httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=b'{"binary":{"file":{"mimeType":"application/pdf","data":"YWJj',
            ),
        )
        result = [e async for e in runner.run(value)]
        assert [kind(e) for e in result] == ["run.failed"]
        assert result[-1].data["code"] == "n8n.response_invalid"
        assert "YWJj" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, "failed"])
async def test_dify_requires_confirmed_workflow_success_to_read_files(monkeypatch, status):
    with load_runner("dify-agent") as (module, runner):
        value = context({"base-url": "https://configured.test/v1", "api-key": "test", "app-type": "workflow"})

        def endpoint(req):
            assert req.method == "POST"
            doc = {"dify_model_identity": "__dify__file__", "url": FILE_URL}
            return httpx.Response(200, json={"data": {"status": status, "outputs": {"report": doc, "answer": "text"}}})

        transport(monkeypatch, endpoint)
        result = [e async for e in runner.run(value)]
        assert not selected(result)
        if module.RemoteOutputs is not None:
            assert kind(result[-1]) == "run.failed" and result[-1].data["code"] == "dify.output_incomplete"


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_n8n_reads_all_requested_inputs_before_one_webhook(monkeypatch, batch):
    with load_runner("n8n-agent") as (module, runner):
        value = context({"webhook-url": "https://configured.test/webhook/qa"})
        if module.iter_remote_inputs is None:
            pytest.skip("SDK has no remote input API")
        if batch and not hasattr(value.context.available_apis, "input_attachment_batches"):
            pytest.skip("SDK predates batch reads")
        if batch:
            value.context.available_apis.input_attachment_batches = True
        files = {"att-2": b"first", "att-1": b"second"}
        value.input.attachments = [
            InputAttachment(ref=ref, name="orders.xlsx", size=len(data), type="file") for ref, data in files.items()
        ]
        items = [
            {"ref": ref, "size": len(data), "content": base64.b64encode(data).decode()} for ref, data in files.items()
        ]
        rpc = AsyncMock(side_effect=[{"items": items}] if batch else items)
        value._api = RunnerAPIProxy(ctx=value, plugin_runtime_handler=SimpleNamespace(call_action=rpc))
        requests = []

        def endpoint(req):
            requests.append(json.loads(req.content)["binary"])
            return httpx.Response(200, json={"response": "done"})

        transport(monkeypatch, endpoint)
        events = [e async for e in runner.run(value)]
        assert kind(events[-1]) == "run.completed", events
        (binary,) = requests
        assert list(binary) == list(files)
        assert {ref: base64.b64decode(item["data"], validate=True) for ref, item in binary.items()} == files
        expected = [{"refs": list(files)}] if batch else [{"ref": ref} for ref in files]
        assert [call.args[:2] for call in rpc.await_args_list] == [
            (PluginToRuntimeAction.READ_INPUT_ATTACHMENT, {"run_id": value.run_id, **body}) for body in expected
        ]
