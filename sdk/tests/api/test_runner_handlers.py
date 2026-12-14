"""Explicit EBA handlers, concurrent invocation and legacy event preservation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot_plugin.api.definition.components.runner import Runner, RunnerContext
from langbot_plugin.api.entities.builtin.platform import events, entities, message
from langbot_plugin.api.entities.builtin.runner.event import ConversationContext
from langbot_plugin.api.entities.builtin.runner.result import RunnerResult


def run_context(*, run_id, event, config=None):
    return RunnerContext.model_validate(
        {
            "run_id": run_id,
            "trigger": {"type": event.data.get("type") or "invalid"},
            "event": {
                "event_id": run_id,
                "event_type": event.data.get("type") or "invalid",
                "source": "test",
                "data": event.data,
            },
            "input": {},
            "delivery": {"surface": "test"},
            "resources": {},
            "runtime": {},
            "config": config or {},
        }
    )


def context(run_id="one", event_type="group.member_joined"):
    return run_context(
        run_id=run_id,
        config={"prefix": run_id},
        event=SimpleNamespace(data={"type": event_type, "member": {"id": run_id}}),
    )


def processor():
    component = Runner()
    component.get_run_api = Mock(
        return_value=SimpleNamespace(call_tool=AsyncMock(return_value={"ok": True}))
    )
    return component


async def test_cancelled_result_is_terminal_and_does_not_synthesize_completion():
    component = processor()

    async def run(ctx):
        yield RunnerResult.run_cancelled(ctx.run_id, cleanup_confirmed=True)
        raise AssertionError("Runner continued after its terminal cancellation")

    component.run = run
    results = [result async for result in component.invoke(context())]
    assert [result.type for result in results] == ["run.cancelled"]


async def test_one_event_invokes_once_and_completes_without_model_loop():
    component = processor()
    calls = []

    @component.handler(events.MemberJoinedEvent)
    async def handle(ctx):
        calls.append(ctx.platform_event.member.id)
        await ctx.log("received")
        await ctx.reply("Welcome")

    results = [result async for result in component.invoke(context())]
    assert calls == ["one"]
    assert [result.type for result in results] == [
        "processor.log",
        "tool.call.started",
        "tool.call.completed",
        "run.completed",
    ]
    component.get_run_api.return_value.call_tool.assert_awaited_once_with(
        "event_reply", {"text": "Welcome"}
    )


async def test_concurrent_instances_keep_invocation_context_and_logs_separate():
    component = processor()

    @component.handler(events.EBAEvent)
    async def handle(ctx):
        await asyncio.sleep(0)
        await ctx.log(ctx.config["prefix"] + ctx.platform_event.member.id)

    async def collect(run_id):
        return [result async for result in component.invoke(context(run_id))]

    first, second = await asyncio.gather(collect("first"), collect("second"))
    assert first[0].data["text"] == "firstfirst"
    assert second[0].data["text"] == "secondsecond"
    assert all(item.run_id == "first" for item in first)
    assert processor().registered_handlers == {}


async def test_failure_preserves_prior_logs_and_does_not_report_completion():
    component = processor()

    @component.handler(events.EBAEvent)
    async def handle(ctx):
        await ctx.log("before error")
        raise RuntimeError("handler failed")

    results = []
    with pytest.raises(RuntimeError, match="handler failed"):
        async for result in component.invoke(context()):
            results.append(result)
    assert [item.type for item in results] == ["processor.log"]


async def test_closing_stream_cancels_handler():
    component = processor()
    stopped = asyncio.Event()

    @component.handler(events.EBAEvent)
    async def handle(ctx):
        try:
            await ctx.log("started")
            await asyncio.Event().wait()
        finally:
            stopped.set()

    stream = component.invoke(context())
    assert (await anext(stream)).type == "processor.log"
    await stream.aclose()
    assert stopped.is_set()


async def test_missing_handler_fails_explicitly():
    with pytest.raises(ValueError, match="No handler"):
        await anext(processor().invoke(context()))


@pytest.mark.parametrize("event_class", events.EBAEvent.__subclasses__())
def test_all_builtin_eba_types_deserialize(event_class):
    event = events.parse_eba_event(
        {
            "type": event_class.model_fields["type"].default,
            "feedback_id": "test",
            "feedback_type": 1,
            "callback_token": "test-token",
        }
    )
    assert type(event) is event_class


def test_message_thread_is_metadata_not_a_runner_scope():
    ctx = run_context(
        run_id="threaded",
        event=SimpleNamespace(
            data={"type": "message.received", "chat_id": "chat", "thread_id": "t1"}
        ),
    )
    ctx.conversation = ConversationContext(conversation_id="chat", thread_id="scope")
    restored = RunnerContext.model_validate_json(ctx.model_dump_json())
    assert restored.platform_event.thread_id == "t1"
    assert restored.platform_event.chat_id == "chat"
    assert restored.conversation.thread_id == "scope"


def test_remote_event_cannot_supply_host_only_original():
    event = events.parse_eba_event(
        {
            "type": "message.received",
            "source_platform_object": {"secret": True},
            "legacy_event": {"invalid": "host-only"},
        }
    )
    assert event.legacy_event is None
    assert event.source_platform_object is None


def test_legacy_roundtrip_preserves_permissions_title_and_message_edits():
    group = entities.Group(
        id=1, name="Group", permission=entities.Permission.Administrator
    )
    legacy = events.GroupMessage(
        sender=entities.GroupMember(
            id=2,
            member_name="Card",
            permission=entities.Permission.Owner,
            special_title="Title",
            group=group,
        ),
        message_chain=message.MessageChain([message.Plain(text="Original")]),
        source_platform_object=object(),
    )
    eba = events.MessageReceivedEvent(
        legacy_event=legacy,
        message_chain=message.MessageChain([message.Plain(text="Edited")]),
        source_platform_object=legacy.source_platform_object,
    )
    restored = eba.to_legacy_event()
    assert restored.sender == legacy.sender
    assert restored.source_platform_object is legacy.source_platform_object
    assert str(restored.message_chain) == "Edited"
    assert "legacy_event" not in eba.model_dump()


def test_eba_membership_projects_legacy_fields():
    user = entities.User(id=2, nickname="Nick")
    event = events.MessageReceivedEvent(
        sender=user,
        chat_type="group",
        chat_id=1,
        sender_member=entities.UserGroupMember(
            user=user, group_id=1, role="owner", display_name="Card", title="Title"
        ),
        bot_role="admin",
    )
    restored = event.to_legacy_event()
    assert restored.sender.member_name == "Card"
    assert restored.sender.special_title == "Title"
    assert restored.sender.permission == entities.Permission.Owner
    assert restored.sender.group.permission == entities.Permission.Administrator


async def test_tool_failure_is_logged_before_run_failure():
    component = processor()
    component.get_run_api.return_value.call_tool.side_effect = ValueError(
        "delivery failed"
    )

    @component.handler(events.EBAEvent)
    async def handle(ctx):
        await ctx.api.call_tool("event_reply", {"text": "Hi"})

    results = []
    with pytest.raises(ValueError, match="delivery failed"):
        async for result in component.invoke(context()):
            results.append(result)
    assert [item.type for item in results] == [
        "tool.call.started",
        "tool.call.completed",
    ]
    assert results[-1].data["error"] == "delivery failed"


@pytest.mark.parametrize(
    ("event_type", "field"),
    [("message.received", "message_chain"), ("message.edited", "new_content")],
)
def test_eba_message_payload_preserves_component_fields_across_json_roundtrip(
    event_type, field
):
    payload = {
        "type": event_type,
        field: [
            {"type": "Plain", "text": "Hello from the debug editor"},
            {"type": "Image", "url": "https://example.com/image.png"},
        ],
    }
    event = events.parse_eba_event(payload)
    restored = events.parse_eba_event(event.model_dump(mode="json"))
    assert getattr(restored, field)[0].text == "Hello from the debug editor"
    assert getattr(restored, field)[1].url == "https://example.com/image.png"
    assert payload[field][0] == {"type": "Plain", "text": "Hello from the debug editor"}


async def test_custom_run_uses_the_same_context_and_traces_handler_apis():
    from langbot_plugin.api.definition.components.runner import RunnerResult

    class Hybrid(Runner):
        async def run(self, ctx):
            await ctx.log("custom")
            await super().run(ctx)
            yield RunnerResult.run_completed(ctx.run_id)
            raise AssertionError("Execution must stop at the terminal result")

    component = Hybrid()
    component.get_run_api = Mock(
        return_value=SimpleNamespace(call_tool=AsyncMock(return_value={}))
    )
    ctx = context()
    seen = []

    @component.handler(events.MemberJoinedEvent)
    async def handle(received):
        seen.append(received)
        await received.reply("hello")

    results = [item async for item in component.invoke(ctx)]
    assert seen == [ctx]
    assert [item.type for item in results] == [
        "processor.log",
        "tool.call.started",
        "tool.call.completed",
        "run.completed",
    ]
    with pytest.raises(RuntimeError, match="not active"):
        _ = ctx.api


async def test_custom_coroutine_finishes_automatically_and_keeps_plugin_access():
    class Custom(Runner):
        async def run(self, ctx):
            await ctx.log(self.plugin.get_config()["prefix"])

    component = Custom()
    component.plugin = SimpleNamespace(get_config=lambda: {"prefix": "plugin config"})
    component.get_run_api = Mock()
    results = [item async for item in component.invoke(context())]
    assert results[0].data["text"] == "plugin config"
    assert results[-1].type == "run.completed"


async def test_cross_run_result_is_rejected_and_context_is_released():
    from langbot_plugin.api.definition.components.runner import RunnerResult

    class Invalid(Runner):
        async def run(self, ctx):
            yield RunnerResult.run_completed("another-run")

    component = Invalid()
    component.get_run_api = Mock()
    ctx = context()
    with pytest.raises(ValueError, match="different invocation"):
        await anext(component.invoke(ctx))
    with pytest.raises(RuntimeError, match="not active"):
        _ = ctx.api


async def test_session_control_is_optional_typed_and_never_sent_to_run():
    from langbot_plugin.api.entities.builtin.runner.session_controls import (
        SessionRequest,
    )

    runner = processor()
    runner.run = AsyncMock()
    ctx = context()
    ctx.session_control = SessionRequest(operation="resume", argument="2")
    with pytest.raises(NotImplementedError):
        _ = [result async for result in runner.invoke(ctx)]
    runner.run.assert_not_called()
    ctx = context()
    ctx.session_control = SessionRequest(operation="current")
    runner.manage_session = AsyncMock(return_value={"text": "Project A"})
    frames = [result async for result in runner.invoke(ctx)]
    runner.manage_session.assert_awaited_once_with(ctx, ctx.session_control)
    assert [r.type for r in frames] == ["run.completed"]
    assert frames[0].data["session_control"]["text"] == "Project A"
    runner.run.assert_not_called()


async def test_session_discovery_cannot_change_selection():
    from langbot_plugin.api.entities.builtin.runner.session_controls import (
        SessionRequest,
    )

    runner = processor()
    ctx = context()
    ctx.session_control = SessionRequest(operation="describe")
    runner.manage_session = AsyncMock(return_value={"changes": {"selected": "B"}})
    with pytest.raises(ValueError, match="read-only"):
        _ = [result async for result in runner.invoke(ctx)]


def test_session_schema_rejects_untrusted_identity_and_account_writes():
    from langbot_plugin.api.entities.builtin.runner.session_controls import (
        SessionRequest,
        SessionSetting,
    )

    with pytest.raises(ValueError):
        SessionRequest.model_validate({"operation": "resume", "actor": "owner"})
    with pytest.raises(ValueError):
        SessionRequest.model_validate({"operation": "execute"})
    with pytest.raises(ValueError, match="read-only"):
        SessionSetting(
            current="off", allowed=["off", "on"], scope="account", writable=True
        )
    assert not SessionSetting(
        current=None, allowed=[], scope="account", writable=False
    ).writable


def test_session_setting_keys_are_shared_by_commands_and_descriptions():
    from typing import get_args

    from langbot_plugin.api.entities.builtin.runner import (
        SESSION_SETTING_KEYS,
        SessionControls,
        SessionReply,
        SessionRequest,
        SessionSettingKey,
    )

    assert SESSION_SETTING_KEYS == get_args(SessionSettingKey)
    commands = {key: {"en_US": key} for key in SESSION_SETTING_KEYS}
    controls = SessionControls(owners_config="owners", commands=commands)
    for key in controls.commands:
        assert SessionRequest(operation=key).operation == key
    setting = dict(current=None, allowed=[], scope="session", writable=False)
    reply = SessionReply.model_validate(
        {"settings": {k: setting for k in SESSION_SETTING_KEYS}}
    )
    assert reply.settings.keys() == controls.commands.keys()
    with pytest.raises(ValueError):
        SessionReply.model_validate({"settings": {"models": setting}})
