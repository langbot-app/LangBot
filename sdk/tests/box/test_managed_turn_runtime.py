"""Managed global E2B: a turn can suspend compute, but never retires the VM."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import e2b
import pytest

from langbot_plugin.box.e2b_backend import E2BSandboxBackend
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxCapacityExceededError,
    BoxError,
    BoxQueueTimeoutError,
)
from langbot_plugin.box.models import (
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxSpec,
    E2BConnectionConfig,
    SandboxAdmissionRevocation,
)
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id

from . import test_opensandbox_capacity
from .test_opensandbox_capacity import wait_until

from .test_admission import _context, _grant
from .test_managed_e2b_recovery import _LOG, _Provider, _cloud_config, _stop

platform_cloud = test_opensandbox_capacity.cloud
account = test_opensandbox_capacity.account

FIRST = "a" * 32
SECOND = "b" * 32
NEXT = "c" * 32
FILE = "/workspace/report.txt"


@pytest.fixture
async def cloud(tmp_path, monkeypatch, request):
    provider = _Provider(monkeypatch)
    backend = E2BSandboxBackend(_LOG)
    runtime = BoxRuntime(_LOG, backends=[backend], data_dir=tmp_path, max_sessions=1)
    config = _cloud_config()
    runtime.get_readiness = AsyncMock(
        return_value={"mode": "grant_enforced", "ready": True}
    )
    delay = getattr(request, "param", 0)
    if delay is not None:
        config["managed_turn_idle_sec"] = delay
    runtime.init(config)
    await runtime.initialize()
    ctx = _context()
    sid = namespace_session_id(ctx, "global")
    spec = BoxSpec(
        session_id=sid,
        backend="e2b",
        managed_turn_id=FIRST,
        credential_source="workspace",
        e2b_config=E2BConnectionConfig(api_key="workspace-test-key"),
    )
    files = {}

    async def pause(info):
        provider.rows[info.backend_session_id].state = e2b.SandboxState.PAUSED

    async def resume(info):
        provider.rows[info.backend_session_id].state = e2b.SandboxState.RUNNING

    def running_vm(info):
        vm = info.backend_session_id
        assert provider.rows[vm].state == e2b.SandboxState.RUNNING
        return vm

    async def upload(info, path, content, max_bytes):
        files[running_vm(info), path] = content

    async def download(info, path, max_bytes):
        return files[running_vm(info), path]

    async def execute(info, request):
        return BoxExecutionResult(
            session_id=info.session_id,
            backend_name="e2b",
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout=running_vm(info),
            duration_ms=1,
        )

    for name, method in (
        ("pause_managed_session", pause),
        ("resume_managed_session", resume),
        ("upload_file", upload),
        ("download_file", download),
        ("exec", execute),
    ):
        monkeypatch.setattr(E2BSandboxBackend, name, AsyncMock(side_effect=method))
    try:
        await runtime.upsert_sandbox_admission_grant(_grant(ctx))
        yield SimpleNamespace(
            runtime=runtime,
            ctx=ctx,
            sid=sid,
            spec=spec,
            provider=provider,
            pause=backend.pause_managed_session,
            resume=backend.resume_managed_session,
            execute=backend.exec,
            download=backend.download_file,
        )
    finally:
        await _stop(runtime)


async def _open(cloud):
    row = await cloud.runtime.create_session(cloud.spec, cloud.ctx)
    assert row["managed_turn_tracked"] and row["managed_turn_supported"]
    assert row["backend_session_id"] == cloud.provider.created[0].sandbox_id
    return row["session_generation"]


async def _finish(cloud, generation, turn=FIRST):
    return await cloud.runtime.finish_managed_turn(
        cloud.sid, generation, turn, cloud.ctx
    )


async def _retain(cloud, generation, turn=SECOND):
    return await cloud.runtime.retain_managed_turn(
        cloud.sid, generation, turn, cloud.ctx
    )


async def _wait_paused(cloud):
    async def poll():
        while cloud.runtime.get_session(cloud.sid)["status"] != "paused":
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=5)
    assert (await cloud.runtime.get_capacity(cloud.ctx))["used"] == 0


async def _revoke(runtime, ctx):
    await runtime.revoke_sandbox_admission_grant(
        SandboxAdmissionRevocation(
            instance_uuid=ctx.instance_uuid,
            workspace_uuid=ctx.workspace_uuid,
            entitlement_revision=2,
        )
    )


async def test_holders_and_generation_fence_share_a_single_global_session(cloud):
    generation = await _open(cloud)
    assert "managed_turn_release" in (await cloud.runtime.get_status())["features"]
    again = await cloud.runtime.create_session(
        cloud.spec.model_copy(update={"managed_turn_id": SECOND}), cloud.ctx
    )
    assert again["managed_turn_tracked"] and again["session_generation"] == generation
    assert await _retain(cloud, generation, SECOND)
    assert not await _finish(cloud, "old-generation", SECOND)
    assert not await _retain(cloud, "old-generation")
    assert not await _finish(cloud, generation, NEXT)
    assert await _finish(cloud, generation)
    assert not await _finish(cloud, generation)
    await asyncio.sleep(0)
    cloud.pause.assert_not_awaited()
    assert await _finish(cloud, generation, SECOND)
    await _wait_paused(cloud)
    assert cloud.runtime.peek_usage_records() == []
    cloud.pause.assert_awaited_once()
    assert len(cloud.provider.created) == 1
    (item,) = cloud.runtime.get_sessions_for_workspace(cloud.ctx)
    assert item["managed_turn_supported"] and item["status"] == "paused"
    assert item["session_generation"] == generation
    assert (await cloud.runtime.get_capacity(cloud.ctx))["remaining"] == 1


@pytest.mark.parametrize("cloud", [None], indirect=True)
async def test_default_grace_can_be_cancelled_by_a_new_holder(cloud):
    generation = await _open(cloud)
    assert await _finish(cloud, generation)
    await asyncio.sleep(0)
    cloud.pause.assert_not_awaited()
    assert await _retain(cloud, generation)
    await asyncio.sleep(2.1)
    cloud.pause.assert_not_awaited()
    assert (await cloud.runtime.get_capacity(cloud.ctx))["used"] == 1
    assert await _finish(cloud, generation, SECOND)
    await _wait_paused(cloud)
    cloud.pause.assert_awaited_once()


@pytest.mark.parametrize("cloud", [-1], indirect=True)
async def test_disabled_runtime_advertises_no_managed_release(cloud):
    assert "managed_turn_release" not in (await cloud.runtime.get_status())["features"]
    row = await cloud.runtime.create_session(cloud.spec, cloud.ctx)
    assert not row.get("managed_turn_tracked") and not row.get("managed_turn_supported")
    assert not await _finish(cloud, row["session_generation"])
    cloud.pause.assert_not_awaited()


@pytest.mark.parametrize("legacy_first", [True, False])
async def test_legacy_acquire_prevents_suspension_until_the_session_is_replaced(
    cloud, legacy_first
):
    older = cloud.spec.model_copy(update={"managed_turn_id": None})
    first, second = (older, cloud.spec) if legacy_first else (cloud.spec, older)
    row = await cloud.runtime.create_session(first, cloud.ctx)
    generation = row["session_generation"]
    same = await cloud.runtime.create_session(second, cloud.ctx)
    assert same["session_generation"] == generation
    assert not same.get("managed_turn_supported")
    assert not await _retain(cloud, generation)
    await _finish(cloud, generation)
    await asyncio.sleep(0)
    cloud.pause.assert_not_awaited()
    assert (await cloud.runtime.get_capacity(cloud.ctx))["used"] == 1


async def test_paused_inspection_and_retain_are_passive_file_access_resumes_once(cloud):
    runtime, ctx = cloud.runtime, cloud.ctx
    generation = await _open(cloud)
    await runtime.upload_file(
        cloud.sid, FILE, b"first", ctx, expected_session_generation=generation
    )
    assert await _finish(cloud, generation)
    await _wait_paused(cloud)
    assert await _retain(cloud, generation)
    usage = (await runtime.get_storage_analysis(ctx))["workspace_usage"]
    assert usage["temporary"]["unmeasured_sessions"] == 1
    await runtime.get_status()
    cloud.execute.assert_not_awaited()
    cloud.resume.assert_not_awaited()
    assert runtime.get_session(cloud.sid)["status"] == "paused"
    assert not await _finish(cloud, generation, FIRST)
    downloaded = await asyncio.gather(
        *(
            runtime.download_file(
                cloud.sid, FILE, ctx, expected_session_generation=generation
            )
            for _ in range(2)
        )
    )
    assert downloaded == [b"first", b"first"]
    cloud.resume.assert_awaited_once()
    assert runtime.get_session(cloud.sid)["session_generation"] == generation
    assert len(cloud.provider.created) == 1
    assert (await runtime.get_capacity(ctx))["used"] == 1


async def test_paused_exec_reuses_the_original_provider_and_generation(cloud):
    generation = await _open(cloud)
    assert await _finish(cloud, generation)
    await _wait_paused(cloud)
    assert await _retain(cloud, generation)
    command = cloud.spec.model_copy(
        update={
            "cmd": "pwd",
            "managed_turn_id": None,
            "expected_session_generation": generation,
        }
    )
    result = await cloud.runtime.execute(command, cloud.ctx)
    assert result.ok and result.stdout == cloud.provider.created[0].sandbox_id
    cloud.resume.assert_awaited_once()
    assert len(cloud.provider.created) == 1
    assert await _finish(cloud, generation, SECOND)
    await _wait_paused(cloud)


@pytest.mark.parametrize("cause", ["revoke", "expiry", "delete"])
async def test_paused_resource_is_destroyed_on_authority_loss_or_explicit_delete(
    cloud, cause
):
    runtime, ctx = cloud.runtime, cloud.ctx
    generation = await _open(cloud)
    assert await _finish(cloud, generation)
    await _wait_paused(cloud)
    if cause == "revoke":
        await _revoke(runtime, ctx)
    elif cause == "expiry":
        future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
        async with runtime._lock:
            jobs = runtime._reap_expired_admissions_locked(future)
        await asyncio.gather(*jobs)
    else:
        await runtime.delete_session(cloud.sid)
    assert not cloud.provider.rows and not runtime.get_sessions_for_workspace(ctx)
    assert [vm for op, vm, _ in cloud.provider.calls if op == "kill"] == [
        cloud.provider.created[0].sandbox_id
    ]
    cloud.resume.assert_not_awaited()
    if cause != "delete":
        with pytest.raises(BoxAdmissionError):
            await runtime.download_file(
                cloud.sid, FILE, ctx, expected_session_generation=generation
            )


async def test_pause_does_not_free_capacity_until_confirmed(cloud):
    generation = await _open(cloud)
    entered, release = asyncio.Event(), asyncio.Event()
    pause = cloud.pause.side_effect

    async def block(info):
        entered.set()
        await release.wait()
        await pause(info)

    cloud.pause.side_effect = block
    try:
        assert await _finish(cloud, generation)
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert (await cloud.runtime.get_capacity(cloud.ctx))["used"] == 1
        assert cloud.runtime.get_session(cloud.sid)["status"] != "paused"
    finally:
        release.set()
    await _wait_paused(cloud)


async def test_competing_workspace_must_not_wake_into_an_occupied_slot(cloud):
    runtime = cloud.runtime
    generation = await _open(cloud)
    assert await _finish(cloud, generation)
    await _wait_paused(cloud)
    peer = _context(workspace="workspace-b")
    await runtime.upsert_sandbox_admission_grant(_grant(peer))
    await runtime.create_session(
        cloud.spec.model_copy(update={"managed_turn_id": SECOND}), peer
    )
    assert (await runtime.get_capacity(cloud.ctx))["remaining"] == 0
    runtime.queue_timeout = 0.1
    with pytest.raises(BoxQueueTimeoutError):
        await runtime.download_file(
            cloud.sid, FILE, cloud.ctx, expected_session_generation=generation
        )
    cloud.resume.assert_not_awaited()
    assert len(cloud.provider.rows) == 2
    assert runtime._global_queue.facts()["timeout"] == 1
    await _revoke(runtime, peer)
    assert (await runtime.get_capacity(cloud.ctx))["remaining"] == 1
    await runtime.upload_file(
        cloud.sid, FILE, b"second", cloud.ctx, expected_session_generation=generation
    )
    cloud.resume.assert_awaited_once()
    assert len(cloud.provider.created) == 2


async def test_lost_resume_ack_keeps_capacity_reserved_and_does_not_recreate(cloud):
    generation = await _open(cloud)
    assert await _finish(cloud, generation)
    await _wait_paused(cloud)
    resume = cloud.resume.side_effect

    async def lost(info):
        await resume(info)
        raise BoxError("acknowledgement lost")

    cloud.resume.side_effect = lost
    with pytest.raises(BoxError):
        await cloud.runtime.download_file(
            cloud.sid, FILE, cloud.ctx, expected_session_generation=generation
        )
    cloud.download.assert_not_awaited()
    assert (await cloud.runtime.get_capacity(cloud.ctx))["used"] == 1
    assert len(cloud.provider.created) == 1
    assert cloud.runtime.get_session(cloud.sid)["session_generation"] == generation


@pytest.mark.parametrize("operation", ["read", "exec"])
async def test_release_waits_for_inflight_guest_work(cloud, operation):
    generation = await _open(cloud)
    runtime = cloud.runtime
    entered, proceed = asyncio.Event(), asyncio.Event()
    await runtime.upload_file(
        cloud.sid, FILE, b"kept", cloud.ctx, expected_session_generation=generation
    )
    target = cloud.download if operation == "read" else cloud.execute
    original = target.side_effect

    async def hold(*args, **kwargs):
        entered.set()
        await proceed.wait()
        return await original(*args, **kwargs)

    target.side_effect = hold
    if operation == "read":
        work = runtime.download_file(
            cloud.sid, FILE, cloud.ctx, expected_session_generation=generation
        )
    else:
        command = cloud.spec.model_copy(
            update={
                "cmd": "pwd",
                "managed_turn_id": None,
                "expected_session_generation": generation,
            }
        )
        work = runtime.execute(command, cloud.ctx)
    task = asyncio.create_task(work)
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert await _finish(cloud, generation)
        assert (await runtime.get_capacity(cloud.ctx))["used"] == 1
        cloud.pause.assert_not_awaited()
    finally:
        proceed.set()
        result = await asyncio.wait_for(task, timeout=3)
    if operation == "read":
        assert result == b"kept"
    else:
        assert result.ok
    await _wait_paused(cloud)
    cloud.pause.assert_awaited_once()


async def test_lost_pause_ack_is_charged_and_verified_before_next_io(cloud):
    generation = await _open(cloud)
    actual_pause = cloud.pause.side_effect
    called = asyncio.Event()

    async def lose_reply(info):
        await actual_pause(info)
        called.set()
        raise BoxError("lost response")

    cloud.pause.side_effect = lose_reply
    assert await _finish(cloud, generation)
    await asyncio.wait_for(called.wait(), timeout=2)
    assert (await cloud.runtime.get_capacity(cloud.ctx))["used"] == 1
    assert await _retain(cloud, generation)
    await cloud.runtime.upload_file(
        cloud.sid, FILE, b"seen", cloud.ctx, expected_session_generation=generation
    )
    cloud.resume.assert_awaited_once()
    assert len(cloud.provider.created) == 1


@pytest.mark.parametrize("revoke", [False, True], ids=["peer-acquire", "revoke"])
async def test_inflight_resume_reserves_capacity_and_rechecks_authority(cloud, revoke):
    runtime, ctx = cloud.runtime, cloud.ctx
    generation = await _open(cloud)
    await runtime.upload_file(
        cloud.sid, FILE, b"kept", ctx, expected_session_generation=generation
    )
    assert await _finish(cloud, generation)
    await _wait_paused(cloud)
    assert await _retain(cloud, generation)
    peer = _context(workspace="other")
    await runtime.upsert_sandbox_admission_grant(_grant(peer))
    entered, proceed = asyncio.Event(), asyncio.Event()
    original = cloud.resume.side_effect

    async def resume(info):
        entered.set()
        await proceed.wait()
        await original(info)

    cloud.resume.side_effect = resume
    read = asyncio.create_task(
        runtime.download_file(
            cloud.sid, FILE, ctx, expected_session_generation=generation
        )
    )
    revoking = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert (await asyncio.wait_for(runtime.get_capacity(ctx), timeout=2))[
            "used"
        ] == 1
        if revoke:
            revoking = asyncio.create_task(_revoke(runtime, ctx))

            async def wait_for_fence():
                while runtime.get_sessions_for_workspace(ctx):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_fence(), timeout=2)
        else:
            with pytest.raises(BoxCapacityExceededError):
                runtime.queue_timeout = 0.15
                await asyncio.wait_for(
                    runtime.create_session(cloud.spec, peer), timeout=2
                )
        assert not read.done()
        cloud.download.assert_not_awaited()
    finally:
        proceed.set()
        (result,) = await asyncio.wait_for(
            asyncio.gather(read, return_exceptions=True), timeout=3
        )
        if revoking is not None:
            await asyncio.wait_for(revoking, timeout=3)
    if revoke:
        assert isinstance(result, BoxError)
        cloud.download.assert_not_awaited()
        assert not cloud.provider.rows
    else:
        assert result == b"kept"
    assert len(cloud.provider.created) == 1


@pytest.mark.parametrize("invalid", [-2, 301, 0.25, True, "2", None])
async def test_grace_is_validated_before_changing_the_runtime(cloud, invalid):
    with pytest.raises(ValueError, match="managed_turn_idle_sec"):
        cloud.runtime.init({"managed_turn_idle_sec": invalid})
    assert cloud.runtime.managed_turn_release


async def test_busy_managed_process_and_legacy_holder_overflow_keep_ttl_semantics(
    cloud,
):
    generation = await _open(cloud)
    session = cloud.runtime._sessions[cloud.sid]
    session.managed_processes["job"] = SimpleNamespace(is_running=True)
    try:
        assert await _finish(cloud, generation)
        await asyncio.sleep(0.05)
        cloud.pause.assert_not_awaited()
    finally:
        session.managed_processes.clear()

    for i in range(257):
        assert await _retain(cloud, generation, f"{i:032x}")
    assert not cloud.runtime.get_session(cloud.sid).get("managed_turn_supported")
    assert not await _finish(cloud, generation, f"{0:032x}")
    cloud.pause.assert_not_awaited()


async def test_expired_idle_ttl_destroys_an_already_paused_session_without_reconnect(
    cloud,
):
    cloud.spec = cloud.spec.model_copy(update={"idle_ttl_sec": 60})
    generation = await _open(cloud)
    assert await _finish(cloud, generation)
    await _wait_paused(cloud)
    cloud.runtime._sessions[cloud.sid].info.last_used_at -= dt.timedelta(seconds=120)
    async with cloud.runtime._lock:
        jobs = await cloud.runtime._reap_expired_sessions_locked()
    await asyncio.gather(*jobs)
    assert not cloud.provider.rows and not cloud.runtime.get_sessions_for_workspace(
        cloud.ctx
    )
    cloud.resume.assert_not_awaited()
    assert (await cloud.runtime.get_status())["active_sessions"] == 0


async def test_platform_final_hold_pauses_billing_and_retains_units(platform_cloud):
    cloud = platform_cloud
    row = await cloud.acquire()
    sid, generation = row["session_id"], row["session_generation"]
    assert await cloud.runtime.retain_managed_turn(
        sid, generation, SECOND, cloud.contexts[0]
    )
    await cloud.finish(row)
    assert cloud.runtime._occupied_session_slots() == 1
    assert await cloud.runtime.finish_managed_turn(
        sid, generation, SECOND, cloud.contexts[0]
    )
    await wait_until(lambda: sid in cloud.runtime._paused_session_ids)
    assert cloud.runtime._units_used() == 2
    (record,) = cloud.runtime.peek_usage_records()
    assert (
        record["session_generation"] == generation
        and record["backend"] == "opensandbox"
    )
    resumed = await cloud.acquire(managed_turn_id=NEXT)
    assert resumed["session_generation"] == generation and len(cloud.opened) == 1


@pytest.mark.parametrize("cancel_retry", [False, True])
async def test_pending_retry_does_not_double_count_workspace_or_global_slots(
    cloud, monkeypatch, cancel_retry
):
    from langbot_plugin.box.e2b_recovery import E2BCreateUnconfirmed

    runtime = cloud.runtime
    runtime.max_sessions = 2
    runtime.queue_timeout = 2
    recovery = runtime._managed_recovery
    monkeypatch.setattr(recovery, "retry", lambda: None)
    peer = _context(workspace="peer")
    await runtime.upsert_sandbox_admission_grant(_grant(peer))
    with monkeypatch.context() as patches:
        patches.setattr(
            E2BSandboxBackend,
            "start_managed_session",
            AsyncMock(side_effect=E2BCreateUnconfirmed("lost reply")),
        )
        creating = asyncio.create_task(runtime.create_session(cloud.spec, cloud.ctx))
        try:
            await wait_until(lambda: recovery.pending_count == 1)
            (owner,) = recovery._pending
            assert runtime._occupied_session_slots() == 1
            assert (await runtime.get_capacity(cloud.ctx))["used"] == 1
            assert (await runtime.get_capacity(peer))["remaining"] == 1
            patches.undo()
            await runtime.create_session(
                cloud.spec.model_copy(
                    update={"session_id": namespace_session_id(peer, "global")}
                ),
                peer,
            )
            if not cancel_retry:
                await recovery.forget(owner)
                # The retry still owns its reservation between provider calls.
                assert runtime._occupied_session_slots() == 2
                assert (await runtime.get_capacity(cloud.ctx))["used"] == 1
                await asyncio.wait_for(creating, timeout=3)
        finally:
            creating.cancel()
            await asyncio.gather(creating, return_exceptions=True)
    assert runtime._occupied_session_slots() == 2
    assert (await runtime.get_capacity(cloud.ctx))["used"] == 1
    if cancel_retry:
        assert creating.cancelled() and recovery.pending_count == 1
        await recovery.forget(owner)
        assert runtime._occupied_session_slots() == 1
    else:
        assert recovery.pending_count == 0


@pytest.mark.parametrize("outcome", ["cancel", "probe_error"])
async def test_last_hold_released_during_aborted_probe_pauses_compute(
    cloud, monkeypatch, outcome
):
    generation = await _open(cloud)
    rt = cloud.runtime
    session = rt._sessions[cloud.sid]
    session.liveness_checked_at = None
    entered, finish = asyncio.Event(), asyncio.Event()

    async def probe(info):
        entered.set()
        await finish.wait()
        raise BoxError("probe interrupted")

    monkeypatch.setattr(session.backend, "is_session_alive", probe)
    next_acquire = cloud.spec.model_copy(update={"managed_turn_id": NEXT})
    task = asyncio.create_task(rt.create_session(next_acquire, cloud.ctx))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert await _finish(cloud, generation)
        cloud.pause.assert_not_awaited()
        if outcome == "cancel":
            task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError if outcome == "cancel" else BoxError):
            await task
        assert not session.lease_count
        await _wait_paused(cloud)
        assert rt.get_session(cloud.sid)["session_generation"] == generation
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
