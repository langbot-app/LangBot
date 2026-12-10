"""Exercise ACP's local inputs, run-scoped output tools and completion boundary."""

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.runner import InputAttachment, RunnerResult

from tests.test_native_parity_external import ctx, kind, load_runner


def test_local_run_files_default_and_disable(tmp_path, monkeypatch):
    with load_runner("acp-agent-runner") as (_, runner):
        monkeypatch.setattr(runner, "get_plugin_config", lambda: {})
        for options, enabled in (({}, True), ({"local-output-files-enabled": False}, False)):
            context = ctx({"provider": "custom", "acp-command": "agent", "workspace": str(tmp_path), **options})
            assert runner._validate_config(context)["local_output_files_enabled"] is enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,enabled", [("local", True), ("local", False), ("remote-ssh", True), ("daemon", True)])
async def test_run_stages_only_authorized_documents_in_local_mode(tmp_path, monkeypatch, mode, enabled):
    with load_runner("acp-agent-runner") as (module, runner):
        context = ctx()
        context.input.attachments = [
            InputAttachment(ref="att-1", type="file", name="orders.xlsx"),
            InputAttachment(ref="att-2", type="file", name="orders.xlsx"),
            InputAttachment(ref="att-3", type="image", name="photo.png"),
        ]
        flags = SimpleNamespace(
            input_attachment_chunks=True, input_attachments=True, steering_pull=False, run_outputs=False
        )
        context = context.model_copy(update={"context": SimpleNamespace(available_apis=flags)})
        source = {"att-1": b"one", "att-2": b"two", "att-3": b"picture"}
        whole = AsyncMock(
            side_effect=lambda file: SimpleNamespace(data=source[file.ref], name=file.name, mime_type="image/png")
        )
        has_attachment_reader = hasattr(type(context), "read_input_attachment")
        if has_attachment_reader:
            monkeypatch.setattr(type(context), "read_input_attachment", whole)
        chunks = AsyncMock(side_effect=lambda ref, off: SimpleNamespace(data=source[ref], is_last=True))
        monkeypatch.setattr(runner, "get_run_api", lambda _: SimpleNamespace(read_input_attachment_chunk=chunks))
        config = {
            "workspace": str(tmp_path),
            "location": mode,
            "mcp_bridge_enabled": False,
            "reuse_session": False,
            "provider": "custom",
            "local_output_files_enabled": enabled,
        }
        monkeypatch.setattr(runner, "_validate_config", lambda _: config)
        monkeypatch.setattr(runner, "_managed_session_id", AsyncMock(return_value=""))
        seen = []

        async def turn(ctx_, config_, prompt, session, agent_input):
            seen.append(prompt)
            yield RunnerResult.run_completed(ctx_.run_id, finish_reason="stop")

        monkeypatch.setattr(runner, "_run_acp_turn", turn)
        events = [event async for event in runner.run(context)]
        assert [kind(event) for event in events] == ["run.completed"]
        if has_attachment_reader:
            picture = context.input.attachments[-1]
            assert base64.b64decode(picture.content.split(",", 1)[1]) == b"picture"
        else:
            # Archived SDKs cannot hydrate a metadata-only attachment.
            assert all(not item.content for item in context.input.attachments)
            whole.assert_not_awaited()
        if mode == "local" and enabled and module.local_attachment_entries is not None:
            entries = json.loads(seen[0].splitlines()[-1])
            assert [item["ref"] for item in entries] == ["att-1", "att-2"]
            paths = [Path(item["path"]) for item in entries]
            assert all(path.is_relative_to(tmp_path) for path in paths) and paths[0] != paths[1]
            assert [path.read_bytes() for path in paths] == [b"one", b"two"]
            assert [call.args[0] for call in chunks.await_args_list] == ["att-1", "att-2"]
        else:
            assert not list(tmp_path.iterdir())
            assert str(tmp_path) not in seen[0]
            chunks.assert_not_awaited()
            assert whole.await_count == (3 if has_attachment_reader else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [("end_turn", "run.completed"), ("cancelled", "run.failed"), ("max_tokens", "run.failed"), (None, "run.failed")],
)
async def test_selected_file_only_turn_honors_acp_stop_reason(stop_reason, expected):
    with load_runner("acp-agent-runner") as (_, runner):
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        pending = SimpleNamespace(future=done, wait=AsyncMock(return_value={"stopReason": stop_reason}))
        client = SimpleNamespace(send_request=lambda *_: pending, next_update_nowait=lambda: None)
        events = [
            event
            async for event in runner._stream_prompt_results(
                client, ctx(), "session", [], timeout=2, streaming=True, outputs=SimpleNamespace(file_ids=["selected"])
            )
        ]
        assert [kind(event) for event in events] == [expected]
        if expected == "run.failed":
            assert events[0].data["code"] == "acp.incomplete_output_turn"
        empty = [
            event
            async for event in runner._stream_prompt_results(client, ctx(), "session", [], timeout=2, streaming=False)
        ]
        assert empty[0].data["code"] == "acp.empty_response"


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic,fail", [(True, False), (False, False), (True, True)])
async def test_local_native_output_at_run_completion(tmp_path, monkeypatch, automatic, fail):
    with load_runner("acp-agent-runner") as (module, runner):
        context = ctx({"location": "local", "workspace": str(tmp_path), "provider": "custom", "acp-command": "agent"})
        capabilities = context.context.available_apis.model_copy(update={"run_outputs": True, "steering_pull": False})
        context = context.model_copy(
            update={
                "context": context.context.model_copy(update={"available_apis": capabilities}),
                "delivery": SimpleNamespace(
                    automatic_reply=automatic, reply_target={"target_type": "group", "target_id": "here"}
                ),
                "resources": SimpleNamespace(tools=[SimpleNamespace(tool_name="event_reply", operations=["call"])]),
            }
        )
        reply = AsyncMock()
        monkeypatch.setattr(type(context), "reply_files", reply)
        api = SimpleNamespace(register_run_output=AsyncMock(return_value=SimpleNamespace(id="this-file")))
        monkeypatch.setattr(runner, "get_plugin_config", lambda: {})
        monkeypatch.setattr(runner, "get_run_api", lambda _: api)
        monkeypatch.setattr(runner, "_managed_session_id", AsyncMock(return_value=""))
        selected_paths = []

        async def turn(ctx_, config, prompt, session, agent_input):
            outputs = config.get("_local_outputs")
            if outputs is not None:
                prefix = "LangBot output directory: "
                directory = Path(
                    json.loads(next(s[len(prefix) :] for s in prompt.splitlines() if s.startswith(prefix)))
                )
                selected_paths.append(directory)
                assert directory.parent == tmp_path.resolve()
                (directory / "result.txt").write_bytes(b"authorized final")
                (directory / "scratch.txt").write_bytes(b"not selected")

                # Capture the exact tool registered for this turn's MCP server.
                class Access:
                    server_config = None

                    def __init__(self, *args, **kwargs):
                        self.tools = kwargs["tools"]

                    def start(self):
                        pass

                monkeypatch.setattr(module, "AgentRunMCPAccess", Access)
                bridge, _ = runner._mcp_servers(ctx_, config)
                await bridge.tools.deliver_output_file(SimpleNamespace(filename="result.txt"))
                await bridge.tools.deliver_output_file(SimpleNamespace(filename="result.txt"))
                reply.assert_not_awaited()
            if fail:
                yield RunnerResult.run_failed(ctx_.run_id, error="ACP cancelled", code="acp.incomplete_output_turn")
            else:
                yield RunnerResult.run_completed(ctx_.run_id, finish_reason="stop")

        monkeypatch.setattr(runner, "_run_acp_turn", turn)
        result = [e async for e in runner.run(context)]
        if module.LocalOutputs is None:  # Compatibility suite against an SDK without run-local files.
            assert not selected_paths and not list(tmp_path.iterdir())
            api.register_run_output.assert_not_awaited()
            reply.assert_not_awaited()
            return
        assert len(selected_paths) == 1 and not selected_paths[0].exists()
        api.register_run_output.assert_awaited_once()
        assert api.register_run_output.await_args.args == ("result.txt", b"authorized final")
        if fail:
            assert [kind(e) for e in result] == ["run.failed"]
            reply.assert_not_awaited()
        elif automatic:
            assert [kind(e) for e in result] == ["message.completed", "run.completed"]
            assert result[0].data["file_ids"] == ["this-file"]
            reply.assert_not_awaited()
        else:
            assert [kind(e) for e in result] == ["run.completed"]
            reply.assert_awaited_once_with(["this-file"])
