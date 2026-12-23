"""Provider selection, dispatch and lifecycle invariants shared by Box deployments."""

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError
from langbot_plugin.box.file_operations import StatFile
from langbot_plugin.box.models import BoxExecutionStatus, BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from .test_admission import _context
from . import test_managed_turn_runtime as turns
from .test_runtime import FakeBackend, _make_spec

cloud = turns.cloud
LOG = logging.getLogger(__name__)


@pytest.mark.parametrize("flag", ["explicit_only", "unsafe_direct_execution"])
async def test_local_selection_never_includes_an_explicit_only_provider(tmp_path, flag):
    explicit = FakeBackend(LOG, "docker")
    setattr(explicit, flag, True)
    fallback = FakeBackend(LOG, "nsjail")
    rt = BoxRuntime(LOG, backends=[explicit, fallback], data_dir=tmp_path)
    rt.init({"backend": "local"})
    assert await rt._get_backend() is fallback
    rt.init({"backend": "docker"})
    assert await rt._get_backend() is explicit


async def test_scoped_detection_bypasses_shared_cache_and_preserves_registration(
    tmp_path,
):
    default, alternate = FakeBackend(LOG, "docker"), FakeBackend(LOG, "docker")
    default.scoped = True
    default.for_workspace = lambda ws: alternate if ws == "other" else default
    alternate.capabilities = lambda: {"network_off": True}
    default.initialize = AsyncMock()
    rt = BoxRuntime(LOG, backends=[default], data_dir=tmp_path)

    for workspace in ("first", "other", "first"):
        rows = await rt.get_backends(workspace_uuid=workspace)
        assert [row["name"] for row in rows] == ["docker", "e2b", "nsjail"]
        assert ("capabilities" in rows[0]) == (workspace == "other")
    assert await rt._get_backend() is default
    assert await rt._get_backend("docker") is default
    default.initialize.assert_awaited_once()


async def test_reconfigure_refreshes_provider_without_repeating_orphan_cleanup(
    tmp_path,
):
    backend = FakeBackend(LOG, "docker")
    backend.initialize = AsyncMock()
    backend.cleanup_orphaned_containers = AsyncMock()
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    rt._can_cleanup_orphans = True
    await rt._get_backend("docker")
    rt.init({"docker": {"cpu_limit_enabled": False}})
    await rt._get_backend("docker")
    assert backend.initialize.await_count == 2
    backend.cleanup_orphaned_containers.assert_awaited_once()


async def test_provider_receives_typed_execution_and_file_requests(tmp_path):
    backend = FakeBackend(LOG, "docker")
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    ctx = _context()
    spec = _make_spec(env={"OPTION": "one"})
    backend.execute = AsyncMock(wraps=backend.execute)
    try:
        result = await rt.execute(spec, ctx)
        assert result.ok
        session, command, environment = backend.execute.await_args.args
        assert command.command == spec.cmd and dict(command.env) == spec.env
        assert environment.cmd == "" and not environment.env
        generation = session.session_generation
        target = BoxSpec(
            session_id="s1",
            expected_session_generation=generation,
            read_only_rootfs=False,
        )
        request = StatFile(op="stat", path="/workspace/file")
        backend.execute_file_operation = AsyncMock(return_value=result)
        assert await rt.execute_file_operation(target, request, ctx) is result
        actual, received, launch = backend.execute_file_operation.await_args.args
        assert actual is session and received is request
        assert not launch.cmd and not launch.env
        assert backend.execute.await_count == 1
        for invalid in (
            {"cmd": "a"},
            {"env": {"K": "v"}},
            {"expected_session_generation": None},
        ):
            with pytest.raises(BoxValidationError):
                await rt.execute_file_operation(
                    target.model_copy(update=invalid), request, ctx
                )
        with pytest.raises(BoxSessionNotFoundError):
            await rt.execute_file_operation(
                target.model_copy(update={"expected_session_generation": "old"}),
                request,
                ctx,
            )
        assert backend.execute_file_operation.await_count == 1
        rt._sessions["s1"].liveness_checked_at = None
        backend.execute_file_operation.return_value = result.model_copy(
            update={"status": BoxExecutionStatus.TIMED_OUT}
        )
        timeout = await rt.execute_file_operation(target, request, ctx)
        assert timeout.status == BoxExecutionStatus.TIMED_OUT
        assert "s1" not in rt._sessions
    finally:
        await rt.shutdown()


async def test_cancel_after_confirmed_pause_publishes_once_under_registry_contention(
    cloud, monkeypatch
):
    """Cancellation cannot strand a confirmed pause while the registry lock is busy."""
    await turns._open(cloud)
    rt = cloud.runtime
    session = rt._sessions[cloud.sid]
    session.managed_turns.clear()
    entered = asyncio.Event()
    proceed = asyncio.Event()
    confirmed = asyncio.Event()
    waiting = asyncio.Event()
    original = cloud.pause.side_effect
    acquire = rt._lock.acquire

    async def observe_acquire():
        if confirmed.is_set():
            waiting.set()
        return await acquire()

    monkeypatch.setattr(rt._lock, "acquire", observe_acquire)

    async def pause(info):
        entered.set()
        await proceed.wait()
        await original(info)
        confirmed.set()

    cloud.pause.side_effect = pause
    task = asyncio.create_task(rt._pause_managed_session(session))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        async with rt._lock:
            proceed.set()
            await asyncio.wait_for(confirmed.wait(), timeout=3)
            await asyncio.wait_for(waiting.wait(), timeout=3)
            task.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.pause_state == "paused"
        assert cloud.sid in rt._paused_session_ids
        assert rt._occupied_session_slots() == 0
    finally:
        proceed.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("entry", ["resolve", "discovery", "readiness"])
async def test_reconfiguration_cannot_publish_an_old_probe(tmp_path, entry):
    from langbot_plugin.box.errors import BoxBackendUnavailableError

    docker = FakeBackend(LOG, "docker")
    jail = FakeBackend(LOG, "nsjail")
    rt = BoxRuntime(LOG, backends=[docker, jail], data_dir=tmp_path)
    rt.init({"backend": "docker"})
    entered = asyncio.Event()
    release = asyncio.Event()

    async def wait_for_reload():
        entered.set()
        await release.wait()
        return True

    if entry == "readiness":
        await rt._get_backend()
    docker.is_available = wait_for_reload
    probe = {
        "resolve": rt._get_backend,
        "discovery": rt.get_backends,
        "readiness": rt.get_readiness,
    }[entry]
    pending = asyncio.create_task(probe())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        rt.init({"backend": "nsjail"})
        release.set()
        with pytest.raises(BoxBackendUnavailableError, match="configuration changed"):
            await pending
        assert rt._backends_cache is None and rt._readiness_cache is None
        assert await rt._get_backend() is jail
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await rt.shutdown()
