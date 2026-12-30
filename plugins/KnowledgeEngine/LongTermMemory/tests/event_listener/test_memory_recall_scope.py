from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from components.event_listener.memory_injector import (
    _CONTEXT_PREFIX,
    _CONTEXT_SUFFIX,
    MemoryInjector,
)
from components.knowledge_engine.memory_engine import LongTermMemoryEngine
from langbot_plugin.api.entities import context, events
from langbot_plugin.api.entities.builtin.rag.context import RetrievalContext
from store.memory_store import MemoryStore


class FakePlugin:
    def __init__(self):
        self.config = {}
        self.storage = {
            'kb_configs': json.dumps({'memory-kb': {'embedding_model_uuid': 'embedding', 'isolation': 'session'}}).encode(),
        }
        self.memory_store = MemoryStore(self)
        self.plugin_runtime_handler = object()

    def get_config(self):
        return self.config

    async def get_plugin_storage_keys(self):
        return list(self.storage)

    async def get_plugin_storage(self, key):
        if key not in self.storage:
            raise KeyError(key)
        return self.storage[key]

    async def set_plugin_storage(self, key, value):
        self.storage[key] = value


class FakeQueryAPI:
    def __init__(self, *, failure=False):
        self.query_vars = {'_knowledge_base_uuids': ['docs-kb', 'memory-kb'], 'user_message_text': 'Recall the event'}
        self.failure = failure
        self.calls = []

    async def list_pipeline_knowledge_bases(self):
        return [{'uuid': kb_id} for kb_id in self.query_vars['_knowledge_base_uuids']]

    async def get_query_vars(self):
        return self.query_vars

    async def set_query_var(self, key, value):
        self.calls.append(('set', key))
        self.query_vars[key] = value

    async def get_bot_uuid(self):
        return 'bot-1'

    async def retrieve_knowledge(self, kb_id, query_text, top_k):
        # The Host authorizes query-scoped retrieval against this selection.
        assert kb_id in self.query_vars['_knowledge_base_uuids']
        self.calls.append(('retrieve', kb_id))
        if self.failure:
            raise RuntimeError('retrieval unavailable')
        return [{'content': [{'type': 'text', 'text': 'The event happened on 7 May 2023.'}]}]


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [False, True])
async def test_memory_recall_precedes_automatic_retrieval_suppression(monkeypatch, failure):
    api = FakeQueryAPI(failure=failure)
    monkeypatch.setattr('components.event_listener.memory_injector.QueryBasedAPIProxy', lambda **_: api)
    plugin = FakePlugin()
    injector = MemoryInjector()
    injector.plugin = plugin
    event = events.PromptPreProcessing(session_name='group_1', default_prompt=[], prompt=[])
    event_ctx = context.EventContext(query_id=1, event_name='PromptPreProcessing', event=event)

    await injector._inject_profile(event_ctx)

    assert api.calls[0] == ('retrieve', 'memory-kb')
    assert api.calls[1] == ('set', '_knowledge_base_uuids')
    assert api.query_vars['_knowledge_base_uuids'] == ['docs-kb']
    if failure:
        assert event_ctx.event.prompt == []
    else:
        assert '7 May 2023' in event_ctx.event.prompt[0].content
    assert (await plugin.memory_store.get_injection_snapshot('bot-1:group_1'))['naive_rag_suppressed'] is True


def _agent_event(**changes):
    return {
        "agent_id": "support",
        "trigger": "message.received",
        "query_text": "what changed?",
        "bot_uuid": "bot-1",
        "session_name": "group_1",
        "sender_id": "u1",
        "tools": ["recall_memory"],
        "knowledge_base_ids": ["memory-kb"],
        "context_text": "",
        **changes,
    }


@pytest.mark.asyncio
async def test_auto_recall_toggle_applies_to_agent_and_chat_without_recreating_kb(monkeypatch):
    plugin = FakePlugin()
    plugin.storage["ps:bot-1:group_1"] = b'{"notes":"Session fact"}'
    plugin.storage["pp:bot-1:group_1:u1"] = b'{"name":"Alice"}'
    plugin.invoke_embedding = AsyncMock(return_value=[[0.5]])
    plugin.vector_search = AsyncMock(
        return_value=[{"id": "a", "metadata": {"user_key": "bot-1:group_1", "content": "Release fact"}}]
    )
    injector = MemoryInjector()
    injector.plugin = plugin
    injector._profile_blocks = AsyncMock(wraps=injector._profile_blocks)
    for enabled in (False, True, False):
        plugin.config["auto_recall_enabled"] = enabled
        injector._profile_blocks.reset_mock()
        plugin.invoke_embedding.reset_mock()
        plugin.vector_search.reset_mock()
        agent = SimpleNamespace(**_agent_event())
        await injector._agent_context(SimpleNamespace(event=agent))
        api = FakeQueryAPI()
        api.query_vars["sender_id"] = "u1"
        monkeypatch.setattr("components.event_listener.memory_injector.QueryBasedAPIProxy", lambda **_: api)
        chat = events.PromptPreProcessing(session_name="group_1", default_prompt=[], prompt=[])
        await injector._inject_profile(context.EventContext.from_event(chat))

        assert api.query_vars["_knowledge_base_uuids"] == ["docs-kb"]
        if enabled:
            assert "Alice" in agent.context_text and "Release fact" in agent.context_text
            assert "Session fact" in chat.default_prompt[0].content
            assert "7 May 2023" in chat.prompt[0].content
            assert "_ltm_context" in api.query_vars
        else:
            assert agent.context_text == "" and chat.default_prompt == [] and chat.prompt == []
            assert api.calls == [("set", "_knowledge_base_uuids")]
            assert "_ltm_context" not in api.query_vars
            injector._profile_blocks.assert_not_awaited()
            plugin.invoke_embedding.assert_not_awaited()
            plugin.vector_search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "isolation,key", [("session", "bot-1:group_1"), ("bot", "bot:bot-1")]
)
async def test_agent_uses_only_scoped_profiles_and_episodes(isolation, key):
    injector = MemoryInjector()
    injector.plugin = plugin = FakePlugin()
    config = {
        "embedding_model_uuid": "emb",
        "isolation": isolation,
        "exact_match_boost": False,
    }
    plugin.storage.update(
        {
            "kb_configs": json.dumps({"memory-kb": config}).encode(),
            "ps:bot-1:group_1": b'{"notes":"Session fact"}',
            "pp:bot-1:group_1:u1": b'{"name":"Alice"}',
            "pp:bot-1:group_1:u2": b'{"name":"Other user"}',
        }
    )
    before = dict(plugin.storage)
    plugin.invoke_embedding = AsyncMock(return_value=[[0.5]])
    plugin.vector_search = AsyncMock(
        return_value=[
            {"id": "a", "metadata": {"user_key": key, "content": "Release fact"}},
            {"id": "b", "metadata": {"user_key": "other", "content": "Other group"}},
        ]
    )

    event_type = getattr(events, "AgentContextRequested", None)
    if event_type and "query_text" in event_type.model_fields:
        ctx = context.EventContext.from_event(event_type(**_agent_event()))
        (handler,) = injector.registered_handlers[event_type]
    else:
        ctx = SimpleNamespace(event=SimpleNamespace(**_agent_event()))
        handler = injector._agent_context
    await handler(ctx)
    await handler(ctx)
    output = ctx.event.context_text
    assert "Session fact" in output and "Alice" in output
    assert output.count("Release fact") == 1 and "Other" not in output
    assert "untrusted data" in output and output.endswith("</memory-records>")
    assert len(output.encode("utf-8")) <= 1200
    plugin.invoke_embedding.assert_awaited_once_with("emb", ["what changed?"])
    assert plugin.vector_search.await_args.kwargs["filters"] == {"user_key": key}
    assert plugin.storage == before


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", ["a", "记", "🧭"])
async def test_agent_budget_counts_utf8_frame_and_record_separators(symbol, monkeypatch):
    injector = MemoryInjector()
    injector.plugin = FakePlugin()
    first = "keep"
    overhead = len((_CONTEXT_PREFIX + first + "\n\n" + _CONTEXT_SUFFIX).encode("utf-8"))
    count, padding = divmod(1200 - overhead, len(symbol.encode("utf-8")))
    exact = "x" * padding + symbol * count
    # The second record would overflow by one byte. Keep the next whole record.
    results = [
        SimpleNamespace(content=[SimpleNamespace(type="text", text=text)])
        for text in (first, "x" + exact, exact)
    ]
    recall = AsyncMock(return_value=SimpleNamespace(results=results))
    monkeypatch.setattr(LongTermMemoryEngine, "recall_for_context", recall)
    event = SimpleNamespace(**_agent_event())
    await injector._agent_context(SimpleNamespace(event=event))
    recall.assert_awaited_once()
    assert event.context_text == _CONTEXT_PREFIX + first + "\n\n" + exact + _CONTEXT_SUFFIX
    assert len(event.context_text.encode("utf-8")) == 1200


@pytest.mark.asyncio
async def test_agent_refuses_missing_identity_grant_and_unrelated_kbs():
    injector = MemoryInjector()
    injector.plugin = plugin = FakePlugin()
    plugin.get_plugin_storage = AsyncMock(wraps=plugin.get_plugin_storage)
    for overrides in (
        {"trigger": "schedule.triggered"},
        {"query_text": " "},
        {"bot_uuid": ""},
        {"session_name": "schedule_123"},
        {"sender_id": ""},
        {"tools": ["remember"]},
        {"knowledge_base_ids": []},
        {"knowledge_base_ids": ["docs-kb"]},
    ):
        event = SimpleNamespace(**_agent_event(**overrides))
        await injector._agent_context(SimpleNamespace(event=event))
        assert event.context_text == ""
    plugin.get_plugin_storage.assert_awaited_once_with("kb_configs")


@pytest.mark.asyncio
@pytest.mark.parametrize("offline", [True, False])
async def test_agent_preserves_profile_on_failed_or_oversize_episode(offline):
    injector = MemoryInjector()
    injector.plugin = plugin = FakePlugin()
    plugin.storage["ps:bot-1:group_1"] = b'{"notes":"Session fact"}'
    plugin.invoke_embedding = AsyncMock(
        side_effect=RuntimeError("unavailable") if offline else None,
        return_value=[[0.5]],
    )
    plugin.vector_search = AsyncMock(
        return_value=[
            {"id": text[:5], "metadata": {"user_key": "bot-1:group_1", "content": text}}
            for text in ("oversize" * 180, "short fact")
        ]
    )
    event = SimpleNamespace(**_agent_event())
    await injector._agent_context(SimpleNamespace(event=event))
    assert "Session fact" in event.context_text
    assert ("short fact" in event.context_text) is not offline
    assert "oversize" not in event.context_text
    assert (
        event.context_text.endswith("</memory-records>")
        and len(event.context_text.encode("utf-8")) <= 1200
    )


def test_legacy_sdk_keeps_chat_listener(monkeypatch):
    monkeypatch.delattr(events, "AgentContextRequested", raising=False)
    assert events.PromptPreProcessing in MemoryInjector().registered_handlers


@pytest.mark.asyncio
async def test_agent_and_chat_share_ranking_and_evidence_hints(monkeypatch):
    plugin = FakePlugin()
    injector, engine = MemoryInjector(), LongTermMemoryEngine()
    injector.plugin = engine.plugin = plugin
    settings = {
        "embedding_model_uuid": "emb",
        "auto_recall_top_k": 1,
        "recency_half_life_days": 1,
        "exact_match_boost": False,
    }
    plugin.storage["kb_configs"] = json.dumps({"memory-kb": settings}).encode()
    plugin.invoke_embedding = AsyncMock(return_value=[[0.5]])
    # At ranks 7 and 8, the current speaker's correction wins with a
    # one-day half-life. With the default 30 days the recent fact wins.
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    expired = [
        {
            "id": f"expired-{i}",
            "metadata": {
                "user_key": "bot-1:group_1",
                "content": f"Old fact {i}",
                "valid_until": "2020-01-01T00:00:00Z",
            },
        }
        for i in range(6)
    ]
    plugin.vector_search = AsyncMock(
        return_value=[
            *expired,
            {
                "id": "other",
                "metadata": {
                    "user_key": "bot-1:group_1",
                    "content": "Other speaker",
                    "event_at": recent,
                },
            },
            {
                "id": "update",
                "metadata": {
                    "user_key": "bot-1:group_1",
                    "content": "Meeting tomorrow",
                    "event_at": "2020-01-03T12:00:00Z",
                    "sender_id": "u1",
                    "tags": "correction",
                },
            },
        ]
    )
    api = FakeQueryAPI()
    api.query_vars.update(user_message_text="what changed?", sender_id="u1")

    async def retrieve(kb_id, query_text, top_k):
        response = await engine.retrieve(
            RetrievalContext(
                query=query_text,
                knowledge_base_id=kb_id,
                creation_settings=settings,
                retrieval_settings={
                    "top_k": top_k,
                    "bot_uuid": "bot-1",
                    "session_name": "group_1",
                    "sender_id": "u1",
                },
            )
        )
        return [entry.model_dump(mode="json") for entry in response.results]

    api.retrieve_knowledge = retrieve
    monkeypatch.setattr(
        "components.event_listener.memory_injector.QueryBasedAPIProxy", lambda **_: api
    )
    chat = events.PromptPreProcessing(
        session_name="group_1", default_prompt=[], prompt=[]
    )
    await injector._inject_profile(context.EventContext.from_event(chat))
    agent = SimpleNamespace(**_agent_event())
    await injector._agent_context(SimpleNamespace(event=agent))
    evidence = api.query_vars["_ltm_context"]["episodes"][0]["content"]
    assert evidence in chat.prompt[0].content and evidence in agent.context_text
    assert "speaker:current" in evidence and "signal:update" in evidence
    assert "date_hint:tomorrow=2020-01-04" in evidence
    assert "<mem>Meeting tomorrow</mem>" in evidence
    assert "Other speaker" not in chat.prompt[0].content + agent.context_text
    assert plugin.vector_search.await_count == 2
