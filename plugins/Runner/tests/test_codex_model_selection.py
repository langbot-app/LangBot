"""CodexAgent passes the configured model and reasoning effort to the Codex app-server."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from pathlib import Path

import pytest
from test_codex_session_prompt import FAKE_APP_SERVER

ROOT = Path(__file__).resolve().parents[1] / "codex-agent"


@pytest.fixture
def native_cli(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    for name in [name for name in sys.modules if name == "pkg" or name.startswith("pkg.")]:
        monkeypatch.delitem(sys.modules, name)
    return importlib.import_module("pkg.native_cli")


def _requests(native_cli, tmp_path, *, resume="", **kwargs):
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
            **kwargs,
        )
        return [event async for event in events]

    results = asyncio.run(run())
    assert results[-1]["type"] == "run.completed", results
    return {item["method"]: item["params"] for item in map(json.loads, log.read_text().splitlines())}


def test_new_thread_uses_configured_model_and_effort(native_cli, tmp_path):
    requests = _requests(native_cli, tmp_path, model="gpt-5.4-mini", reasoning_effort="high")
    assert requests["thread/start"]["model"] == "gpt-5.4-mini"
    assert requests["turn/start"]["model"] == "gpt-5.4-mini"
    assert requests["turn/start"]["effort"] == "high"


def test_resumed_thread_follows_current_config(native_cli, tmp_path):
    requests = _requests(native_cli, tmp_path, resume="thread-1", model="gpt-5.5", reasoning_effort="low")
    assert requests["thread/resume"]["model"] == "gpt-5.5"
    assert requests["turn/start"]["effort"] == "low"


def test_unset_selection_inherits_codex_config(native_cli, tmp_path):
    requests = _requests(native_cli, tmp_path)
    assert requests["thread/start"]["model"] is None
    assert "model" not in requests["turn/start"]
    assert "effort" not in requests["turn/start"]


def _validate(native_cli, config):
    runner = native_cli.NativeCodexRunner.__new__(native_cli.NativeCodexRunner)
    runner.get_plugin_config = lambda: {}
    return runner._validate_config(types.SimpleNamespace(config=config))


def test_config_maps_inherit_and_rejects_unknown_effort(native_cli, tmp_path):
    config = _validate(native_cli, {"workspace": str(tmp_path), "model": " gpt-5.5 ", "reasoning-effort": "inherit"})
    assert config["model"] == "gpt-5.5"
    assert config["reasoning_effort"] == ""
    assert (
        _validate(native_cli, {"workspace": str(tmp_path), "reasoning-effort": "xhigh"})["reasoning_effort"] == "xhigh"
    )
    with pytest.raises(native_cli.NativeCliError):
        _validate(native_cli, {"workspace": str(tmp_path), "reasoning-effort": "max"})
