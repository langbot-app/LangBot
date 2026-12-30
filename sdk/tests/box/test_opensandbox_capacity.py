"""Managed OpenSandbox retains memory and releases running capacity on pause."""

import asyncio
import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from opensandbox import Sandbox

from langbot_plugin.box.errors import BoxError, BoxQueueTimeoutError
from langbot_plugin.box.runtime import BoxRuntime

from . import test_opensandbox_managed
from .test_admission import _context, _grant
from .test_managed_e2b_recovery import _stop
from .test_opensandbox_managed import LOG, POLICY, allocation, info

account = test_opensandbox_managed.account


async def wait_until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=5)


@pytest.fixture
async def cloud(account, tmp_path, monkeypatch, request):
    live = {}
    opened = []
    monkeypatch.setattr(account, "is_available", AsyncMock(return_value=True))
    monkeypatch.setattr(account, "_python", AsyncMock())
    runtime = BoxRuntime(LOG, backends=[account], data_dir=tmp_path)
    runtime.init(POLICY | {"limits": {"max_units": 4, **getattr(request, "param", {})}})
    await runtime.initialize()

    async def create(*args, metadata, **kwargs):
        row = info()
        row.id = str(len(opened))
        row.metadata = metadata
        sandbox = AsyncMock()
        sandbox.id = row.id
        sandbox.get_info.return_value = row
        sandbox.get_metrics.return_value = SimpleNamespace(
            cpu_count=1, memory_total_in_mib=1024
        )
        sandbox.get_egress_policy.return_value = kwargs["network_policy"]
        sandbox.pause.side_effect = lambda: setattr(row.status, "state", "Paused")
        sandbox.kill.side_effect = lambda: live.pop(row.id)
        live[row.id] = sandbox
        opened.append(sandbox)
        return sandbox

    async def resume(sid, **kwargs):
        sandbox = live[sid]
        sandbox.get_info.return_value.status.state = "Running"
        return sandbox

    async def owned_ids(record, **kwargs):
        return {record.sandbox} if record.sandbox in live else set()

    monkeypatch.setattr(Sandbox, "create", create)
    monkeypatch.setattr(Sandbox, "resume", resume)
    monkeypatch.setattr(runtime._managed_recovery, "_owned_ids", owned_ids)
    contexts = [_context(workspace=f"ws-{i}") for i in range(4)]
    for ctx in contexts:
        await runtime.upsert_sandbox_admission_grant(
            _grant(ctx).model_copy(update={"max_units": 2})
        )
    spec = allocation(account)

    async def acquire(i=0, **update):
        return await runtime.create_session(spec.model_copy(update=update), contexts[i])

    async def finish(row, i=0):
        assert await runtime.finish_managed_turn(
            row["session_id"],
            row["session_generation"],
            spec.managed_turn_id,
            contexts[i],
        )

    async def pause(i=0, **update):
        row = await acquire(i, **update)
        sid = row["session_id"]
        session = runtime._sessions[sid]
        await finish(row, i)
        # Pause is published before the outer session lock is released.
        # A one-shot expiry sweep skips the session while that lock is held.
        await wait_until(
            lambda: sid in runtime._paused_session_ids and not session.lock.locked()
        )
        return row

    try:
        yield SimpleNamespace(
            runtime=runtime,
            acquire=acquire,
            finish=finish,
            pause=pause,
            live=live,
            opened=opened,
            contexts=contexts,
            backend=account,
            spec=spec,
        )
    finally:
        await _stop(runtime)


async def test_readiness_rejects_public_sandbox_missing_deny_rules(cloud, monkeypatch):
    from langbot_plugin.box.models import BoxNetworkMode

    monkeypatch.setenv("LANGBOT_OPENSANDBOX_NODE_IPS", "8.8.4.4")
    monkeypatch.setattr(
        cloud.runtime,
        "_admission_policy",
        cloud.runtime.admission_policy.model_copy(
            update={"assistant_public_network": True}
        ),
    )
    row = await cloud.acquire(
        session_id="assistant", network=BoxNetworkMode.ON, managed_assistant=True
    )
    assert row["network"] == "on"
    assert cloud.runtime._units_used() == 2
    assert (await cloud.runtime.get_readiness(force=True))["ready"]
    (sandbox,) = cloud.opened
    sandbox.get_egress_policy.return_value = SimpleNamespace(
        default_action="allow", egress=[]
    )
    readiness = await cloud.runtime.get_readiness(force=True)
    assert (
        not readiness["ready"] and not readiness["checks"]["assistant_public_network"]
    )


@pytest.mark.parametrize("cloud", [{"max_units": 2}], indirect=True)
async def test_ack_is_not_paused_and_resume_reuses_retained_units(cloud):
    runtime = cloud.runtime
    first = await cloud.acquire()
    sandbox = cloud.opened[0]
    state = sandbox.get_info.return_value.status
    sandbox.pause.side_effect = lambda: setattr(state, "state", "Pausing")
    await cloud.finish(first)
    await wait_until(lambda: state.state == "Pausing")
    assert runtime._occupied_session_slots() == 1
    assert not runtime._paused_session_ids
    state.state = "Paused"
    await wait_until(lambda: runtime._occupied_session_slots() == 0)
    assert runtime._units_used() == 2
    assert (await runtime.get_runtime_facts())["sessions"]["platform_units_used"] == 2
    before = runtime.peek_usage_records()
    await runtime.emit_active_usage_checkpoints(now=1e10)
    assert runtime.peek_usage_records() == before
    runtime.queue_timeout = 0.2
    second = await cloud.acquire()
    assert first["backend_session_id"] == second["backend_session_id"]
    assert runtime._units_used() == 2 and len(cloud.opened) == 1
    assert runtime._occupied_session_slots() == 1


async def test_oldest_paused_evicted_only_after_confirmed_cleanup(cloud):
    runtime = cloud.runtime
    assert runtime.opensandbox_pause_ttl_sec == 120
    a = await cloud.pause()
    b = await cloud.pause(1)
    old = cloud.opened[0]
    stop = old.kill.side_effect
    release = asyncio.Event()

    async def delayed_delete():
        await release.wait()
        stop()

    old.kill.side_effect = delayed_delete
    waiting = asyncio.create_task(cloud.acquire(2))
    try:
        await wait_until(lambda: old.kill.await_count == 1)
        assert runtime._units_used() == 4 and len(cloud.opened) == 2
        assert not waiting.done()
    finally:
        release.set()
    await asyncio.wait_for(waiting, timeout=5)
    assert a["backend_session_id"] not in cloud.live
    assert b["backend_session_id"] in cloud.live
    assert len(cloud.live) == 2 and runtime._units_used() == 4


@pytest.mark.parametrize("cloud", [{"max_units": 2}], indirect=True)
async def test_retained_turn_and_pending_create_cannot_be_evicted(cloud, monkeypatch):
    runtime = cloud.runtime
    runtime.queue_timeout = 0.2
    release = asyncio.Event()
    start = cloud.backend.start_managed_session

    async def delayed_start(spec, owner):
        await release.wait()
        return await start(spec, owner)

    monkeypatch.setattr(cloud.backend, "start_managed_session", delayed_start)
    waiting = asyncio.create_task(cloud.acquire())
    try:
        await wait_until(lambda: runtime._units_used() == 2)
        with pytest.raises(BoxQueueTimeoutError):
            await cloud.acquire(1)
        assert not cloud.opened
    finally:
        release.set()
    a = await waiting
    await cloud.finish(a)
    await wait_until(lambda: runtime._occupied_session_slots() == 0)
    assert await runtime.retain_managed_turn(
        a["session_id"], a["session_generation"], "b" * 32, cloud.contexts[0]
    )
    with pytest.raises(BoxQueueTimeoutError):
        await cloud.acquire(1)
    assert a["backend_session_id"] in cloud.live


@pytest.mark.parametrize("cloud", [{"opensandbox_pause_ttl_sec": 1}], indirect=True)
async def test_retention_reaper_cleans_up_without_new_requests(cloud):
    await cloud.pause()
    first = cloud.runtime.peek_usage_records()
    await wait_until(lambda: cloud.runtime._units_used() == 0)
    assert not cloud.live and cloud.runtime.peek_usage_records() == first


@pytest.mark.parametrize("cloud", [{"opensandbox_pause_ttl_sec": 1800}], indirect=True)
async def test_paused_files_outlive_runtime_idle_ttl(cloud):
    runtime = cloud.runtime
    assert runtime.session_ttl_sec == 300
    a = await cloud.pause()
    sandbox = cloud.opened[0]
    # The provider lease is extended before pausing so it covers the retention.
    (lease,) = sandbox.renew.await_args.args
    assert lease >= dt.timedelta(seconds=1800)
    assert sandbox.renew.await_count >= 1
    session = runtime._sessions[a["session_id"]]
    session.info.last_used_at -= dt.timedelta(seconds=1200)
    async with runtime._lock:
        tasks = await runtime._reap_expired_sessions_locked()
    await asyncio.gather(*tasks)
    assert a["backend_session_id"] in cloud.live
    session.paused_at -= 1801
    async with runtime._lock:
        tasks = await runtime._reap_expired_sessions_locked()
    await asyncio.gather(*tasks)
    assert not cloud.live and not runtime._units_used()


async def test_existing_shorter_idle_ttl_wins(cloud):
    a = await cloud.pause(idle_ttl_sec=20)
    runtime = cloud.runtime
    session = runtime._sessions[a["session_id"]]
    session.info.last_used_at -= dt.timedelta(seconds=21)
    async with runtime._lock:
        tasks = await runtime._reap_expired_sessions_locked()
    await asyncio.gather(*tasks)
    assert not cloud.live and not runtime._units_used()


@pytest.mark.parametrize("cloud", [{"max_units": 2}], indirect=True)
async def test_retained_resume_cannot_deadlock_behind_waiting_create(cloud):
    runtime = cloud.runtime
    runtime.queue_timeout = 1
    a = await cloud.pause()
    assert await runtime.retain_managed_turn(
        a["session_id"], a["session_generation"], "b" * 32, cloud.contexts[0]
    )
    waiting = asyncio.create_task(cloud.acquire(1))
    try:
        await wait_until(lambda: runtime._global_queue.facts()["length"] == 1)
        resumed = await cloud.acquire()
        assert resumed["backend_session_id"] == a["backend_session_id"]
        assert not waiting.done()
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.parametrize("cloud", [{"opensandbox_pause_ttl_sec": 0}], indirect=True)
async def test_zero_retention_retires_instead_of_freezing(cloud):
    await cloud.finish(await cloud.acquire())
    await wait_until(lambda: cloud.runtime._units_used() == 0)
    cloud.opened[0].pause.assert_not_awaited()
    assert not cloud.live


@pytest.mark.parametrize("failure", ["pause", "resume", "ownership"])
async def test_ambiguous_transition_is_retired(cloud, failure, monkeypatch):
    if failure == "resume":
        await cloud.pause()
        monkeypatch.setattr(Sandbox, "resume", AsyncMock(side_effect=TimeoutError))
        with pytest.raises(BoxError):
            await cloud.acquire()
    else:
        row = await cloud.acquire()
        sandbox = cloud.opened[0]
        if failure == "ownership":
            sandbox.pause.side_effect = (
                lambda: sandbox.get_info.return_value.metadata.clear()
            )
        else:
            sandbox.pause.side_effect = TimeoutError
        await cloud.finish(row)
    await wait_until(lambda: cloud.runtime._units_used() == 0)
    assert not cloud.live and not cloud.runtime._paused_session_ids


async def test_uncertain_start_reserves_units_until_journal_cleanup(cloud, monkeypatch):
    runtime = cloud.runtime
    recovery = runtime._managed_recovery
    runtime.queue_timeout = 0.2
    with monkeypatch.context() as patches:
        patches.setattr(Sandbox, "create", AsyncMock(side_effect=TimeoutError))
        with pytest.raises(BoxError):
            await cloud.acquire()
    assert recovery.pending_opensandbox_units == 2
    await cloud.acquire(1)
    with pytest.raises(BoxQueueTimeoutError):
        await cloud.acquire(2)
    assert runtime._units_used() == 4 and len(cloud.opened) == 1
    await recovery.forget(next(iter(recovery._pending)))
    await cloud.acquire(2)
    assert runtime._units_used() == 4 and len(cloud.opened) == 2


@pytest.mark.parametrize("limit", [-1, True, 3601])
def test_invalid_retention_rejected(tmp_path, limit):
    runtime = BoxRuntime(LOG, backends=[], data_dir=tmp_path)
    with pytest.raises(ValueError, match="opensandbox_pause_ttl_sec"):
        runtime.init(POLICY | {"limits": {"opensandbox_pause_ttl_sec": limit}})


def test_core_init_cannot_replace_operator_limits(tmp_path, monkeypatch):
    local = {"max_sessions": 2, "max_units": 4, "opensandbox_pause_ttl_sec": 60}
    monkeypatch.setenv("LANGBOT_BOX_CONFIG", json.dumps(POLICY | {"limits": local}))
    runtime = BoxRuntime(LOG, backends=[], data_dir=tmp_path)
    for limits in (
        {"max_sessions": 64},
        {key: value * 2 for key, value in local.items()},
    ):
        runtime.init({"limits": limits})
        assert runtime.max_sessions == 2
        assert runtime.max_units == 4
        assert runtime.opensandbox_pause_ttl_sec == 60
    runtime.init({"limits": {"max_units": 2, "opensandbox_pause_ttl_sec": 0}})
    assert runtime.max_units == 2
    assert runtime.opensandbox_pause_ttl_sec == 0


async def test_restored_receipt_blocks_new_allocations_until_verified(
    cloud, monkeypatch
):
    runtime = cloud.runtime
    recovery = runtime._managed_recovery
    monkeypatch.setattr(recovery, "_owners", lambda: {"owner": "unknown-scope"})
    monkeypatch.setattr(recovery, "retry", lambda: None)
    await recovery.restore()
    runtime.queue_timeout = 0.2
    with pytest.raises(BoxQueueTimeoutError):
        await cloud.acquire()
    assert not cloud.opened
    await recovery.forget("owner")
    await cloud.acquire()
    assert len(cloud.opened) == 1
