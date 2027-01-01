"""A real child process stands in for the Claude CLI: stored sessions and long output lines."""

import json
import sys
from types import SimpleNamespace

import pytest

from tests.test_native_parity_external import collect, ctx, kind, load_runner

# Matches Claude Code 2.1: `--resume` with an unknown ID exits with 1 and names it on stderr.
FAKE_CLI = """
import json, pathlib, sys
args = sys.argv[1:]
home = pathlib.Path(__file__).parent
with (home / "calls").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
sys.stdin.read()
if "--resume" in args:
    session = args[args.index("--resume") + 1]
    if not (home / session).exists():
        print("No conversation found with session ID: " + session, file=sys.stderr)
        print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True}))
        sys.exit(1)
else:
    session = args[args.index("--session-id") + 1]
    (home / session).touch()
size = int((home / "size").read_text())
print(json.dumps({"type": "user", "session_id": session, "message": {"content": [
    {"type": "tool_result", "content": "x" * size}]}}))
print(json.dumps({"type": "result", "subtype": "success", "result": "done", "session_id": session}))
"""
STATE = "external.claude_code_session_id"


@pytest.fixture
def cli(tmp_path):
    (tmp_path / "cli.py").write_text(FAKE_CLI)
    (tmp_path / "size").write_text("10")

    def run(session=None, recovery=None):
        with load_runner("claude-code-agent") as (_, plugin):
            plugin.bind_runtime(plugin_runtime_handler=SimpleNamespace())
            plugin._plugin_config = {}
            context = ctx(
                {
                    "workspace": str(tmp_path),
                    "command": f"{sys.executable} {tmp_path / 'cli.py'}",
                    "langbot-assets-enabled": False,
                },
                state={STATE: session} if session else None,
            )
            if recovery:
                context.runtime.metadata["recovery"] = recovery
            results = collect(plugin.run(context))
        calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
        return results, calls

    run.home = tmp_path
    return run


def stored_session(results):
    return [r.data["value"] for r in results if kind(r) == "state.updated"][-1]


def test_a_session_that_was_never_created_is_replaced(cli):
    results, calls = cli("11111111-2222-4333-8444-555555555555")

    assert kind(results[-1]) == "run.completed"
    assert not [r for r in results if kind(r) == "run.failed"]
    assert ["--resume" in call for call in calls] == [True, False]
    # The conversation keeps the new ID, so its next message resumes that session.
    session = stored_session(results)
    assert (cli.home / session).exists()
    results, calls = cli(session)
    assert kind(results[-1]) == "run.completed"
    assert calls[-1][calls[-1].index("--resume") + 1] == session
    assert len(calls) == 3


def test_a_checkpoint_is_not_restarted_in_an_empty_session(cli):
    session = "11111111-2222-4333-8444-555555555555"
    checkpoint = {"type": "state.updated", "data": {"key": STATE, "value": session, "scope": "conversation"}}
    results, calls = cli(session, recovery={"mode": "resume", "events": [checkpoint]})

    assert kind(results[-1]) == "run.failed"
    assert len(calls) == 1


def test_a_long_tool_result_line_does_not_fail_the_run(cli):
    (cli.home / "size").write_text(str(1024 * 1024))
    results, _ = cli()

    assert kind(results[-1]) == "run.completed"


def test_an_oversized_line_reports_the_limit(cli, monkeypatch):
    (cli.home / "size").write_text(str(200_000))
    with load_runner("claude-code-agent") as (_, plugin):
        native = sys.modules["pkg.native_cli"]
        monkeypatch.setattr(native, "_STDOUT_LINE_LIMIT", 100_000)
        plugin.bind_runtime(plugin_runtime_handler=SimpleNamespace())
        plugin._plugin_config = {}
        results = collect(
            plugin.run(
                ctx(
                    {
                        "workspace": str(cli.home),
                        "command": f"{sys.executable} {cli.home / 'cli.py'}",
                        "langbot-assets-enabled": False,
                    }
                )
            )
        )
    assert results[-1].data["code"] == "claude_code.output_too_large"
