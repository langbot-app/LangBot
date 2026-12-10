"""Model the lifetime of two network workspace slots and their contents."""

import asyncio
import io
import random
import zipfile
from pathlib import Path

import pytest

from langbot_plugin.box.errors import (
    BoxCapacityExceededError,
    BoxError,
    BoxSessionNotFoundError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxExecutionStatus
from .test_network_workspace import _CONTEXT, _spec, network_runtime  # noqa: F401
from .test_runtime import _wait_until


@pytest.mark.parametrize("seed", [7, 43, 3438])
async def test_session_and_outbox_transitions(network_runtime, seed):  # noqa: F811
    runtime, backend = network_runtime
    rng = random.Random(seed)
    specs = [_spec(name) for name in ("red", "green", "blue")]
    live = {}
    retired = []
    workspace_parents = set()
    owner = (_CONTEXT.instance_uuid, _CONTEXT.workspace_uuid)
    outbox = "/workspace/outbox/run/report.txt"
    for step in range(40):
        spec = rng.choice(specs)
        sid = spec.session_id
        if sid in live and rng.randrange(3) == 0:
            path, _, _ = live.pop(sid)
            await runtime.delete_session(sid)
            retired.append(path)
        elif sid not in live and len(live) == 2:
            with pytest.raises(BoxCapacityExceededError):
                await runtime.create_session(spec, _CONTEXT)
        else:
            public = await runtime.create_session(spec, _CONTEXT)
            path = Path(runtime._sessions[sid].info.host_path)
            workspace_parents.add(path.parent)
            generation = public["session_generation"]
            if sid in live:
                assert (path, generation) == live[sid][:2]
            else:
                assert path not in retired
                assert not (path / "outbox/run/report.txt").exists()
            payload = f"{sid}/{step}".encode()
            await runtime.upload_file(sid, outbox, payload, _CONTEXT)
            live[sid] = (path, generation, payload)
            result = await runtime.execute(spec, _CONTEXT)
            assert result.session_id == sid and result.exit_code == 0

        assert {entry["session_id"] for entry in runtime.get_sessions()} == live.keys()
        assert backend.started_sessions - backend.stopped_sessions == len(live)
        for session_id, (_, generation, content) in live.items():
            assert (
                await runtime.download_file(
                    session_id, outbox, _CONTEXT, expected_session_generation=generation
                )
                == content
            )
        assert runtime._workspace_reserved_sessions.get(owner, set()) == live.keys()
        assert {
            entry
            for root in workspace_parents
            if root.exists()
            for entry in root.iterdir()
        } == {state[0] for state in live.values()}
        assert all(not path.exists() for path in retired)
        assert not runtime._session_leases
        assert not runtime._active_exec_counts

    for sid, (path, _, _) in live.items():
        await runtime.delete_session(sid)
        assert not path.exists()
    assert all(
        not root.exists() or not any(root.iterdir()) for root in workspace_parents
    )
    assert backend.started_sessions == backend.stopped_sessions
    assert not runtime.get_sessions()
    assert not runtime._workspace_reserved_sessions


@pytest.mark.parametrize("outcome", ["cancel", "timeout", "exception"])
async def test_execution_race_with_queued_and_independent_session(
    network_runtime,  # noqa: F811
    outcome,
):
    runtime, backend = network_runtime
    first, other = _spec(), _spec("other")
    original = backend.exec
    entered, release = asyncio.Event(), asyncio.Event()
    queued = first.model_copy(update={"cmd": "queued"})

    async def execute(session, spec):
        if spec.cmd == "queued":
            return await original(session, spec)
        if session.session_id == first.session_id:
            entered.set()
            await release.wait()
            if outcome == "exception":
                raise RuntimeError("backend interrupted")
            result = await original(session, spec)
            return result.model_copy(update={"status": BoxExecutionStatus.TIMED_OUT})
        return await original(session, spec)

    backend.exec = execute
    active = asyncio.create_task(runtime.execute(first, _CONTEXT))
    waiting = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        path = Path(runtime._sessions[first.session_id].info.host_path)
        waiting = asyncio.create_task(runtime.execute(queued, _CONTEXT))
        await _wait_until(
            lambda: runtime._active_exec_counts.get(first.session_id) == 2
        )
        assert (
            await asyncio.wait_for(runtime.execute(other, _CONTEXT), 3)
        ).exit_code == 0
        assert not waiting.done()
        if outcome == "cancel":
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(active, 3)
        else:
            release.set()
            if outcome == "timeout":
                assert (
                    await asyncio.wait_for(active, 3)
                ).status == BoxExecutionStatus.TIMED_OUT
            else:
                with pytest.raises(RuntimeError, match="backend interrupted"):
                    await asyncio.wait_for(active, 3)
        if outcome == "exception":
            assert (await asyncio.wait_for(waiting, 3)).exit_code == 0
            await runtime.delete_session(first.session_id)
        else:
            with pytest.raises(BoxSessionNotFoundError):
                await asyncio.wait_for(waiting, 3)
            assert all(cmd != "queued" for _, cmd in backend.exec_calls)
        assert not path.exists()
        await runtime.delete_session(other.session_id)
        assert backend.started_sessions == backend.stopped_sessions == 2
        assert not runtime.get_sessions()
        assert not runtime._active_exec_counts
        assert not runtime._workspace_reserved_sessions
    finally:
        release.set()
        tasks = [t for t in (active, waiting) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_outbox_generation_and_path_validation(network_runtime, tmp_path):  # noqa: F811
    runtime, _ = network_runtime
    spec = _spec()
    public = await runtime.create_session(spec, _CONTEXT)
    sid = spec.session_id
    path = "/workspace/outbox/current/result"
    old_generation = public["session_generation"]
    await runtime.upload_file(sid, path, b"old", _CONTEXT)
    await runtime.delete_session(sid)
    new = await runtime.create_session(spec, _CONTEXT)
    assert new["session_generation"] != old_generation
    await runtime.upload_file(sid, path, b"new", _CONTEXT)
    with pytest.raises(BoxSessionNotFoundError):
        await runtime.download_file(
            sid, path, _CONTEXT, expected_session_generation=old_generation
        )

    await runtime.upload_file(
        sid, "/workspace/outbox/other/result", b"sibling", _CONTEXT
    )
    exported = await runtime.download_file(
        sid, "/workspace/outbox/current", _CONTEXT, directory_archive=True
    )
    with zipfile.ZipFile(io.BytesIO(exported)) as archive:
        assert archive.namelist() == ["result"]
        assert archive.read("result") == b"new"

    outside = tmp_path / "sentinel"
    outside.write_bytes(b"unchanged")
    workspace = Path(runtime._sessions[sid].info.host_path)
    link = workspace / "outbox/current/link"
    link.symlink_to(outside)
    for invalid in ("/workspace/outbox/../result", "/workspace/outbox/current/link"):
        with pytest.raises(BoxValidationError):
            await runtime.download_file(sid, invalid, _CONTEXT)
    assert await runtime.download_file(sid, path, _CONTEXT) == b"new"
    assert not runtime._session_leases
    await runtime.delete_session(sid)
    assert not workspace.exists()
    assert outside.read_bytes() == b"unchanged"


async def test_failed_destroy_holds_workspace_slot_until_retry(network_runtime):  # noqa: F811
    runtime, backend = network_runtime
    first = _spec("first", workspace_max_sessions=1)
    second = _spec("second", workspace_max_sessions=1)
    await runtime.create_session(first, _CONTEXT)
    workspace = Path(runtime._sessions[first.session_id].info.host_path)
    backend.stop_session.side_effect = RuntimeError("backend busy")
    with pytest.raises(BoxError, match="backend busy"):
        await runtime.delete_session(first.session_id)
    assert workspace.is_dir()
    with pytest.raises(BoxCapacityExceededError):
        await runtime.create_session(second, _CONTEXT)

    stopping, release = asyncio.Event(), asyncio.Event()

    async def stop(info):
        stopping.set()
        await release.wait()
        await backend._stop_session(info)

    backend.stop_session.side_effect = stop
    destroy = asyncio.create_task(runtime.delete_session(first.session_id))
    try:
        await asyncio.wait_for(stopping.wait(), 2)
        destroy.cancel()
        with pytest.raises(asyncio.CancelledError):
            await destroy
        with pytest.raises(BoxCapacityExceededError):
            await runtime.create_session(second, _CONTEXT)
    finally:
        release.set()
        await asyncio.gather(destroy, return_exceptions=True)
    await _wait_until(lambda: not runtime._closing_session_tasks)
    assert not workspace.exists()
    await runtime.create_session(second, _CONTEXT)
    await runtime.delete_session(second.session_id)
    assert not runtime._workspace_reserved_sessions
    assert backend.started_sessions == backend.stopped_sessions == 2
