"""Bounded, backend-independent selection of complete memory records."""

from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

MAX_RECALL_CHARS = 8000
MAX_PROFILE_CHARS = 2000
MAX_RECALL_RESULTS = 20

def project_key(context: Any) -> str:
    """Only Host metadata can select a project. Never accept a tool argument."""
    scope = getattr(context, "project_scope_id", "")
    if not isinstance(scope, str) or not re.fullmatch(r"project-[0-9a-f]{64}", scope):
        return ""
    return "project:" + scope


async def episode_context(store, session):
    """Separate delegated episodes from every chat and bot-global namespace."""
    trigger = getattr(session, "host_trigger", None)
    if trigger not in {"schedule", "member_schedule"}:
        return await store.resolve_user_context(session, session.bot_uuid or "")
    key = project_key(session)
    agent = getattr(session, "scheduled_agent_id", None)
    if trigger == "schedule" and key and agent:
        kb = await store.get_kb_config()
        if kb and kb[0] in getattr(session, "knowledge_base_ids", ()):
            return key, key, kb[0], "project", kb[1]
    raise ValueError("Scheduled memory requires an authorized project and memory knowledge base.")


_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "did", "does", "was", "were", "are", "is",
    "what", "when", "where", "who", "how", "why", "has", "have", "had",
    "can", "could", "would", "should", "will", "about", "from", "that",
    "this", "into", "over", "her", "his", "she", "he", "they", "them",
    "their", "you", "your", "our", "not", "but", "all", "any", "been",
    "being", "more", "most", "some", "such", "than", "too", "very",
})

_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}
_MONTH_PATTERN = "|".join(_MONTHS.keys())
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DMY_DATE_RE = re.compile(rf"\b(\d{{1,2}})\s+({_MONTH_PATTERN}),?\s+(\d{{4}})\b", re.IGNORECASE)
_MDY_DATE_RE = re.compile(rf"\b({_MONTH_PATTERN})\s+(\d{{1,2}}),?\s+(\d{{4}})\b", re.IGNORECASE)


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def currently_valid(metadata: dict, now: datetime) -> bool:
    start = parse_time(metadata.get("valid_from"))
    end = parse_time(metadata.get("valid_until"))
    if (metadata.get("valid_from") and start is None) or (
        metadata.get("valid_until") and end is None
    ):
        return False
    return (start is None or start <= now) and (end is None or now < end)


def matches_filters(metadata: dict, filters: dict | None) -> bool:
    """Recheck Host-controlled filters for ID lookups and backend responses."""
    if not filters:
        return True
    if "$and" in filters:
        return all(matches_filters(metadata, item) for item in filters["$and"])
    for key, expected in filters.items():
        actual = str(metadata.get(key, ""))
        if isinstance(expected, dict):
            if not actual or any(
                (operator == "$gte" and actual < str(value))
                or (operator == "$lte" and actual > str(value))
                or operator not in {"$gte", "$lte"}
                for operator, value in expected.items()
            ):
                return False
        elif actual != str(expected):
            return False
    return True


def exact_match_score(query: str, item_id: str, metadata: dict) -> float:
    needle = query.strip().casefold()
    if not needle:
        return 0.0
    score = 2.0 if needle == str(item_id).casefold() else 0.0
    for field in ("sender_id", "sender_name"):
        if needle == str(metadata.get(field, "")).strip().casefold():
            score += 1.2
    if needle in {
        tag.strip().casefold() for tag in str(metadata.get("tags", "")).split(",")
    }:
        score += 1.2
    if needle in str(metadata.get("content", "")).casefold():
        score += 0.6
    return score


def _query_terms_with_weights(query: str) -> list[tuple[str, float]]:
    terms: dict[str, float] = {}
    words = re.findall(r"[A-Za-z0-9_'-]+", query or "")
    for idx, raw in enumerate(words):
        token = raw.strip("'-_").casefold()
        if len(token) < 2 or token in _STOP_WORDS:
            continue
        is_entity_or_num = any(ch.isdigit() for ch in raw) or (
            idx > 0 and any(ch.isupper() for ch in raw)
        )
        weight = 1.5 if is_entity_or_num else 1.0
        terms[token] = max(terms.get(token, 0.0), weight)
    for run in re.findall(r"[\u4e00-\u9fff]+", query or ""):
        if len(run) == 1:
            terms[run] = max(terms.get(run, 0.0), 1.0)
        else:
            for pos in range(len(run) - 1):
                bg = run[pos : pos + 2]
                terms[bg] = max(terms.get(bg, 0.0), 1.0)
    return list(terms.items())


def lexical_relevance_score(query: str, metadata: dict) -> float:
    """Lightweight BM25-style entity & term overlap boost independent of backend scores."""
    weighted_terms = _query_terms_with_weights(query)
    if not weighted_terms:
        return 0.0
    haystack = " ".join(
        str(metadata.get(field, "") or "")
        for field in ("content", "tags", "sender_name")
    )
    lowered = haystack.casefold()
    target_tokens = {
        tok.strip("'-_")
        for tok in re.findall(r"[A-Za-z0-9_'-]+", lowered)
        if tok.strip("'-_")
    }
    for run in re.findall(r"[\u4e00-\u9fff]+", lowered):
        if len(run) == 1:
            target_tokens.add(run)
        else:
            for pos in range(len(run) - 1):
                target_tokens.add(run[pos : pos + 2])
    if not target_tokens:
        return 0.0
    total_weight = sum(weight for _, weight in weighted_terms)
    matched_weight = sum(
        weight for term, weight in weighted_terms if term in target_tokens
    )
    if total_weight <= 0 or matched_weight <= 0:
        return 0.0
    return round(0.12 * (matched_weight / total_weight), 6)


def _extract_anchor_date(
    content: str, *, event_at: str = "", timestamp: str = "", source: str = ""
) -> date | None:
    parsed_event = parse_time(event_at)
    if parsed_event is not None:
        return parsed_event.date()
    if content:
        m = _ISO_DATE_RE.search(content)
        if m:
            try:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                pass
        m = _DMY_DATE_RE.search(content)
        if m:
            try:
                return date(
                    int(m.group(3)),
                    _MONTHS[m.group(2).casefold()],
                    int(m.group(1)),
                )
            except (ValueError, KeyError):
                pass
        m = _MDY_DATE_RE.search(content)
        if m:
            try:
                return date(
                    int(m.group(3)),
                    _MONTHS[m.group(1).casefold()],
                    int(m.group(2)),
                )
            except (ValueError, KeyError):
                pass
    if source != "import":
        parsed_ts = parse_time(timestamp)
        if parsed_ts is not None:
            return parsed_ts.date()
    return None


def resolve_relative_date_hints(
    content: str,
    *,
    anchor_time: str = "",
    event_at: str = "",
    timestamp: str = "",
    source: str = "",
) -> list[str]:
    """Return deterministic date_hint tokens without mutating original evidence quotes."""
    if not content:
        return []
    anchor = _extract_anchor_date(
        content,
        event_at=event_at or anchor_time,
        timestamp=timestamp,
        source=source,
    )
    if anchor is None:
        return []

    hints: list[str] = []
    seen_labels: set[str] = set()
    masked = content.casefold()

    def _add_hint(label: str, resolved: str) -> None:
        if label not in seen_labels:
            seen_labels.add(label)
            hints.append(f"date_hint:{label}={resolved}")

    def _safe_delta(days: int) -> str | None:
        try:
            return (anchor + timedelta(days=days)).isoformat()
        except OverflowError:
            return None

    # Check multi-word phrases before single-word yesterday/tomorrow so spans do not double match.
    day_patterns = (
        ("the_day_before_yesterday", r"\bthe\s+day\s+before\s+yesterday\b|前天", -2),
        ("the_day_after_tomorrow", r"\bthe\s+day\s+after\s+tomorrow\b|后天", 2),
        ("yesterday", r"\byesterday\b|昨天", -1),
        ("tomorrow", r"\btomorrow\b|明天", 1),
        ("today", r"\btoday\b|今天", 0),
    )
    for label, pattern, delta_days in day_patterns:
        if re.search(pattern, masked):
            resolved = _safe_delta(delta_days)
            if resolved:
                _add_hint(label, resolved)
            masked = re.sub(pattern, " ", masked)

    year_patterns = (
        ("last_year", r"\blast\s+year\b|去年", -1),
        ("next_year", r"\bnext\s+year\b|明年", 1),
    )

    weekdays = (
        ("monday", 0),
        ("tuesday", 1),
        ("wednesday", 2),
        ("thursday", 3),
        ("friday", 4),
        ("saturday", 5),
        ("sunday", 6),
    )
    en_weekday_by_name = dict(weekdays)
    zh_weekday_map = {
        "一": ("monday", 0),
        "二": ("tuesday", 1),
        "三": ("wednesday", 2),
        "四": ("thursday", 3),
        "五": ("friday", 4),
        "六": ("saturday", 5),
        "日": ("sunday", 6),
        "天": ("sunday", 6),
    }
    en_days_re = "|".join(en_weekday_by_name.keys())
    weekday_patterns = (
        ("last", -1, rf"\blast\s+({en_days_re})\b", False),
        ("next", 1, rf"\bnext\s+({en_days_re})\b", False),
        ("last", -1, r"上周([一二三四五六日天])", True),
        ("next", 1, r"下周([一二三四五六日天])", True),
    )
    for prefix, direction, pattern, is_zh in weekday_patterns:
        for match in re.finditer(pattern, masked):
            token = match.group(1)
            if is_zh:
                day_name, target_wd = zh_weekday_map[token]
            else:
                day_name = token
                target_wd = en_weekday_by_name[token]
            if direction < 0:
                offset_days = -((anchor.weekday() - target_wd) % 7 or 7)
            else:
                offset_days = (target_wd - anchor.weekday()) % 7 or 7
            resolved = _safe_delta(offset_days)
            if resolved:
                _add_hint(f"{prefix}_{day_name}", resolved)
        masked = re.sub(pattern, " ", masked)

    week_patterns = (
        ("last_week", r"\blast\s+week\b|上周", -1),
        ("next_week", r"\bnext\s+week\b|下周", 1),
    )
    for label, pattern, delta_weeks in week_patterns:
        if re.search(pattern, masked):
            try:
                week_start = anchor - timedelta(days=anchor.weekday()) + timedelta(weeks=delta_weeks)
                week_end = week_start + timedelta(days=6)
                _add_hint(label, f"{week_start.isoformat()}..{week_end.isoformat()}")
            except OverflowError:
                pass
            masked = re.sub(pattern, " ", masked)

    month_patterns = (
        ("last_month", r"\blast\s+month\b|上个月", -1),
        ("this_month", r"\bthis\s+month\b|这个月|本月", 0),
        ("next_month", r"\bnext\s+month\b|下个月", 1),
    )
    for label, pattern, delta_months in month_patterns:
        if re.search(pattern, masked):
            month_idx = anchor.year * 12 + (anchor.month - 1) + delta_months
            target_year, target_month_zero = divmod(month_idx, 12)
            if 1 <= target_year <= 9999:
                _add_hint(label, f"{target_year:04d}-{target_month_zero + 1:02d}")
            masked = re.sub(pattern, " ", masked)

    for label, pattern, delta_years in year_patterns:
        if re.search(pattern, masked):
            target_year = anchor.year + delta_years
            if 1 <= target_year <= 9999:
                _add_hint(label, str(target_year))
    return hints


def _terms(content: str) -> set[str]:
    content = content.casefold()
    words = set(re.findall(r"\w+", content.casefold()))
    # Character shingles also work for CJK text without a tokenizer dependency.
    words.update(
        content[index : index + 3] for index in range(max(0, len(content) - 2))
    )
    return words


def _source_ids(metadata: dict) -> set[str]:
    try:
        sources = json.loads(metadata.get("consolidation_source_ids", "[]"))
    except (ValueError, TypeError):
        return set()
    return (
        {item for item in sources if isinstance(item, str)}
        if isinstance(sources, list)
        else set()
    )


def select_memories(
    records: list[dict],
    query: str,
    *,
    top_k: int = 5,
    exact_match_boost: bool = True,
    current_sender_id: str = "",
    historical: bool = False,
    max_chars: int = MAX_RECALL_CHARS,
    half_life_days: float = 30.0,
    now: datetime | None = None,
) -> list[dict]:
    """Use backend rank as relevance; scores/distances have no shared calibration.

    Complete serialized records count against the character budget. Oversized
    records are omitted instead of truncating facts or producing partial JSON.
    """
    now = now or datetime.now(timezone.utc)
    try:
        half_life_days = float(half_life_days)
        if not math.isfinite(half_life_days) or half_life_days <= 0:
            half_life_days = 30.0
    except (ValueError, TypeError):
        half_life_days = 30.0
    candidates = []
    identities = set()
    for rank, record in enumerate(records):
        metadata = record.get("metadata", {})
        if not historical and not currently_valid(metadata, now):
            continue
        content = str(metadata.get("content", "") or "")
        if not content or len(content) > max_chars:
            continue
        if len(json.dumps(record, ensure_ascii=False, default=str)) + 2 > max_chars:
            continue
        identity = (
            " ".join(content.casefold().split()),
            str(metadata.get("sender_id", "")),
            str(metadata.get("event_at") or metadata.get("timestamp", "")),
            str(metadata.get("valid_from", "")),
            str(metadata.get("valid_until", "")),
        )
        if identity in identities:
            continue
        identities.add(identity)
        try:
            importance = min(5, max(1, int(metadata.get("importance", 2))))
        except (ValueError, TypeError):
            importance = 2
        score = 0.1 / (rank + 1) + (importance - 2) * 0.0025
        event_at = parse_time(metadata.get("event_at"))
        if event_at is not None:
            age = max(0.0, (now - event_at).total_seconds() / 86400)
            score += 0.008 * math.exp(-math.log(2) * age / half_life_days)
        if (
            current_sender_id
            and str(metadata.get("sender_id", "")) == current_sender_id
        ):
            score += 0.004
        if exact_match_boost:
            score += exact_match_score(query, str(record.get("id", "")), metadata)
            score += lexical_relevance_score(query, metadata)
        candidates.append((record, score, _terms(content)))
    chosen = []
    chosen_terms: list[set[str]] = []
    covered_ids: set[str] = set()
    used_chars = 2
    while candidates and len(chosen) < max(0, min(MAX_RECALL_RESULTS, top_k)):

        def diverse_score(candidate):
            terms = candidate[2]
            overlap = max(
                (
                    len(terms & prior) / max(1, len(terms | prior))
                    for prior in chosen_terms
                ),
                default=0.0,
            )
            return candidate[1] - overlap * 0.015

        best = max(
            range(len(candidates)), key=lambda index: diverse_score(candidates[index])
        )
        record, _score, terms = candidates.pop(best)
        ids = {str(record.get("id", ""))} | _source_ids(record.get("metadata", {}))
        if ids & covered_ids:
            continue
        size = len(json.dumps(record, ensure_ascii=False, default=str)) + 2
        if used_chars + size > max_chars:
            continue
        chosen.append(record)
        chosen_terms.append(terms)
        covered_ids.update(ids)
        used_chars += size
    return chosen


def bounded_profile(text: str) -> str:
    return (
        text if len(json.dumps(text, ensure_ascii=False)) <= MAX_PROFILE_CHARS else ""
    )
