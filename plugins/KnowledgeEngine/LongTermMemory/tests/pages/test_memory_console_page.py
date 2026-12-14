from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from components.pages.memory_console.memory_console import MemoryConsolePage
from langbot_plugin.api.definition.components.page import PageRequest
from store.memory_store import MemoryStore


class FakeStore:
    EPISODE_STATUS_ACTIVE = "active"
    EPISODE_STATUS_SUPERSEDED = "superseded"
    EPISODE_STATUS_ARCHIVED = "archived"
    EPISODE_STATUS_DELETED = "deleted"
    EPISODE_STATUSES = {
        EPISODE_STATUS_ACTIVE,
        EPISODE_STATUS_SUPERSEDED,
        EPISODE_STATUS_ARCHIVED,
        EPISODE_STATUS_DELETED,
    }

    def __init__(self):
        self.audit_entries: list[dict] = []
        self.status_updates: list[dict] = []
        self.deleted: list[dict] = []
        self.list_calls: list[dict] = []
        self.probe_calls: list[dict] = []
        self.snapshots: dict[str, dict] = {}
        self.fences: list[dict] = []
        self.cleared_fences: list = []
        self.episodes = [
            {
                "id": "ep-1",
                "content": "Alice prefers concise answers",
                "tags": ["preference"],
                "importance": 3,
                "timestamp": "2026-01-01T00:00:00Z",
                "status": "active",
            },
            {
                "id": "ep-2",
                "content": "Alice corrected a preference",
                "tags": ["correction"],
                "importance": 2,
                "timestamp": "2026-01-02T00:00:00Z",
                "status": "superseded",
            },
        ]

    async def update_episode_status(
        self,
        collection_id,
        embedding_model_uuid,
        episode_id,
        user_key,
        status,
    ):
        self.status_updates.append({
            "collection_id": collection_id,
            "embedding_model_uuid": embedding_model_uuid,
            "episode_id": episode_id,
            "user_key": user_key,
            "status": status,
        })
        if episode_id == "missing":
            return None
        return {"id": episode_id, "status": status}

    async def delete_episode_by_id(self, collection_id, episode_id, user_key):
        self.deleted.append({
            "collection_id": collection_id,
            "episode_id": episode_id,
            "user_key": user_key,
        })
        return 1

    async def list_episodes(
        self,
        collection_id,
        user_key,
        limit=20,
        offset=0,
        include_statuses=None,
    ):
        self.list_calls.append({
            "collection_id": collection_id,
            "user_key": user_key,
            "limit": limit,
            "offset": offset,
            "include_statuses": include_statuses,
        })
        statuses = set(include_statuses or ["active"])
        episodes = [ep for ep in self.episodes if ep["status"] in statuses]
        return episodes[offset: offset + limit], len(episodes)

    async def append_audit_entry(self, **entry):
        self.audit_entries.append(entry)
        return entry

    async def list_audit_entries(self, scope_key, limit=10, offset=0):
        entries = list(reversed(self.audit_entries))
        return entries[offset: offset + limit], len(entries)

    async def export_audit_entries(self, scope_key):
        return list(self.audit_entries)

    async def export_profiles_by_scope(self, scope_key):
        return [{
            "type": "session",
            "scope_key": scope_key,
            "profile": {"name": "Release group"},
        }]

    async def get_kb_configs(self):
        return {
            "kb-1": {"embedding_model_uuid": "emb-1", "isolation": "session"},
        }

    async def run_metadata_filter_probe(self, collection_id, embedding_model_uuid):
        self.probe_calls.append({
            "collection_id": collection_id,
            "embedding_model_uuid": embedding_model_uuid,
        })
        return {
            "status": "OK",
            "checks": [
                {"id": "write", "status": "OK", "detail": "wrote probe records"},
                {"id": "search", "status": "OK", "detail": "search respects filter"},
            ],
        }

    async def get_injection_snapshot(self, scope_key):
        return self.snapshots.get(scope_key)

    async def list_fences(self):
        return list(self.fences)

    async def clear_fence(self, identity=None):
        self.cleared_fences.append(identity)
        self.fences = [
            fence for fence in self.fences
            if fence.get("scope") != (identity if identity is not None else "installation")
        ]


class FakePlugin:
    def __init__(self):
        self.memory_store = FakeStore()

    async def get_plugin_storage_keys(self):
        return []

    def get_config(self):
        return {}


async def _post(page: MemoryConsolePage, endpoint: str, body: dict):
    response = await page.handle_api(
        PageRequest(endpoint=endpoint, method="POST", body=body)
    )
    assert response.error is None
    return response.data


@pytest.fixture
def page() -> MemoryConsolePage:
    component = MemoryConsolePage()
    component.plugin = FakePlugin()
    return component


@pytest.mark.asyncio
async def test_episode_pagination_when_filtered_total_is_unknown(page):
    page.plugin.memory_store = MemoryStore(page.plugin)
    items = [{"id": str(i)} for i in range(51)]
    items.insert(1, {"id": "hidden", "metadata": {"status": "archived"}})

    async def vector_list(collection_id, filters, limit, offset):
        assert collection_id == "kb-1"
        assert filters == {"user_key": "bot:bot-1"}
        return {"items": items[offset:offset + limit], "total": len(items)}

    page.plugin.vector_list = vector_list
    body = {"collection_id": "kb-1", "user_key": "bot:bot-1", "page_size": 10}
    first = await _post(page, "/episodes/list", body)
    assert first["total"] == -1
    assert first["has_more"] is True
    assert [ep["id"] for ep in first["episodes"]] == [str(i) for i in range(10)]

    second = await _post(page, "/episodes/list", {**body, "page": 2})
    assert second["episodes"][0]["id"] == "10"
    last = await _post(page, "/episodes/list", {**body, "page": 6})
    assert last["total"] == 51
    assert last["has_more"] is False
    assert [ep["id"] for ep in last["episodes"]] == ["50"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [50, 51])
async def test_episode_lookahead_preserves_page_size_limit(page, count):
    page.plugin.memory_store.episodes = [{"id": str(i), "status": "active"} for i in range(count)]
    data = await _post(page, "/episodes/list", {
        "collection_id": "kb-1", "user_key": "bot:bot-1", "page_size": 100,
    })
    assert data["page_size"] == len(data["episodes"]) == 50
    assert data["has_more"] is (count > 50)


@pytest.mark.asyncio
async def test_episode_status_update_writes_scoped_audit(page):
    data = await _post(page, "/episodes/status", {
        "collection_id": "kb-1",
        "embedding_model_uuid": "emb-1",
        "scope_key": "bot-1:group_1",
        "user_key": "bot-1:group_1",
        "episode_id": "ep-1",
        "status": "archived",
    })

    assert data["episode"] == {"id": "ep-1", "status": "archived"}
    assert page.plugin.memory_store.status_updates == [{
        "collection_id": "kb-1",
        "embedding_model_uuid": "emb-1",
        "episode_id": "ep-1",
        "user_key": "bot-1:group_1",
        "status": "archived",
    }]
    assert page.plugin.memory_store.audit_entries[-1]["operation"] == "archived"
    assert page.plugin.memory_store.audit_entries[-1]["scope_key"] == "bot-1:group_1"
    assert page.plugin.memory_store.audit_entries[-1]["user_key"] == "bot-1:group_1"


@pytest.mark.asyncio
async def test_episode_delete_writes_scoped_audit(page):
    data = await _post(page, "/episodes/delete", {
        "collection_id": "kb-1",
        "scope_key": "bot-1:group_1",
        "user_key": "bot-1:group_1",
        "episode_id": "ep-1",
    })

    assert data == {"episode_id": "ep-1", "deleted": 1}
    assert page.plugin.memory_store.deleted == [{
        "collection_id": "kb-1",
        "episode_id": "ep-1",
        "user_key": "bot-1:group_1",
    }]
    assert page.plugin.memory_store.audit_entries[-1]["operation"] == "delete"
    assert page.plugin.memory_store.audit_entries[-1]["metadata"]["deleted"] == 1


@pytest.mark.asyncio
async def test_episode_export_uses_current_user_scope_and_statuses(page):
    data = await _post(page, "/episodes/export", {
        "collection_id": "kb-1",
        "scope_key": "bot-1:group_1",
        "user_key": "bot-1:group_1",
        "statuses": ["active", "superseded"],
    })

    assert data["scope_key"] == "bot-1:group_1"
    assert data["user_key"] == "bot-1:group_1"
    assert data["count"] == 2
    assert {episode["id"] for episode in data["episodes"]} == {"ep-1", "ep-2"}
    assert page.plugin.memory_store.list_calls[0]["include_statuses"] == [
        "active",
        "superseded",
    ]
    assert page.plugin.memory_store.audit_entries[-1]["operation"] == "export_l2"


@pytest.mark.asyncio
async def test_profile_export_writes_scoped_audit(page):
    data = await _post(page, "/export-profiles", {
        "scope_key": "bot-1:group_1",
        "user_key": "bot-1:group_1",
    })

    assert data["scope_key"] == "bot-1:group_1"
    assert data["user_key"] == "bot-1:group_1"
    assert data["count"] == 1
    assert data["profiles"][0]["profile"]["name"] == "Release group"
    assert page.plugin.memory_store.audit_entries[-1]["operation"] == "export_profiles"
    assert page.plugin.memory_store.audit_entries[-1]["target_type"] == "profile"


@pytest.mark.asyncio
async def test_health_runs_probe_and_combines_status(page):
    data = await _post(page, "/health", {
        "collection_id": "kb-1",
        "embedding_model_uuid": "emb-1",
    })

    assert data["status"] == "OK"
    check_ids = [check["id"] for check in data["checks"]]
    assert check_ids[:2] == ["kb_config", "embedding"]
    assert "search" in check_ids
    assert page.plugin.memory_store.probe_calls == [{
        "collection_id": "kb-1",
        "embedding_model_uuid": "emb-1",
    }]


@pytest.mark.asyncio
async def test_health_skips_probe_when_kb_missing(page):
    data = await _post(page, "/health", {
        "collection_id": "missing-kb",
        "embedding_model_uuid": "emb-1",
    })

    assert data["status"] == "ERROR"
    statuses = {check["id"]: check["status"] for check in data["checks"]}
    assert statuses["kb_config"] == "ERROR"
    assert statuses["probe"] == "WARN"
    assert page.plugin.memory_store.probe_calls == []


@pytest.mark.asyncio
async def test_health_falls_back_to_configured_embedding_model(page):
    data = await _post(page, "/health", {"collection_id": "kb-1"})

    assert data["status"] == "OK"
    assert page.plugin.memory_store.probe_calls == [{
        "collection_id": "kb-1",
        "embedding_model_uuid": "emb-1",
    }]


@pytest.mark.asyncio
async def test_injection_returns_snapshot_when_present(page):
    page.plugin.memory_store.snapshots["bot-1:group_1"] = {
        "injected": True,
        "block_count": 2,
        "episodes": [{"content": "Alice flies to Tokyo next Tuesday"}],
    }

    data = await _post(page, "/injection", {"scope_key": "bot-1:group_1"})

    assert data["scope_key"] == "bot-1:group_1"
    assert data["snapshot"]["injected"] is True
    assert data["snapshot"]["episodes"][0]["content"].startswith("Alice")


@pytest.mark.asyncio
async def test_injection_returns_none_when_absent(page):
    data = await _post(page, "/injection", {"scope_key": "bot-1:group_9"})

    assert data == {"scope_key": "bot-1:group_9", "snapshot": None}


async def _get(page: MemoryConsolePage, endpoint: str):
    response = await page.handle_api(
        PageRequest(endpoint=endpoint, method="GET", body=None)
    )
    assert response.error is None
    return response.data


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [("session", "bot"), ("bot", "session")])
async def test_summary_exposes_scope_keys_for_each_kb_isolation(page, first, second):
    page.plugin.memory_store.get_kb_configs = AsyncMock(return_value={
        "kb-1": {"isolation": first},
        "kb-2": {"isolation": second},
    })
    page.plugin.get_plugin_storage_keys = AsyncMock(return_value=[
        "ps:bot-1:group_1", "pp:bot-1:group_1:alice", "pp:person_2:bob",
    ])

    data = await _get(page, "/summary")

    group, person = data["scopes"]
    assert group["user_keys"] == {"session": "bot-1:group_1", "bot": "bot:bot-1"}
    assert person["user_keys"] == {"session": "person_2", "bot": "global"}
    assert group["speaker_ids"] == ["alice"]
    for scope in data["scopes"]:
        assert scope["user_key"] == scope["user_keys"][first]


@pytest.mark.asyncio
@pytest.mark.parametrize("isolation", ["session", "bot"])
@pytest.mark.parametrize("bot_uuid", ["bot-1", ""])
async def test_derive_scope_uses_explicit_bot_identity(page, isolation, bot_uuid):
    page.plugin.memory_store = MemoryStore(page.plugin)
    data = await _post(page, "/derive-scope", {
        "bot_uuid": bot_uuid, "session_name": "group_room:42", "isolation": isolation,
    })
    session_key = "bot-1:group_room:42" if bot_uuid else "group_room:42"
    assert data["session_key"] == session_key
    assert data["user_keys"] == {"session": session_key, "bot": "bot:bot-1" if bot_uuid else "global"}
    assert data["user_key"] == data["user_keys"][isolation]


@pytest.mark.asyncio
async def test_summary_reports_fenced_scopes(page):
    page.plugin.memory_store.fences = [
        {"scope": "bot-1:group_1", "reason": "Host vector_upsert outcome unknown: timeout"},
    ]

    data = await _get(page, "/summary")

    assert data["fences"] == [
        {"scope": "bot-1:group_1", "reason": "Host vector_upsert outcome unknown: timeout"},
    ]


@pytest.mark.asyncio
async def test_clear_fence_acknowledges_selected_space_and_kb(page):
    page.plugin.memory_store.fences = [
        {"scope": "bot-1:group_1", "reason": "a"},
        {"scope": "kb-1", "reason": "b"},
    ]

    data = await _post(page, "/fences/clear", {
        "scope_key": "bot-1:group_1",
        "collection_id": "kb-1",
    })

    assert data == {"cleared": ["bot-1:group_1", "kb-1"]}
    assert page.plugin.memory_store.cleared_fences == ["bot-1:group_1", "kb-1"]
    assert page.plugin.memory_store.fences == []


@pytest.mark.asyncio
async def test_clear_fence_requires_a_selected_scope_or_kb(page):
    response = await page.handle_api(
        PageRequest(endpoint="/fences/clear", method="POST", body={})
    )

    assert response.error is not None
    assert "required" in response.error
    assert page.plugin.memory_store.cleared_fences == []


@pytest.mark.asyncio
async def test_clear_fence_clears_installation_only_on_request(page):
    data = await _post(page, "/fences/clear", {"installation": True})

    assert data == {"cleared": ["installation"]}
    assert page.plugin.memory_store.cleared_fences == [None]
