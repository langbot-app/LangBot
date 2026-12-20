"""Private desktop controls through the real Runner, SDK events and a local stdio app-server."""

import asyncio
import importlib
import json
import shlex
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER = Path(__file__).parent / "fixtures" / "desktop_app_server.py"
KEY = "external.codex_session_id"
IDS = [str(uuid.UUID(int=i + 1)) for i in range(10)]
pytestmark = pytest.mark.asyncio


@pytest.fixture
def bot(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "codex-agent"))
    for name in list(sys.modules):
        if name == "pkg" or name.startswith("pkg."):
            monkeypatch.delitem(sys.modules, name)
    mod = importlib.import_module("pkg.native_cli")
    runner = mod.NativeCodexRunner.__new__(mod.NativeCodexRunner)
    runner.get_plugin_config = lambda: {}
    monkeypatch.delenv("LANGBOT_PLUGIN_RUNTIME_PROFILE", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text('model = "unchanged"')
    rows = {
        sid: dict(
            id=sid,
            name=f"Project {i}",
            source="vscode",
            cwd=str(tmp_path),
            preview="private text",
            model="alpha",
            reasoningEffort="high",
            serviceTier="default",
        )
        for i, sid in enumerate(IDS)
    }
    rows[IDS[-1]]["name"] = "private text"
    db = home / "fixture.json"
    db.write_text(json.dumps(rows))
    config = {
        "workspace": str(tmp_path),
        "command": shlex.join([sys.executable, str(SERVER)]),
        "desktop-owners-json": '{"bot":"owner","second":"other"}',
        "env-json": {"CODEX_HOME": str(home)},
        "timeout": 10,
        "approval-policy": "inherit",
        "sandbox-mode": "inherit",
        "langbot-assets-enabled": False,
        "streaming": False,
    }
    state = {KEY: IDS[0]}
    ctx = NS(
        config=config,
        run_id="test",
        state=NS(conversation=state),
        actor=NS(actor_type="user", actor_id="owner"),
        event=NS(source="host_adapter", event_type="message.received"),
        get_turn_input=lambda text: text,
        context=NS(available_apis=NS(steering_pull=False)),
        session_control=None,
        runtime=NS(metadata={}),
        conversation=NS(
            session_id="person_owner", bot_id="bot", launcher_type="person", sender_id="owner", launcher_id="owner"
        ),
    )
    log = home / "rpc.log"

    async def send(text, *, mode="", failed=False, attachments=None):
        config["env-json"]["TEST_MODE"] = mode
        ctx.input = NS(to_text=lambda: text, attachments=attachments or [])
        events = [e async for e in runner.run(ctx)]
        if failed:
            assert [e.type for e in events] == ["run.failed"]
            assert "sensitive upstream failure" not in str(events[0].data)
            return events[0].data
        assert events[-1].type == "run.completed", events
        assert [e.sequence for e in events] == list(range(1, len(events) + 1))
        for e in events:
            if e.type == "state.updated":
                assert e.data["scope"] == "conversation"
                ctx.state.conversation[e.data["key"]] = e.data["value"]
        return next(e.data["message"]["content"] for e in events if e.type == "message.completed")

    def calls(method):
        if not log.exists():
            return []
        return [args for name, args in map(json.loads, log.read_text().splitlines()) if name == method]

    yield NS(
        runner=runner,
        ctx=ctx,
        send=send,
        calls=calls,
        home=home,
        mod=mod,
        d=mod.desktop,
        config=config,
        state=state,
        db=db,
    )
    assert (home / "config.toml").read_text() == 'model = "unchanged"'
    assert not (tmp_path / ".langbot-codex-home").exists()


async def test_desktop_commands_are_parsed_before_reference_data(bot):
    bot.ctx.get_turn_input = lambda _: pytest.fail("rendered a desktop command")
    await bot.send("/sessions")
    assert not bot.calls("turn/start")


async def test_search_resume_back_new_and_expiry(bot):
    result = await bot.send("/sessions project")
    assert "Project 7" in result and "Project 8" not in result and "private text" not in result
    assert "Project 8" in await bot.send("/sessions project --page 2")
    assert IDS[8] in await bot.send("/resume 1")
    assert IDS[8] in await bot.send("/current")
    assert IDS[0] in await bot.send("/back")
    assert IDS[2] in await bot.send("/resume " + IDS[2])
    await bot.send("/codex new")
    assert not bot.state[KEY]
    assert "first" in await bot.send("/fast on")
    assert IDS[2] in await bot.send("/back")
    bot.state[bot.d.MENU]["time"] = time.time() - 1801
    assert "Refresh" in await bot.send("/resume 1")
    assert "private text" not in await bot.send("/sessions")
    assert "0 ·" in await bot.send("/sessions missing")
    assert "Refresh" in await bot.send("/resume 1")
    assert bot.state[KEY] == IDS[2] and not bot.calls("turn/start") and not bot.calls("thread/start")


async def test_settings_are_per_thread_and_shared_by_id(bot):
    assert "hidden" not in await bot.send("/models")
    assert "alpha" in await bot.send("/model")
    assert "beta" in await bot.send("/codex model beta")
    assert "medium" in await bot.send("/effort medium")
    assert "Fast: on" in await bot.send("/fast on")
    assert "Fast: on" in await bot.send("/fast")
    assert bot.calls("thread/settings/update") == [
        {"threadId": IDS[0], "model": "beta"},
        {"threadId": IDS[0], "effort": "medium"},
        {"threadId": IDS[0], "serviceTier": "priority"},
    ]
    bot.ctx.conversation = NS(
        session_id="person_other", bot_id="second", sender_id="other", launcher_id="other", launcher_type="person"
    )
    bot.ctx.actor.actor_id = "other"
    bot.ctx.state.conversation = {KEY: IDS[1]}
    assert "alpha" in await bot.send("/effort")
    assert "off" in await bot.send("/model")
    await bot.send("/resume " + IDS[0])
    assert await bot.send("/model") == "Model: beta\nEffort: medium\nFast: on"
    assert "off" in await bot.send("/fast off")
    assert not bot.calls("turn/start") and not bot.calls("thread/start")


@pytest.mark.parametrize(
    "text",
    [
        "/fast maybe",
        "/effort extreme",
        "/model hidden",
        "/model invalid",
        "/resume ../x",
        "/sessions --page 0",
        "/models extra",
        "/new extra",
    ],
)
async def test_invalid_arguments_do_not_reach_a_turn(bot, text):
    await bot.send(text)
    assert bot.state == {KEY: IDS[0]}
    assert not bot.calls("turn/start") and not bot.calls("thread/settings/update")


@pytest.mark.parametrize("mode", ["busy", "queued", "wrong-id", "wrong-cwd", "failure", "held"])
async def test_never_fork_or_enqueue_on_resume_failure(bot, mode):
    await bot.send("continue", mode=mode, failed=True)
    assert not bot.calls("thread/start") and not bot.calls("turn/start") and not bot.calls("thread/queue/add")
    assert bot.state[KEY] == IDS[0]


async def test_missing_archived_and_child_threads(bot):
    rows = json.loads(bot.db.read_text())
    rows[IDS[1]]["parentThreadId"] = IDS[0]
    rows[IDS[2]]["source"] = {"subAgent": "review"}
    rows[IDS[3]]["cwd"] = "/nonexistent/removed"
    bot.db.write_text(json.dumps(rows))
    for sid in (IDS[1], IDS[2], IDS[3], str(uuid.uuid4())):
        await bot.send("/resume " + sid)
        assert bot.state[KEY] == IDS[0]
    assert not bot.calls("turn/start")


async def test_switch_requires_readback_and_valid_capabilities(bot):
    assert "not confirmed" in await bot.send("/fast on", mode="ignored")
    await bot.send("/model slow")
    assert "Unsupported" in await bot.send("/fast on")
    assert "Another client" in await bot.send("/effort medium", mode="held")
    assert len(bot.calls("thread/settings/update")) == 2


async def test_new_then_continue_and_handoff(bot):
    await bot.send("/new")
    assert "direct reply" == await bot.send("first")
    assert "direct reply" == await bot.send("next")
    assert len(bot.calls("thread/start")) == 1
    assert [item["threadId"] for item in bot.calls("turn/start")] == [IDS[0], IDS[0]]
    bot.config["desktop-queue"] = True
    assert "queued reply" == await bot.send("held", mode="held")
    assert len(bot.calls("thread/queue/add")) == 1
    assert len(bot.calls("turn/start")) == 2 and bot.state[KEY] == IDS[0]
    assert not bot.calls("thread/queue/delete")


@pytest.mark.parametrize(
    "case",
    [
        "group",
        "group_scope",
        "unknown",
        "actor",
        "bot",
        "source",
        "shared",
        "assets",
        "model",
        "reuse",
        "privilege",
        "attachment",
    ],
)
async def test_deny_before_starting_process(bot, case, monkeypatch):
    if case == "group":
        bot.ctx.conversation.launcher_type = "group"
    if case == "group_scope":
        bot.ctx.conversation.session_id = "groupmember_4_room_owner"
    if case == "unknown":
        bot.ctx.conversation.sender_id = bot.ctx.conversation.launcher_id = bot.ctx.actor.actor_id = "other"
    if case == "actor":
        bot.ctx.actor.actor_id = "other"
    if case == "bot":
        bot.ctx.conversation.bot_id = "second"
    if case == "source":
        bot.ctx.event.source = "api"
    if case == "shared":
        monkeypatch.setenv("LANGBOT_PLUGIN_RUNTIME_PROFILE", "shared")
    if case == "assets":
        bot.config["langbot-assets-enabled"] = True
    if case == "model":
        bot.config["model"] = "forced"
    if case == "reuse":
        bot.config["reuse-session"] = False
    if case == "privilege":
        bot.config["sandbox-mode"] = "danger-full-access"
    await bot.send("/model", failed=True, attachments=[{}] if case == "attachment" else [])
    assert not bot.calls("initialize")


async def test_defaults_and_unrelated_commands(bot):
    bot.config.pop("desktop-owners-json")
    runner = bot.mod.NativeCodexRunner.__new__(bot.mod.NativeCodexRunner)
    runner.get_plugin_config = lambda: {}
    assert not runner._validate_config(bot.ctx)["desktop_owners"]
    assert bot.d.parse("/help") is None
    assert bot.d.parse("explain /new") is None
    assert bot.d.parse("/modeling") is None


@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_or_timeout_only_withdraws_own_input(bot, cancel):
    deleted = []
    entry = {}

    async def rpc(method, params):
        if method == "thread/queue/add":
            entry.update(id="ours", clientUserMessageId=params["clientUserMessageId"])
            return {"queuedSubmission": entry}
        if method == "thread/queue/list":
            return {"data": [{"id": "other"}, entry] if entry else []}
        if method == "thread/queue/delete":
            deleted.append(params["queuedSubmissionId"])
            return {"deleted": True}
        assert method == "thread/turns/list"
        if entry and cancel:
            raise asyncio.CancelledError
        return {"data": [{"items": [], "status": "completed"}]}

    with pytest.raises(asyncio.CancelledError if cancel else bot.d.DesktopError):
        await bot.d.enqueue(NS(request=rpc), {"id": IDS[0], "cwd": str(bot.home)}, "prompt", pickup_timeout=0)
    assert deleted == ["ours"]


async def test_status_uses_matching_settings_only_and_never_guesses(bot):
    path = bot.home / "sessions" / f"rollout-test-{IDS[0]}.jsonl"
    path.parent.mkdir()
    rows = json.loads(bot.db.read_text())
    row = rows[IDS[0]]
    row["path"] = str(path)
    del row["serviceTier"]
    bot.db.write_text(json.dumps(rows))
    assert "unknown" in await bot.send("/model")

    def line(sid, tier):
        return json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "thread_settings_applied",
                    "thread_id": sid,
                    "thread_settings": {"service_tier": tier},
                },
            }
        )

    path.write_text("\n".join([line(IDS[0], "default"), line(IDS[0], "priority"), line(IDS[1], "default"), "{"]))
    assert "Fast: on" in await bot.send("/model")
    assert "* alpha" in await bot.send("/models")
    assert not bot.calls("thread/resume")
    assert bot.d.recorded_tier(bot.home / "other", row) is None


async def test_unresolved_tools_cannot_trigger_fallback(bot):
    path = bot.home / "sessions" / f"rollout-test-{IDS[0]}.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"payload": {"type": "function_call", "call_id": "pending"}}))
    result = await bot.send("continue", failed=True)
    assert result["code"] == "codex.resume_unsafe"
    assert not bot.calls("thread/start")


async def test_queue_is_never_used_to_replay_recovery(bot):
    bot.config["desktop-queue"] = True
    bot.ctx.runtime.metadata = {
        "recovery": {
            "mode": "resume",
            "events": [{"type": "state.updated", "data": {"key": KEY, "value": IDS[0], "scope": "conversation"}}],
        }
    }
    await bot.send("continue", mode="held", failed=True)
    assert not bot.calls("thread/queue/add")
    assert not bot.calls("thread/start")


@pytest.mark.parametrize("status", ["failed", "multiple", "no-answer", "wrong-confirmation"])
async def test_ambiguous_queue_result_cannot_leak_a_different_reply(bot, status):
    entry = {}

    async def rpc(method, params):
        if method == "thread/queue/list":
            return {"data": []}
        if method == "thread/queue/add":
            entry.update(id="ours", clientUserMessageId=params["clientUserMessageId"])
            if status == "wrong-confirmation":
                return {"queuedSubmission": {"id": "wrong"}}
            return {"queuedSubmission": entry}
        assert method == "thread/turns/list"
        if not entry:
            return {"data": [{"status": "completed"}]}
        items = [{"type": "userMessage", "clientId": entry["clientUserMessageId"]}]
        if status == "multiple":
            items.append({"type": "userMessage", "clientId": "other"})
        if status != "no-answer":
            items.append({"type": "agentMessage", "phase": "final_answer", "text": "sensitive"})
        return {"data": [{"status": "failed" if status == "failed" else "completed", "items": items}]}

    with pytest.raises(bot.d.DesktopError, match="unconfirmed"):
        await bot.d.enqueue(NS(request=rpc), {"id": IDS[0], "cwd": str(bot.home)}, "prompt")


async def control(bot, operation, argument=""):
    bot.ctx.input = NS(attachments=[], to_text=lambda: "")
    reply = await bot.runner.manage_session(bot.ctx, NS(operation=operation, argument=argument))
    bot.state.update(reply["changes"])
    return reply


async def test_managed_selection_and_settings_feed_the_next_ordinary_turn(bot):
    rows = json.loads(bot.db.read_text())
    rows[IDS[1]]["reasoningEffort"] = "medium"
    bot.db.write_text(json.dumps(rows))
    assert "Project 1" in (await control(bot, "sessions"))["text"]
    assert bot.state[KEY] == IDS[0]
    assert IDS[1] in (await control(bot, "resume", "2"))["text"]
    settings = (await control(bot, "describe"))["settings"]
    assert settings["effort"]["current"] == "medium"
    assert set(settings["effort"]["allowed"]) == {"high", "medium"}
    assert settings["fast"] == dict(current="off", allowed=["on", "off"], scope="session", writable=True)
    assert "hidden" not in settings["model"]["allowed"]
    assert "Allowed:" in (await control(bot, "effort"))["text"]
    assert "high" in (await control(bot, "effort", "high"))["text"]
    assert bot.calls("thread/settings/update") == [{"threadId": IDS[1], "effort": "high"}]
    assert not bot.calls("turn/start")
    bot.ctx.runtime.metadata["managed_session"] = True
    await bot.send("/codex resume 1", failed=True)
    assert await bot.send("continue") == "direct reply"
    assert [args["threadId"] for args in bot.calls("turn/start")] == [IDS[1]]
    assert not bot.calls("thread/start")
    await control(bot, "new")
    assert not bot.state[KEY] and not (await control(bot, "describe"))["settings"]
    await bot.send("start fresh")
    assert len(bot.calls("thread/start")) == 1


async def test_capabilities_follow_selected_model_and_recheck_owner(bot):
    await control(bot, "model", "slow")
    assert "fast" not in (await control(bot, "describe"))["settings"]
    assert "Unsupported" in (await control(bot, "fast", "off"))["text"]
    assert len(bot.calls("thread/settings/update")) == 1
    bot.ctx.actor.actor_id = "stranger"
    with pytest.raises(bot.d.DesktopError):
        await control(bot, "describe")
    assert not bot.calls("turn/start")


async def test_older_host_pending_followup_and_switch_get_busy_replies(bot):
    from unittest.mock import AsyncMock, call

    bot.ctx.context = NS(available_apis=NS(steering_pull=True, steering_ack=True))
    bot.ctx.input = NS(to_text=lambda: "continue", attachments=[])
    pending = [NS(items=[NS(delivery_id=str(i), text=text)]) for i, text in enumerate(["more", "/resume 2"])]
    api = NS(
        steering_pull=AsyncMock(side_effect=[*pending, NS(items=[])]),
        steering_ack=AsyncMock(side_effect=[NS(acknowledged=["0"]), NS(acknowledged=["1"])]),
    )
    bot.runner.get_run_api = lambda ctx: api
    events = [e async for e in bot.runner.run(bot.ctx)]
    assert [e.data["message"]["content"] for e in events if e.type == "message.completed"] == [
        "direct reply",
        bot.d.REJECTED,
        bot.d.REJECTED,
    ]
    assert events[-1].type == "run.completed"
    assert [e.sequence for e in events] == list(range(1, len(events) + 1))
    assert api.steering_ack.await_args_list == [call(["0"]), call(["1"])]
    assert [args["threadId"] for args in bot.calls("turn/start")] == [IDS[0]]
    assert all(row["includedThreadIds"] == [IDS[0]] for row in bot.calls("thread/list"))
