"""The immutable environment and the individual command have different lifetimes."""

from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box.execution import EnvironmentSpec, ExecutionRequest
from langbot_plugin.box.errors import BoxSessionConflictError
from langbot_plugin.box.models import BoxSpec
from .test_durable_workspace import context, spec, start, stop


def test_execution_snapshot_is_separate_from_environment_and_provider_start():
    raw = BoxSpec(
        session_id="a",
        cmd="private command",
        env={"TOKEN": "private value"},
        timeout_sec=8,
    )
    launch, request = ExecutionRequest.split(raw)
    assert not launch.env and not launch.cmd
    assert "private" not in repr(request)
    raw.env.clear()
    assert dict(request.env) == {"TOKEN": "private value"}
    other = raw.model_copy(update={"cmd": "ls", "timeout_sec": 99})
    assert EnvironmentSpec.from_spec(other) == EnvironmentSpec.from_spec(launch)
    assert EnvironmentSpec.from_spec(
        raw.model_copy(update={"cpus": 2})
    ) != EnvironmentSpec.from_spec(launch)


async def test_command_data_only_enters_exec_and_storage_disposition_is_explicit(
    tmp_path, monkeypatch
):
    runtime = await start(tmp_path, monkeypatch)
    backend = runtime._backend
    backend.start_session = AsyncMock(wraps=backend.start_session)
    backend.exec = AsyncMock(wraps=backend.exec)
    ctx = context()
    try:
        command = spec(ctx, env={"ONE_COMMAND": "yes"})
        await runtime.execute(command, ctx)
        assert backend.start_session.await_args.args[0].env == {}
        assert backend.exec.await_args.args[1].env == command.env
        assert runtime.get_session(command.session_id)["retains_workspace_on_timeout"]
        assert not (
            await runtime.create_session(
                spec(ctx, "other", durable_workspace=None), ctx
            )
        )["retains_workspace_on_timeout"]
        with pytest.raises(BoxSessionConflictError, match="memory_mb"):
            await runtime.execute(command.model_copy(update={"memory_mb": 2048}), ctx)
    finally:
        await stop(runtime)
