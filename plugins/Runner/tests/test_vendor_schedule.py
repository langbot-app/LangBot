"""Check scheduled conversation turns at the provider client boundary."""

import pytest

from tests.test_coding_schedule_input import scheduled
from tests.test_native_parity_external import contents, kind, load_runner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "client", "config"),
    [
        ("coze", "AsyncCozeClient", {"bot-id": "bot", "user-id-source": "legacy-session"}),
        ("dashscope", "DashScopeClient", {"app-id": "app", "app-type": "agent"}),
        ("dashscope", "DashScopeClient", {"app-id": "app", "app-type": "workflow"}),
        ("tbox", "AsyncTboxClient", {"app-id": "app"}),
    ],
)
async def test_scheduled_instruction_reaches_provider(monkeypatch, tmp_path, provider, client, config):
    instruction = "汇总今天的工单"
    context = scheduled(tmp_path)
    context.config = {"api-key": "fixture", "langbot-assets-enabled": False, **config}
    context.event.data.pop("task_mode")
    context.event.data.update(instruction=instruction, instruction_author="member")
    context.delivery.supports_streaming = False
    context.delivery.automatic_reply = False
    context.delivery.reply_target = {"target_type": "group", "target_id": "42"}
    requests = []

    class Vendor:
        def __init__(self, **kwargs):
            pass

        async def close(self):
            pass

        async def chat_messages(self, **kwargs):
            requests.append(kwargs)
            yield {"event": "conversation.message.delta", "data": {"type": "answer", "content": "完成"}}
            yield {"event": "conversation.chat.completed"}

        async def iter_agent(self, **kwargs):
            requests.append(kwargs)
            yield {"status_code": 200, "output": {"text": "完成", "finish_reason": "stop"}}

        iter_workflow = iter_agent

        async def chat(self, **kwargs):
            requests.append(kwargs)
            yield {"errorCode": "0", "data": {"result": [{"chunk": "完成"}]}}

    with load_runner(provider + "-agent") as (module, runner):
        monkeypatch.setattr(module, client, Vendor)
        runner.bind_runtime(plugin_runtime_handler=None)
        results = [result async for result in runner.run(context)]

    assert kind(results[-1]) == "run.completed", results[-1].data
    (request,) = requests
    if provider == "coze":
        assert request["user_id"] == "group_42"
        assert request["additional_messages"] == [{"role": "user", "content": instruction, "content_type": "text"}]
    elif provider == "dashscope":
        assert request["prompt"] == instruction
    else:
        assert request["query"] == instruction
        assert request["stream"] is False
    assert contents(results) == ["完成"]
    assert context.input.to_text() == ""


# These packages ship separately. Check the same Host contract in every copy
# without making any plugin import a sibling or require a newer SDK.
@pytest.mark.parametrize(
    "name", ["dify", "n8n", "coze", "dashscope", "tbox", "deerflow", "langflow", "weknora", "multica"]
)
def test_external_schedule_input_contract(name, tmp_path):
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement

    context = scheduled(tmp_path)
    context.event.data["instruction_author"] = "end_user"
    context.input.text = None
    context.input.contents = [ContentElement.from_text("pinned resource")]
    with load_runner(name + "-agent") as (module, _):
        assert module.scheduled_input(context) == context.event.data["instruction"] + "\n\npinned resource"
        context.input.text = "explicit input"
        assert module.scheduled_input(context) == "explicit input"
        context.input.text = None
        context.trigger.source = "platform"
        assert module.scheduled_input(context) is None
        context.trigger.source = "scheduler"
        context.event.event_id = "schedule:different-attempt"
        assert module.scheduled_input(context) is None
