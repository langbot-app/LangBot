"""#3728: drive external Runner entry points and inspect the provider requests."""

import json

import httpx
import pytest
from langbot_plugin.api.entities.builtin.provider.message import ContentElement
from langbot_plugin.api.entities.builtin.runner import ActorContext, AgentEventContext, AgentTrigger

from tests.test_native_parity_external import contents, ctx, kind, load_runner
from tests.test_self_hosted_file_exchange import AGENT, CONFIG, REPLY, SESSION, Vendor

# A command prefix and issue key in an assignment are data, even for Multica.
INSTRUCTION = "/multica status\n汇总今天的工单 LB-42  "
PINNED = "MCP resource context selected by LangBot host:\npinned resource"
CLIENTS = {
    "dify": ("AsyncDifyClient", {"base-prompt": "file fallback"}),
    "coze": ("AsyncCozeClient", {"bot-id": "bot"}),
    "n8n": ("AsyncN8nClient", {"webhook-url": "https://fixture.invalid"}),
    "dashscope": ("DashScopeClient", {"app-id": "app"}),
    "tbox": ("AsyncTboxClient", {"app-id": "app"}),
}


def conversation_task(tmp_path, scope="group"):
    # Core constructs AgentInput() with no text. An explicit empty string hides pinned contents.
    context = ctx({"workspace": str(tmp_path), "langbot-assets-enabled": False}, text=None)
    context.trigger = AgentTrigger(type="schedule.triggered", source="scheduler")
    context.actor = ActorContext(actor_type="system", actor_id="scheduler")
    context.event = AgentEventContext(
        event_id="schedule:job",
        event_type="schedule.triggered",
        source="scheduler",
        source_event_type="schedule.triggered",
        data={
            "schedule": {"task_uuid": "private-task-id", "run_uuid": "job"},
            "instruction": INSTRUCTION,
            "instruction_author": "member",
            "allow_skip": False,
            "trigger": {"scheduled_for": "2026-08-11T08:00:00+00:00", "other": "private-value"},
            "extra": "private-value",
        },
    )
    context.delivery.surface = "scheduler"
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
    context.context.scheduled_task = context.get_scheduled_task()
    context.event.data["instruction"] = "stale event data"
    if request.param == "pinned":
        context.input.contents = [ContentElement.from_text(PINNED)]
    return context, request.param


def assert_turn_text(text, mode):
    if mode == "chat":
        assert text == "ordinary chat"
        return
    expected = INSTRUCTION + "\n\n" + PINNED if mode == "pinned" else INSTRUCTION
    assert text == expected, "literal provider input differs from the assignment"
    assert "private-task-id" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [*CLIENTS, "deerflow", "langflow", "weknora", "multica"])
async def test_host_denial_precedes_plugin_and_provider_side_effects(tmp_path, monkeypatch, provider):
    context = conversation_task(tmp_path)
    context.context.scheduled_task = None
    context.input.text = "must not be submitted"
    context.config["base-prompt"] = "must not be used"
    with load_runner(provider + "-agent") as (_, runner):
        monkeypatch.setattr(runner, "run", lambda *_: pytest.fail("rejected assignment reached plugin code"))
        (result,) = [frame async for frame in runner.invoke(context)]
    assert kind(result) == "run.failed"
    assert result.data["code"] == "runner.invalid_schedule"
    assert result.data["retryable"] is False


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
@pytest.mark.parametrize("scope", ["person", "group", "missing", "ordinary", "isolated"])
async def test_legacy_session_identity(monkeypatch, tmp_path, provider, scope):
    # No launcher on a timed turn. Only a scheduled conversation can use its frozen target.
    context = conversation_task(tmp_path, scope)
    if scope == "missing":
        context.delivery.reply_target = None
    elif scope == "isolated":
        context.event.data["task_mode"] = "isolated"
        context.delivery.reply_target = {"target_type": "group", "target_id": "42"}
    elif scope == "ordinary":
        context = ctx()
        context.delivery.reply_target = {"target_type": "group", "target_id": "42"}
    requests, events = await run_client(monkeypatch, provider, context, **{"user-id-source": "legacy-session"})
    if scope in ("missing", "ordinary", "isolated"):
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
    with load_runner(provider + "-agent") as (module, runner):
        if provider == "multica" and turn_type != "chat":
            monkeypatch.setattr(module, "_parse_command", lambda *_: pytest.fail("assignment parsed as a command"))
            monkeypatch.setattr(runner, "_issue_cards", lambda *_: pytest.fail("assignment triggered issue lookup"))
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
