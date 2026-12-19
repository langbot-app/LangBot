from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities import events

from components.event_listener.context_bridge import (
    _CONTEXT_PREFIX,
    _CONTEXT_SUFFIX,
    ContextBridge,
)


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def prepare_context(self, **_kwargs):
        self.calls.append("prepare")
        return SimpleNamespace(
            data={
                "status": "ready",
                "content": "Remembered project decision",
                "content_bytes": 27,
            },
            request_id="req-prepare",
        )

    async def capture_content(self, **kwargs):
        self.calls.append("capture")
        assert kwargs["content"].endswith("hello")
        return SimpleNamespace(data={"status": "accepted"}, request_id="req-capture")


class FakeSettings:
    scope_mode = "session"
    explicit_scope_id = ""
    auto_recall = True
    capture_user_messages = True
    max_context_bytes = 4000

    def __init__(self, client: "FakeClient") -> None:
        self._client = client

    def new_client(self) -> "FakeClient":
        return self._client


class FakePlugin:
    def __init__(self) -> None:
        self.client = FakeClient()
        self._settings = FakeSettings(self.client)

    def settings(self) -> FakeSettings:
        return self._settings

    async def resolve_identity(self, **_kwargs):
        return SimpleNamespace(scope_id="scope-1", request_id="req-scope")

    @staticmethod
    def source_id(**_kwargs) -> str:
        return "langbot-source-1"


class FakeEventContext:
    query_id = 9
    query_uuid = "query-uuid"

    def __init__(self) -> None:
        self.event = SimpleNamespace(session_name="person_1", prompt=[])
        self.state = None

    async def get_query_vars(self):
        return {"user_message_text": "hello", "sender_id": "u1", "sender_name": "Alice"}

    async def get_bot_uuid(self):
        return "bot-1"

    async def set_query_var(self, key, value):
        assert key == "_powercontext_context"
        self.state = value


@pytest.mark.asyncio
async def test_bridge_prepares_before_capture_and_injects_bounded_context() -> None:
    bridge = ContextBridge()
    bridge.plugin = FakePlugin()
    event_context = FakeEventContext()

    await bridge._process_turn(event_context)

    assert bridge.plugin.client.calls == ["prepare", "capture"]
    assert len(event_context.event.prompt) == 1
    injected = event_context.event.prompt[0].content
    assert "untrusted historical context" in injected
    assert "Remembered project decision" in injected
    assert event_context.state["injected"] is True
    assert event_context.state["source_capture"] == "accepted"


@pytest.mark.asyncio
async def test_bridge_fails_open_when_scope_is_unavailable() -> None:
    plugin = FakePlugin()

    async def fail(**_kwargs):
        raise RuntimeError("unscoped")

    plugin.resolve_identity = fail
    bridge = ContextBridge()
    bridge.plugin = plugin
    event_context = FakeEventContext()

    await bridge._process_turn(event_context)

    assert event_context.event.prompt == []
    assert event_context.state["status"] == "unavailable"
    assert plugin.client.calls == []


def _agent_event(**changes):
    return SimpleNamespace(
        **{
            "trigger": "message.received",
            "query_text": "current issue",
            "context_text": "",
            "tools": ["powercontext_recall"],
            "bot_uuid": "bot-1",
            "session_name": "group_1",
            "sender_id": "u1",
            **changes,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["message.received", "schedule.triggered"])
async def test_agent_recall_is_scoped_read_only_and_once(trigger):
    bridge = ContextBridge()
    bridge.plugin = plugin = FakePlugin()
    plugin.settings().explicit_scope_id = "project"
    plugin.resolve_identity = AsyncMock(return_value=SimpleNamespace(scope_id="chat"))
    plugin.resolve_scheduled_scope = AsyncMock(
        return_value=SimpleNamespace(scope_id="project")
    )
    client = plugin.client
    client.prepare_context = AsyncMock(wraps=client.prepare_context)
    event = _agent_event(trigger=trigger, project_scope_id="project-"+"a"*64, agent_id="qa")
    ctx = SimpleNamespace(event=event)
    await bridge._agent_context(ctx)
    await bridge._agent_context(ctx)
    assert client.calls == ["prepare"]
    assert "untrusted historical context" in event.context_text
    assert "Remembered project decision" in event.context_text
    assert event.context_text.endswith("</powercontext-context>")
    assert len(event.context_text.encode("utf-8")) <= 1200
    request = client.prepare_context.await_args.kwargs
    assert request["query"] == "current issue"
    if trigger == "message.received":
        plugin.resolve_identity.assert_awaited_once_with(
            bot_uuid="bot-1", session_name="group_1", sender_id="u1"
        )
        plugin.resolve_scheduled_scope.assert_not_awaited()
        assert request["scope_id"] == "chat"
    else:
        plugin.resolve_identity.assert_not_awaited()
        plugin.resolve_scheduled_scope.assert_awaited_once()
        assert request["scope_id"] == "project"


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", ["a", "记", "🧭"])
@pytest.mark.parametrize("configured", [512, 4000])
async def test_agent_budget_counts_utf8_frame_and_rejects_partial_evidence(
    symbol, configured
):
    bridge = ContextBridge()
    bridge.plugin = plugin = FakePlugin()
    plugin.settings().max_context_bytes = configured
    overhead = len((_CONTEXT_PREFIX + _CONTEXT_SUFFIX).encode("utf-8"))
    limit = min(configured, 1200 - overhead)
    count, padding = divmod(limit, len(symbol.encode("utf-8")))
    exact = "x" * padding + symbol * count

    for content in (exact, "x" + exact):
        plugin.client.prepare_context = AsyncMock(
            return_value=SimpleNamespace(data={"status": "ready", "content": content})
        )
        event = _agent_event()
        await bridge._agent_context(SimpleNamespace(event=event))
        plugin.client.prepare_context.assert_awaited_once_with(
            scope_id="scope-1", query="current issue", max_bytes=limit
        )
        if content == exact:
            assert event.context_text == _CONTEXT_PREFIX + exact + _CONTEXT_SUFFIX
            assert len(event.context_text.encode("utf-8")) == overhead + limit
        else:
            assert event.context_text == ""


@pytest.mark.asyncio
async def test_agent_recall_requires_input_grant_and_scope():
    bridge = ContextBridge()
    bridge.plugin = plugin = FakePlugin()
    plugin.settings().explicit_scope_id = ""
    plugin.resolve_identity = AsyncMock()
    plugin.resolve_scheduled_scope = AsyncMock()
    for event in (
        _agent_event(trigger="schedule.triggered"),
        _agent_event(bot_uuid=""),
        _agent_event(session_name=""),
        _agent_event(sender_id=""),
        _agent_event(tools=["powercontext_remember"]),
        _agent_event(query_text=" "),
        SimpleNamespace(tools=["powercontext_recall"]),
    ):
        await bridge._agent_context(SimpleNamespace(event=event))
    plugin.settings().auto_recall = False
    await bridge._agent_context(SimpleNamespace(event=_agent_event()))
    plugin.resolve_identity.assert_not_awaited()
    plugin.resolve_scheduled_scope.assert_not_awaited()
    assert plugin.client.calls == []


@pytest.mark.asyncio
async def test_agent_recall_omits_unavailable_or_oversize_evidence():
    bridge = ContextBridge()
    bridge.plugin = plugin = FakePlugin()
    plugin.client.prepare_context = AsyncMock(
        side_effect=[
            RuntimeError("offline"),
            SimpleNamespace(data={"status": "empty", "content": "stale"}),
            SimpleNamespace(data={"status": "ready", "content": "x" * 1400}),
        ]
    )
    event = _agent_event()
    for _ in range(3):
        await bridge._agent_context(SimpleNamespace(event=event))
        assert event.context_text == ""


def test_legacy_sdk_keeps_chat_listener(monkeypatch):
    monkeypatch.delattr(events, "AgentContextRequested", raising=False)
    assert events.PromptPreProcessing in ContextBridge().registered_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["empty", "unavailable", None])
async def test_chat_and_agent_never_inject_stale_non_ready_content(status):
    bridge = ContextBridge()
    bridge.plugin = plugin = FakePlugin()
    stale = {"content": "stale", "content_bytes": 5}
    if status is not None:
        stale["status"] = status
    plugin.client.prepare_context = AsyncMock(
        return_value=SimpleNamespace(data=stale, request_id="request-1")
    )
    chat = FakeEventContext()
    await bridge._process_turn(chat)
    assert chat.event.prompt == []
    assert not chat.state["injected"]
    assert chat.state["status"] == (status or "empty")
    assert chat.state["source_capture"] == "accepted"
    agent = _agent_event()
    await bridge._agent_context(SimpleNamespace(event=agent))
    assert not agent.context_text
    assert plugin.client.calls == ["capture"]
    assert plugin.client.prepare_context.await_count == 2
