"""Local Claude file transfer through the Runner, SDK tool and native result stream."""

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.runner import InputAttachment

from tests.test_native_parity_external import ctx, load_runner


@pytest.fixture
def runner():
    with load_runner("claude-code-agent") as (_, plugin):
        plugin.bind_runtime(plugin_runtime_handler=None)
        yield plugin


def file_context(tmp_path, **config):
    context = ctx({"workspace": str(tmp_path), **config})
    context.delivery.automatic_reply = True
    context.input.attachments = [InputAttachment(ref="att-1", name="input.csv", type="file", source="message")]
    return context


@pytest.mark.asyncio
@pytest.mark.skipif(
    importlib.util.find_spec("langbot_plugin.api.agent_tools.local_outputs") is None,
    reason="Local workspace transfer requires the in-tree SDK",
)
@pytest.mark.parametrize(
    ("enabled", "assets", "input_grant", "output_grant", "expected_input", "expected_output"),
    [
        (None, True, True, True, True, True),
        (False, True, True, True, True, False),
        (True, False, True, True, False, False),
        (True, True, False, True, False, True),
        (True, True, True, False, True, False),
    ],
)
async def test_run_respects_independent_file_grants(
    runner, monkeypatch, tmp_path, enabled, assets, input_grant, output_grant, expected_input, expected_output
):
    native = sys.modules["pkg.native_cli"]
    context = file_context(tmp_path, **{"langbot-assets-enabled": assets})
    context.context.available_apis.run_outputs = output_grant
    context.context.available_apis.input_attachments = input_grant
    context.context.available_apis.input_attachment_chunks = False
    if enabled is not None:
        context.config["local-output-files-enabled"] = enabled
    if expected_input:
        context.input.text = None  # A file alone can start the CLI.
    api = SimpleNamespace(
        read_input_attachment=AsyncMock(return_value=SimpleNamespace(data=b"order,42\n")),
        register_run_output=AsyncMock(return_value=SimpleNamespace(id="file-result")),
    )
    runner.get_run_api = lambda ctx: api
    monkeypatch.setattr(native.AgentRunMCPAccess, "start", lambda self: None)
    paths = []

    async def turn(ctx, config, prompt, session_id, resume):
        _, tools = runner._mcp_access(ctx, config)
        offered = {tool["name"] for tool in tools.mcp_tools()}
        assert "ask_user_question" in offered
        assert ("deliver_output_file" in offered) == expected_output
        assert ("LangBot output directory: " in prompt) == expected_output
        if expected_input:
            entries = json.loads(next(line for line in prompt.splitlines() if line.startswith("[{")))
            assert Path(entries[0]["path"]).read_bytes() == b"order,42\n"
        else:
            assert prompt.startswith("hello") and ".langbot-attachments" not in prompt
        if expected_output:
            output = config["_local_outputs"].path
            assert output.parent == tmp_path
            paths.append(output)
            (output / "result.csv").write_bytes(b"fixture result")
            (output / "private.csv").write_bytes(b"unselected")
            assert await tools.call_tool("deliver_output_file", {"filename": "result.csv"}) == {
                "selected": "result.csv"
            }
        yield native.RunnerResult.run_completed(ctx.run_id)

    monkeypatch.setattr(runner, "_run_local_or_ssh", turn)
    frames = [event async for event in runner.run(context)]
    assert [f.data["file_ids"] for f in frames if f.data.get("file_ids")] == (
        [["file-result"]] if expected_output else []
    )
    assert frames[-1].type == "run.completed"
    assert all(not path.exists() for path in paths)
    assert api.read_input_attachment.await_count == int(expected_input)
    assert api.register_run_output.await_count == int(expected_output)
    if expected_output:
        assert api.register_run_output.await_args.args == ("result.csv", b"fixture result")
    if not expected_input:
        assert not (tmp_path / ".langbot-attachments").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["remote-ssh", "daemon", "local-old-sdk"])
async def test_remote_and_older_sdk_keep_normal_prompt(runner, monkeypatch, tmp_path, location):
    native = sys.modules["pkg.native_cli"]
    context = file_context(tmp_path)
    if location == "local-old-sdk":
        monkeypatch.setitem(sys.modules, "langbot_plugin.api.agent_tools.local_outputs", None)
    else:
        context.config.update({"location": location, "ssh-target": "host", "daemon-id": "daemon"})
    context.state.conversation[native.SESSION_STATE_KEY] = "previous-session"
    runner.get_run_api = lambda ctx: pytest.fail("must not transfer local files")

    async def turn(ctx, config, prompt, session_id, resume):
        assert prompt == "hello"
        assert session_id == "previous-session" and resume
        assert not config.get("_local_outputs")
        yield native.RunnerResult.run_completed(ctx.run_id)

    monkeypatch.setattr(runner, "_run_local_or_ssh", turn)
    monkeypatch.setattr(runner, "_run_daemon", turn)
    frames = [event async for event in runner.run(context)]
    assert frames[-1].type == "run.completed"
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("frame", "selected", "error"),
    [
        ({"type": "result", "subtype": "success", "result": ""}, True, None),
        ({"type": "result", "subtype": "success", "result": ""}, False, "claude_code.empty_response"),
        ({"type": "system", "subtype": "init"}, True, "claude_code.incomplete_result"),
        ({"type": "assistant", "message": {"content": "partial"}}, True, "claude_code.incomplete_result"),
        ({"type": "result", "subtype": "error_max_turns", "result": "out of turns"}, True, "claude_code.cli_error"),
        ({"type": "result", "is_error": True, "result": "failed"}, True, "claude_code.cli_error"),
    ],
)
async def test_file_only_completion_requires_native_success(runner, tmp_path, frame, selected, error):
    native = sys.modules["pkg.native_cli"]
    events = native._run_cli_process(
        ctx(),
        sys.executable,
        ["-c", "import sys; print(sys.argv[1])", json.dumps(frame)],
        cwd=str(tmp_path),
        env=dict(os.environ),
        timeout=15,
        streaming=True,
        expected_session_id="",
        local_outputs=SimpleNamespace(file_ids=["selected"] if selected else []),
    )
    result = [event async for event in events][-1]
    if error:
        assert result.type == "run.failed" and result.data["code"] == error
    else:
        assert result.type == "run.completed"
