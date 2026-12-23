"""Protect a named process even when its parent session is unchanged."""

import asyncio
import datetime as dt
import logging

import pytest

from langbot_plugin.box.errors import (
    BoxError,
    BoxManagedProcessConflictError,
    BoxRuntimeCompatibilityError,
)
from langbot_plugin.box.models import BoxManagedProcessSpec
from langbot_plugin.box.runtime import BoxRuntime
from .test_admission import _context
from .test_runtime import FakeBackend, _make_spec

LOG = logging.getLogger(__name__)


@pytest.mark.parametrize("cancel", [True, False])
async def test_process_start_holds_session_until_publication_or_cancel(
    tmp_path, cancel
):
    backend = FakeBackend(LOG)
    runtime = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    context = _context()
    entered, release = asyncio.Event(), asyncio.Event()
    start = backend.start_managed_process

    async def delayed(*args):
        entered.set()
        await release.wait()
        return await start(*args)

    backend.start_managed_process = delayed
    await runtime.create_session(_make_spec(), context)
    session = runtime._sessions["s1"]
    pending = asyncio.create_task(
        runtime.start_managed_process("s1", BoxManagedProcessSpec(command="server"))
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        session.info.last_used_at -= dt.timedelta(days=2)
        async with runtime._lock:
            assert not await runtime._reap_expired_sessions_locked()
        assert runtime._sessions.get("s1") is session
        if cancel:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            release.set()
            await pending
            assert runtime.get_managed_process("s1")["status"] == "running"
        assert session.lease_count == 0 and runtime._capacity._starting_processes == 0
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.shutdown()


async def test_process_safe_start_and_delayed_stop_after_replacement_rpc(
    tmp_path, monkeypatch
):
    from .test_managed_turn_rpc import _rpc_client

    backend = FakeBackend(LOG, name="docker")
    runtime = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path / "box")
    ctx = _context()
    runtime.init({"backend": "docker"})
    await runtime.initialize()
    try:
        async with _rpc_client(runtime, ctx, tmp_path) as client:
            session = await client.create_session(_make_spec(), ctx)
            assert "managed_process_receipt" in client.capabilities
            guard = {"expected_session_generation": session["session_generation"]}
            spec = BoxManagedProcessSpec(command="server", process_id="mcp")
            before = await client.start_managed_process(
                "s1", spec, ctx, require_process_absent=True, **guard
            )
            proc1 = backend.last_process
            with pytest.raises(BoxManagedProcessConflictError):
                await client.start_managed_process(
                    "s1", spec, ctx, require_process_absent=True, **guard
                )
            assert proc1.returncode is None and backend.last_process is proc1
            # Legacy clients may explicitly request a restart with the same logical name.
            after = await client.start_managed_process("s1", spec, ctx, **guard)
            proc2 = backend.last_process
            assert proc2 is not proc1 and proc1.returncode is not None
            assert before.process_generation and after.process_generation
            assert before.process_generation != after.process_generation
            stale = dict(guard, expected_process_generation=before.process_generation)
            current = dict(guard, expected_process_generation=after.process_generation)
            with pytest.raises(BoxError):
                await client.stop_managed_process("s1", "mcp", ctx, **stale)
            with pytest.raises(BoxError):
                await client.get_managed_process("s1", "mcp", ctx, **stale)
            assert (
                await client.get_managed_process("s1", "mcp", ctx, **current)
            ).process_generation == after.process_generation
            with monkeypatch.context() as patch:
                patch.setattr(
                    client, "capabilities", frozenset({"managed_process_generation"})
                )
                with pytest.raises(BoxRuntimeCompatibilityError):
                    await client.stop_managed_process("s1", "mcp", ctx, **current)
            assert proc2.returncode is None
            await client.stop_managed_process("s1", "mcp", ctx, **current)
            assert proc2.returncode is not None
    finally:
        await runtime.stop_background_reaper()
        await runtime.shutdown()


async def test_cancel_after_spawn_keeps_process_discoverable_and_releases_slot(
    tmp_path,
):
    backend = FakeBackend(LOG)
    runtime = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()
    spawned = asyncio.Event()
    start = backend.start_managed_process

    async def delayed(*args):
        entered.set()
        await release.wait()
        result = await start(*args)
        spawned.set()
        return result

    backend.start_managed_process = delayed
    await runtime.create_session(_make_spec(), _context())
    pending = asyncio.create_task(
        runtime.start_managed_process("s1", BoxManagedProcessSpec(command="server"))
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        async with runtime._lock:
            release.set()
            await asyncio.wait_for(spawned.wait(), timeout=3)
            pending.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert runtime._capacity._starting_processes == 0
        assert runtime._sessions["s1"].lease_count == 0
        info = runtime.get_managed_process("s1")
        assert info["status"] == "running" and info["process_generation"]
        await runtime.stop_managed_process(
            "s1", expected_process_generation=info["process_generation"]
        )
        assert backend.last_process.returncode is not None
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.shutdown()


@pytest.mark.parametrize("cancel", [False, True])
async def test_unconfirmed_stop_preserves_live_process_and_receipt(tmp_path, cancel):
    backend = FakeBackend(LOG)
    runtime = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    await runtime.create_session(_make_spec(), _context())
    spec = BoxManagedProcessSpec(command="server")
    info = await runtime.start_managed_process("s1", spec)
    generation = info["process_generation"]
    proc = backend.last_process
    try:
        if cancel:
            signalled = asyncio.Event()
            proc.terminate.side_effect = signalled.set
            pending = asyncio.create_task(runtime.stop_managed_process("s1"))
            await asyncio.wait_for(signalled.wait(), timeout=3)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            proc.terminate.side_effect = OSError("failed to signal")
            with pytest.raises(OSError, match="failed to signal"):
                await runtime.stop_managed_process("s1")
        current = runtime.get_managed_process("s1")
        assert current["process_generation"] == generation
        assert current["status"] == "running" and current["exited_at"] is None
        with pytest.raises(BoxManagedProcessConflictError):
            await runtime.start_managed_process("s1", spec, require_process_absent=True)
        proc.terminate.side_effect = proc._terminate
        await runtime.stop_managed_process("s1", expected_process_generation=generation)
        assert proc.returncode is not None
    finally:
        proc.finish()
        await runtime.shutdown()
