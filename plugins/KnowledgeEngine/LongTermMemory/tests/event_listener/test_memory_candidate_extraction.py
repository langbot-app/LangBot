from __future__ import annotations

import json

import pytest

from components.event_listener.memory_injector import MemoryInjector
from langbot_plugin.api.entities import context, events
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes, Session
from store.memory_store import MemoryStore


class FakeAPI:
    query_vars: dict = {}

    async def get_bot_uuid(self) -> str:
        return "bot-1"

    async def get_query_vars(self) -> dict:
        return self.query_vars

    async def list_pipeline_knowledge_bases(self) -> list[dict]:
        return [{"uuid": "kb-1"}]


class FakePlugin:
    def __init__(self, config: dict):
        self.config = {}
        self.storage = {
            "kb_configs": json.dumps({"kb-1": config}).encode("utf-8"),
        }
        self.memory_store = MemoryStore(self)
        self.plugin_runtime_handler = object()
        self.upserts = []

    def get_config(self):
        return self.config

    async def get_plugin_storage_keys(self) -> list[str]:
        return list(self.storage)

    async def get_plugin_storage(self, key: str) -> bytes:
        if key not in self.storage:
            raise KeyError(key)
        return self.storage[key]

    async def set_plugin_storage(self, key: str, value: bytes) -> None:
        self.storage[key] = value

    async def invoke_embedding(self, _embedding_model_uuid: str, texts: list[str]):
        return [[float(index + 1)] for index, _ in enumerate(texts)]

    async def vector_upsert(self, **kwargs):
        self.upserts.append(kwargs)


def _event_context() -> context.EventContext:
    event = events.NormalMessageResponded(
        launcher_type="group",
        launcher_id="1",
        sender_id="u-1",
        session=Session(launcher_type=LauncherTypes.GROUP, launcher_id="1"),
        prefix="",
        response_text="ok",
        finish_reason="stop",
        funcs_called=[],
    )
    return context.EventContext(
        query_id=1,
        event_name="NormalMessageResponded",
        event=event,
    )


@pytest.mark.asyncio
async def test_candidate_extraction_disabled_by_default(monkeypatch):
    FakeAPI.query_vars = {
        "user_message_text": "Alice has a meeting tomorrow",
        "sender_name": "Alice",
    }
    monkeypatch.setattr(
        "components.event_listener.memory_injector.QueryBasedAPIProxy",
        lambda **_: FakeAPI(),
    )
    plugin = FakePlugin({
        "embedding_model_uuid": "emb-1",
        "isolation": "session",
        "candidate_extraction_enabled": False,
    })
    injector = MemoryInjector()
    injector.plugin = plugin

    await injector._extract_memory_candidates(_event_context())

    assert not any(key.startswith("candidates:") for key in plugin.storage)
    assert plugin.upserts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_recall", [True, False])
async def test_candidate_extraction_creates_pending_candidate_without_auto_apply(monkeypatch, auto_recall):
    FakeAPI.query_vars = {
        "user_message_text": "Alice has a meeting tomorrow",
        "sender_name": "Alice",
    }
    monkeypatch.setattr(
        "components.event_listener.memory_injector.QueryBasedAPIProxy",
        lambda **_: FakeAPI(),
    )
    plugin = FakePlugin({
        "embedding_model_uuid": "emb-1",
        "isolation": "session",
        "candidate_extraction_enabled": True,
        "candidate_auto_apply": False,
        "candidate_max_per_turn": 3,
    })
    plugin.config["auto_recall_enabled"] = auto_recall
    injector = MemoryInjector()
    injector.plugin = plugin

    await injector._extract_memory_candidates(_event_context())

    candidates = json.loads(plugin.storage["candidates:bot-1:group_1"].decode("utf-8"))
    assert len(candidates) == 1
    assert candidates[0]["status"] == "pending"
    assert candidates[0]["candidate_type"] == "l2_episode"
    assert "Alice has a meeting tomorrow" in candidates[0]["payload"]["content"]
    assert plugin.upserts == []


@pytest.mark.asyncio
async def test_candidate_extraction_redacts_sensitive_ignore_candidate(monkeypatch):
    FakeAPI.query_vars = {
        "user_message_text": "password: hunter2 token=abc123",
        "sender_name": "Alice",
    }
    monkeypatch.setattr(
        "components.event_listener.memory_injector.QueryBasedAPIProxy",
        lambda **_: FakeAPI(),
    )
    plugin = FakePlugin({
        "embedding_model_uuid": "emb-1",
        "isolation": "session",
        "candidate_extraction_enabled": True,
        "candidate_auto_apply": False,
        "candidate_max_per_turn": 3,
    })
    injector = MemoryInjector()
    injector.plugin = plugin

    await injector._extract_memory_candidates(_event_context())

    candidates = json.loads(plugin.storage["candidates:bot-1:group_1"].decode("utf-8"))
    assert len(candidates) == 1
    assert candidates[0]["candidate_type"] == "ignore"
    assert candidates[0]["payload"]["redacted"] is True
    serialized = json.dumps(candidates, ensure_ascii=False)
    assert "hunter2" not in serialized
    assert "abc123" not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize("recall_fails", [False, True])
async def test_scoped_recall_runs_before_automatic_rag_suppression(monkeypatch, recall_fails):
    class ScopedAPI(FakeAPI):
        def __init__(self):
            self.query_vars = {
                "_knowledge_base_uuids": ["kb-1", "kb-docs"],
                "user_message_text": "Alice has a meeting tomorrow",
            }
            self.calls = []

        async def retrieve_knowledge(self, *, kb_id, query_text, top_k):
            self.calls.append(("recall", kb_id))
            if kb_id not in self.query_vars["_knowledge_base_uuids"]:
                raise ValueError("KB removed from effective scope")
            if recall_fails:
                raise RuntimeError("backend unavailable")
            return [{"content": [{"type": "text", "text": "Alice's meeting"}]}]

        async def set_query_var(self, key, value):
            self.calls.append(("set", key))
            self.query_vars[key] = value

    api = ScopedAPI()
    monkeypatch.setattr(
        "components.event_listener.memory_injector.QueryBasedAPIProxy",
        lambda **_: api,
    )
    injector = MemoryInjector()
    injector.plugin = FakePlugin({"embedding_model_uuid": "emb-1", "isolation": "session"})
    event = events.PromptPreProcessing(session_name="group_1", default_prompt=[], prompt=[])
    event_ctx = context.EventContext(query_id=1, event_name="PromptPreProcessing", event=event)

    await injector._inject_profile(event_ctx)

    assert api.calls[:2] == [("recall", "kb-1"), ("set", "_knowledge_base_uuids")]
    assert api.query_vars["_knowledge_base_uuids"] == ["kb-docs"]
    blocks = [message for message in event_ctx.event.prompt if "<memory-records>" in message.content]
    assert len(blocks) == (0 if recall_fails else 1)
