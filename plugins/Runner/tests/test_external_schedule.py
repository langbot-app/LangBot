"""#3728: drive external Runner entry points and inspect the provider requests."""

import json

import httpx
import pytest
from langbot_plugin.api.entities.builtin.provider.message import ContentElement

from tests.test_coding_schedule_input import scheduled
from tests.test_native_parity_external import contents, ctx, kind, load_runner
from tests.test_self_hosted_file_exchange import AGENT, CONFIG, REPLY, SESSION, Vendor

INSTRUCTION = "汇总今天的工单"
PINNED = "MCP resource context selected by LangBot host:\npinned resource"
CLIENTS = {
    "dify": ("AsyncDifyClient", {"base-prompt": "file fallback"}),
    "coze": ("AsyncCozeClient", {"bot-id": "bot"}),
    "n8n": ("AsyncN8nClient", {"webhook-url": "https://fixture.invalid"}),
    "dashscope": ("DashScopeClient", {"app-id": "app"}),
    "tbox": ("AsyncTboxClient", {"app-id": "app"}),
}


def conversation_task(tmp_path, scope="group"):
    context = scheduled(tmp_path)
    # Core constructs AgentInput() with no text. An explicit empty string hides pinned contents.
    context.input.text = None
    context.event.data.pop("task_mode")
    context.event.data.update(instruction=INSTRUCTION, instruction_author="member")
    context.delivery.reply_target = {"target_type": scope, "target_id": "42"}
    context.delivery.supports_streaming = False
    context.delivery.automatic_reply = False
    return context


@pytest.fixture(params=["chat", "scheduled", "pinned"])
def turn(request, tmp_path):
    if request.param == "chat":
        context = ctx(text="ordinary chat")
        context.delivery.supports_streaming = False
        context.event.data["instruction"] = "unrelated event data"
        return context, request.param
    context = conversation_task(tmp_path)
    if request.param == "pinned":
        context.input.contents = [ContentElement.from_text(PINNED)]
    return context, request.param


def assert_turn_text(text, mode):
    if mode == "chat":
        assert text == "ordinary chat"
        return
    # Older SDKs may send plain text. Newer SDKs can wrap task data in a JSON prompt.
    assert text.count(INSTRUCTION) == 1
    assert text.count("pinned resource") == int(mode == "pinned")
    assert "private-task-id" not in text


async def run_client(monkeypatch, provider, context, **config):
    requests = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def close(self):
            pass

        async def chat_messages(self, **kwargs):
            requests.append(kwargs)
            if provider == "coze":
                yield {"event": "conversation.message.delta", "data": {"type": "answer", "content": REPLY}}
                yield {"event": "conversation.chat.completed"}
            else:
                yield {"event": "message", "answer": REPLY}
                yield {"event": "message_end"}

        async def workflow_run(self, **kwargs):
            requests.append(kwargs)
            yield {"event": "workflow_finished", "data": {"outputs": {"summary": REPLY}}}

        async def call_webhook(self, **kwargs):
            requests.append(kwargs["payload"])
            yield {"type": "json", "content": REPLY}

        async def iter_agent(self, **kwargs):
            requests.append(kwargs)
            yield {"status_code": 200, "output": {"text": REPLY, "finish_reason": "stop"}}

        iter_workflow = iter_agent

        async def chat(self, **kwargs):
            requests.append(kwargs)
            yield {"errorCode": "0", "data": {"result": [{"chunk": REPLY}]}}

    client, defaults = CLIENTS[provider]
    context.config = {"api-key": "fixture", "langbot-assets-enabled": False, **defaults, **config}
    with load_runner(provider + "-agent") as (module, runner):
        monkeypatch.setattr(module, client, Client)
        runner.bind_runtime(plugin_runtime_handler=None)
        events = [event async for event in runner.run(context)]
    return requests, events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "mode"),
    [
        ("dify", "chat"),
        ("dify", "chatflow"),
        ("dify", "agent"),
        ("dify", "workflow"),
        pytest.param("coze", None, id="coze"),
        pytest.param("n8n", None, id="n8n"),
        ("dashscope", "agent"),
        ("dashscope", "workflow"),
        pytest.param("tbox", None, id="tbox"),
    ],
)
async def test_provider_input(turn, monkeypatch, provider, mode):
    context, turn_type = turn
    config = {"app-type": mode} if mode else {}
    requests, events = await run_client(monkeypatch, provider, context, **config)
    assert kind(events[-1]) == "run.completed", events[-1].data
    (payload,) = requests
    if provider in ("dify", "n8n", "coze", "tbox"):
        identity = "user_parity-sender" if turn_type == "chat" else "system_scheduler"
        assert payload["user" if provider == "dify" else "user_id"] == identity
    if provider == "coze":
        (message,) = payload["additional_messages"]
        assert message["role"] == "user" and message["content_type"] == "text"
        assert_turn_text(message["content"], turn_type)
    elif provider == "n8n":
        for key in ("chatInput", "message", "user_message_text"):
            assert_turn_text(payload[key], turn_type)
    elif provider == "dify" and mode == "workflow":
        assert_turn_text(payload["inputs"]["langbot_user_message_text"], turn_type)
    else:
        assert_turn_text(payload["prompt" if provider == "dashscope" else "query"], turn_type)
    assert contents(events) == [REPLY]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["dify", "coze", "n8n"])
@pytest.mark.parametrize("scope", ["person", "group", "missing", "ordinary"])
async def test_legacy_session_identity(monkeypatch, tmp_path, provider, scope):
    # No launcher on a timed turn. Only a scheduled conversation can use its frozen target.
    context = conversation_task(tmp_path, scope)
    if scope == "missing":
        context.delivery.reply_target = None
    elif scope == "ordinary":
        context = ctx()
        context.delivery.reply_target = {"target_type": "group", "target_id": "42"}
    requests, events = await run_client(monkeypatch, provider, context, **{"user-id-source": "legacy-session"})
    if scope in ("missing", "ordinary"):
        assert requests == []
        assert kind(events[-1]) == "run.failed"
        assert events[-1].data["code"] == f"{provider}.identity_unavailable"
    else:
        assert kind(events[-1]) == "run.completed", events[-1].data
        (payload,) = requests
        assert payload["user" if provider == "dify" else "user_id"] == f"{scope}_42"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["deerflow", "langflow", "weknora", "multica"])
async def test_self_hosted_input(monkeypatch, provider, turn):
    context, turn_type = turn
    context.config = {**CONFIG[provider], "output-files-enabled": False}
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
        events = [event async for event in runner.run(context)]

    assert kind(events[-1]) == "run.completed", events[-1].data
    (payload,) = requests
    if provider == "deerflow":
        (message,) = payload["input"]["messages"]
        assert message["role"] == "user"
        assert_turn_text(message["content"], turn_type)
    else:
        key = {"multica": "content", "weknora": "query", "langflow": "input_value"}[provider]
        assert_turn_text(payload[key], turn_type)
    assert contents(events) == [REPLY]


@pytest.mark.parametrize("provider", [*CLIENTS, "deerflow", "langflow", "weknora", "multica"])
def test_scheduled_input_respects_host_projection(tmp_path, provider):
    context = conversation_task(tmp_path)
    with load_runner(provider + "-agent") as (module, _):
        context.event.event_id = "schedule:another-attempt"
        assert module.scheduled_input(context) is None
        context.event.event_id = "schedule:job"
        assert module.scheduled_input(context) == INSTRUCTION

        if hasattr(context, "get_scheduled_task"):
            # The validated Host projection wins even if a stale raw event is still present.
            task = context.get_scheduled_task()
            context.context.scheduled_task = task.model_copy(update={"instruction": "from Host"})
            assert module.scheduled_input(context) == "from Host"
            context.context.scheduled_task = None
            assert module.scheduled_input(context) is None
            if provider in ("dify", "coze", "n8n"):
                assert module.scheduled_session(context) is None


@pytest.mark.parametrize("provider", ["dify", "coze", "n8n"])
def test_isolated_task_has_no_legacy_chat_identity(tmp_path, provider):
    context = conversation_task(tmp_path)
    context.event.data["task_mode"] = "isolated"
    with load_runner(provider + "-agent") as (module, _):
        assert module.scheduled_input(context) == INSTRUCTION
        assert module.scheduled_session(context) is None
