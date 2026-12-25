"""Socket-free lifecycle fixtures shared by SDK stateful tests and Core DST."""

import asyncio
import logging
from pathlib import Path

from langbot_plugin.box.e2b_recovery import kill_confirmed
from langbot_plugin.box.errors import BoxError
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id

from .test_admission import _context, _grant
from .test_runtime import FakeBackend

LOG = logging.getLogger(__name__)


def check_slots(rt, context):
    owner = context.instance_uuid, context.workspace_uuid
    live = set(rt._sessions)
    closing = set(rt._closing_sessions)
    failed = set(rt._failed_start_workspaces)
    assert closing == rt._closing_session_tasks.keys()
    assert not live & closing and not (live | closing) & failed
    reserved = live | closing | failed | set(rt._creating_session_tasks)
    assert rt._workspace_reserved_sessions == ({owner: reserved} if reserved else {})
    assert rt._paused_session_ids <= live | closing
    occupied = rt._occupied_session_slots()
    assert 0 <= occupied <= rt.max_sessions
    assert occupied == len(reserved - rt._paused_session_ids)
    assert all(
        s.lease_count >= 0 and s.active_exec_count >= 0 for s in rt._sessions.values()
    )


def check_directories(rt):
    root = Path(rt._runtime_workspace_root()) / ".langbot-network-workspaces"
    expected = {
        Path(s.info.host_path) for s in rt._sessions.values() if s.info.host_path
    }
    expected.update(
        Path(a.owned_workspace[0]) for a in rt._failed_start_workspaces.values()
    )
    assert set(root.glob("*/*")) == expected


async def close_runtime(rt):
    await rt.stop_background_reaper()
    await rt.event_loop_monitor.stop()
    await rt.shutdown()
    assert not rt._occupied_session_slots() and not rt._workspace_reserved_sessions
    assert not rt._sessions and not rt._background_tasks
    assert not rt._failed_start_workspaces
    assert not rt._closing_sessions and not rt._creating_session_tasks
    assert not rt._managed_recovery._owners()
    check_directories(rt)


async def late_upload(rt, spec, ctx, checkpoint=None):
    """Suspend after unlocking, before the old transfer's lease finalizer."""
    sid = spec.session_id
    released, finish = asyncio.Event(), asyncio.Event()

    exits = 0

    class ExitGate(asyncio.Lock):
        async def __aexit__(self, *args):
            nonlocal exits
            await super().__aexit__(*args)
            if asyncio.current_task() is old:
                exits += 1
                if exits == 2:
                    released.set()
                    await finish.wait()
                    if checkpoint is not None:
                        await checkpoint("upload.finalize")

    previous = rt._sessions[sid]
    previous.lock = ExitGate()
    old = asyncio.create_task(rt.upload_file(sid, "/workspace/file", b"x", ctx))
    tasks = [old]
    try:
        await asyncio.wait_for(released.wait(), 3)
        assert previous.lease_count == 1
        await rt.delete_session(sid)
        await rt.create_session(spec, ctx)
        fresh = rt._sessions[sid]
        assert (
            fresh.lease_count == 0
            and fresh.info.session_generation != previous.info.session_generation
        )
        async with fresh.lock:
            new = asyncio.create_task(rt.upload_file(sid, "/workspace/new", b"y", ctx))
            tasks.append(new)
            await asyncio.sleep(0)
            assert fresh.lease_count == 1
            finish.set()
            await old
            assert fresh.lease_count == 1
        await new
        assert fresh.lease_count == 0
        return fresh.info.session_generation
    finally:
        finish.set()
        await asyncio.gather(*tasks, return_exceptions=True)


class MemoryE2B(FakeBackend):
    uses_remote_workspace = True
    supports_managed_remote_lifecycle = True
    requires_connection_config_match_on_reuse = True
    strict_readiness_checks = ("available",)
    connection_config = None

    def __init__(self):
        super().__init__(LOG, name="e2b")
        self.rows = {}
        self.lose_pause = self.reject_kill = False
        self.stop_session.side_effect = self.stop

    def recovery_connection(self):
        return {}

    async def start_managed_session(self, spec, owner):
        info = await self.start_session(spec)
        self.owner = owner
        return info

    async def owned_ids(self, record, *, remove: bool = False):
        assert record.owner == self.owner
        if remove and record.sandbox is not None:
            if not await kill_confirmed(self, record.sandbox):
                raise BoxError("Unconfirmed kill")
        return set(self.rows)

    async def start_session(self, spec):
        info = await super().start_session(spec)
        self.rows[info.backend_session_id] = "running"
        return info

    async def pause_managed_session(self, info):
        assert self.rows[info.backend_session_id] == "running"
        self.rows[info.backend_session_id] = "paused"
        if self.lose_pause:
            raise BoxError("Lost pause acknowledgement")

    async def resume_managed_session(self, info):
        assert info.backend_session_id in self.rows
        self.rows[info.backend_session_id] = "running"

    async def exec(self, session, spec):
        assert self.rows[session.backend_session_id] == "running"
        return await super().exec(session, spec)

    async def kill(self, sandbox_id):
        if self.reject_kill:
            return False
        del self.rows[sandbox_id]
        return True

    async def get_info(self, sandbox_id):
        return self.rows[sandbox_id]

    async def stop(self, info):
        if not await kill_confirmed(self, info.backend_session_id):
            raise BoxError("Unconfirmed kill")
        await self._stop_session(info)


async def managed_runtime(root):
    backend = MemoryE2B()
    rt = BoxRuntime(LOG, backends=[backend], data_dir=root, max_sessions=1)
    rt._managed_recovery._owned_ids = backend.owned_ids
    rt._providers.allows_workspace_connection = lambda _profile, _cfg: True

    async def _ready(*, force: bool = False):
        return {"mode": "grant_enforced", "ready": True}

    rt.get_readiness = _ready
    rt.init(
        {
            "backend": "opensandbox",
            "admission": {
                "required": True,
                "required_backend": "opensandbox",
                "workspace_backends": ["e2b"],
                "workspace_e2b_allowed_hosts": ["*.e2b.app"],
                "read_only_rootfs": False,
            },
            "managed_turn_idle_sec": 0,
        }
    )
    await rt.initialize()
    ctx = _context()
    await rt.upsert_sandbox_admission_grant(_grant(ctx))
    spec = BoxSpec(
        session_id=namespace_session_id(ctx, "global"),
        backend="e2b",
        credential_source="workspace",
        cmd="true",
    )
    return rt, backend, ctx, spec


async def wait_for_pause(rt, sid):
    async def drain():
        while rt._sessions[sid].pause_timer is not None or rt._background_tasks:
            await asyncio.sleep(0)

    await asyncio.wait_for(drain(), 3)


def inline_io(loop):
    """Keep small fixture filesystem jobs on the deterministic test loop."""
    from unittest.mock import patch

    def submit(executor, fn, *args):
        assert executor is None
        result = loop.create_future()
        try:
            result.set_result(fn(*args))
        except Exception as exc:
            result.set_exception(exc)
        return result

    return patch.object(loop, "run_in_executor", submit)
