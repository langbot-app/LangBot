"""Native Runner steering wiring and session continuity."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
from langbot_plugin.api.entities.builtin.runner import (
    AgentEventContext,
    AgentInput,
    AgentResources,
    AgentRunState,
    AgentRuntimeContext,
    AgentTrigger,
    ConversationContext,
    DeliveryContext,
    RunnerContext,
    RunnerResult,
)
from langbot_plugin.api.entities.builtin.runner.context_access import (
    ContextAccess,
    ContextAPICapabilities,
)

ROOT = Path(__file__).resolve().parents[1]


def test_codex_checkpoint_resume_never_falls_back_to_new_thread():
    _load_plugin("codex-agent")
    native = sys.modules["pkg.native_cli"]
    client = object.__new__(native._CodexAppServerClient)
    client.request = AsyncMock(side_effect=RuntimeError("source session unavailable"))

    async def check():
        try:
            await client.start_or_resume_thread(
                "source", "/tmp", approval_policy=None, sandbox_mode=None, require_resume=True
            )
        except native.NativeCliError as exc:
            assert exc.code == "codex.resume_failed"
        else:
            raise AssertionError("Resume silently started a new thread")

    asyncio.run(check())
    assert [call.args[0] for call in client.request.call_args_list] == ["thread/resume"]


def _load_plugin(plugin_dir: str):
    """Load a plugin's runner module and return its ``pkg`` submodules."""
    for module_name in list(sys.modules):
        if module_name == "pkg" or module_name.startswith("pkg."):
            del sys.modules[module_name]
    plugin_root = ROOT / plugin_dir
    sys.path.insert(0, str(plugin_root))
    try:
        module_path = plugin_root / "components" / "runner" / "default.py"
        spec = importlib.util.spec_from_file_location(
            f"test_steering_{plugin_dir.replace('-', '_')}_runner", module_path
        )
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(plugin_root))


async def _collect(generator) -> list[RunnerResult]:
    return [item async for item in generator]


def _type(result: RunnerResult) -> str:
    return getattr(result.type, "value", str(result.type))


def _ctx(*, steering: bool, config: dict[str, Any] | None = None, text: str = "hello") -> RunnerContext:
    return RunnerContext(
        run_id="run_steering",
        trigger=AgentTrigger(type="message.received"),
        event=AgentEventContext(event_id="evt_1", event_type="message.received", source="test"),
        conversation=ConversationContext(conversation_id="conv-1", session_id="sess-1"),
        input=AgentInput(text=text),
        delivery=DeliveryContext(surface="test", supports_streaming=True),
        resources=AgentResources(),
        state=AgentRunState(conversation={}),
        runtime=AgentRuntimeContext(),
        context=ContextAccess(available_apis=ContextAPICapabilities(steering_pull=steering)),
        config=config or {},
    )


class _FakeRunApi:
    """Returns queued steering batches, one per ``steering_pull`` call."""

    def __init__(self, batches: list[list[str]]) -> None:
        self._batches = batches
        self.calls = 0

    async def steering_pull(self, mode: str = "all", limit: int | None = None) -> SimpleNamespace:
        batch = self._batches[self.calls] if self.calls < len(self._batches) else []
        self.calls += 1
        items = [SimpleNamespace(input=AgentInput(text=text)) for text in batch]
        return SimpleNamespace(items=items)


def test_claude_argv_uses_resume_to_continue_session() -> None:
    # Verified e2e: `claude -p --session-id <existing>` errors ("already in
    # use"); continuing a session requires `--resume`. New sessions still use
    # `--session-id` so the runner controls the id.
    module = _load_plugin("claude-code-agent")
    runner = object.__new__(module.DefaultRunner)
    config = {"command": "claude", "args": []}

    create = runner._argv(config, session_id="sid-1", mcp_config_path="", resume=False)
    assert "--session-id" in create and "sid-1" in create and "--resume" not in create

    cont = runner._argv(config, session_id="sid-1", mcp_config_path="", resume=True)
    assert "--resume" in cont and "sid-1" in cont and "--session-id" not in cont


# --------------------------------------------------------------------------- #
# Runner run() wiring
# --------------------------------------------------------------------------- #


def _patch_turn(runner, attr: str, session_key: str, *, emit_session: bool = True) -> list[tuple[str, str]]:
    """Replace a runner's single-turn executor with a recorder; return its calls."""
    calls: list[tuple[str, str]] = []

    async def fake_turn(ctx, config, prompt, resume_session_id, *args):
        calls.append((prompt, resume_session_id))
        if emit_session and len(calls) == 1:
            yield RunnerResult.state_updated(ctx.run_id, session_key, "session-xyz", scope="conversation")
        yield RunnerResult.message_delta(ctx.run_id, MessageChunk(role="assistant", content=f"reply:{prompt}"))
        yield RunnerResult.run_completed(ctx.run_id, finish_reason="stop")

    setattr(runner, attr, fake_turn)
    return calls


def _run_codex(api):
    module = _load_plugin("codex-agent")
    native = sys.modules["pkg.native_cli"]
    runner = object.__new__(module.DefaultRunner)
    runner._plugin_config = {}
    runner._plugin_runtime_handler = None
    calls = _patch_turn(runner, "_run_local_or_ssh", native.SESSION_STATE_KEY)
    runner.get_run_api = lambda ctx: api

    ctx = _ctx(steering=True, config={"location": "local", "workspace": "/tmp", "command": "codex"})
    return calls, asyncio.run(_collect(runner.run(ctx)))


def test_codex_run_drains_steering() -> None:
    calls, results = _run_codex(_FakeRunApi([["second message"], []]))
    assert calls == [("hello", ""), ("second message", "session-xyz")]
    assert [_type(r) for r in results].count("run.completed") == 1


def test_follow_up_attachments_are_never_confused_with_the_active_run():
    text = "see [attachment att-1: file b.mp4]"
    item = SimpleNamespace(input=SimpleNamespace(to_text=lambda: text, attachments=[object()]), delivery_id="d")
    api = SimpleNamespace(
        ctx=SimpleNamespace(context=SimpleNamespace(available_apis=SimpleNamespace(steering_ack=True))),
        steering_pull=AsyncMock(side_effect=[SimpleNamespace(items=[item]), SimpleNamespace(items=[])]),
        steering_ack=AsyncMock(return_value=SimpleNamespace(acknowledged=["d"])),
    )
    calls, results = _run_codex(api)
    assert len(calls) == 2
    assert calls[1][0].startswith(text) and "were not received" in calls[1][0]
    assert calls[1][1] == "session-xyz"
    api.steering_ack.assert_awaited_once_with(["d"])
    assert _type(results[-1]) == "run.completed"


def test_claude_run_drains_steering() -> None:
    module = _load_plugin("claude-code-agent")
    native = sys.modules["pkg.native_cli"]
    runner = object.__new__(module.DefaultRunner)
    runner._plugin_config = {}
    runner._plugin_runtime_handler = None
    calls = _patch_turn(runner, "_run_local_or_ssh", native.SESSION_STATE_KEY, emit_session=False)
    api = _FakeRunApi([["second message"], []])
    runner.get_run_api = lambda ctx: api

    ctx = _ctx(steering=True, config={"location": "local", "workspace": "/tmp", "command": "claude"})
    results = asyncio.run(_collect(runner.run(ctx)))

    # Claude generates a client-side session id, so follow-ups resume that id.
    assert len(calls) == 2
    assert calls[0][0] == "hello"
    assert calls[1][0] == "second message"
    assert calls[1][1] == calls[0][1]  # same session id reused across turns
    assert [_type(r) for r in results].count("run.completed") == 1


def test_acp_run_drains_steering() -> None:
    module = _load_plugin("acp-agent-runner")
    runner = object.__new__(module.DefaultRunner)
    runner._plugin_config = {}
    runner._plugin_runtime_handler = None
    calls = _patch_turn(runner, "_run_acp_turn", module.ACP_SESSION_STATE_KEY)
    record_turn = runner._run_acp_turn
    append_tool_hints = []

    def observe_turn(ctx, config, *args):
        append_tool_hints.append(config["append_run_scope_prompt"])
        return record_turn(ctx, config, *args)

    runner._run_acp_turn = observe_turn
    api = _FakeRunApi([["second message"], []])
    runner.get_run_api = lambda ctx: api

    ctx = _ctx(
        steering=True,
        config={
            "provider": "opencode",
            "location": "local",
            "workspace": "/tmp",
            "langbot-assets-mode": "gateway",
            "append-run-scope-prompt": True,
        },
    )
    results = asyncio.run(_collect(runner.run(ctx)))

    assert [prompt for prompt, _ in calls] == ["hello", "second message"]
    assert append_tool_hints == [True, False]
    assert calls[1][1] == "session-xyz"  # follow-up resumes captured session id
    assert [_type(r) for r in results].count("run.completed") == 1
