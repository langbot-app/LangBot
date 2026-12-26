from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from langbot_plugin.api.entities import events
from langbot_plugin.api.definition.components.runner import RunnerContext
from langbot_plugin.api.entities.builtin.platform import message
from langbot_plugin.api.proxies.invocation import bind_invocation
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.entities.io.context import InstallationBinding
from langbot_plugin.entities.io.errors import ActionCallError
from langbot_plugin.api.proxies.runner import PermissionDeniedError

ROOT = Path(__file__).resolve().parents[1]


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bridge = load_module(ROOT / "main.py", "handoff_bridge")
sys.modules["main"] = bridge
listener_module = load_module(ROOT / "components/event_listener/handoff.py", "handoff_listener")
runner_module = load_module(ROOT / "components/runner/staff_reply.py", "handoff_runner")
CONFIG = {
    "source_bot": "oa-1", "staff_bot": "slack-1", "staff_target_type": "group", "staff_target_id": "C-1",
    "reply_window_hours": 48,
    "keywords": ["help", "人工"], "case_sensitive": False,
    "takeover_minutes": 60, "forward_followups": True,
    # Notices are covered by their own tests; keep the original message counts here.
    "start_notice": "", "end_notice": "", "send_user_details": False,
}
NOTICES = {**CONFIG, "start_notice": "start-notice", "end_notice": "end-notice"}
OPENID = "openid-complete-value-12345"


class Host:
    def __init__(self):
        self.storage = {}
        self.sent = []
        self.failure = None
        self.root_result = {"message_id": "1234.000001"}
        self.history = []
        self.bots = {
            "oa-1": {"uuid": "oa-1", "name": "微信公众号", "adapter": "officialaccount-omni"},
            "slack-1": {"uuid": "slack-1", "name": "Slack CS", "adapter": "slack-omni"},
            "tg-1": {"uuid": "tg-1", "name": "Staff TG", "adapter": "telegram-omni"},
        }
        self.operations = []
        self.operation_response = None

    async def call_action(self, action, data, *args, **kwargs):
        if action == getattr(self, "denied_action", None):
            raise self.denial
        if action == Action.CALL_TOOL:
            return {"result": await self.reply(data["tool_name"], data["parameters"])}
        if action == Action.CALL_PLATFORM_API:
            assert data["action"] == "send_message"
            data = {"bot_uuid": data["bot_uuid"], "target_type": data["params"]["target_type"],
                    "target_id": data["params"]["target_id"], "message_chain": data["params"]["message"]}
            action = Action.SEND_MESSAGE
        if action == Action.CALL_APPLICATION_OPERATION:
            self.operations.append(data)
            if self.operation_response is not None:
                return self.operation_response
            args = data["arguments"]
            rows = self.history[args["offset"]:args["offset"] + args["limit"]]
            return {"ok": True, "result": [rows, len(self.history)]}
        if action == Action.GET_BOT_INFO:
            return {"bot": self.bots.get(data["bot_uuid"], {"uuid": data["bot_uuid"], "name": "", "adapter": ""})}
        if action == Action.GET_PLUGIN_STORAGE_KEYS:
            return {"keys": list(self.storage)}
        if action == Action.GET_PLUGIN_STORAGE:
            return {"value_base64": base64.b64encode(self.storage[data["key"]]).decode()}
        if action == Action.SET_PLUGIN_STORAGE:
            self.storage[data["key"]] = base64.b64decode(data["value_base64"])
            return {}
        if action == Action.DELETE_PLUGIN_STORAGE:
            self.storage.pop(data["key"], None)
            return {}
        if action == Action.SEND_MESSAGE:
            if data["target_type"] == "person" and self.failure:
                raise self.failure
            self.sent.append(data)
            return {"result": self.root_result}
        raise AssertionError(f"Unexpected API action: {action}")


def binding(installation="first", workspace="workspace-1", revision=1):
    return InstallationBinding(
        instance_uuid="instance-1", workspace_uuid=workspace,
        installation_uuid=installation, placement_generation=1,
        runtime_revision=revision, artifact_digest="a" * 64,
    )


def context(text="help", *, bot="oa-1", channel="C-1", user=OPENID, thread="", mention=False):
    parts = [message.Plain(text=text)]
    if mention:
        parts.insert(0, message.At(target="SlackBot"))
    if thread:
        parts.append(message.Quote(id=thread, origin=message.MessageChain([message.Plain(text="not user input")])))
    return SimpleNamespace(
        event=SimpleNamespace(sender_id=user, launcher_id=channel, message_chain=message.MessageChain(parts)),
        get_bot_uuid=AsyncMock(return_value=bot), prevent_default=Mock(), prevent_postorder=Mock(),
    )


async def graph(host=None):
    host = host or Host()
    plugin = bridge.HandoffBridge()
    plugin.plugin_runtime_handler = host
    listener = listener_module.HandoffListener()
    listener.plugin = plugin
    await listener.initialize()
    assert events.GroupMessageReceived not in listener.registered_handlers
    runner = runner_module.StaffReplyProcessor()
    runner.plugin = plugin
    runner.bind_runtime(plugin_runtime_handler=host)
    await runner.initialize()
    return plugin, host, (listener.registered_handlers, runner, host)


async def receive(handlers, ctx, *, group=False):
    listeners, runner, host = handlers
    if not group:
        await listeners[events.PersonMessageReceived][0](ctx)
        return
    bot = await ctx.get_bot_uuid()
    data = {
        "type": "message.received", "bot_uuid": bot, "chat_id": ctx.event.launcher_id,
        "chat_type": getattr(ctx, "chat_type", "group"),
        "message_chain": ctx.event.message_chain.model_dump(mode="json"),
    }
    run_ctx = RunnerContext.model_validate({
        "run_id": "test", "trigger": {"type": "message.received"},
        "event": {"event_id": "test", "event_type": "message.received", "source": "test", "data": data},
        "input": {}, "delivery": {"surface": "test"},
        "resources": {"storage": {"plugin_storage": True},
                      "tools": [{"tool_name": "event_reply", "tool_type": "platform", "operations": ["call"]}]},
        "runtime": {}, "config": {"source_bot": "ignored-processor-setting"},
    })

    async def call_tool(name, parameters):
        assert name == "event_reply"
        if getattr(host, "reply_failure", None):
            raise host.reply_failure
        chain = message.MessageChain([
            *(part for part in ctx.event.message_chain if isinstance(part, message.Quote)),
            message.Plain(text=parameters["text"]),
        ])
        host.sent.append({"bot_uuid": bot, "target_type": "group", "target_id": ctx.event.launcher_id,
                          "message_chain": chain.model_dump(mode="json")})
        return {"ok": True}

    host.reply = AsyncMock(side_effect=call_tool)
    ctx.results = [result async for result in runner.invoke(run_ctx)]
    ctx.reply_api = host.reply


def contents(payload):
    return message.MessageChain.model_validate(payload["message_chain"])


def text(payload):
    return bridge.plain_text(contents(payload))


def thread_id(payload):
    return next((part.id for part in contents(payload) if isinstance(part, message.Quote)), "")


@pytest.mark.asyncio
async def test_keyword_creates_root_and_persistent_mapping(monkeypatch):
    monkeypatch.setattr(bridge.time, "time", lambda: 1000)
    plugin, host, handlers = await graph()
    ctx = context("HELP <!channel>")
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await receive(handlers, ctx)
        session = await plugin.load(plugin.key("session", "oa-1", OPENID))
        mapping = await plugin.load(plugin.ref_key(session, session["root"]))
        assert mapping["session_key"] == plugin.key("session", "oa-1", OPENID)
    ctx.prevent_default.assert_called_once()
    ctx.prevent_postorder.assert_called_once()
    assert session["user"] == OPENID
    assert session["last_user_at"] == 1000
    assert session["expires_at"] == 4600
    assert len(host.storage) == 2
    assert len(host.sent) == 1
    assert not thread_id(host.sent[0])
    assert "HELP &lt;!channel&gt;" in text(host.sent[0])
    assert OPENID not in text(host.sent[0])
    assert "1970-01-01" in text(host.sent[0])
    assert host.sent[0]["target_id"] == "C-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("forward", [True, False])
async def test_followups_refresh_both_timers_and_reuse_thread(monkeypatch, forward):
    now = [1000]
    monkeypatch.setattr(bridge.time, "time", lambda: now[0])
    plugin, host, handlers = await graph()
    with bind_invocation(host, config={**CONFIG, "forward_followups": forward}, binding=binding()):
        await receive(handlers, context())
        now[0] = 2000
        followup = context("another question")
        await receive(handlers, followup)
        session = await plugin.load(plugin.key("session", "oa-1", OPENID))
    assert session["last_user_at"] == 2000
    assert session["expires_at"] == 5600
    followup.prevent_default.assert_called_once()
    assert len(host.sent) == (2 if forward else 1)
    if forward:
        assert thread_id(host.sent[-1]) == "1234.000001"
        assert text(host.sent[-1]) == "another question"


@pytest.mark.asyncio
@pytest.mark.parametrize("mention", [False, True])
async def test_staff_reply_uses_plain_components_and_acknowledges(mention):
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await receive(handlers, context())
        reply = context("<@B123> Answer" if mention else "Answer", bot="slack-1", thread="1234.000001", mention=mention)
        await receive(handlers, reply, group=True)
    assert len(host.sent) == 3
    assert host.sent[1]["bot_uuid"] == "oa-1"
    assert host.sent[1]["target_type"] == "person"
    assert host.sent[1]["target_id"] == OPENID
    assert text(host.sent[1]) == "Answer"
    assert thread_id(host.sent[2]) == "1234.000001"
    assert "✅" in text(host.sent[2])
    reply.prevent_default.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mention", [False, True])
@pytest.mark.parametrize("encoded,expected", [
    (
        "价格 &lt; 100 &amp; 包邮，详见 <https://example.com>",
        "价格 < 100 & 包邮，详见 https://example.com",
    ),
    (
        "<https://example.com?a=1&amp;b=2|购买 &amp; 详情>",
        "购买 & 详情 https://example.com?a=1&b=2",
    ),
    (
        "<mailto:help@example.com|客服邮箱> <mailto:help@example.com>",
        "客服邮箱 help@example.com",
    ),
    (
        "<@U123> <@U456|Alice> <#C123|support> <#C456>",
        "@U123 @Alice #support #C456",
    ),
    ("<!here> <!channel> <!everyone>", "@here @channel @everyone"),
    ("&amp;lt; &amp;gt; &amp;amp; &lt; &gt; &amp;", "&lt; &gt; &amp; < > &"),
    ("&lt;@U123&gt; &lt;https://example.com&gt;", "<@U123> <https://example.com>"),
    ("&lt;!close&gt;", "<!close>"),
    ("&amp;!close&amp;", "&!close&"),
    ("!close &amp;", "!close &"),
    ("&amp; !close", "& !close"),
    ("<!close>", "<!close>"),
    ("<mailto:help@example.com|!close>", "!close"),
])
async def test_staff_reply_normalizes_slack_without_interpreting_commands(mention, encoded, expected):
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await receive(handlers, context())
        reply = context(
            f"<@B123> {encoded}" if mention else encoded,
            bot="slack-1", thread="1234.000001", mention=mention,
        )
        await receive(handlers, reply, group=True)
    assert len(host.sent) == 3
    assert host.sent[1]["target_type"] == "person"
    assert text(host.sent[1]) == expected
    assert text(host.sent[2]) == "✅ 已发送 / Sent"
    assert thread_id(host.sent[2]) == "1234.000001"
    assert len(host.storage) == 2
    reply.prevent_default.assert_not_called()


@pytest.mark.asyncio
async def test_staff_reply_keeps_other_mentions_when_core_removed_the_bot_mention():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await receive(handlers, context())
        reply = context("<@U456|Alice> is looking into it", bot="slack-1", thread="1234.000001")
        reply.event.message_chain = message.MessageChain([message.At(target="B123"), *reply.event.message_chain])
        await receive(handlers, reply, group=True)
    assert text(host.sent[1]) == "@Alice is looking into it"


@pytest.mark.asyncio
@pytest.mark.parametrize("code,reason", [(45015, "48-hour"), (45047, "limit"), (43004, "following"), (48001, "permission"), (99999, "rejected")])
async def test_provider_errcode_is_readable_without_raw_secrets(code, reason):
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await receive(handlers, context())
        host.failure = RuntimeError(f"OfficialAccountSendError: OfficialAccount send_message failed: errcode={code} (secret-token)")
        await receive(handlers, context("answer", bot="slack-1", thread="1234.000001"), group=True)
    assert len(host.sent) == 2
    assert f"errcode={code}" in text(host.sent[-1])
    assert reason in text(host.sent[-1])
    assert "secret-token" not in text(host.sent[-1])
    assert thread_id(host.sent[-1]) == "1234.000001"


def test_unknown_error_never_discloses_raw_diagnostics():
    assert "secret-token" not in bridge.send_error(RuntimeError("secret-token"))


@pytest.mark.asyncio
@pytest.mark.parametrize("bot,channel,thread,group", [
    ("other-oa", "C-1", "", False), ("", "C-1", "", False),
    ("other-slack", "C-1", "1234.000001", True),
    ("slack-1", "C-other", "1234.000001", True),
    ("slack-1", "C-1", "unknown", True), ("slack-1", "C-1", "", True),
])
async def test_unrelated_events_are_ignored(bot, channel, thread, group):
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await receive(handlers, context())
        ctx = context(bot=bot, channel=channel, thread=thread)
        await receive(handlers, ctx, group=group)
    assert len(host.sent) == 1
    ctx.prevent_default.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/close", "!close"])
@pytest.mark.parametrize("mention", [False, True])
async def test_close_releases_takeover(command, mention):
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await receive(handlers, context())
        await receive(handlers, context(
            f"<@B123> {command}" if mention else command,
            bot="slack-1", thread="1234.000001", mention=mention,
        ), group=True)
        followup = context("ordinary text")
        await receive(handlers, followup)
    assert host.storage == {}
    assert len(host.sent) == 2
    assert "closed" in text(host.sent[-1])
    followup.prevent_default.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("from_staff", [False, True])
async def test_timeout_releases_takeover(monkeypatch, from_staff):
    now = [1000]
    monkeypatch.setattr(bridge.time, "time", lambda: now[0])
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await receive(handlers, context())
        now[0] = 4600
        ctx = context("normal", bot="slack-1", thread="1234.000001") if from_staff else context("normal")
        await receive(handlers, ctx, group=from_staff)
    assert host.storage == {}
    if from_staff:
        assert "expired" in text(host.sent[-1])
        ctx.prevent_default.assert_not_called()
        assert all(payload["target_type"] == "group" for payload in host.sent)
    else:
        ctx.prevent_default.assert_not_called()
        assert len(host.sent) == 1


@pytest.mark.asyncio
async def test_window_expires_even_with_long_takeover(monkeypatch):
    now = [1000]
    monkeypatch.setattr(bridge.time, "time", lambda: now[0])
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config={**CONFIG, "takeover_minutes": 4000}, binding=binding()):
        await receive(handlers, context())
        now[0] += 48 * 3600
        await receive(handlers, context("answer", bot="slack-1", thread="1234.000001"), group=True)
    assert len(host.sent) == 2
    assert "48-hour" in text(host.sent[-1])
    assert host.storage == {}


@pytest.mark.asyncio
async def test_mapping_survives_restart_and_runtime_revision():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await receive(handlers, context())
    _restarted, host, handlers = await graph(host)
    with bind_invocation(host, config=CONFIG, binding=binding(revision=2)):
        await receive(handlers, context("after restart", bot="slack-1", thread="1234.000001"), group=True)
    assert host.sent[1]["target_id"] == OPENID
    assert text(host.sent[1]) == "after restart"


@pytest.mark.asyncio
async def test_installations_and_workspaces_do_not_share_rows_or_locks():
    plugin, host, handlers = await graph()
    first, second, third = binding(), binding("second"), binding(workspace="workspace-2")
    for active in (first, second, third):
        with bind_invocation(host, config=CONFIG, binding=active):
            reply = context("answer", bot="slack-1", thread="1234.000001")
            await receive(handlers, reply, group=True)
            reply.prevent_default.assert_not_called()
            await receive(handlers, context())
    assert len(host.sent) == 3
    assert len(host.storage) == 6
    await plugin.on_installation_revoked(first)
    assert set(plugin._locks) == {plugin.scope(second), plugin.scope(third)}
    assert len(host.storage) == 6
    await plugin.destroy()
    assert plugin._locks == {}


@pytest.mark.asyncio
async def test_bot_and_user_keys_are_independent():
    _plugin, host, handlers = await graph()
    for bot, user in (("oa-1", OPENID), ("oa-2", OPENID), ("oa-1", "another-user")):
        host.root_result = {"message_id": f"{len(host.sent)}.000001"}
        with bind_invocation(host, config={**CONFIG, "source_bot": bot}, binding=binding()):
            await receive(handlers, context(bot=bot, user=user))
    rows = [json.loads(value) for value in host.storage.values() if "user" in json.loads(value)]
    assert len(rows) == 3
    assert {(row["source_bot"], row["user"]) for row in rows} == {("oa-1", OPENID), ("oa-2", OPENID), ("oa-1", "another-user")}


@pytest.mark.asyncio
async def test_shared_runtime_without_binding_refuses_storage(monkeypatch):
    monkeypatch.setenv("LANGBOT_PLUGIN_RUNTIME_PROFILE", "shared")
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG):
        with pytest.raises(RuntimeError, match="installation binding"):
            await receive(handlers, context())
    assert host.storage == {}
    assert host.sent == []


@pytest.mark.asyncio
async def test_concurrent_messages_create_one_root():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG, binding=binding()):
        await asyncio.gather(receive(handlers, context()), receive(handlers, context()))
    assert len(host.sent) == 2
    assert [thread_id(payload) for payload in host.sent] == ["", "1234.000001"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case_sensitive,expected", [(False, 1), (True, 0)])
async def test_case_sensitive_matching(case_sensitive, expected):
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config={**CONFIG, "case_sensitive": case_sensitive, "keywords": ["", " ", "help"]}):
        await receive(handlers, context("HELP"))
    assert len(host.sent) == expected


@pytest.mark.asyncio
async def test_missing_root_id_does_not_persist_unroutable_session():
    _plugin, host, handlers = await graph()
    host.root_result = None
    with bind_invocation(host, config=CONFIG):
        with pytest.raises(RuntimeError, match="message_id"):
            await receive(handlers, context())
    assert not host.storage


@pytest.mark.asyncio
async def test_empty_staff_reply_does_not_send_quoted_origin():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG):
        await receive(handlers, context())
        await receive(handlers, context("", bot="slack-1", thread="1234.000001"), group=True)
    assert len(host.sent) == 2
    assert "Only text" in text(host.sent[-1])


@pytest.mark.asyncio
async def test_channel_change_creates_new_thread():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG):
        await receive(handlers, context())
    host.root_result = {"message_id": "2222.000001"}
    with bind_invocation(host, config={**CONFIG, "staff_target_id": "C-2"}):
        await receive(handlers, context())
    assert len(host.storage) == 2
    assert host.sent[-1]["target_id"] == "C-2"
    assert not thread_id(host.sent[-1])


def denied():
    return ActionCallError("Host rejected the operation", {
        "error": {"code": "permission_denied", "message": "Host rejected the operation"},
    })





@pytest.mark.asyncio
@pytest.mark.parametrize("missing_session", [False, True])
async def test_unmapped_threads_log_without_reply(missing_session):
    plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG):
        if missing_session:
            await plugin.save(plugin.key("ref", "slack-1", "group", "C-1", "1234.000001"), {"session_key": "missing"})
        reply = context("answer", bot="slack-1", thread="1234.000001")
        await receive(handlers, reply, group=True)
    assert not host.sent
    reply.reply_api.assert_not_called()
    assert any("Ignoring a staff reply" in result.data.get("text", "") for result in reply.results)


@pytest.mark.asyncio
@pytest.mark.parametrize("action,command,capability", [
    (Action.GET_PLUGIN_STORAGE_KEYS, "answer", "storage.plugin"),
    (Action.GET_PLUGIN_STORAGE, "answer", "storage.plugin"),
    (Action.DELETE_PLUGIN_STORAGE, "!close", "storage.plugin"),
    (Action.CALL_PLATFORM_API, "answer", "bot.message.send"),
])
async def test_runner_permission_denial_logs_and_acknowledges(action, command, capability):
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG):
        await receive(handlers, context())
        host.denied_action, host.denial = action, denied()
        reply = context(command, bot="slack-1", thread="1234.000001")
        await receive(handlers, reply, group=True)
    assert len(host.sent) == 2
    assert capability in text(host.sent[-1])
    assert any(capability in result.data.get("text", "") for result in reply.results)
    assert reply.results[-1].type == "run.completed"


@pytest.mark.asyncio
async def test_denied_receipt_does_not_retry_customer_send():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG):
        await receive(handlers, context())
        host.reply_failure = denied()
        reply = context("answer", bot="slack-1", thread="1234.000001")
        await receive(handlers, reply, group=True)
    assert len(host.sent) == 2
    assert host.sent[-1]["target_type"] == "person"
    assert any("event_reply" in result.data.get("text", "") for result in reply.results)
    assert reply.results[-1].type == "run.completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("action,existing,incoming_text", [
    (action, existing, incoming_text)
    for action, existing, texts in [
        (Action.GET_PLUGIN_STORAGE_KEYS, False, ["help", "你好，请问营业时间？"]),
        (Action.GET_PLUGIN_STORAGE, True, ["help", "你好，请问营业时间？"]),
        (Action.SET_PLUGIN_STORAGE, False, ["help"]),
        (Action.SET_PLUGIN_STORAGE, True, ["help", "你好，请问营业时间？"]),
        (Action.SEND_MESSAGE, False, ["help"]),
        (Action.SEND_MESSAGE, True, ["help", "你好，请问营业时间？"]),
    ]
    for incoming_text in texts
])
async def test_listener_permission_denial_leaves_pipeline_open(action, existing, incoming_text, caplog):
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=CONFIG):
        if existing:
            await receive(handlers, context())
        host.denied_action, host.denial = action, denied()
        incoming = context(incoming_text)
        await receive(handlers, incoming)
    incoming.prevent_default.assert_not_called()
    incoming.prevent_postorder.assert_not_called()
    assert "Permission denied" in caplog.text
    assert "Host rejected" not in caplog.text


def test_sdk_local_permission_denial_is_recognized():
    assert bridge.permission_denied(PermissionDeniedError("Plugin storage is not authorized."))
    assert not bridge.permission_denied(RuntimeError("network failed"))


def test_component_and_permission_manifest():
    plugin = yaml.safe_load((ROOT / "manifest.yaml").read_text())
    runner = yaml.safe_load((ROOT / "components/runner/staff_reply.yaml").read_text())
    assert plugin["metadata"]["version"] == "0.1.0"
    assert plugin["spec"]["permissions"] == {
        "capabilities": ["bot.read", "bot.message.send", "storage.plugin"], "workspace_operations": ["monitoring.messages"],
    }
    assert runner["spec"]["usages"] == ["event"]
    assert runner["spec"]["events"] == ["message.received"]
    assert runner["spec"]["permissions"] == {"tools": ["call"], "storage": ["plugin"]}
    assert runner["spec"]["config"] == []
    locales = {"en_US", "zh_Hans", "zh_Hant", "ja_JP", "es_ES", "ru_RU", "th_TH", "vi_VN"}
    for manifest in (plugin, runner):
        for field in ("label", "description"):
            assert set(manifest["metadata"][field]) == locales


def to_user(host):
    return [text(payload) for payload in host.sent if payload["target_type"] == "person"]


@pytest.mark.asyncio
async def test_start_notice_follows_root_and_keeps_takeover():
    plugin, host, handlers = await graph()
    ctx = context()
    with bind_invocation(host, config=NOTICES, binding=binding()):
        await receive(handlers, ctx)
        assert await plugin.load(plugin.key("session", "oa-1", OPENID))
    assert [payload["target_type"] for payload in host.sent] == ["group", "person"]
    assert host.sent[1]["bot_uuid"] == "oa-1"
    assert host.sent[1]["target_id"] == OPENID
    assert to_user(host) == ["start-notice"]
    ctx.prevent_default.assert_called_once()


@pytest.mark.asyncio
async def test_followups_do_not_repeat_start_notice():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=NOTICES, binding=binding()):
        await receive(handlers, context())
        await receive(handlers, context("another question"))
    assert to_user(host) == ["start-notice"]


@pytest.mark.asyncio
async def test_missing_notice_keys_use_defaults_after_upgrade():
    _plugin, host, handlers = await graph()
    legacy = {key: value for key, value in CONFIG.items() if not key.endswith("_notice")}
    with bind_invocation(host, config=legacy, binding=binding()):
        await receive(handlers, context())
        await receive(handlers, context("!close", bot="slack-1", thread="1234.000001"), group=True)
    assert to_user(host) == [bridge.DEFAULT_START_NOTICE, bridge.DEFAULT_END_NOTICE]


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/close", "!close"])
async def test_close_sends_end_notice_after_release(command):
    plugin, host, handlers = await graph()
    with bind_invocation(host, config=NOTICES, binding=binding()):
        await receive(handlers, context())
        await receive(handlers, context(command, bot="slack-1", thread="1234.000001"), group=True)
        followup = context("ordinary text")
        await receive(handlers, followup)
    assert host.storage == {}
    assert to_user(host) == ["start-notice", "end-notice"]
    assert "closed" in text(host.sent[2])
    followup.prevent_default.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("from_staff", [False, True])
async def test_expiry_sends_end_notice(monkeypatch, from_staff):
    now = [1000]
    monkeypatch.setattr(bridge.time, "time", lambda: now[0])
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=NOTICES, binding=binding()):
        await receive(handlers, context())
        now[0] = 4600
        ctx = context("normal", bot="slack-1", thread="1234.000001") if from_staff else context("normal")
        await receive(handlers, ctx, group=from_staff)
    assert host.storage == {}
    assert to_user(host) == ["start-notice", "end-notice"]
    ctx.prevent_default.assert_not_called()


@pytest.mark.asyncio
async def test_expired_session_with_keyword_starts_again_without_end_notice(monkeypatch):
    now = [1000]
    monkeypatch.setattr(bridge.time, "time", lambda: now[0])
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=NOTICES, binding=binding()):
        await receive(handlers, context())
        now[0] = 4600
        ctx = context("help again")
        await receive(handlers, ctx)
    assert to_user(host) == ["start-notice", "start-notice"]
    ctx.prevent_default.assert_called_once()


@pytest.mark.asyncio
async def test_no_end_notice_after_reply_window(monkeypatch):
    now = [1000]
    monkeypatch.setattr(bridge.time, "time", lambda: now[0])
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config={**NOTICES, "takeover_minutes": 4000}, binding=binding()):
        await receive(handlers, context())
        now[0] += 48 * 3600
        await receive(handlers, context("answer", bot="slack-1", thread="1234.000001"), group=True)
    assert to_user(host) == ["start-notice"]
    assert "48-hour" in text(host.sent[-1])


@pytest.mark.asyncio
async def test_failed_start_notice_warns_in_thread_and_keeps_takeover():
    plugin, host, handlers = await graph()
    host.failure = RuntimeError("OfficialAccount customer message rejected: errcode=45047 (secret-token)")
    ctx = context()
    with bind_invocation(host, config=NOTICES, binding=binding()):
        await receive(handlers, ctx)
        assert await plugin.load(plugin.key("session", "oa-1", OPENID))
    ctx.prevent_default.assert_called_once()
    ctx.prevent_postorder.assert_called_once()
    warning = text(host.sent[-1])
    assert thread_id(host.sent[-1]) == "1234.000001"
    assert "errcode=45047" in warning and "start notice" in warning
    assert "secret-token" not in warning


@pytest.mark.asyncio
async def test_failed_end_notice_is_reported_after_close():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=NOTICES, binding=binding()):
        await receive(handlers, context())
        host.failure = RuntimeError("errcode=45015")
        await receive(handlers, context("!close", bot="slack-1", thread="1234.000001"), group=True)
    assert host.storage == {}
    assert "closed" in text(host.sent[-2])
    assert "end notice" in text(host.sent[-1]) and "errcode=45015" in text(host.sent[-1])


DETAILS = {**CONFIG, "send_user_details": True}


def history_row(index, role, text, ts):
    return {
        "role": role, "bot_name": "微信公众号", "timestamp": ts,
        "message_content": json.dumps([{"type": "Source", "id": index}, {"type": "Plain", "text": text}]),
    }


@pytest.mark.asyncio
async def test_user_details_follow_root_in_thread(monkeypatch):
    monkeypatch.setattr(bridge.time, "time", lambda: 1000)
    _plugin, host, handlers = await graph()
    # Newest first, as monitoring.messages returns them.
    host.history = [
        history_row(3, "user", "help <me>", "2026-11-06T07:29:33"),
        history_row(2, "assistant", "I am the assistant", "2026-11-06T07:29:25"),
        history_row(1, "user", "who are you", "2026-11-06T07:29:08"),
    ]
    ctx = context()
    with bind_invocation(host, config={**DETAILS, "history_messages": 2}, binding=binding()):
        await receive(handlers, ctx)
    assert [payload["target_type"] for payload in host.sent] == ["group", "group"]
    details = text(host.sent[1])
    assert thread_id(host.sent[1]) == "1234.000001"
    assert f"User ID: `{OPENID}`" in details
    assert f"person_{OPENID}" in details
    assert "微信公众号" in details
    assert "Messages so far: 3" in details
    assert "First contact (UTC): 2026-11-06 07:29" in details
    assert "who are you" not in details
    assert details.index("I am the assistant") < details.index("help &lt;me&gt;")
    assert host.operations[0]["operation_id"] == "monitoring.messages"
    assert host.operations[0]["arguments"]["session_ids"] == [f"person_{OPENID}"]
    assert host.operations[0]["arguments"]["bot_ids"] == ["oa-1"]
    ctx.prevent_default.assert_called_once()


@pytest.mark.asyncio
async def test_user_details_first_contact_reads_oldest_page():
    _plugin, host, handlers = await graph()
    host.history = [history_row(i, "user", f"m{i}", f"2026-11-0{6 - i}T00:00:00") for i in range(5)]
    with bind_invocation(host, config={**DETAILS, "history_messages": 2}, binding=binding()):
        await receive(handlers, context())
    details = text(host.sent[1])
    assert "Messages so far: 5" in details
    assert "First contact (UTC): 2026-11-02 00:00" in details
    assert host.operations[1]["arguments"]["offset"] == 4


@pytest.mark.asyncio
async def test_user_details_without_permission_still_takes_over():
    _plugin, host, handlers = await graph()
    host.operation_response = {"ok": False, "error": {"code": "permission_denied", "message": "denied"}}
    ctx = context()
    with bind_invocation(host, config=DETAILS, binding=binding()):
        await receive(handlers, ctx)
    details = text(host.sent[1])
    assert f"User ID: `{OPENID}`" in details
    assert "monitoring.messages" in details
    ctx.prevent_default.assert_called_once()


@pytest.mark.asyncio
async def test_user_details_only_on_new_takeover_and_can_be_disabled():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=DETAILS, binding=binding()):
        await receive(handlers, context())
        await receive(handlers, context("another question"))
    assert sum("User details" in text(payload) for payload in host.sent) == 1
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config={**DETAILS, "send_user_details": False}, binding=binding()):
        await receive(handlers, context())
    assert host.operations == []
    assert len(host.sent) == 1


@pytest.mark.asyncio
async def test_zero_history_keeps_summary_without_conversation():
    _plugin, host, handlers = await graph()
    host.history = [history_row(1, "user", "secret question", "2026-11-06T07:00:00")]
    with bind_invocation(host, config={**DETAILS, "history_messages": 0}, binding=binding()):
        await receive(handlers, context())
    details = text(host.sent[1])
    assert "Messages so far: 1" in details
    assert "secret question" not in details


def test_stored_text_renders_components_and_truncates():
    content = json.dumps([
        {"type": "Source", "id": 1}, {"type": "Plain", "text": "hi"},
        {"type": "Image", "url": "x"}, {"type": "Plain", "text": " there"},
    ])
    assert bridge.stored_text(content) == "hi[图片 / Image] there"
    long = bridge.stored_text(json.dumps([{"type": "Plain", "text": "a" * 400}]))
    assert len(long) == bridge.MAX_HISTORY_CHARS + 1 and long.endswith("…")
    assert bridge.stored_text("not json") == "not json"


TELEGRAM = {**CONFIG, "staff_bot": "tg-1", "staff_target_id": "-100200"}


@pytest.mark.asyncio
async def test_non_slack_staff_gets_raw_text_and_replies_to_any_forwarded_message():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=TELEGRAM, binding=binding()):
        await receive(handlers, context("help <b>now</b> & more"))
        host.root_result = {"message_id": "555"}
        await receive(handlers, context("follow <up>"))
        # Staff reply to the forwarded follow-up (not the root), with HTML-like text.
        reply = context("use <code>x</code> &amp; y", bot="tg-1", channel="-100200", thread="555")
        await receive(handlers, reply, group=True)
    assert "help <b>now</b> & more" in text(host.sent[0])
    assert host.sent[0]["bot_uuid"] == "tg-1" and host.sent[0]["target_id"] == "-100200"
    assert text(host.sent[1]) == "follow <up>" and thread_id(host.sent[1]) == "1234.000001"
    to_customer = [payload for payload in host.sent if payload["target_type"] == "person"]
    assert [text(payload) for payload in to_customer] == ["use <code>x</code> &amp; y"]
    assert "✅" in text(host.sent[-1])


@pytest.mark.asyncio
async def test_private_chat_staff_target():
    _plugin, host, handlers = await graph()
    config = {**TELEGRAM, "staff_target_type": "person", "staff_target_id": "staff-user"}
    with bind_invocation(host, config=config, binding=binding()):
        await receive(handlers, context())
        group_reply = context("from a group", bot="tg-1", channel="staff-user", thread="1234.000001")
        await receive(handlers, group_reply, group=True)
        private_reply = context("hello from staff", bot="tg-1", channel="staff-user", thread="1234.000001")
        private_reply.chat_type = "private"
        await receive(handlers, private_reply, group=True)
    assert host.sent[0]["target_type"] == "person" and host.sent[0]["target_id"] == "staff-user"
    to_customer = [text(payload) for payload in host.sent if payload["target_id"] == OPENID]
    assert to_customer == ["hello from staff"]


@pytest.mark.asyncio
async def test_zero_reply_window_allows_late_staff_replies(monkeypatch):
    now = [1000]
    monkeypatch.setattr(bridge.time, "time", lambda: now[0])
    _plugin, host, handlers = await graph()
    config = {**TELEGRAM, "reply_window_hours": 0, "takeover_minutes": 10000}
    with bind_invocation(host, config=config, binding=binding()):
        await receive(handlers, context())
        now[0] += 72 * 3600
        await receive(handlers, context("late answer", bot="tg-1", channel="-100200", thread="1234.000001"), group=True)
    assert [text(payload) for payload in host.sent if payload["target_type"] == "person"] == ["late answer"]


@pytest.mark.asyncio
async def test_any_source_platform():
    _plugin, host, handlers = await graph()
    config = {**CONFIG, "source_bot": "tg-1"}
    with bind_invocation(host, config=config, binding=binding()):
        ctx = context(bot="tg-1", user="tg-user-7")
        await receive(handlers, ctx)
        await receive(handlers, context("answer", bot="slack-1", thread="1234.000001"), group=True)
    ctx.prevent_default.assert_called_once()
    assert "Staff TG" in text(host.sent[0])
    customer = [payload for payload in host.sent if payload["target_type"] == "person"]
    assert customer[0]["bot_uuid"] == "tg-1" and customer[0]["target_id"] == "tg-user-7"


@pytest.mark.asyncio
async def test_close_removes_every_reply_reference():
    _plugin, host, handlers = await graph()
    with bind_invocation(host, config=TELEGRAM, binding=binding()):
        await receive(handlers, context())
        host.root_result = {"message_id": "556"}
        await receive(handlers, context("more"))
        await receive(handlers, context("!close", bot="tg-1", channel="-100200", thread="556"), group=True)
        late = context("after close", bot="tg-1", channel="-100200", thread="1234.000001")
        await receive(handlers, late, group=True)
    assert host.storage == {}
    assert not [payload for payload in host.sent if payload["target_type"] == "person"]
