"""A durable workspace outlives its sessions and the Runtime until it is deleted."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from langbot_plugin.box import e2b_backend
from langbot_plugin.box.errors import (
    BoxError,
    BoxSessionConflictError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id
from langbot_plugin.entities.io.context import ActionContext

from .test_e2b_backend import backend, logger, mock_e2b_module  # noqa: F401
from .test_runtime import FakeBackend

_LOGGER = logging.getLogger(__name__)


def context(workspace="workspace-a", generation=1):
    return ActionContext(
        instance_uuid="durable-instance",
        workspace_uuid=workspace,
        placement_generation=generation,
    )


def spec(ctx, name="assistant", **kwargs):
    kwargs.setdefault("durable_workspace", "assistant")
    return BoxSpec(session_id=namespace_session_id(ctx, name), cmd="true", **kwargs)


async def start(tmp_path, monkeypatch, mode="network"):
    monkeypatch.setenv(
        "LANGBOT_BOX_CONFIG",
        json.dumps(
            {
                "local": {
                    "host_root": str(tmp_path / "root"),
                    "default_workspace": "default",
                }
            }
        ),
    )
    runtime = BoxRuntime(
        _LOGGER,
        backends=[FakeBackend(_LOGGER, name="docker")],
        max_sessions=4,
        instance_id="durable-instance",
        data_dir=tmp_path / "identity",
    )
    runtime.init({"backend": "docker", "file_transfer_mode": mode})
    await runtime.initialize()
    return runtime


async def stop(runtime):
    await runtime.stop_background_reaper()
    await runtime.event_loop_monitor.stop()
    await runtime.shutdown()


async def directory(runtime, ctx, **kwargs):
    request = spec(ctx, **kwargs)
    await runtime.execute(request, action_context=ctx)
    return Path(runtime._sessions[request.session_id].info.host_path)


async def test_files_outlive_sessions_restarts_and_placements(tmp_path, monkeypatch):
    runtime = await start(tmp_path, monkeypatch)
    ctx = context()
    path = await directory(runtime, ctx)
    (path / "notes.txt").write_text("kept")
    await runtime.delete_session(spec(ctx).session_id)
    assert await directory(runtime, ctx) == path
    await stop(runtime)
    assert (path / "notes.txt").read_text() == "kept"

    runtime = await start(tmp_path, monkeypatch)
    moved = context(generation=2)
    assert await runtime.get_durable_workspace("assistant", moved) == {
        "awake": False,
        "running": False,
        "exists": True,
        "size_bytes": 4,
        "entries": mock.ANY,
        "partial": False,
    }
    assert await directory(runtime, moved) == path
    assert (path / "notes.txt").read_text() == "kept"
    await stop(runtime)


async def test_idle_sessions_go_and_the_files_stay(tmp_path, monkeypatch):
    runtime = await start(tmp_path, monkeypatch)
    ctx = context()
    path = await directory(runtime, ctx, idle_ttl_sec=600)
    (path / "a").write_text("1")
    session = runtime._sessions[spec(ctx).session_id]
    session.info.last_used_at -= __import__("datetime").timedelta(seconds=601)
    async with runtime._lock:
        tasks = await runtime._reap_expired_sessions_locked()
    await runtime._wait_for_session_cleanups(tasks)
    assert spec(ctx).session_id not in runtime._sessions
    assert (path / "a").exists()
    await stop(runtime)


async def test_workspaces_names_and_ordinary_sessions_are_apart(tmp_path, monkeypatch):
    runtime = await start(tmp_path, monkeypatch)
    ctx, other = context(), context("workspace-b")
    mine = await directory(runtime, ctx)
    (mine / "secret").write_text("x")
    theirs = await directory(runtime, other)
    named = await directory(runtime, ctx, name="second", durable_workspace="second")
    plain = await directory(runtime, ctx, name="plain", durable_workspace=None)
    assert len({mine, theirs, named, plain}) == 4
    assert mine.parent not in plain.parents
    # An ordinary request does not slip into the session that keeps files.
    with pytest.raises(BoxSessionConflictError, match="durable_workspace"):
        await runtime.execute(spec(ctx, durable_workspace=None), action_context=ctx)
    await runtime.delete_session(spec(ctx, "plain").session_id)
    assert not plain.exists() and (mine / "secret").exists()
    await stop(runtime)


@pytest.mark.parametrize("awake", [True, False])
async def test_deleting_removes_only_that_workspace(tmp_path, monkeypatch, awake):
    runtime = await start(tmp_path, monkeypatch)
    ctx, other = context(), context("workspace-b")
    mine, theirs = await directory(runtime, ctx), await directory(runtime, other)
    (mine / "a").write_text("1")
    (theirs / "b").write_text("1")
    if not awake:
        await runtime.delete_session(spec(ctx).session_id)
    await runtime.delete_durable_workspace(spec(ctx), ctx)
    assert not mine.exists() and (theirs / "b").exists()
    assert (await runtime.get_durable_workspace("assistant", ctx))["exists"] is False
    # And it can be used again, empty.
    assert list((await directory(runtime, ctx)).iterdir()) == []
    await stop(runtime)


async def test_a_full_workspace_can_be_tidied_up(tmp_path, monkeypatch):
    runtime = await start(tmp_path, monkeypatch)
    ctx = context()
    limited = {"workspace_quota_mb": 1}
    path = await directory(runtime, ctx, **limited)
    (path / "big").write_bytes(b"x" * (1024 * 1024 + 1))
    with pytest.raises(BoxValidationError, match="quota exceeded after"):
        await runtime.execute(spec(ctx, **limited), action_context=ctx)
    assert spec(ctx).session_id in runtime._sessions
    (path / "big").unlink()
    await runtime.execute(spec(ctx, **limited), action_context=ctx)
    (path / "big").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    with pytest.raises(BoxValidationError, match="quota exceeded before"):
        await runtime.execute(spec(ctx, **limited), action_context=ctx)
    await stop(runtime)


async def test_what_the_runtime_may_not_read_is_measured_inside(tmp_path, monkeypatch):
    runtime = await start(tmp_path, monkeypatch)
    ctx = context()
    limited = {"workspace_quota_mb": 1}
    await directory(runtime, ctx, **limited)
    fake = runtime.backends[0]
    reported = "100\n5\n"

    async def run(session, request):
        result = await FakeBackend.exec(fake, session, request)
        if request.cmd.startswith("du "):
            result.stdout = reported
        return result

    fake.exec = run
    with mock.patch(
        "langbot_plugin.box.file_io.workspace_usage", side_effect=PermissionError
    ):
        await runtime.execute(spec(ctx, **limited), action_context=ctx)
        kept = await runtime.get_durable_workspace("assistant", ctx)
        assert (kept["size_bytes"], kept["entries"]) == (102400, 4)
        reported = "1025\n5\n"
        with pytest.raises(BoxValidationError, match="quota exceeded after"):
            await runtime.execute(spec(ctx, **limited), action_context=ctx)
        reported = "nonsense"
        with pytest.raises(BoxValidationError, match="Cannot measure"):
            await runtime.execute(spec(ctx, **limited), action_context=ctx)
    await stop(runtime)


async def test_a_failed_start_can_be_tried_again(tmp_path, monkeypatch):
    runtime = await start(tmp_path, monkeypatch)
    ctx = context()
    path = await directory(runtime, ctx)
    (path / "a").write_text("1")
    await runtime.delete_session(spec(ctx).session_id)
    fake = runtime.backends[0]
    with mock.patch.object(fake, "start_session", side_effect=BoxError("no image")):
        with pytest.raises(BoxError, match="no image"):
            await runtime.execute(spec(ctx), action_context=ctx)
    assert await directory(runtime, ctx) == path and (path / "a").exists()
    await stop(runtime)


async def test_shared_directories_have_none(tmp_path, monkeypatch):
    runtime = await start(tmp_path, monkeypatch, mode="legacy")
    with pytest.raises(BoxValidationError, match="Durable workspaces require"):
        await runtime.create_session(spec(context()), action_context=context())
    assert (await runtime.get_status())["features"] == []
    await stop(runtime)


@pytest.mark.parametrize("name", ["", "../x", "A", "a/b", "a" * 33])
def test_names_are_plain(name):
    with pytest.raises(ValueError):
        BoxSpec(session_id="s", durable_workspace=name)


def listing(sandbox, *items):
    page = SimpleNamespace(next_items=mock.AsyncMock(return_value=list(items)))
    sandbox.list = mock.Mock(return_value=page)


async def test_e2b_creates_one_that_pauses_and_pauses_it(backend, mock_e2b_module):  # noqa: F811
    listing(mock_e2b_module)
    mock_e2b_module.pause = mock.AsyncMock()
    session = await backend.start_durable_session(spec(context()), "owner-1")
    options = mock_e2b_module.create.await_args.kwargs
    assert options["lifecycle"] == {"on_timeout": "pause"}
    assert options["metadata"] == {e2b_backend._DURABLE_METADATA: "owner-1"}
    await backend.stop_session(session)
    mock_e2b_module.pause.assert_awaited_once()
    mock_e2b_module.kill.assert_not_awaited()


async def test_e2b_resumes_only_its_own(backend, mock_e2b_module):  # noqa: F811
    def kept(sandbox_id, owner):
        return SimpleNamespace(
            sandbox_id=sandbox_id, metadata={e2b_backend._DURABLE_METADATA: owner}
        )

    listing(mock_e2b_module, kept("other", "owner-2"), kept("mine", "owner-1"))
    session = await backend.start_durable_session(spec(context()), "owner-1")
    assert session.backend_session_id == "mine"
    mock_e2b_module.create.assert_not_awaited()
    assert mock_e2b_module.connect.await_args.kwargs["sandbox_id"] == "mine"
    session._durable_purge = True
    await backend.stop_session(session)
    mock_e2b_module.kill.assert_awaited_once()


async def test_e2b_says_when_deleting_failed(backend, mock_e2b_module):  # noqa: F811
    listing(mock_e2b_module)
    session = await backend.start_durable_session(spec(context()), "owner-1")
    session._durable_purge = True
    mock_e2b_module.kill.side_effect = RuntimeError("down")
    with pytest.raises(BoxError, match="Failed to delete"):
        await backend.stop_session(session)
