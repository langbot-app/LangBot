from __future__ import annotations

import types
from datetime import UTC
from unittest.mock import AsyncMock, Mock

import pytest
from components.commands import session_commands
from components.commands.session_commands import _format_session_time
from components.runner import default as runner_module
from components.runner.default import DefaultRunner
from langbot_plugin.api.agent_tools.mcp_protocol import DEFAULT_LANGBOT_MCP_INSTRUCTIONS
from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
from langbot_plugin.api.entities.builtin.runner import AgentInput, RunnerResult


@pytest.mark.parametrize(
    ("tz", "expected"),
    [
        ("Asia/Shanghai", "2026-11-08 10:16 CST"),
        ("UTC", "2026-11-08 02:16 UTC"),
        ("America/New_York", "2026-11-07 21:16 EST"),
    ],
)
def test_format_session_time_uses_tz_and_labels_zone(monkeypatch, tz, expected):
    monkeypatch.setenv("TZ", tz)
    assert _format_session_time("2026-11-08T02:16:33Z") == expected


def test_format_session_time_without_tz_uses_host_local_zone(monkeypatch):
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(session_commands, "_display_timezone", lambda: UTC)
    assert _format_session_time("2026-11-08T02:16:33Z") == "2026-11-08 02:16 UTC"


def test_format_session_time_falls_back_for_unparseable_and_naive_values(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    assert _format_session_time("") == ""
    assert _format_session_time("not-a-time") == "not-a-time"
    assert _format_session_time("2026-11-08T02:16:33") == "2026-11-08 02:16"


class _FakeHub:
    def __init__(self, *, daemon_error: Exception | None = None):
        self.daemon_error = daemon_error

    async def start(self, **_kwargs):
        return None

    async def wait_for_daemon(self, *_args):
        if self.daemon_error is not None:
            raise self.daemon_error

    async def run_job(self, **_kwargs):
        chunk = MessageChunk(role="assistant", content="hi", all_content="hi", msg_sequence=1)
        yield RunnerResult.message_delta("run-1", chunk).model_dump(mode="json")


def _daemon_config(streaming: bool = True) -> dict:
    return {
        "streaming": streaming,
        "daemon_hub": {"host": "127.0.0.1", "port": 0, "token": "t"},
        "daemon_id": "daemon-1",
        "daemon_connect_timeout": 1,
        "mcp_bridge_enabled": False,
        "timeout": 5,
    }


async def _collect(runner: DefaultRunner, config: dict) -> list[RunnerResult]:
    ctx = types.SimpleNamespace(run_id="run-1")
    return [result async for result in runner._run_daemon(ctx, config, "hello", "")]


@pytest.mark.asyncio
async def test_run_daemon_emits_placeholder_before_first_frame(monkeypatch):
    monkeypatch.setattr(runner_module, "get_agent_runtime_daemon_hub", lambda *_a, **_k: _FakeHub())
    runner = DefaultRunner()
    monkeypatch.setattr(runner, "_daemon_payload", lambda *_a: {})

    results = await _collect(runner, _daemon_config())

    assert [r.type for r in results] == ["message.delta", "message.delta"]
    assert results[0].data["chunk"]["all_content"] == "⏳"
    assert results[1].data["chunk"]["all_content"] == "hi"


@pytest.mark.asyncio
async def test_run_daemon_skips_placeholder_when_not_streaming(monkeypatch):
    monkeypatch.setattr(runner_module, "get_agent_runtime_daemon_hub", lambda *_a, **_k: _FakeHub())
    runner = DefaultRunner()
    monkeypatch.setattr(runner, "_daemon_payload", lambda *_a: {})

    results = await _collect(runner, _daemon_config(streaming=False))

    assert [r.data["chunk"]["all_content"] for r in results] == ["hi"]


@pytest.mark.asyncio
async def test_run_daemon_emits_no_placeholder_when_daemon_is_offline(monkeypatch):
    hub = _FakeHub(daemon_error=TimeoutError("daemon offline"))
    monkeypatch.setattr(runner_module, "get_agent_runtime_daemon_hub", lambda *_a, **_k: hub)
    runner = DefaultRunner()
    emitted: list[RunnerResult] = []

    with pytest.raises(TimeoutError):
        async for result in runner._run_daemon(types.SimpleNamespace(run_id="run-1"), _daemon_config(), "hello", ""):
            emitted.append(result)

    assert emitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "location",
        "transport",
        "assets_mode",
        "bridge_has_instructions",
        "agent_version",
        "append_hint",
        "expected_hint",
    ),
    [
        # The local SDK always supplies instructions. A remote stdio bridge may still use an older SDK.
        pytest.param("remote-ssh", "stdio", "ephemeral", False, "1.17.10", True, True, id="old-sdk"),
        pytest.param("local", "stdio", "ephemeral", True, "1.17.10", True, False, id="local-sdk"),
        pytest.param("local", "stdio", "ephemeral", True, "2.4.4", True, False, id="supported-endpoints"),
        pytest.param("local", "stdio", "ephemeral", True, "1.17.9", True, True, id="older-agent"),
        pytest.param("remote-ssh", "stdio", "ephemeral", False, "2.4.4", True, True, id="remote-stdio"),
        pytest.param("remote-ssh", "http", "ephemeral", True, "2.4.4", True, False, id="remote-http"),
        pytest.param("remote-ssh", "http", "gateway", True, "2.4.4", True, False, id="gateway-with-old-sdk"),
        pytest.param("local", "http", "gateway", True, "1.17.9", True, True, id="gateway-with-older-agent"),
        pytest.param("local", "stdio", "ephemeral", None, "1.17.9", False, False, id="hint-disabled"),
        pytest.param("local", None, "ephemeral", None, "1.17.9", True, False, id="assets-disabled"),
    ],
)
async def test_acp_turn_only_includes_needed_mcp_fallback(
    monkeypatch, location, transport, assets_mode, bridge_has_instructions, agent_version, append_hint, expected_hint
):
    assert "langbot_list_assets" in DEFAULT_LANGBOT_MCP_INSTRUCTIONS
    fallback = Mock(wraps=runner_module.with_mcp_instruction_fallback)
    monkeypatch.setattr(runner_module, "with_mcp_instruction_fallback", fallback)

    client = AsyncMock()
    client.initialize.return_value = {"agentInfo": {"name": "OpenCode", "version": agent_version}}
    monkeypatch.setattr(runner_module, "AcpStdioClient", lambda **_kwargs: client)
    runner = DefaultRunner()
    access = (
        types.SimpleNamespace(server_config=types.SimpleNamespace(transport=transport), stop=lambda: None)
        if transport is not None
        else None
    )
    monkeypatch.setattr(runner, "_mcp_servers", lambda *_args: (access, []))
    monkeypatch.setattr(
        runner, "_launch_config", lambda *_args: {"command": "opencode", "args": [], "cwd": None, "unset_env": ()}
    )
    monkeypatch.setattr(runner, "_create_or_resume_session", AsyncMock(return_value=("session-1", True)))
    monkeypatch.setattr(runner, "_record_managed_session", AsyncMock())
    captured = []

    async def capture_prompt(_client, ctx, _session, prompt_blocks, **_kwargs):
        captured.extend(block["text"] for block in prompt_blocks if block["type"] == "text")
        yield RunnerResult.run_completed(ctx.run_id, finish_reason="stop")

    monkeypatch.setattr(runner, "_stream_prompt_results", capture_prompt)
    config = {
        "location": location,
        "langbot_assets_mode": assets_mode,
        "append_run_scope_prompt": append_hint,
        "reuse_session": False,
        "env": {},
        "permission_decision": "allow_once",
        "startup_timeout": 1.0,
        "initialize_timeout": 1.0,
        "timeout": 1.0,
        "streaming": False,
    }
    user_input = "  Look up the forecast.\nKeep this second line.  "
    ctx = types.SimpleNamespace(run_id="run-1")
    results = [
        result async for result in runner._run_acp_turn(ctx, config, user_input, "", AgentInput(text=user_input))
    ]

    assert [r.type for r in results] == ["state.updated", "run.completed"]
    if bridge_has_instructions is None:
        fallback.assert_not_called()
    else:
        fallback.assert_called_once_with(
            user_input, client.initialize.return_value, bridge_has_instructions=bridge_has_instructions
        )
    assert len(captured) == 1
    if expected_hint:
        hint, original = captured[0].split("\n\n", 1)
        assert "langbot_list_assets" in hint
        assert original == user_input
    else:
        assert captured == [user_input]
