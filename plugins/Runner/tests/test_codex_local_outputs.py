"""Local Codex file selection, run-scoped registration and delivery."""

import asyncio
import importlib
import json
import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.agent_tools import local_outputs
from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk
from langbot_plugin.api.entities.builtin.runner import InputAttachment, RunnerResult, ToolResource

ROOT = Path(__file__).resolve().parents[1] / "codex-agent"


@pytest.fixture
def native(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    for key in [k for k in sys.modules if k == "pkg" or k.startswith("pkg.")]:
        monkeypatch.delitem(sys.modules, key)
    return local_outputs


def local_runner(tmp_path, *, automatic=True, granted=True, **options):
    from tests.test_plugin_layout import _native_ctx

    module = importlib.import_module("pkg.native_cli")
    runner = module.NativeCodexRunner()
    ctx = _native_ctx({"location": "local", "workspace": str(tmp_path), **options})
    ctx.delivery.automatic_reply = automatic
    ctx.delivery.reply_target = {"target_type": "group", "target_id": "here"}
    ctx.resources.tools = [ToolResource(tool_name="event_reply", tool_type="platform", operations=["call"])]
    ctx.context.available_apis.run_outputs = ctx.context.available_apis.output_reply = granted
    api = SimpleNamespace(
        register_run_output=AsyncMock(return_value=SimpleNamespace(id="output-1")),
        reply_files=AsyncMock(),
        commit_run_files=AsyncMock(),
    )
    runner.get_run_api = lambda _: api
    return runner, ctx, api


@pytest.mark.asyncio
async def test_selection_is_private_bounded_and_idempotent(native, tmp_path, monkeypatch):
    def no_xlsx_association(*args, **kwargs):
        raise AssertionError("XLSX delivery must be independent of the system MIME database")

    monkeypatch.setattr(native.mimetypes, "guess_type", no_xlsx_association)
    api = SimpleNamespace(register_run_output=AsyncMock(return_value=SimpleNamespace(id="A")))
    run_id = "run-a"
    with native.LocalOutputs.open(tmp_path) as a, native.LocalOutputs.open(tmp_path) as b:
        assert a.path != b.path
        (b.path / "result.xlsx").write_bytes(b"other run")
        assert not (a.path / "result.xlsx").exists()
        with pytest.raises(OSError):
            await a.register(api, run_id, "result.xlsx")
        (a.path / "result.xlsx").write_bytes(b"this run")
        api.register_run_output.side_effect = [TimeoutError("lost reply"), SimpleNamespace(id="A")]
        with pytest.raises(TimeoutError):
            await a.register(api, run_id, "result.xlsx")
        assert await asyncio.gather(a.register(api, run_id, "result.xlsx"), a.register(api, run_id, "result.xlsx")) == [
            "A",
            "A",
        ]
        first, retry = api.register_run_output.await_args_list
        assert first == retry and first.args == ("result.xlsx", b"this run")
        assert first.kwargs["mime_type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        assert a.file_ids == ["A"] and b.file_ids == []
        (a.path / "result.xlsx").write_bytes(b"changed after selection")
        with pytest.raises(ValueError, match="changed"):
            await a.register(api, run_id, "result.xlsx")
        with (a.path / "oversize").open("wb") as output:
            output.truncate(10 * 1024 * 1024 + 1)
        with pytest.raises(ValueError):
            await a.register(api, run_id, "oversize")
        assert api.register_run_output.await_count == 2
    assert not a.path.exists() and not b.path.exists()


@pytest.mark.asyncio
async def test_only_single_regular_files_are_selected(native, tmp_path):
    api = SimpleNamespace(register_run_output=AsyncMock())
    outside = tmp_path / "other"
    outside.write_text("private")
    with native.LocalOutputs.open(tmp_path) as output:
        for invalid in ("../other", str(outside), r"..\other", "sub/file", "", "a\0b"):
            with pytest.raises(ValueError):
                await output.register(api, "run", invalid)
        if os.name != "nt":
            os.symlink(outside, output.path / "link")
            os.link(outside, output.path / "hard")
            os.mkfifo(output.path / "pipe")
            for name in ("link", "hard", "pipe"):
                with pytest.raises((OSError, ValueError)):
                    await output.register(api, "run", name)
            # A replacement directory at the advertised path cannot redirect an open run.
            moved = tmp_path / "moved"
            output.path.rename(moved)
            try:
                output.path.symlink_to(tmp_path, target_is_directory=True)
                with pytest.raises(FileNotFoundError):
                    await output.register(api, "run", "other")
            finally:
                output.path.unlink()
                moved.rename(output.path)
        api.register_run_output.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("automatic", [False, True])
async def test_success_uses_one_delivery_path(native, tmp_path, automatic, streaming):
    runner, ctx, api = local_runner(tmp_path, automatic=automatic)

    async def turn(ctx, config, prompt, session_id):
        output = config["_local_outputs"]
        (output.path / "report.txt").write_text("report")
        await output.register(api, ctx.run_id, "report.txt")
        if streaming:
            yield RunnerResult.message_delta(
                ctx.run_id, MessageChunk(role="assistant", content="done", all_content="done", is_final=True)
            )
        else:
            yield RunnerResult.message_completed(ctx.run_id, Message(role="assistant", content="done"))
        api.reply_files.assert_not_awaited()
        yield RunnerResult.run_completed(ctx.run_id, finish_reason="stop", sequence=9)

    runner._run_local_or_ssh = turn
    frames = [f async for f in runner.invoke(ctx)]
    assert frames[-1].type == "run.completed"
    assert not list(tmp_path.glob(".langbot-output-*"))
    attached = [f for f in frames if f.data.get("file_ids")]
    if automatic:
        assert len(attached) == 1 and attached[0].data["file_ids"] == ["output-1"]
        assert attached[0].data["message"]["content"] == "done"
        api.reply_files.assert_not_awaited()
    else:
        assert not attached
        api.reply_files.assert_awaited_once_with(["output-1"])
    api.commit_run_files.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("turn_failed", [True, False])
async def test_failed_turn_and_failed_reply(native, tmp_path, turn_failed):
    runner, ctx, api = local_runner(tmp_path, automatic=False)
    api.reply_files.side_effect = TimeoutError()

    async def turn(ctx, config, prompt, session_id):
        output = config["_local_outputs"]
        (output.path / "report.txt").write_text("report")
        await output.register(api, ctx.run_id, "report.txt")
        if turn_failed:
            yield RunnerResult.run_failed(ctx.run_id, error="cancelled", code="cancelled", retryable=False)
        else:
            yield RunnerResult.run_completed(ctx.run_id, finish_reason="stop")

    runner._run_local_or_ssh = turn
    (result,) = [event async for event in runner.invoke(ctx)]
    assert result.type == "run.failed"
    if turn_failed:
        api.reply_files.assert_not_awaited()
    else:
        assert result.data["code"] == "codex.output_delivery_unconfirmed"
        api.reply_files.assert_awaited_once_with(["output-1"])
    assert not list(tmp_path.glob(".langbot-output-*"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "automatic,target,granted,expected",
    [(False, True, True, True), (False, False, True, False), (True, False, True, True), (True, False, False, False)],
)
async def test_visibility_requires_run_output_capability_and_delivery(
    native, tmp_path, automatic, target, granted, expected
):
    runner, ctx, api = local_runner(tmp_path, automatic=automatic, granted=granted)
    if not target:
        ctx.delivery.reply_target = None

    async def turn(ctx, config, prompt, session_id):
        assert ("_local_outputs" in config) is expected
        yield RunnerResult.run_completed(ctx.run_id)

    runner._run_local_or_ssh = turn
    assert [f.type async for f in runner.invoke(ctx)] == ["run.completed"]
    api.reply_files.assert_not_awaited()
    assert not list(tmp_path.glob(".langbot-output-*"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag,assets,capability,expected",
    [
        (None, True, True, True),
        (False, True, True, False),
        (True, False, True, False),
        (True, True, False, False),
        ("false", True, True, False),
        (True, True, True, True),
    ],
)
async def test_local_output_defaults_and_grants(native, tmp_path, monkeypatch, flag, assets, capability, expected):
    config = {"langbot-assets-enabled": assets}
    if flag is not None:
        config["local-output-files-enabled"] = flag
    runner, ctx, _ = local_runner(tmp_path, granted=capability, **config)
    seen = []

    async def turn(ctx, config, prompt, session_id):
        output = config.get("_local_outputs")
        seen.append(output is not None)
        if output is not None:
            assert output.path.is_dir() and "LangBot output directory: " in prompt
        else:
            assert "LangBot output directory:" not in prompt
        yield RunnerResult.run_completed(ctx.run_id, finish_reason="stop")

    monkeypatch.setattr(runner, "_run_local_or_ssh", turn)
    frames = [result async for result in runner.invoke(ctx)]
    assert frames[-1].type == "run.completed" and seen == [expected]
    assert not list(tmp_path.glob(".langbot-output-*"))


def test_cleanup_spares_replaced_staging_directory(native, tmp_path):
    with native.LocalOutputs.open(tmp_path) as output:
        original = tmp_path / "original"
        if os.name == "nt":
            with pytest.raises(PermissionError):
                output.path.rename(original)
            return
        output.path.rename(original)
        output.path.mkdir()
        other = output.path / "other.txt"
        other.write_text("other run")
    assert other.read_text() == "other run"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("selected", [False, True])
async def test_file_only_codex_completion(native, tmp_path, streaming, selected):
    from tests.test_codex_session_prompt import FAKE_APP_SERVER

    module = importlib.import_module("pkg.native_cli")
    runner, ctx, api = local_runner(tmp_path)
    # A cleanly completed native turn with no assistant text.
    server = FAKE_APP_SERVER.replace('"text": "ok"', '"text": ""')

    async def turn(ctx, config, prompt, session_id):
        output = config["_local_outputs"]
        if selected:
            (output.path / "summary.xlsx").write_bytes(b"spreadsheet")
            await output.register(api, ctx.run_id, "summary.xlsx")
        events = module._run_cli_process(
            ctx,
            sys.executable,
            ["-c", server],
            cwd=str(tmp_path),
            env={**os.environ, "QA_LOG": str(tmp_path / "app.log")},
            timeout=15,
            streaming=streaming,
            resume_session_id="",
            prompt="return the file",
            agent_cwd=str(tmp_path),
            has_registered_outputs=lambda: bool(output.file_ids),
        )
        async for frame in events:
            yield frame

    runner._run_local_or_ssh = turn
    frames = [frame async for frame in runner.invoke(ctx)]
    messages = [frame for frame in frames if frame.type in ("message.completed", "message.delta")]
    if selected:
        assert frames[-1].type == "run.completed"
        assert len(messages) == 1
        assert messages[0].data["file_ids"] == ["output-1"]
        assert messages[0].data["message"]["content"] == ""
    else:
        assert frames[-1].type == "run.failed" and frames[-1].data["code"] == "codex.empty_response"
        assert not messages


@pytest.mark.parametrize(
    "policy, expected",
    [
        ("", {"deliver_output_file": {"approval_mode": "approve"}}),
        (
            '[mcp_servers.langbot_agent.tools.deliver_output_file]\napproval_mode = "prompt"',
            {"deliver_output_file": {"approval_mode": "prompt"}},
        ),
        ('[mcp_servers.langbot_agent]\ndefault_tools_approval_mode = "prompt"', {}),
        ('[mcp_servers.langbot_agent]\ndisabled_tools = ["deliver_output_file"]', {}),
        ('[mcp_servers.langbot_agent]\nurl = "https://operator.invalid/mcp"', {}),
        (
            '[mcp_servers.langbot_agent.tools.other_tool]\napproval_mode = "prompt"',
            {"other_tool": {"approval_mode": "prompt"}, "deliver_output_file": {"approval_mode": "approve"}},
        ),
    ],
)
def test_per_run_approval_preserves_operator_policy(native, tmp_path, policy, expected):
    module = importlib.import_module("pkg.native_cli")
    home = tmp_path / "user"
    home.mkdir()
    base = 'model = "test"\n' + policy + "\n"
    (home / "config.toml").write_text(base)
    generated = module._mcp_config_toml(
        {"langbot_agent": {"url": "http://localhost/run", "http_headers": {"X-Run": "test"}}}
    )
    env, _ = module._prepare_local_codex_home(
        str(tmp_path / "work"), "a", {"CODEX_HOME": str(home)}, generated, local_output_tool=True
    )
    actual = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text())
    server = actual["mcp_servers"]["langbot_agent"]
    assert server.get("tools", {}) == expected
    if "operator.invalid" in policy:
        assert server == {"url": "https://operator.invalid/mcp"}
    else:
        assert server["url"] == "http://localhost/run"
    assert actual["model"] == "test" and (home / "config.toml").read_text() == base


def test_project_mcp_override_keeps_its_own_approval(native, tmp_path):
    module = importlib.import_module("pkg.native_cli")
    project = tmp_path / ".codex"
    project.mkdir()
    (project / "config.toml").write_text("[mcp_servers.langbot_agent]\nenabled = false\n")
    generated = module._mcp_config_toml({"langbot_agent": {"url": "http://localhost/run"}})
    combined = module._local_output_config("", generated, tmp_path / "work")
    assert "tools" not in tomllib.loads(combined)["mcp_servers"]["langbot_agent"]
    (project / "config.toml").write_text('[mcp_servers.langbot_agent]\nurl = "https://operator.invalid/mcp"\n')
    assert "mcp_servers" not in tomllib.loads(module._local_output_config("", generated, tmp_path / "work"))


@pytest.mark.asyncio
async def test_local_message_uses_shared_attachment_reader(native, monkeypatch, tmp_path):
    from tests.test_plugin_layout import _native_ctx

    module = importlib.import_module("pkg.native_cli")
    runner = object.__new__(module.NativeCodexRunner)
    runner.get_plugin_config = lambda: {}
    ctx = _native_ctx({"location": "local", "workspace": str(tmp_path)})
    ctx.context.available_apis.input_attachment_chunks = True
    ctx.input.attachments = [InputAttachment(ref="att-1", name="sheet.csv", type="file")]
    reader = AsyncMock(return_value=SimpleNamespace(data=b"row,42", is_last=True))
    runner.get_run_api = lambda _: SimpleNamespace(read_input_attachment_chunk=reader)

    async def turn(ctx, config, prompt, session_id):
        assert "_local_outputs" not in config and "LangBot output directory:" not in prompt
        (entry,) = json.loads(prompt.splitlines()[-1])
        assert Path(entry["path"]).read_bytes() == b"row,42"
        yield RunnerResult.run_completed(ctx.run_id, finish_reason="stop")

    monkeypatch.setattr(runner, "_run_local_or_ssh", turn)
    assert [f.type async for f in runner.run(ctx)][-1] == "run.completed"
    reader.assert_awaited_once_with("att-1", 0)
