"""A durable workspace outlives its sessions and the Runtime until it is deleted."""

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from langbot_plugin.box import e2b_backend
from langbot_plugin.box.errors import (
    BoxCapacityExceededError,
    BoxError,
    BoxSessionConflictError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxNetworkMode, BoxSpec, E2BConnectionConfig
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


async def start(tmp_path, monkeypatch):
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
    local_backend = FakeBackend(_LOGGER, name="docker")
    local_backend.supports_durable_local_workspace = True
    local_backend.supports_workspace_checkpoints = True
    runtime = BoxRuntime(
        _LOGGER,
        backends=[local_backend],
        max_sessions=4,
        instance_id="durable-instance",
        data_dir=tmp_path / "identity",
    )
    runtime.init({"backend": "docker"})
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


async def test_durable_workspace_requires_workspace_context(tmp_path, monkeypatch):
    runtime = await start(tmp_path, monkeypatch)
    with pytest.raises(BoxValidationError, match="Durable workspaces require"):
        await runtime.create_session(spec(context()), action_context=None)
    assert "durable_workspace" in (await runtime.get_status())["features"]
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
    mock_e2b_module.pause.return_value = True
    session = await backend.start_durable_session(spec(context()), "owner-1")
    options = mock_e2b_module.create.await_args.kwargs
    assert options["lifecycle"] == {"on_timeout": "pause"}
    assert options["metadata"] == {
        e2b_backend._DURABLE_METADATA: "owner-1",
        e2b_backend._DURABLE_NETWORK_METADATA: "off",
    }
    await backend.stop_session(session)
    mock_e2b_module.pause.assert_awaited_once()
    mock_e2b_module.kill.assert_not_awaited()


async def test_e2b_resumes_only_its_own(backend, mock_e2b_module):  # noqa: F811
    def kept(sandbox_id, owner):
        return SimpleNamespace(
            sandbox_id=sandbox_id,
            metadata={
                e2b_backend._DURABLE_METADATA: owner,
                e2b_backend._DURABLE_NETWORK_METADATA: "off",
            },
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


@pytest.mark.parametrize("network", [BoxNetworkMode.OFF, BoxNetworkMode.ON])
@pytest.mark.parametrize("ttl,expected", [(None, 900), (120, 120)])
@pytest.mark.parametrize("resume", [False, True])
async def test_e2b_durable_parameters(
    backend,  # noqa: F811
    mock_e2b_module,  # noqa: F811
    network,
    ttl,
    expected,
    resume,
):
    metadata = {
        e2b_backend._DURABLE_METADATA: "owner",
        e2b_backend._DURABLE_NETWORK_METADATA: network.value,
    }
    listing(
        mock_e2b_module,
        *([SimpleNamespace(sandbox_id="kept", metadata=metadata)] if resume else []),
    )
    session = await backend.start_durable_session(
        spec(context(), network=network, idle_ttl_sec=ttl), "owner"
    )
    assert session._e2b_timeout_sec == expected
    if resume:
        assert session.backend_session_id == "kept"
        assert mock_e2b_module.connect.await_args.kwargs["timeout"] == expected
        mock_e2b_module.create.assert_not_awaited()
    else:
        options = mock_e2b_module.create.await_args.kwargs
        assert options["metadata"] == metadata
        assert options["timeout"] == expected
        assert options["allow_internet_access"] is (network == BoxNetworkMode.ON)


@pytest.mark.parametrize("old,new", [("off", "on"), ("on", "off")])
async def test_e2b_durable_network_requires_reset(backend, mock_e2b_module, old, new):  # noqa: F811
    metadata = {
        e2b_backend._DURABLE_METADATA: "owner",
        e2b_backend._DURABLE_NETWORK_METADATA: old,
    }
    listing(mock_e2b_module, SimpleNamespace(sandbox_id="legacy", metadata=metadata))
    with pytest.raises(
        BoxValidationError, match="Back up its files before using Reset"
    ):
        await backend.start_durable_session(
            spec(context(), network=BoxNetworkMode(new)), "owner"
        )
    mock_e2b_module.connect.assert_not_awaited()
    mock_e2b_module.create.assert_not_awaited()
    mock_e2b_module.kill.assert_not_awaited()


@pytest.mark.parametrize("wanted", [BoxNetworkMode.ON, BoxNetworkMode.OFF])
@pytest.mark.parametrize("reported", [True, False, None])
async def test_e2b_legacy_durable_resume(backend, mock_e2b_module, reported, wanted):  # noqa: F811
    listing(
        mock_e2b_module,
        SimpleNamespace(
            sandbox_id="legacy", metadata={e2b_backend._DURABLE_METADATA: "owner"}
        ),
    )
    mock_e2b_module.get_info.return_value = SimpleNamespace(
        allow_internet_access=reported
    )
    request = spec(context(), network=wanted)
    if reported is (wanted == BoxNetworkMode.ON):
        session = await backend.start_durable_session(request, "owner")
        assert session.backend_session_id == "legacy"
        assert mock_e2b_module.connect.await_args.kwargs["sandbox_id"] == "legacy"
    else:
        with pytest.raises(BoxValidationError, match="files.*Reset"):
            await backend.start_durable_session(request, "owner")
        mock_e2b_module.connect.assert_not_awaited()
    assert mock_e2b_module.get_info.await_args.kwargs["sandbox_id"] == "legacy"
    mock_e2b_module.create.assert_not_awaited()
    mock_e2b_module.kill.assert_not_awaited()


async def test_e2b_legacy_probe_error(backend, mock_e2b_module):  # noqa: F811
    listing(
        mock_e2b_module,
        SimpleNamespace(
            sandbox_id="legacy", metadata={e2b_backend._DURABLE_METADATA: "owner"}
        ),
    )
    mock_e2b_module.get_info.side_effect = RuntimeError("unavailable")
    with pytest.raises(BoxError, match="unavailable.*Reset deletes"):
        await backend.start_durable_session(spec(context()), "owner")
    mock_e2b_module.connect.assert_not_awaited()
    mock_e2b_module.create.assert_not_awaited()
    mock_e2b_module.kill.assert_not_awaited()


@pytest.mark.parametrize("active", [False, True])
async def test_e2b_runtime_reset_without_resuming(
    backend,  # noqa: F811
    mock_e2b_module,  # noqa: F811
    tmp_path,
    active,
):
    runtime = BoxRuntime(
        _LOGGER, backends=[backend], instance_id="durable-instance", data_dir=tmp_path
    )
    runtime.init({"backend": "e2b"})
    runtime._backend = backend
    runtime._initialized_backends.add("e2b")
    ctx = context()
    owner = runtime._durable_owner(ctx, "assistant")
    request = spec(ctx, backend="e2b", network=BoxNetworkMode.ON)
    if active:
        listing(mock_e2b_module)
        await runtime.create_session(spec(ctx, backend="e2b"), action_context=ctx)
        mock_e2b_module.connect.reset_mock()
        mock_e2b_module.create.reset_mock()
    pages = mock.Mock()
    pages.has_next = True

    async def next_items():
        pages.has_next = False
        return [
            SimpleNamespace(
                sandbox_id="mine-paused",
                metadata={e2b_backend._DURABLE_METADATA: owner},
            ),
            SimpleNamespace(
                sandbox_id="foreign", metadata={e2b_backend._DURABLE_METADATA: "other"}
            ),
        ]

    pages.next_items = mock.AsyncMock(side_effect=next_items)
    mock_e2b_module.list = mock.Mock(return_value=pages)
    with mock.patch.object(
        runtime,
        "_get_or_create_session",
        side_effect=AssertionError("Reset must not create"),
    ):
        await runtime.delete_durable_workspace(request, ctx)
    killed = [
        call.kwargs["sandbox_id"] for call in mock_e2b_module.kill.await_args_list
    ]
    assert killed == (
        ["sandbox-test-123", "mine-paused"] if active else ["mine-paused"]
    )
    assert not runtime._sessions
    mock_e2b_module.connect.assert_not_awaited()
    mock_e2b_module.create.assert_not_awaited()
    listing(mock_e2b_module)
    await runtime.create_session(request, action_context=ctx)
    assert mock_e2b_module.create.await_args.kwargs["allow_internet_access"] is True
    await stop(runtime)


async def test_e2b_delete_all_pages(backend, mock_e2b_module):  # noqa: F811
    from e2b import SandboxNotFoundException, SandboxState

    pages = mock.Mock(has_next=True)
    pending = [
        [
            SimpleNamespace(
                sandbox_id="first", metadata={e2b_backend._DURABLE_METADATA: "owner"}
            )
        ],
        [
            SimpleNamespace(
                sandbox_id="second", metadata={e2b_backend._DURABLE_METADATA: "owner"}
            )
        ],
    ]

    async def next_items():
        items = pending.pop(0)
        pages.has_next = bool(pending)
        return items

    pages.next_items = mock.AsyncMock(side_effect=next_items)
    mock_e2b_module.list.return_value = pages
    mock_e2b_module.kill.side_effect = [False, True]
    mock_e2b_module.get_info.side_effect = SandboxNotFoundException("gone")
    await backend.delete_durable_workspace("owner")
    query = mock_e2b_module.list.call_args.kwargs["query"]
    assert query.metadata == {e2b_backend._DURABLE_METADATA: "owner"}
    assert query.state == [SandboxState.RUNNING, SandboxState.PAUSED]
    assert [
        call.kwargs["sandbox_id"] for call in mock_e2b_module.kill.await_args_list
    ] == ["first", "second"]
    mock_e2b_module.connect.assert_not_awaited()
    mock_e2b_module.create.assert_not_awaited()


@pytest.mark.parametrize("failure", ["list", "kill"])
async def test_e2b_delete_reports_safe_error(backend, mock_e2b_module, failure):  # noqa: F811
    backend._api_key = "private-key"
    error = RuntimeError("failure private-key")
    if failure == "list":
        mock_e2b_module.list.side_effect = error
    else:
        page = SimpleNamespace(
            has_next=True,
            next_items=mock.AsyncMock(
                return_value=[
                    SimpleNamespace(
                        sandbox_id="mine",
                        metadata={e2b_backend._DURABLE_METADATA: "owner"},
                    )
                ]
            ),
        )
        mock_e2b_module.list.return_value = page
        mock_e2b_module.kill.side_effect = error
    with pytest.raises(
        BoxError, match="Failed to delete E2B durable workspace"
    ) as caught:
        await backend.delete_durable_workspace("owner")
    assert "private-key" not in str(caught.value)


@pytest.mark.parametrize("policies", [("off", "on"), ("on", "off"), ("off", "off")])
async def test_duplicate_durable_owner_requires_reset(
    backend,  # noqa: F811
    mock_e2b_module,  # noqa: F811
    policies,
):
    listing(
        mock_e2b_module,
        *[
            SimpleNamespace(
                sandbox_id=str(index),
                metadata={
                    e2b_backend._DURABLE_METADATA: "owner",
                    e2b_backend._DURABLE_NETWORK_METADATA: policy,
                },
            )
            for index, policy in enumerate(policies)
        ],
    )
    with pytest.raises(BoxValidationError, match="duplicate.*Reset"):
        await backend.start_durable_session(spec(context()), "owner")
    mock_e2b_module.connect.assert_not_awaited()
    mock_e2b_module.create.assert_not_awaited()
    mock_e2b_module.kill.assert_not_awaited()


@pytest.mark.parametrize("failure", ["list", "kill"])
async def test_custom_service_reset_redacts_error_body(
    backend,  # noqa: F811
    mock_e2b_module,  # noqa: F811
    failure,
):
    backend.connection_config = E2BConnectionConfig(
        api_url="http://api.test",
        sandbox_url="http://proxy.test",
        api_key="private-key",
    )
    error = RuntimeError("private-key private-provider-body")
    if failure == "list":
        mock_e2b_module.list.side_effect = error
    else:
        mock_e2b_module.list.return_value = SimpleNamespace(
            has_next=True,
            next_items=mock.AsyncMock(
                return_value=[
                    SimpleNamespace(
                        sandbox_id="mine",
                        metadata={e2b_backend._DURABLE_METADATA: "owner"},
                    )
                ]
            ),
        )
        mock_e2b_module.kill.side_effect = error
    with pytest.raises(BoxError, match="Failed to delete.*RuntimeError") as caught:
        await backend.delete_durable_workspace("owner")
    import traceback

    rendered = "".join(traceback.format_exception(caught.value))
    assert "private-key" not in rendered and "private-provider-body" not in rendered


@pytest.mark.parametrize("different", ["api_url", "api_key"])
async def test_remote_reset_isolates_backends_and_accounts(
    backend,  # noqa: F811
    mock_e2b_module,  # noqa: F811
    tmp_path,
    monkeypatch,
    different,
):
    runtime = await start(tmp_path, monkeypatch)
    ctx = context()
    local_path = await directory(runtime, ctx)
    (local_path / "kept").write_text("local data")
    local = runtime._sessions[spec(ctx).session_id]
    runtime.backends.append(backend)
    config = E2BConnectionConfig(
        api_url="http://api.test", sandbox_url="http://proxy.test", api_key="account-a"
    )
    other = config.model_copy(
        update={
            different: (
                "http://other-api.test" if different == "api_url" else "account-b"
            )
        }
    )
    same_owner = config.model_copy(
        update={
            "template": "another-template",
            "sandbox_url": "http://other-proxy.test",
        }
    )
    listing(mock_e2b_module)
    requests = [
        spec(ctx, name, backend="e2b", e2b_config=cfg)
        for name, cfg in [
            ("mine", config),
            ("other", other),
            ("same-owner", same_owner),
        ]
    ]
    try:
        for request in requests:
            await runtime.create_session(request, action_context=ctx)
        sessions = [runtime._sessions[r.session_id] for r in requests]
        mock_e2b_module.list.return_value.has_next = False
        await runtime.delete_durable_workspace(requests[0], ctx)
        assert set(runtime._sessions) == {spec(ctx).session_id, requests[1].session_id}
        assert not local.info._durable_purge and not sessions[1].info._durable_purge
        assert sessions[0].info._durable_purge and sessions[2].info._durable_purge
        assert (local_path / "kept").read_text() == "local data"
        assert mock_e2b_module.kill.await_count == 2
        assert all(
            call.kwargs["api_key"] == "account-a"
            and call.kwargs["api_url"] == "http://api.test"
            for call in mock_e2b_module.kill.await_args_list
        )
    finally:
        await stop(runtime)


@pytest.mark.parametrize("stage", ["creation", "pause"])
async def test_reset_waits_for_inflight_durable_lifecycle(
    backend,  # noqa: F811
    mock_e2b_module,  # noqa: F811
    tmp_path,
    stage,
):
    runtime = BoxRuntime(
        _LOGGER, backends=[backend], instance_id="durable-instance", data_dir=tmp_path
    )
    runtime.init({"backend": "e2b"})
    runtime._backend = backend
    runtime._initialized_backends.add("e2b")
    ctx = context()
    request = spec(ctx, backend="e2b")
    listing(mock_e2b_module)
    entered, release, reset_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order = []

    async def blocked(*args, **kwargs):
        entered.set()
        await release.wait()
        order.append(stage + " finished")
        return mock_e2b_module if stage == "creation" else True

    if stage == "creation":
        mock_e2b_module.create.side_effect = blocked
        inflight = asyncio.create_task(
            runtime.create_session(request, action_context=ctx)
        )
    else:
        await runtime.create_session(request, action_context=ctx)
        mock_e2b_module.pause = mock.AsyncMock(side_effect=blocked)
        inflight = asyncio.create_task(runtime.delete_session(request.session_id))

    async def remote_delete(owner):
        assert owner == runtime._durable_owner(ctx, "assistant")
        assert inflight.done()
        assert not runtime._closing_session_tasks
        order.append("remote delete")

    original_get_backend = runtime._get_backend

    async def reset_backend(*args, **kwargs):
        selected = await original_get_backend(*args, **kwargs)
        reset_entered.set()
        return selected

    reset = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with (
            mock.patch.object(
                backend, "delete_durable_workspace", side_effect=remote_delete
            ),
            mock.patch.object(runtime, "_get_backend", side_effect=reset_backend),
        ):
            reset = asyncio.create_task(runtime.delete_durable_workspace(request, ctx))
            await asyncio.wait_for(reset_entered.wait(), 5)
            await asyncio.sleep(0)
            assert not reset.done()
            assert "remote delete" not in order
            assert not runtime._lock.locked()
            release.set()
            await asyncio.wait_for(asyncio.gather(inflight, reset), 5)
        assert order == [stage + " finished", "remote delete"]
        assert not runtime._sessions and not runtime._closing_sessions
        if stage == "creation":
            mock_e2b_module.kill.assert_awaited_once()
        else:
            mock_e2b_module.pause.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(
            inflight, *([reset] if reset else []), return_exceptions=True
        )
        await stop(runtime)


async def test_acquisition_waits_until_reset_finishes(
    backend,  # noqa: F811
    mock_e2b_module,  # noqa: F811
    tmp_path,  # noqa: F811
):
    runtime = BoxRuntime(
        _LOGGER, backends=[backend], instance_id="durable-instance", data_dir=tmp_path
    )
    runtime.init({"backend": "e2b"})
    runtime._backend = backend
    runtime._initialized_backends.add("e2b")
    ctx = context()
    entered, release, acquiring = asyncio.Event(), asyncio.Event(), asyncio.Event()
    listing(mock_e2b_module)

    async def remote_delete(owner):
        entered.set()
        await release.wait()

    async def acquire():
        acquiring.set()
        return await runtime.create_session(
            spec(ctx, "new", backend="e2b"), action_context=ctx
        )

    reset = creation = None
    try:
        with mock.patch.object(
            backend, "delete_durable_workspace", side_effect=remote_delete
        ):
            reset = asyncio.create_task(
                runtime.delete_durable_workspace(spec(ctx, backend="e2b"), ctx)
            )
            await asyncio.wait_for(entered.wait(), 5)
            creation = asyncio.create_task(acquire())
            await asyncio.wait_for(acquiring.wait(), 5)
            await asyncio.sleep(0)
            assert not creation.done()
            mock_e2b_module.create.assert_not_awaited()
            assert not runtime._lock.locked()
            release.set()
            await asyncio.wait_for(asyncio.gather(reset, creation), 5)
        assert set(runtime._sessions) == {spec(ctx, "new").session_id}
        mock_e2b_module.create.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(
            *[task for task in (reset, creation) if task], return_exceptions=True
        )
        await stop(runtime)


async def test_last_tracked_turn_releases_only_its_bound_generation(
    tmp_path, monkeypatch
):
    runtime = await start(tmp_path, monkeypatch)
    ctx = context()
    try:
        first = spec(ctx, durable_turn_id="a" * 32)
        second = spec(ctx, durable_turn_id="b" * 32)
        info = await runtime.create_session(first, ctx)
        assert info["durable_turn_tracked"]
        generation = info["session_generation"]
        await runtime.create_session(second, ctx)
        assert not await runtime.finish_durable_turn(
            first.session_id, generation, first.durable_turn_id
        )
        assert (await runtime.get_capacity(ctx))["used"] == 1
        assert not await runtime.finish_durable_turn(
            second.session_id, "stale", second.durable_turn_id
        )
        assert await runtime.finish_durable_turn(
            second.session_id, generation, second.durable_turn_id
        )
        assert (await runtime.get_capacity(ctx))["used"] == 0
        reopened = await runtime.create_session(first, ctx)
        assert reopened["session_generation"] != generation
        assert not await runtime.finish_durable_turn(
            first.session_id, generation, first.durable_turn_id
        )
    finally:
        await stop(runtime)


@pytest.mark.parametrize("busy", ["untracked", "command", "transfer", "process"])
async def test_busy_durable_workspace_keeps_its_generation(tmp_path, monkeypatch, busy):
    runtime = await start(tmp_path, monkeypatch)
    ctx = context()
    request = spec(ctx, durable_turn_id="a" * 32)
    sid = request.session_id
    assert "durable_turn_id" not in request.model_dump(mode="json")
    try:
        info = await runtime.create_session(request, ctx)
        if busy == "untracked":
            await runtime.create_session(spec(ctx), ctx)
        elif busy == "command":
            async with runtime._lock:
                runtime._registry.claim_execution(runtime._sessions[sid])
        elif busy == "transfer":
            async with runtime._lock:
                assert runtime._registry.lease(sid) is runtime._sessions[sid]
        else:
            runtime._sessions[sid].managed_processes["background"] = SimpleNamespace(
                is_running=True
            )
        assert not await runtime.finish_durable_turn(
            sid, info["session_generation"], request.durable_turn_id
        )
        assert (
            runtime._sessions[sid].info.session_generation == info["session_generation"]
        )
    finally:
        runtime._sessions[sid].managed_processes.clear()
        await stop(runtime)


async def test_failed_durable_pause_is_reported(backend, mock_e2b_module):  # noqa: F811
    listing(mock_e2b_module)
    session = await backend.start_durable_session(spec(context()), "owner")
    mock_e2b_module.pause.side_effect = RuntimeError("busy")
    with pytest.raises(BoxError, match="Failed to pause E2B"):
        await backend.stop_session(session)
    mock_e2b_module.kill.assert_not_awaited()


async def test_failed_sleep_retains_the_workspace_capacity_until_cleanup_succeeds(
    tmp_path, monkeypatch
):
    runtime = await start(tmp_path, monkeypatch)
    ctx = context()
    first = spec(ctx, workspace_max_sessions=1, durable_turn_id="a" * 32)
    peer = spec(ctx, "another", durable_workspace="another", workspace_max_sessions=1)
    try:
        info = await runtime.create_session(first, ctx)
        backend = runtime._sessions[first.session_id].backend
        backend.stop_session.side_effect = RuntimeError("provider busy")
        with pytest.raises(BoxError, match="provider busy"):
            await runtime.finish_durable_turn(
                first.session_id, info["session_generation"], first.durable_turn_id
            )
        assert (await runtime.get_capacity(ctx))["used"] == 1
        with pytest.raises(BoxCapacityExceededError):
            await runtime.create_session(peer, ctx)
        backend.stop_session.side_effect = None
        session = runtime._sessions[first.session_id]
        session.info.last_used_at -= __import__("datetime").timedelta(
            seconds=runtime.session_ttl_sec + 1
        )
        async with runtime._lock:
            cleanup = await runtime._reap_expired_sessions_locked()
        await runtime._wait_for_session_cleanups(cleanup)
        assert (await runtime.get_capacity(ctx))["used"] == 0
        await runtime.create_session(peer, ctx)
    finally:
        await stop(runtime)


async def test_checkpoint_capture_cursor_fenced_by_owner_generation_and_reopen(
    tmp_path, monkeypatch
):
    from langbot_plugin.box import workspace_checkpoint as codec

    ctx = context()
    runtime = await start(tmp_path, monkeypatch)
    runtime.max_rpc_file_bytes = 20000
    try:
        root = await directory(runtime, ctx)
        for n in range(4):
            (root / str(n)).write_bytes(bytes([n]) * 8192)
        await runtime.delete_session(spec(ctx).session_id)
        _, packet = await runtime.workspace_checkpoint(
            spec(ctx), ctx, set(), attempt="a" * 32
        )
        _, sent = codec.decode(packet, 20000, 65536, 24)
        for attempt, identity in (("b" * 32, ctx), ("a" * 32, context(generation=2))):
            with pytest.raises(BoxValidationError, match="capture expired"):
                await runtime.workspace_checkpoint(
                    spec(identity), identity, set(sent), attempt=attempt, first=False
                )
        await directory(runtime, ctx)
        await runtime.delete_session(spec(ctx).session_id)
        with pytest.raises(BoxValidationError, match="capture expired"):
            await runtime.workspace_checkpoint(
                spec(ctx), ctx, set(sent), attempt="a" * 32, first=False
            )
    finally:
        await stop(runtime)


@pytest.mark.parametrize(
    ("pause_result", "observed_id", "observed_state", "confirmed"),
    [
        (False, "sandbox-test-123", "paused", True),
        (TimeoutError("lost acknowledgement"), "sandbox-test-123", "paused", True),
        (None, "sandbox-test-123", "running", False),
        (False, "other-sandbox", "paused", False),
        (TimeoutError("lost acknowledgement"), None, None, False),
    ],
)
async def test_e2b_uncertain_pause_verifies_the_exact_sandbox(
    backend,  # noqa: F811
    mock_e2b_module,  # noqa: F811
    pause_result,
    observed_id,
    observed_state,
    confirmed,
):
    listing(mock_e2b_module)
    session = await backend.start_durable_session(spec(context()), "owner")
    if isinstance(pause_result, Exception):
        mock_e2b_module.pause.side_effect = pause_result
    else:
        mock_e2b_module.pause.return_value = pause_result
    if observed_id is None:
        mock_e2b_module.get_info.side_effect = RuntimeError("provider unavailable")
    else:
        mock_e2b_module.get_info.return_value = SimpleNamespace(
            sandbox_id=observed_id, state=observed_state
        )
    if confirmed:
        await backend.stop_session(session)
    else:
        with pytest.raises(BoxError, match="Failed to pause E2B sandbox"):
            await backend.stop_session(session)
    mock_e2b_module.get_info.assert_awaited_once_with(
        sandbox_id=session.backend_session_id, **backend._connection_kwargs()
    )
    mock_e2b_module.connect.assert_not_awaited()
    mock_e2b_module.kill.assert_not_awaited()


async def test_e2b_slot_remains_occupied_until_pause_is_confirmed(
    tmp_path,
    backend,  # noqa: F811
    mock_e2b_module,  # noqa: F811
):
    runtime = BoxRuntime(
        _LOGGER,
        backends=[backend],
        max_sessions=1,
        instance_id="durable-instance",
        data_dir=tmp_path,
    )
    runtime.init({"backend": "e2b"})
    runtime._backend = backend
    runtime._initialized_backends.add("e2b")
    ctx = context()
    request = spec(
        ctx,
        backend="e2b",
        durable_turn_id="a" * 32,
        idle_ttl_sec=68,
        workspace_max_sessions=1,
    )
    listing(mock_e2b_module)
    started, finish_command, pausing, finish_pause = (asyncio.Event() for _ in range(4))
    command_result = mock_e2b_module.commands.run.return_value

    async def active_command(*args, **kwargs):
        started.set()
        await finish_command.wait()
        return command_result

    async def rejected_pause(*args, **kwargs):
        pausing.set()
        await finish_pause.wait()
        return False

    try:
        info = await runtime.create_session(request, ctx)
        generation = info["session_generation"]
        sid = request.session_id
        assert (await runtime.get_capacity(ctx)) == {
            "used": 1,
            "limit": 1,
            "remaining": 0,
        }
        mock_e2b_module.commands.run.side_effect = active_command
        execution = asyncio.create_task(
            runtime.execute(
                request.model_copy(update={"expected_session_generation": generation}),
                action_context=ctx,
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        assert not await runtime.finish_durable_turn(
            sid, generation, request.durable_turn_id
        )
        mock_e2b_module.pause.assert_not_awaited()
        finish_command.set()
        await execution

        next_turn = request.model_copy(update={"durable_turn_id": "b" * 32})
        assert (await runtime.create_session(next_turn, ctx))[
            "session_generation"
        ] == generation
        mock_e2b_module.pause.side_effect = rejected_pause
        mock_e2b_module.get_info.return_value = SimpleNamespace(
            sandbox_id=info["backend_session_id"], state="running"
        )
        release = asyncio.create_task(
            runtime.finish_durable_turn(sid, generation, next_turn.durable_turn_id)
        )
        await asyncio.wait_for(pausing.wait(), 5)
        assert await runtime.get_capacity(ctx) == {
            "used": 1,
            "limit": 1,
            "remaining": 0,
        }
        assert (await runtime.get_status())["active_sessions"] == 1
        assert (await runtime.get_capacity(context("other")))["remaining"] == 0
        finish_pause.set()
        with pytest.raises(BoxError, match="not confirmed paused"):
            await release
        assert (await runtime.get_capacity(ctx))["used"] == 1

        mock_e2b_module.pause.side_effect = None
        mock_e2b_module.pause.return_value = True
        remote_id = info["backend_session_id"]
        owner = runtime._durable_owner(ctx, "assistant")
        listing(
            mock_e2b_module,  # noqa: F811
            SimpleNamespace(
                sandbox_id=remote_id,
                metadata={
                    e2b_backend._DURABLE_METADATA: owner,
                    e2b_backend._DURABLE_NETWORK_METADATA: "off",
                },
            ),
        )
        reopened = await runtime.create_session(next_turn, ctx)
        assert (
            reopened["backend_session_id"] == remote_id
            and reopened["session_generation"] != generation
        )
        assert mock_e2b_module.connect.await_args.kwargs["timeout"] == 68
        assert mock_e2b_module.create.await_count == 1
        assert await runtime.finish_durable_turn(
            sid, reopened["session_generation"], next_turn.durable_turn_id
        )
        assert await runtime.get_capacity(ctx) == {
            "used": 0,
            "limit": 1,
            "remaining": 1,
        }
        assert (await runtime.get_status())["active_sessions"] == 0
        mock_e2b_module.kill.assert_not_awaited()
    finally:
        finish_command.set()
        finish_pause.set()
        await stop(runtime)


@pytest.mark.parametrize("changed_limits", [False, True])
async def test_agent_handoff_after_busy_release(tmp_path, monkeypatch, changed_limits):
    rt = await start(tmp_path, monkeypatch)
    ctx = context()
    name = "agent-" + "b" * 26
    req = spec(ctx, name, durable_workspace=name, durable_turn_id="1" * 32)
    successor = spec(
        ctx,
        name + "-new" if changed_limits else name,
        durable_workspace=name,
        durable_turn_id="2" * 32,
    )
    try:
        first = await rt.create_session(req, ctx)
        generation = first["session_generation"]
        # A storage report holds this lock until the guest command completes.
        async with rt._sessions[req.session_id].lock:
            assert not await rt.finish_durable_turn(
                req.session_id, generation, req.durable_turn_id
            )
            with pytest.raises(BoxSessionConflictError, match="busy"):
                await rt.create_session(successor, ctx)
        second = await rt.create_session(successor, ctx)
        assert second["durable_turn_tracked"]
        assert second["session_generation"] != generation
        assert rt.backends[0].stopped_sessions == 1
        assert not await rt.finish_durable_turn(
            req.session_id, generation, req.durable_turn_id
        )
        assert await rt.finish_durable_turn(
            successor.session_id,
            second["session_generation"],
            successor.durable_turn_id,
        )
    finally:
        await stop(rt)


async def test_agent_directory_only_allows_one_run_per_owner(tmp_path, monkeypatch):
    ctx = context()
    rt = await start(tmp_path, monkeypatch)
    name = "agent-" + "a" * 26
    req = spec(ctx, name, durable_workspace=name, durable_turn_id="1" * 32)
    try:
        assert "agent_workspace_turn" in (await rt.get_status())["features"]
        with pytest.raises(BoxValidationError, match="tracked turn"):
            await rt.create_session(spec(ctx, name, durable_workspace=name), ctx)
        first = await rt.create_session(req, ctx)
        repeated = await rt.create_session(req, ctx)
        assert first["session_generation"] == repeated["session_generation"]
        for session_id in (name, name + "-new-policy"):
            other = spec(
                ctx, session_id, durable_workspace=name, durable_turn_id="2" * 32
            )
            with pytest.raises(BoxSessionConflictError, match="busy"):
                await rt.create_session(other, ctx)
        assert await rt.finish_durable_turn(
            req.session_id, first["session_generation"], req.durable_turn_id
        )
        second = await rt.create_session(other, ctx)
        assert second["session_generation"] != first["session_generation"]
    finally:
        await stop(rt)
