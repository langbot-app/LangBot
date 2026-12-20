"""CodexAgent starts every new Codex thread with the configured session prompt."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path

import pytest

from tests.test_native_parity_external import ctx

ROOT = Path(__file__).resolve().parents[1] / "codex-agent"
FAKE_APP_SERVER = r"""
import json, os, sys
log = open(os.environ["QA_LOG"], "a")
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method:
        log.write(json.dumps({"method": method, "params": message.get("params")}) + "\n")
        log.flush()
    reply = lambda result: print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
    if method == "thread/resume":
        if message["params"]["threadId"] == "missing":
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "error": {"message": "gone"}}), flush=True)
        else:
            reply({"thread": {"id": message["params"]["threadId"]}})
    elif method == "thread/start":
        reply({"thread": {"id": "new-thread"}})
    elif method == "turn/start":
        reply({})
        for note in (
            {"method": "turn/started", "params": {}},
            {"method": "item/completed", "params": {"item": {"id": "1", "type": "agentMessage", "phase": "final_answer", "text": "ok"}}},
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ):
            print(json.dumps({"jsonrpc": "2.0", **note}), flush=True)
    elif "id" in message:
        reply({})
"""


@pytest.fixture
def native_cli(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    for name in [name for name in sys.modules if name == "pkg" or name.startswith("pkg.")]:
        monkeypatch.delitem(sys.modules, name)
    return importlib.import_module("pkg.native_cli")


def _requests(native_cli, tmp_path, *, resume="", prompt="Always answer in Chinese.\nUse the review checklist."):
    log = tmp_path / "requests.jsonl"
    log.unlink(missing_ok=True)

    async def run():
        events = native_cli._run_cli_process_events(
            sys.executable,
            ["-c", FAKE_APP_SERVER],
            cwd=str(tmp_path),
            env={"QA_LOG": str(log), "PATH": ""},
            timeout=20,
            streaming=False,
            resume_session_id=resume,
            prompt="hello",
            agent_cwd=str(tmp_path),
            session_prompt=prompt,
        )
        return [event async for event in events]

    results = asyncio.run(run())
    assert results[-1]["type"] == "run.completed", results
    return {item["method"]: item["params"] for item in map(json.loads, log.read_text().splitlines())}


def test_new_thread_starts_with_the_session_prompt(native_cli, tmp_path):
    requests = _requests(native_cli, tmp_path)
    assert requests["thread/start"]["developerInstructions"] == "Always answer in Chinese.\nUse the review checklist."
    # The prompt is session context, not part of the user's message.
    assert requests["turn/start"]["input"] == [{"type": "text", "text": "hello"}]


def test_resumed_thread_is_not_given_the_prompt_again(native_cli, tmp_path):
    requests = _requests(native_cli, tmp_path, resume="thread-1")
    assert "thread/start" not in requests
    assert requests["thread/resume"]["developerInstructions"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", ["", "thread-1"])
async def test_turn_references_only_reach_codex_user_input(native_cli, tmp_path, monkeypatch, resume):
    log = tmp_path / "requests.jsonl"
    context = ctx(
        config={
            "workspace": str(tmp_path),
            "langbot-assets-enabled": False,
            "session-prompt": "Static policy",
            "env-json": {"QA_LOG": str(log), "CODEX_HOME": str(tmp_path)},
        },
        state={native_cli.SESSION_STATE_KEY: resume},
    )
    context.context.turn_references = ["ref-789"]
    monkeypatch.setattr(
        native_cli, "_resolve_local_codex_argv", lambda argv, env: [sys.executable, "-c", FAKE_APP_SERVER]
    )
    monkeypatch.setattr(native_cli, "_prepare_local_codex_home", lambda cwd, key, env, *a, **kw: (env, cwd))
    runner = native_cli.NativeCodexRunner.__new__(native_cli.NativeCodexRunner)
    runner.bind_runtime(plugin_runtime_handler=None)
    results = [item async for item in runner.run(context)]
    assert results[-1].type == "run.completed", results[-1].data
    requests = {item["method"]: item["params"] for item in map(json.loads, log.read_text().splitlines())}
    thread = requests["thread/resume" if resume else "thread/start"]
    assert thread["developerInstructions"] == (None if resume else "Static policy")
    assert "ref-789" not in str(thread)
    (block,) = requests["turn/start"]["input"]
    assert block["type"] == "text" and block["text"].endswith("hello")
    assert block["text"].count("ref-789") == 1


def test_a_thread_that_cannot_be_resumed_starts_with_the_prompt(native_cli, tmp_path):
    requests = _requests(native_cli, tmp_path, resume="missing")
    assert requests["thread/start"]["developerInstructions"].startswith("Always answer")


def test_without_a_prompt_codex_keeps_its_defaults(native_cli, tmp_path):
    assert _requests(native_cli, tmp_path, prompt="")["thread/start"]["developerInstructions"] is None


@pytest.mark.parametrize(("value", "expected"), [(None, ""), ("  ", ""), ("  be brief \n", "be brief")])
def test_config_value(native_cli, value, expected):
    from types import SimpleNamespace

    config = {"location": "local", "workspace": "/tmp"}
    if value is not None:
        config["session-prompt"] = value
    ctx = SimpleNamespace(config=config)
    runner = native_cli.NativeCodexRunner.__new__(native_cli.NativeCodexRunner)
    runner.get_plugin_config = lambda: {}
    assert runner._validate_config(ctx)["session_prompt"] == expected


def test_daemon_job_carries_the_prompt(native_cli, tmp_path, monkeypatch):
    log = tmp_path / "requests.jsonl"
    seen = []

    async def emit(job_id, event):
        seen.append(event)

    daemon = native_cli.NativeCodexDaemon.__new__(native_cli.NativeCodexDaemon)
    daemon.emit_event = emit
    monkeypatch.setattr(
        native_cli, "_resolve_local_codex_argv", lambda argv, env: [sys.executable, "-c", FAKE_APP_SERVER]
    )
    monkeypatch.setenv("QA_LOG", str(log))
    payload = {
        "prompt": "hello",
        "run_id": "run-1",
        "config": {
            "workspace": str(tmp_path),
            "langbot_assets_enabled": False,
            "streaming": False,
            "timeout": 20,
            "session_prompt": "From the daemon",
        },
    }
    asyncio.run(daemon.run_job("job-1", payload))
    started = [json.loads(line) for line in log.read_text().splitlines() if '"thread/start"' in line]
    assert started[0]["params"]["developerInstructions"] == "From the daemon"
