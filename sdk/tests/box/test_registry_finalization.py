"""Cancellation arriving after provider I/O cannot orphan a registry entry."""

import asyncio
import logging

import pytest

from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id
from .test_admission import _context
from .test_runtime import FakeBackend, _make_spec


@pytest.mark.parametrize(
    "operation", ["probe", "execute", "file", "start", "start_failure", "stop"]
)
async def test_cancel_at_registry_finalization(tmp_path, monkeypatch, operation):
    backend = FakeBackend(logging.getLogger(__name__))
    rt = BoxRuntime(logging.getLogger(__name__), backends=[backend], data_dir=tmp_path)
    ctx = _context()
    sid = namespace_session_id(ctx, "s1")
    spec = _make_spec(sid)
    finishing = asyncio.Event()
    waiting = asyncio.Event()
    acquire = rt._lock.acquire

    async def contended():
        # The real lock is held by the test until both cancellations arrive.
        if finishing.is_set() and not waiting.is_set():
            await acquire()
            waiting.set()
        return await acquire()

    monkeypatch.setattr(rt._lock, "acquire", contended)
    if operation not in ("start", "start_failure"):
        await rt.create_session(spec, ctx)
        session = rt._sessions[sid]

    if operation in ("start", "start_failure"):
        if operation == "start_failure":
            backend.stop_session.side_effect = RuntimeError("stop pending")
        publish = rt._registry.publish

        def after_publish(*args, **kwargs):
            publish(*args, **kwargs)
            finishing.set()

        monkeypatch.setattr(rt._registry, "publish", after_publish)
        task = asyncio.create_task(rt.execute(spec, ctx))
    elif operation == "stop":

        async def stop(info):
            await backend._stop_session(info)
            finishing.set()

        backend.stop_session.side_effect = stop
        async with rt._lock:
            task = rt._drop_session_locked(sid)
    else:
        if operation == "probe":

            async def alive(info):
                finishing.set()
                return True

            session.liveness_checked_at = None
            backend.is_session_alive.side_effect = alive
            call = rt.create_session(spec, ctx)
        elif operation == "file":

            async def download(*args):
                finishing.set()
                return b"result"

            monkeypatch.setattr(backend, "download_file", download)
            call = rt.download_file(sid, "/workspace/file", ctx)
        else:
            execute = backend.exec

            async def command(*args):
                result = await execute(*args)
                finishing.set()
                return result

            monkeypatch.setattr(backend, "exec", command)
            call = rt.execute(spec, ctx)
        task = asyncio.create_task(call)

    try:
        await asyncio.wait_for(waiting.wait(), 3)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
    finally:
        if waiting.is_set():
            rt._lock.release()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert not rt._registry.creating
    assert not rt._registry.cleanups
    if operation == "start_failure":
        assert rt._sessions[sid].closing
        assert (await rt.get_capacity(ctx))["used"] == 1
        assert not rt._sessions[sid].active_exec_count
        backend.stop_session.side_effect = backend._stop_session
        await rt.delete_session(sid)
        assert (await rt.get_capacity(ctx))["used"] == 0
    elif operation in ("start", "stop"):
        assert not rt._sessions
        assert backend.stopped_sessions == 1
        assert (await rt.get_capacity(ctx))["used"] == 0
    else:
        assert rt._sessions.get(sid) is session
        assert session.active_exec_count == session.lease_count == 0
        assert backend.stopped_sessions == 0
    await asyncio.wait_for(rt.shutdown(), 3)
