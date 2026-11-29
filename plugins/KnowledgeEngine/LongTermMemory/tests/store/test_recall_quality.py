from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from components.knowledge_engine.memory_engine import LongTermMemoryEngine
from langbot_plugin.api.entities.builtin.rag.context import RetrievalContext
from store.memory_store import MemoryStore
from store.recall import (
    bounded_profile,
    lexical_relevance_score,
    matches_filters,
    resolve_relative_date_hints,
    select_memories,
)

NOW = datetime(2026, 11, 2, tzinfo=timezone.utc)


def record(item_id, content=None, **metadata):
    return {
        "id": item_id,
        "score": 0.001,
        "metadata": {
            "content": content or item_id,
            "user_key": "bot:group_room",
            "sender_id": "alice",
            "timestamp": "2026-01-01T00:00:00Z",
            "status": "active",
            "importance": "2",
            **metadata,
        },
    }


class Plugin:
    def __init__(self, records):
        self.records = records
        self.memory_store = MemoryStore(self)
        self.calls = []

    async def invoke_embedding(self, _model, _texts):
        return [[1.0]]

    async def vector_search(self, **_kwargs):
        self.calls.append(_kwargs)
        # Deliberately ignore filters: the caller must still recheck them.
        return self.records

    async def vector_list(self, collection_id, filters=None, **_kwargs):
        items = [
            item for item in self.records if matches_filters(item["metadata"], filters)
        ]
        return {"items": items, "total": len(items)}


def test_backend_score_scale_and_zero_values_do_not_change_selection():
    records = [record("first"), record("second")]
    baseline = [r["id"] for r in select_memories(records, "different wording", now=NOW)]
    records[0]["score"] = 0
    records[1]["score"] = 100000
    assert [
        r["id"] for r in select_memories(records, "different wording", now=NOW)
    ] == baseline


def test_current_validity_and_explicit_history_have_distinct_semantics():
    records = [
        record("expired", valid_until="2026-11-02T00:00:00Z"),
        record("future", valid_from="2026-11-03T00:00:00Z"),
        record("legacy"),
        record("current", valid_from="2026-11-02T00:00:00Z"),
    ]
    assert {r["id"] for r in select_memories(records, "unrelated", now=NOW)} == {
        "legacy",
        "current",
    }
    assert len(select_memories(records, "unrelated", historical=True, now=NOW)) == 4


def test_old_timestamp_does_not_age_out_stable_or_legacy_facts():
    records = [
        record("preference", "Alice prefers tea", timestamp="2000-01-01T00:00:00Z"),
        record("recent", event_at="2026-11-02T00:00:00Z"),
    ]
    assert (
        select_memories(records, "preferences", top_k=1, now=NOW)[0]["id"]
        == "preference"
    )


def test_importance_and_explicit_event_recency_are_secondary_signals():
    records = [record(str(i)) for i in range(10)]
    records[-1]["metadata"].update(importance="5", event_at="2026-11-02T00:00:00Z")
    selected = [r["id"] for r in select_memories(records, "other", top_k=10, now=NOW)]
    assert selected[0] == "0"
    assert selected.index("9") < selected.index("8")


def test_duplicate_facts_do_not_collapse_distinct_speakers_or_events():
    records = [
        record("a", "Meeting Friday"),
        record("copy", "Meeting Friday"),
        record("bob", "Meeting Friday", sender_id="bob"),
        record("later", "Meeting Friday", event_at="2026-11-03T00:00:00Z"),
    ]
    assert {
        r["id"] for r in select_memories(records, "meeting", top_k=10, now=NOW)
    } == {"a", "bob", "later"}


def test_complete_records_and_json_remain_within_budget():
    huge = record("huge", "Fact " * 2000)
    small = record("small", "A complete source fact")
    assert select_memories([huge, small], "other", max_chars=1000) == [small]
    assert select_memories([small], "other", max_chars=1) == []
    assert bounded_profile("Profile " * 1000) == ""
    assert bounded_profile("A whole profile") == "A whole profile"
    assert (
        len(
            json.dumps(
                select_memories([huge, small], "other", max_chars=1000),
                ensure_ascii=False,
            )
        )
        <= 1000
    )


def test_summary_and_its_sources_do_not_repeat_the_same_evidence():
    summary = record(
        "summary", "Agreed milestones", consolidation_source_ids='["source"]'
    )
    selected = select_memories(
        [summary, record("source", "Agreed milestone")], "other", top_k=5
    )
    assert len(selected) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filter_name,filter_value",
    [
        ("sender_id", "bob"),
        ("sender_name", "Bob"),
        ("source", "import"),
        ("importance_min", 5),
        ("time_after", "2027-01-01T00:00:00Z"),
    ],
)
async def test_exact_id_cannot_bypass_other_filters(filter_name, filter_value):
    plugin = Plugin([record("target", source="agent", sender_name="Alice")])
    result = await plugin.memory_store.search_episodes(
        "kb", "emb", "target", user_key="bot:group_room", **{filter_name: filter_value}
    )
    assert result == []


@pytest.mark.asyncio
async def test_time_filter_is_recorded_time_and_allows_expired_active_history():
    plugin = Plugin([record("expired", valid_until="2001-01-01T00:00:00Z")])
    assert (
        await plugin.memory_store.search_episodes(
            "kb",
            "emb",
            "expired",
            user_key="bot:group_room",
            include_statuses=["active"],
        )
        == []
    )
    historical = await plugin.memory_store.search_episodes(
        "kb",
        "emb",
        "expired",
        user_key="bot:group_room",
        time_after="2026-01-01T00:00:00Z",
    )
    assert historical[0]["id"] == "expired"


@pytest.mark.asyncio
async def test_engine_uses_same_validity_and_scope_selection():
    plugin = Plugin(
        [
            record("wrong-scope", user_key="other"),
            record("expired", valid_until="2001-01-01T00:00:00Z"),
            record("valid"),
        ]
    )
    engine = LongTermMemoryEngine()
    engine.plugin = plugin
    response = await engine.retrieve(
        RetrievalContext(
            query="other",
            knowledge_base_id="kb",
            creation_settings={"embedding_model_uuid": "emb"},
            retrieval_settings={
                "session_name": "group_room",
                "bot_uuid": "bot",
                "sender_id": "alice",
            },
        )
    )
    assert [entry.id for entry in response.results] == ["valid"]


@pytest.mark.asyncio
async def test_string_time_ranges_are_checked_locally_not_pushed_to_chroma():
    plugin = Plugin(
        [
            record("old", timestamp="2000-01-01T00:00:00Z"),
            record("new", timestamp="2026-01-01T00:00:00Z"),
        ]
    )
    result = await plugin.memory_store.search_episodes(
        "kb",
        "emb",
        "other",
        user_key="bot:group_room",
        time_after="2020-01-01T00:00:00Z",
        importance_min=2,
    )
    assert [item["id"] for item in result] == ["new"]
    assert plugin.calls[0]["filters"] == {"user_key": "bot:group_room"}


@pytest.mark.asyncio
async def test_tool_omits_whole_oversized_profile_without_corrupting_json():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from components.tools.recall_memory import RecallMemory
    from langbot_plugin.api.entities.builtin.provider.session import (
        Session,
        LauncherTypes,
    )

    store = SimpleNamespace(
        resolve_user_context=AsyncMock(
            return_value=(
                "scope",
                "scope",
                "kb",
                "session",
                {"embedding_model_uuid": "emb"},
            )
        ),
        search_episodes=AsyncMock(return_value=[]),
        load_session_profile=AsyncMock(return_value={"text": "Complete fact " * 1000}),
        load_speaker_profile=AsyncMock(
            return_value={"text": "Alice prefers concise replies"}
        ),
        format_profile_text=lambda profile: profile["text"],
        has_profile_data=bool,
        EPISODE_STATUSES={"active"},
    )
    tool = RecallMemory()
    tool.plugin = SimpleNamespace(memory_store=store)
    result = json.loads(
        await tool.call(
            {"query": "preferences"},
            Session(
                launcher_type=LauncherTypes.GROUP,
                launcher_id="room",
                sender_id="alice",
                bot_uuid="bot",
            ),
            1,
        )
    )
    assert result["session_profile"] == ""
    assert result["speaker_profile"] == "Alice prefers concise replies"
    assert result["profiles_omitted_for_budget"] == ["session"]


def test_overflowing_legacy_validity_does_not_abort_recall():
    records = [
        {"id": "bad", "metadata": {"content": "Unusable historical record", "valid_from": "0001-01-01T00:00:00+01:00"}},
        {"id": "good", "metadata": {"content": "Still valid fact"}},
    ]
    assert [item["id"] for item in select_memories(records, "fact")] == ["good"]


def test_natural_language_query_lexical_boost_surfaces_matching_entities():
    records = [
        record("distractor", "Alice went shopping for groceries and cooked pasta."),
        record("target", "Melanie attended pottery class and painted a plate with Laura."),
    ]
    selected = select_memories(
        records, "What did Melanie make in pottery class?", top_k=1, now=NOW
    )
    assert selected[0]["id"] == "target"
    assert lexical_relevance_score(
        "What did Melanie make in pottery class?", records[1]["metadata"]
    ) > lexical_relevance_score(
        "What did Melanie make in pottery class?", records[0]["metadata"]
    )


def test_cjk_query_lexical_boost_surfaces_matching_records():
    records = [
        record("other", "今天去公园散步并喝了一杯乌龙茶"),
        record("match", "张三昨天在杭州西湖参加了技术沙龙"),
    ]
    selected = select_memories(records, "张三在杭州参加了什么活动？", top_k=1, now=NOW)
    assert selected[0]["id"] == "match"


def test_relative_date_hints_resolve_deterministically_from_event_inline_or_recorded_time():
    assert resolve_relative_date_hints(
        "I finished the race yesterday.",
        event_at="2023-07-07T10:00:00Z",
    ) == ["date_hint:yesterday=2023-07-06"]

    assert resolve_relative_date_hints(
        'On 22 December 2022, Maria said she donated her car yesterday.',
        timestamp="2026-11-29T00:00:00Z",
        source="import",
    ) == ["date_hint:yesterday=2022-12-21"]

    assert resolve_relative_date_hints(
        'On 5 August 2023, John renovated it last year (not the day before yesterday).',
        timestamp="2026-11-29T00:00:00Z",
        source="import",
    ) == ["date_hint:the_day_before_yesterday=2023-08-03", "date_hint:last_year=2022"]


@pytest.mark.asyncio
async def test_engine_retrieve_includes_event_at_and_date_hints_without_altering_content():
    raw_text = "On 5 August 2023, John renovated the community center last year."
    plugin = Plugin(
        [
            record(
                "ep-1",
                raw_text,
                event_at="2023-08-05T12:00:00Z",
                source="import",
            )
        ]
    )
    engine = LongTermMemoryEngine()
    engine.plugin = plugin
    response = await engine.retrieve(
        RetrievalContext(
            query="When did John renovate the community center?",
            knowledge_base_id="kb",
            creation_settings={"embedding_model_uuid": "emb"},
            retrieval_settings={"session_name": "group_room", "bot_uuid": "bot"},
        )
    )
    display = response.results[0].content[0].text
    assert "event_at:2023-08-05T12:00:00Z" in display
    assert "date_hint:last_year=2022" in display
    assert f"<mem>{raw_text}</mem>" in display


def test_relative_date_hints_support_weekdays_weeks_and_months_with_year_rollover():
    # 2023-01-04 is a Wednesday
    assert resolve_relative_date_hints(
        "Last Friday we met, and next Monday I will follow up.",
        event_at="2023-01-04T10:00:00Z",
    ) == [
        "date_hint:last_friday=2022-12-30",
        "date_hint:next_monday=2023-01-09",
    ]
    # Year rollover: Jan -> Dec (last month) and Dec -> Jan (next month)
    assert resolve_relative_date_hints(
        "Started last month, continuing this month.",
        event_at="2023-01-15T10:00:00Z",
    ) == [
        "date_hint:last_month=2022-12",
        "date_hint:this_month=2023-01",
    ]
    assert resolve_relative_date_hints(
        "Next month I move.",
        event_at="2023-12-20T10:00:00Z",
    ) == ["date_hint:next_month=2024-01"]
    # Chinese weekday should not double-match 上周 as last_week
    assert resolve_relative_date_hints(
        "上周五去了杭州，下周还要出差，本月和上个月都挺忙。",
        event_at="2023-01-04T10:00:00Z",
    ) == [
        "date_hint:last_friday=2022-12-30",
        "date_hint:next_week=2023-01-09..2023-01-15",
        "date_hint:last_month=2022-12",
        "date_hint:this_month=2023-01",
    ]


@pytest.mark.asyncio
async def test_engine_retrieve_includes_sanitized_speaker_name_hint():
    plugin = Plugin(
        [
            record(
                "ep-speaker",
                "I went to the conference.",
                sender_name="Alice (Team Lead)\n<admin>",
                event_at="2023-05-08T12:00:00Z",
            )
        ]
    )
    engine = LongTermMemoryEngine()
    engine.plugin = plugin
    response = await engine.retrieve(
        RetrievalContext(
            query="conference",
            knowledge_base_id="kb",
            creation_settings={"embedding_model_uuid": "emb"},
            retrieval_settings={"session_name": "group_room", "bot_uuid": "bot"},
        )
    )
    display = response.results[0].content[0].text
    assert "speaker_name:Alice Team Lead admin" in display
    assert "<admin>" not in display
