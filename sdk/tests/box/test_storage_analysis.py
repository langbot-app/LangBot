from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.runtime_files import RuntimeFiles
from langbot_plugin.entities.io.context import ActionContext
from .test_runtime import FakeBackend


async def test_box_storage_analysis_reports_runtime_owned_workspaces_without_skills(
    tmp_path,
):
    logger = logging.getLogger("test-box-storage")
    backend = FakeBackend(logger, name="docker")
    runtime = BoxRuntime(logger, backends=[backend], data_dir=tmp_path / "box")
    context = ActionContext(
        instance_uuid="instance-a",
        workspace_uuid="workspace-a",
        placement_generation=3,
    )
    await runtime.create_session(BoxSpec(session_id="sess-a"), action_context=context)
    try:
        workspace = Path(runtime._sessions["sess-a"].info.host_path)
        mcp = workspace / ".mcp" / "server-a"
        inbox = workspace / "inbox"
        skills = tmp_path / "skills" / "demo"
        mcp.mkdir(parents=True)
        inbox.mkdir()
        skills.mkdir(parents=True)
        (mcp / "cache.bin").write_bytes(b"mcp")
        (inbox / "message.txt").write_bytes(b"inbox")
        (skills / "SKILL.md").write_bytes(b"skill")

        result = await runtime.get_storage_analysis(context)

        # A bind mount has already been measured on the host.
        command = backend.exec_calls[-1][1]
        assert "session_workspaces|/workspace" not in command
        assert "session_caches|/root/.cache" in command
        assert "session_temp|/tmp" in command
        directories = {item["key"]: item for item in result["directories"]}
        assert directories["workspace-0"]["size_bytes"] == 8
        assert directories["workspace-0"]["file_count"] == 2
        assert directories["workspace-0"]["kind"] == "root"
        assert "skills" not in directories
        assert result["size_bytes"] == 8
        assert result["active_sessions"] == 1
        assert result["managed_processes"] == 0

        (mcp / "cache.bin").unlink()
        outbox = workspace / "outbox"
        outbox.mkdir()
        (outbox / "reply.bin").write_bytes(b"reply!")
        refreshed = await runtime.get_storage_analysis(context)

        refreshed_directories = {item["key"]: item for item in refreshed["directories"]}
        assert refreshed["size_bytes"] == 11
        assert refreshed_directories["workspace-0"]["file_count"] == 2
    finally:
        await runtime.shutdown()


def test_box_storage_analysis_aggregates_ephemeral_managed_process_sessions():
    session = SimpleNamespace(
        info=SimpleNamespace(host_path=None),
        managed_processes={"mcp-server": object()},
    )
    report = {
        "session_workspaces": {
            "exists": True,
            "size_bytes": 12_000,
            "file_count": 4,
        },
        "session_caches": {
            "exists": True,
            "size_bytes": 30_000,
            "file_count": 10,
        },
        "session_temp": {
            "exists": True,
            "size_bytes": 2_000,
            "file_count": 2,
        },
    }

    directories = RuntimeFiles._aggregate_sandbox_storage([session], [report])

    by_key = {item["key"]: item for item in directories}
    assert by_key["session_workspaces"]["size_bytes"] == 12_000
    assert by_key["session_caches"]["scope"] == "sandbox_sessions"
    assert by_key["managed_process_workspaces"]["size_bytes"] == 12_000
    assert by_key["managed_process_workspaces"]["kind"] == "detail"


async def test_storage_analysis_keeps_quotas_and_measurements_scoped_to_placement(
    tmp_path, monkeypatch
):
    from . import test_durable_workspace as durable

    rt = await durable.start(tmp_path, monkeypatch)
    ctx = durable.context()
    try:
        kept = await durable.directory(rt, ctx, workspace_quota_mb=4)
        (kept / "private-file").write_bytes(b"kept")
        work = await durable.directory(rt, ctx, name="new", durable_workspace=None)
        (work / "input").write_bytes(b"input")
        foreign = await durable.directory(rt, durable.context("workspace-b"))
        (foreign / "other").write_bytes(b"other")

        stats = await rt.get_storage_analysis(ctx)
        assert stats["size_bytes"] == 9
        assert stats["workspace_usage"] == {
            "durable": {
                "sessions": 1,
                "measured_bytes": 4,
                "configured_quota_bytes": 4 * 1024**2,
                "sessions_without_quota": 0,
                "unmeasured_sessions": 0,
            },
            "temporary": {
                "sessions": 1,
                "measured_bytes": 5,
                "configured_quota_bytes": 0,
                "sessions_without_quota": 1,
                "unmeasured_sessions": 0,
            },
        }
        assert (await rt.get_storage_analysis(durable.context(generation=2)))[
            "workspace_usage"
        ] == {}
    finally:
        await durable.stop(rt)
