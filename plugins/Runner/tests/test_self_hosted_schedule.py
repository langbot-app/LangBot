"""Check scheduled turns at each self-hosted provider's HTTP boundary."""

import json

import httpx
import pytest

from tests.test_coding_schedule_input import scheduled
from tests.test_native_parity_external import contents, kind, load_runner
from tests.test_self_hosted_file_exchange import AGENT, CONFIG, REPLY, SESSION, Vendor


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "instruction"),
    [
        ("deerflow", "汇总今天的工单"),
        ("langflow", "汇总今天的工单"),
        ("weknora", "汇总今天的工单"),
        ("multica", "汇总今天的工单"),
        ("multica", "/multica help"),
    ],
)
async def test_schedule_sends_instruction_once_as_user_text(monkeypatch, tmp_path, provider, instruction):
    context = scheduled(tmp_path)
    context.config = {**CONFIG[provider], "output-files-enabled": False}
    context.event.data.pop("task_mode")
    context.event.data.update(instruction=instruction, instruction_author="member")
    context.delivery.supports_streaming = False
    context.delivery.automatic_reply = False
    context.delivery.reply_target = {"target_type": "group", "target_id": "42"}
    context.state.conversation.update(
        {
            "external.thread_id": SESSION,
            "external.session_id": SESSION,
            "multica.session_id": SESSION,
            "multica.session_agent_id": AGENT,
        }
    )

    vendor = Vendor(provider, "off")
    vendor.read_inputs = False
    requests = []

    def handle(request):
        if request.method == "POST":
            requests.append(json.loads(request.content))
        return vendor.handle(request)

    original = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handle)
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    with load_runner(provider + "-agent") as (_, runner):
        runner.bind_runtime(plugin_runtime_handler=None)
        results = [result async for result in runner.run(context)]

    assert kind(results[-1]) == "run.completed", results[-1].data
    (payload,) = requests
    if provider == "deerflow":
        assert payload["input"]["messages"] == [{"role": "user", "content": instruction}]
    else:
        key = {"multica": "content", "weknora": "query", "langflow": "input_value"}[provider]
        assert payload[key] == instruction
    assert contents(results) == [REPLY]
    assert context.input.to_text() == ""
