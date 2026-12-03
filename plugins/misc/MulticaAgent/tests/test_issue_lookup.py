"""Group issue lookup against a simulated Multica HTTP API."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from langbot_plugin.api.entities import events
from langbot_plugin.api.entities.builtin.platform import message as platform_message

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import main as main_module  # noqa: E402
import pkg.multica_client as client_module  # noqa: E402
from pkg import issues  # noqa: E402
from pkg.errors import MulticaConfigError  # noqa: E402

spec = importlib.util.spec_from_file_location("issue_lookup", PLUGIN_ROOT / "components/event_listener/issue_lookup.py")
listener_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(listener_module)

WS_LANG = "74fcb8f1-4215-4776-9e63-edb069796238"
WS_OPS = "11111111-2222-3333-4444-555555555555"
WORKSPACES = {
    WS_LANG: {"id": WS_LANG, "slug": "langbot-app", "issue_prefix": "LANG"},
    WS_OPS: {"id": WS_OPS, "slug": "ops", "issue_prefix": "OPS"},
}


class FakeMultica:
    def __init__(self):
        self.paths: list[str] = []
        self.fail: int | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer mul_test"
        workspace = request.headers["x-workspace-id"]
        path = request.url.path
        self.paths.append(path)
        if self.fail:
            return httpx.Response(self.fail, json={"error": "nope"})
        if path.startswith("/api/workspaces/"):
            return httpx.Response(200, json=WORKSPACES[path.rsplit("/", 1)[1]])
        identifier = path.rsplit("/", 1)[1]
        prefix, number = identifier.split("-")
        if prefix != WORKSPACES[workspace]["issue_prefix"] or int(number) > 900:
            return httpx.Response(404, json={"error": "issue not found"})
        return httpx.Response(
            200,
            json={
                "identifier": identifier,
                "title": f"Title {number}",
                "description": "## Why\n\nSee [docs](https://x.y) **now**",
                "status": "in_progress",
                "status_name": "",
                "priority": "high",
                "due_date": None,
            },
        )


class Context:
    def __init__(self, text, group="100", bot="bot-1"):
        chain = text if isinstance(text, list) else [platform_message.Plain(text=text)]
        self.event = SimpleNamespace(launcher_id=group, message_chain=platform_message.MessageChain(chain))
        self.bot = bot
        self.replies: list[str] = []

    async def get_bot_uuid(self):
        return self.bot

    async def reply(self, chain, quote_origin=False):
        self.replies.append("".join(c.text for c in chain))


@pytest.fixture
def env(monkeypatch):
    fake = FakeMultica()
    real = client_module.AsyncMulticaClient

    def make(*args, **kwargs):
        return real(*args, **kwargs, transport=httpx.MockTransport(fake.handler))

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(listener_module, "AsyncMulticaClient", make)
    monkeypatch.setattr(client_module, "_sleep", no_sleep)
    plugin = main_module.MulticaAgentPlugin()
    config = {
        "language": "zh_Hans",
        "issue-groups": ["100", f"200={WS_OPS}"],
        "issue-api-token": "mul_test",
        "issue-workspace-id": WS_LANG,
        "issue-app-url": "https://multica.ai",
    }
    binding = {"value": None}
    monkeypatch.setattr(plugin, "get_config", lambda: config)
    monkeypatch.setattr(plugin, "get_installation_binding", lambda: binding["value"])
    listener = listener_module.IssueLookupListener()
    listener.plugin = plugin
    asyncio.run(listener.initialize())

    def send(text, **kwargs):
        ctx = Context(text, **kwargs)
        for handler in listener.registered_handlers[events.GroupMessageReceived]:
            asyncio.run(handler(ctx))
        return ctx.replies

    return SimpleNamespace(fake=fake, config=config, plugin=plugin, binding=binding, send=send)


def test_expands_identifier_with_prefix_of_the_workspace(env):
    assert env.send("看下LANG-123的进度") == [
        "📌 LANG-123 Title 123\n状态：进行中 · 优先级：高\nSee docs now\nhttps://multica.ai/langbot-app/issues/LANG-123"
    ]


def test_other_prefixes_are_ignored_without_issue_requests(env):
    assert env.send("GPT-5 UTF-8 OPS-7") == []
    assert env.fake.paths == [f"/api/workspaces/{WS_LANG}"]
    # The prefix is cached; plain chatter causes no request at all.
    assert env.send("GPT-5 again") == env.send("hello") == []
    assert len(env.fake.paths) == 1


def test_group_can_use_its_own_workspace(env):
    assert "OPS-7 Title 7" in env.send("OPS-7 LANG-1", group="200")[0]
    assert env.send("LANG-1", group="200") == []


def test_unlisted_group_missing_token_and_empty_config_stay_off(env):
    assert env.send("LANG-1", group="999") == []
    env.config["issue-api-token"] = ""
    assert env.send("LANG-1") == []
    env.config.update({"issue-api-token": "mul_test", "issue-groups": []})
    assert env.send("LANG-1") == []
    assert env.fake.paths == []


def test_limit_duplicates_missing_and_one_reply(env):
    replies = env.send("LANG-1 lang-1 LANG-999 LANG-2 LANG-3 LANG-4")
    assert len(replies) == 1
    assert [line.split()[1] for line in replies[0].splitlines() if line.startswith("📌")] == [
        "LANG-1",
        "LANG-2",
        "LANG-3",
    ]


def test_cooldown_is_per_group_and_bot_and_expires(env, monkeypatch):
    env.config["issue-groups"] = ["*"]
    assert env.send("LANG-1")
    assert env.send("LANG-1") == []
    assert env.send("LANG-1", group="101")
    assert env.send("LANG-1", bot="bot-2")
    now = main_module.time.monotonic()
    monkeypatch.setattr(main_module.time, "monotonic", lambda: now + main_module.ISSUE_COOLDOWN + 1)
    assert env.send("LANG-1")


def test_errors_are_silent_and_do_not_start_the_cooldown(env, caplog):
    env.send("LANG-5")  # caches the prefix so that the issue request fails next
    env.fake.fail = 500
    with caplog.at_level(logging.WARNING):
        assert env.send("LANG-1") == []
    assert "mul_test" not in caplog.text
    env.fake.fail = None
    assert env.send("LANG-1")


def test_timeout_is_silent_and_releases_the_claim(env, monkeypatch):
    real = client_module.AsyncMulticaClient.get_issue

    async def hang(self, identifier):
        await asyncio.sleep(60)

    monkeypatch.setattr(listener_module, "LOOKUP_TIMEOUT", 0.05)
    monkeypatch.setattr(client_module.AsyncMulticaClient, "get_issue", hang)
    assert env.send("LANG-1") == []
    monkeypatch.setattr(listener_module, "LOOKUP_TIMEOUT", 10)
    monkeypatch.setattr(client_module.AsyncMulticaClient, "get_issue", real)
    assert env.send("LANG-1")


def test_quoted_text_is_not_expanded(env):
    quoted = platform_message.Quote(origin=platform_message.MessageChain([platform_message.Plain(text="LANG-1")]))
    assert env.send([quoted, platform_message.Plain(text="好的")]) == []


def test_two_installations_do_not_share_caches_and_revocation_releases(env):
    def binding(name):
        return SimpleNamespace(instance_uuid="i", workspace_uuid=name, installation_uuid=name)

    first, second = binding("a"), binding("b")
    env.binding["value"] = first
    assert env.send("LANG-1")
    env.binding["value"] = second
    assert env.send("LANG-1")
    assert env.fake.paths.count(f"/api/workspaces/{WS_LANG}") == 2
    asyncio.run(env.plugin.on_installation_revoked(first))
    assert list(env.plugin._caches) == [main_module.installation_scope(second)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("LANG-123", [("LANG", "123")]),
        ("（lang-123），", [("LANG", "123")]),
        ("https://multica.ai/langbot-app/issues/LANG-123", [("LANG", "123")]),
        ("LANG-1、LANG-2,LANG-1", [("LANG", "1"), ("LANG", "2")]),
        ("LANG-123-retry fix-LANG-123 LANG-123a XLANG_LANG-1 LANG-0 LANG-", []),
    ],
)
def test_find_identifiers(text, expected):
    assert issues.find_identifiers(text) == expected


def test_workspace_mapping():
    entries = ["*", f" 200 = {WS_OPS} "]
    assert issues.workspaces_for_group(entries, 200, WS_LANG) == [WS_OPS]
    assert issues.workspaces_for_group(entries, 1, WS_LANG) == [WS_LANG]
    assert issues.workspaces_for_group(None, 1, WS_LANG) == []
    with pytest.raises(MulticaConfigError):
        issues.workspaces_for_group(["1"], 1, "")


def test_card_rendering_details():
    issue = {"title": "T", "status": "qa", "status_name": "QA", "priority": "none", "due_date": "2026-12-31T00:00:00Z"}
    assert issues.render_issue(issue, "A-1", "", "en_US") == "📌 A-1 T\nStatus: QA · Due: 2026-12-31"
    assert issues.issue_url("", "s", "A-1") == ""
    assert issues.issue_url("https://m.example/", "s", "A-1") == "https://m.example/s/issues/A-1"
    long = issues.summarize("字" * 500)
    assert len(long) == issues.MAX_SUMMARY_CHARS + 1 and long.endswith("…")
    assert issues.summarize("- [ ] a\n![i](u)\n```py\ncode\n```\n<!-- x -->") == "a code"
