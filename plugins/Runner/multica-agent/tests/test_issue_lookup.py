"""Issue identifiers in messages, through the Runner, against a simulated Multica API."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import test_multica_runner as base
from pkg import issues

fake_clock = base.fake_clock


class FakeMultica(base.FakeMultica):
    fail = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(("/api/workspaces/", "/api/issues/")):
            self.requests.append((request.method, path, None))
            assert request.headers["authorization"] == "Bearer mul_test"
            assert request.headers["x-workspace-id"] == "ws-1"
            if self.fail:
                return httpx.Response(500, json={"error": "boom"})
            if path == "/api/workspaces/ws-1":
                return httpx.Response(200, json={"slug": "langbot-app", "issue_prefix": "LANG"})
            number = path.rsplit("-", 1)[1]
            if int(number) > 900:
                return httpx.Response(404, json={"error": "issue not found"})
            return httpx.Response(
                200,
                json={
                    "title": f"Title {number}",
                    "description": "## Why\n\nSee [docs](https://x.y) **now**",
                    "status": "in_progress",
                    "status_name": "",
                    "priority": "high",
                },
            )
        return super().handler(request)

    def paths(self, part: str) -> list[str]:
        return [path for _, path, _ in self.requests if part in path]


def send(text, fake=None, language="zh_Hans", **config):
    fake = fake or FakeMultica()
    config = {"expand-issues": True, **config}
    return fake, base.run(base.make_runner(fake, language), base.make_ctx(text, **config))


CARD = "📌 LANG-123 Title 123\n状态：进行中 · 优先级：高\nSee docs now\nhttps://multica.ai/langbot-app/issues/LANG-123"


def test_card_then_agent_answer():
    _, results = send("看下LANG-123的进度")
    assert base.completed_texts(results) == [CARD, "echo:agent-1"]
    assert base.kinds(results)[-1] == "run.completed"


def test_off_by_default():
    fake, results = send("看下LANG-123的进度", **{"expand-issues": False})
    assert base.completed_texts(results) == ["echo:agent-1"]
    assert not fake.paths("/api/issues/") and not fake.paths("/api/workspaces/")


def test_only_identifiers_do_not_start_an_agent_task():
    for mode in ("off", "messages"):
        fake, results = send("LANG-123", **{"progress-mode": mode})
        assert base.completed_texts(results) == [CARD]
        assert base.kinds(results)[-1] == "run.completed"
        assert not fake.paths("/api/chat/")
    _, results = send("LANG-123", **{"progress-mode": "stream"})
    (delta,) = [r for r in results if base.kinds([r]) == ["message.delta"]]
    assert delta.data["chunk"]["all_content"] == CARD and delta.data["chunk"]["is_final"]


def test_stream_mode_keeps_one_message_with_the_answer_last():
    _, results = send("LANG-123 ?? why", **{"progress-mode": "stream"})
    chunks = [r.data["chunk"] for r in results if base.kinds([r]) == ["message.delta"]]
    assert chunks[0]["all_content"].startswith(CARD)
    assert chunks[-1]["all_content"].endswith("echo:agent-1")
    assert [c["is_final"] for c in chunks] == [False] * (len(chunks) - 1) + [True]


def test_other_prefixes_and_missing_issues_go_to_the_agent_only():
    fake, results = send("GPT-5 OPS-7")
    assert base.completed_texts(results) == ["echo:agent-1"]
    assert not fake.paths("/api/issues/")
    _, results = send("LANG-999")
    assert base.completed_texts(results) == ["echo:agent-1"]
    fake, _ = send("no identifier")
    assert not fake.paths("/api/workspaces/")


def test_limit_and_duplicates():
    fake, _ = send("LANG-1 lang-1 LANG-2 LANG-3 LANG-4")
    assert fake.paths("/api/issues/") == ["/api/issues/LANG-1", "/api/issues/LANG-2", "/api/issues/LANG-3"]


def test_failed_or_slow_lookup_never_stops_the_chat(monkeypatch):
    fake = FakeMultica()
    fake.fail = True
    _, results = send("LANG-123", fake)
    assert base.completed_texts(results) == ["echo:agent-1"]

    async def hang(*_args):
        await asyncio.sleep(60)

    monkeypatch.setattr(base.runner_module, "lookup", hang)
    monkeypatch.setattr(base.runner_module, "ISSUE_LOOKUP_TIMEOUT", 0.05)
    _, results = send("LANG-123")
    assert base.completed_texts(results) == ["echo:agent-1"]


def test_card_takes_one_progress_slot():
    _, results = send("LANG-123 hi", **{"progress-mode": "messages", "progress-max-messages": 1})
    assert base.completed_texts(results) == [CARD, "echo:agent-1"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("（lang-123），", [("LANG", "123")]),
        ("https://multica.ai/langbot-app/issues/LANG-123", [("LANG", "123")]),
        ("LANG-1、LANG-2,LANG-1", [("LANG", "1"), ("LANG", "2")]),
        ("LANG-123-retry fix-LANG-123 LANG-123a XLANG_LANG-1 LANG-0 LANG-", []),
    ],
)
def test_find_identifiers(text, expected):
    assert issues.find_identifiers(text) == expected


def test_card_details():
    issue = {"title": "T", "status": "qa", "status_name": "QA", "priority": "none", "due_date": "2026-12-31T00:00:00Z"}
    assert issues.render_issue(issue, "A-1", "", "en_US") == "📌 A-1 T\nStatus: QA · Due: 2026-12-31"
    assert issues.issue_url("https://multica.example", "s", "A-1") == ""
    assert issues.only_identifiers("LANG-1, lang-2。") and not issues.only_identifiers("LANG-1 呢")
    long = issues.summarize("字" * 500)
    assert len(long) == issues.MAX_SUMMARY_CHARS + 1 and long.endswith("…")
