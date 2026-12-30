"""Metered provider admission, durable usage windows and host-only acknowledgements."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from langbot_plugin.box.actions import LangBotToBoxAction
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxError,
    BoxSessionNotFoundError,
)
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.server import BoxServerHandler
from langbot_plugin.entities.io.context import ActionContext
from opensandbox import Sandbox

from . import test_opensandbox_capacity as capacity
from .test_admission import _grant

cloud = capacity.cloud
account = capacity.account


_LOG = logging.getLogger(__name__)
_CONTEXT = ActionContext(
    instance_uuid="host-a", workspace_uuid="ws-1", placement_generation=1
)


async def test_usage_survives_restart_and_rpc_finalization(
    cloud, tmp_path, monkeypatch
):
    runtime = cloud.runtime
    created = await cloud.acquire()
    started = runtime._sessions[created["session_id"]].meter.started_at
    await runtime.emit_active_usage_checkpoints(now=started + 62.25)
    await cloud.acquire(sandbox_config_revision=10)
    monkeypatch.setattr("langbot_plugin.box.runtime.time.time", lambda: started + 67.5)
    handler = BoxServerHandler(
        MagicMock(),
        runtime,
        host_control_authenticated=True,
        trusted_instance_uuid=cloud.contexts[0].instance_uuid,
    )

    async def call(action, data, **kwargs):
        handler.validate_inbound_action_context(action.value, kwargs["action_context"])
        return (await handler.actions[action.value](data)).data

    client = ActionRPCBoxClient(_LOG)
    client.set_handler(MagicMock(call_action=AsyncMock(side_effect=call)))
    await client.finalize_usage()
    first, last = await client.peek_usage_records()
    assert not cloud.live
    assert [first["duration_seconds"], last["duration_seconds"]] == [62, 6]
    assert [first["cumulative_active_ms"], last["cumulative_active_ms"]] == [
        62000,
        67500,
    ]
    assert first["sandbox_config_revision"] == last["sandbox_config_revision"] == 9
    assert (
        first["session_generation"]
        == last["session_generation"]
        == created["session_generation"]
    )
    assert await client.peek_usage_records(limit=1, offset=1) == [last]
    assert await client.ack_usage_records([last["event_id"]]) == 1
    await runtime.shutdown()
    recovered = BoxRuntime(_LOG, data_dir=tmp_path)
    assert recovered.peek_usage_records() == [first]
    assert (
        BoxRuntime(_LOG, data_dir=tmp_path, instance_id="other").peek_usage_records()
        == []
    )
    assert recovered.ack_usage_records([last["event_id"]]) == 0
    assert recovered.ack_usage_records([first["event_id"]]) == 1
    assert not recovered.peek_usage_records()


async def test_managed_pause_excludes_sleep_from_usage(cloud, monkeypatch):
    runtime = cloud.runtime
    row = await cloud.acquire()
    start = runtime._sessions[row["session_id"]].meter.started_at
    clock = "langbot_plugin.box.runtime.time.time"
    monkeypatch.setattr(clock, lambda: start + 10)
    await cloud.finish(row)
    await capacity.wait_until(lambda: row["session_id"] in runtime._paused_session_ids)
    await runtime.emit_active_usage_checkpoints(now=start + 100)
    monkeypatch.setattr(clock, lambda: start + 105)
    assert (await cloud.acquire())["session_generation"] == row["session_generation"]
    monkeypatch.setattr(clock, lambda: start + 110)
    await runtime.finalize_usage()
    assert [
        (r["duration_seconds"], r["cumulative_active_ms"])
        for r in runtime.peek_usage_records()
    ] == [(10, 10000), (5, 15000)]


async def test_outbox_write_failure_does_not_advance_window(cloud, monkeypatch):
    row = await cloud.acquire()
    runtime = cloud.runtime
    meter = runtime._sessions[row["session_id"]].meter
    start = meter.started_at
    with monkeypatch.context() as patch:
        patch.setattr(
            runtime._usage_outbox, "append", MagicMock(side_effect=OSError("disk full"))
        )
        await runtime.emit_active_usage_checkpoints(now=start + 63)
    assert not runtime.peek_usage_records() and meter.billed_up_to == start
    await runtime.emit_active_usage_checkpoints(now=start + 75)
    (record,) = runtime.peek_usage_records()
    assert (
        record["window_index"],
        record["duration_seconds"],
        record["cumulative_active_ms"],
    ) == (0, 75, 75000)


async def test_scoped_sessions_meter_separately_and_reclaim_oldest_before_queue(cloud):
    runtime = cloud.runtime
    grant = _grant(cloud.contexts[0], revision=2, max_sessions=3).model_copy(
        update={"custom_scope": True, "max_units": 4}
    )
    await runtime.upsert_sandbox_admission_grant(grant)
    first = await cloud.acquire(session_id="first")
    second = await cloud.acquire(session_id="second")
    now = max(session.meter.started_at for session in runtime._sessions.values()) + 61
    await runtime.emit_active_usage_checkpoints(now=now)
    records = runtime.peek_usage_records()
    assert {r["session_id"] for r in records} == {
        first["session_id"],
        second["session_id"],
    }
    assert len({r["event_id"] for r in records}) == 2
    await cloud.finish(first)
    await capacity.wait_until(
        lambda: first["session_id"] in runtime._paused_session_ids
    )
    third = await cloud.acquire(session_id="third")
    assert set(runtime._sessions) == {second["session_id"], third["session_id"]}
    assert runtime._units_used() == 4


@pytest.mark.parametrize("cloud", [{"max_units": 2}], indirect=True)
async def test_resume_and_create_share_unit_queue(cloud):
    runtime = cloud.runtime
    row = await cloud.pause()
    assert await runtime.retain_managed_turn(
        row["session_id"], row["session_generation"], "b" * 32, cloud.contexts[0]
    )
    pending = asyncio.create_task(cloud.acquire(1))
    try:
        await capacity.wait_until(lambda: runtime._global_queue.facts()["length"] == 1)
        assert (await cloud.acquire())["session_generation"] == row[
            "session_generation"
        ]
        assert not pending.done() and runtime._units_used() == 2
        await runtime.delete_session(row["session_id"])
        other = await asyncio.wait_for(pending, 5)
        assert (
            other["session_generation"] != row["session_generation"]
            and runtime._units_used() == 2
        )
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_platform_reaper_owns_default_expiry(cloud):
    runtime = cloud.runtime
    row = await cloud.pause()
    before = runtime.peek_usage_records()
    session = runtime._sessions[row["session_id"]]
    # Paused retention follows opensandbox_pause_ttl_sec only; idle time past
    # the Runtime-wide session_ttl_sec does not end a paused allocation.
    session.info.last_used_at -= dt.timedelta(seconds=runtime.session_ttl_sec + 1)
    session.paused_at -= runtime.opensandbox_pause_ttl_sec - 10
    async with runtime._lock:
        assert not await runtime._reap_expired_sessions_locked()
        session.paused_at -= 11
        jobs = await runtime._reap_expired_sessions_locked()
    assert len(jobs) == 1
    await asyncio.gather(*jobs)
    assert not cloud.live and runtime.peek_usage_records() == before


@pytest.mark.parametrize("idle", [None, 750])
async def test_managed_create_timeout(cloud, monkeypatch, idle):
    create = AsyncMock(wraps=Sandbox.create)
    monkeypatch.setattr(Sandbox, "create", create)
    row = await cloud.acquire(idle_ttl_sec=idle)
    session = cloud.runtime._sessions[row["session_id"]]
    assert session.idle_ttl_sec == idle
    timeout = create.await_args.kwargs["timeout"].total_seconds()
    assert timeout == max(
        600, (idle or cloud.backend._ttl) + cloud.spec.timeout_sec + 90
    )


@pytest.mark.parametrize("bound", [True, False])
async def test_platform_resume_missing(cloud, bound):
    row = await cloud.pause()
    before = cloud.runtime.peek_usage_records()
    cloud.opened[0].get_info.side_effect = LookupError("missing allocation")
    with pytest.raises(BoxError):
        await cloud.acquire(
            expected_session_generation=row["session_generation"] if bound else None
        )
    assert len(cloud.opened) == 1 and cloud.runtime.peek_usage_records() == before


async def test_bound_session_is_not_recreated_when_provider_loses_it(cloud):
    row = await cloud.acquire()
    session = cloud.runtime._sessions[row["session_id"]]
    session.liveness_checked_at = None
    cloud.opened[0].get_info.return_value.status.state = "Terminated"
    with pytest.raises(BoxSessionNotFoundError):
        await cloud.acquire(expected_session_generation=row["session_generation"])
    assert len(cloud.opened) == 1 and not cloud.runtime.peek_usage_records()


@pytest.mark.parametrize(
    "action",
    [
        LangBotToBoxAction.FINALIZE_USAGE,
        LangBotToBoxAction.PEEK_USAGE_RECORDS,
        LangBotToBoxAction.ACK_USAGE_RECORDS,
    ],
)
async def test_usage_controls_require_authenticated_host(action):
    handler = BoxServerHandler(
        MagicMock(),
        BoxRuntime(_LOG),
        host_control_authenticated=False,
        trusted_instance_uuid="host-a",
    )
    with pytest.raises(PermissionError):
        handler.validate_inbound_action_context(action.value, None)


@pytest.mark.parametrize("backend", ["docker", "nsjail", "e2b", "opensandbox", "host"])
async def test_unmetered_providers_reject_platform_usage_before_start(
    tmp_path, backend
):
    from langbot_plugin.box.backend import BaseSandboxBackend

    provider = MagicMock(spec=BaseSandboxBackend)
    provider.name = backend
    runtime = BoxRuntime(_LOG, data_dir=tmp_path, backends=[provider])
    spec = BoxSpec(
        session_id="nonbillable",
        backend=backend,
        credential_source="platform",
        sandbox_config_revision=1,
    )
    with pytest.raises(BoxAdmissionError, match="metered connection"):
        await runtime.create_session(spec, _CONTEXT)
    provider.start_session.assert_not_called()
    assert runtime.peek_usage_records() == []


async def test_non_metered_provider_does_not_advertise_billing(tmp_path, monkeypatch):
    from langbot_plugin.box.nsjail_backend import NsjailBackend

    jail = NsjailBackend(_LOG)
    runtime = BoxRuntime(_LOG, data_dir=tmp_path, backends=[jail])
    runtime.init(
        {
            "backend": "nsjail",
            "admission": {"required": True, "required_backend": "nsjail"},
        }
    )
    runtime._backend = jail
    monkeypatch.setattr(
        runtime,
        "get_readiness",
        AsyncMock(return_value={"ready": True, "backend": {"name": "nsjail"}}),
    )
    assert "sandbox_billing_version" not in await runtime.get_backend_info()


async def test_meter_uses_only_confirmed_time_and_preserves_window_identity(tmp_path):
    from langbot_plugin.box.backend import MeteredSandboxBackend
    from langbot_plugin.box.models import BoxSessionInfo
    from langbot_plugin.box.usage import SandboxUsageOutbox, SessionMeter

    provider = MagicMock(spec=MeteredSandboxBackend)
    provider.billing_template.return_value = "provider-image"
    provider.confirm_platform_allocation.side_effect = [True, True, False, True, True]
    spec = BoxSpec(
        session_id="test", credential_source="platform", sandbox_config_revision=7
    )
    stamp = dt.datetime.now(dt.timezone.utc)
    info = BoxSessionInfo(
        session_id="test",
        session_generation="generation",
        backend_name="test-provider",
        backend_session_id="allocation",
        credential_source="platform",
        image="base",
        network=spec.network,
        created_at=stamp,
        last_used_at=stamp,
    )
    outbox = SandboxUsageOutbox(tmp_path, "instance")
    meter = SessionMeter(provider, spec, info, "workspace", outbox, 10.0)
    assert meter.matches(spec.model_copy(update={"sandbox_config_revision": 99}))
    assert not meter.matches(
        spec.model_copy(update={"platform_connection_id": "a" * 64})
    )
    async with meter.lock:
        assert await meter.confirm(69.9)
        await meter.emit()
        assert not outbox.peek(10, 0)
        assert await meter.confirm(70.25)
        await meter.emit()
        assert not await meter.confirm(90)
        await meter.emit(final=True)
        await meter.emit(final=True)
        assert await meter.resume(150)
        assert await meter.confirm(153.4)
        await meter.emit(final=True)
    rows = outbox.peek(10, 0)
    assert [(r["event_id"], r["duration_seconds"]) for r in rows] == [
        ("sbx:generation:0", 60),
        ("sbx:generation:1", 1),
        ("sbx:generation:2", 4),
    ]
    assert all(
        r["template"] == "provider-image" and r["sandbox_config_revision"] == 7
        for r in rows
    )
    assert rows[0]["ended_at"] == rows[1]["started_at"]
    assert rows[1]["ended_at"] < rows[2]["started_at"]


async def test_opensandbox_accumulates_active_intervals_only_after_commit(
    tmp_path, monkeypatch
):
    from langbot_plugin.box.backend import MeteredSandboxBackend
    from langbot_plugin.box.models import BoxSessionInfo
    from langbot_plugin.box.usage import SandboxUsageOutbox, SessionMeter

    provider = MagicMock(spec=MeteredSandboxBackend)
    provider.billing_version = 2
    provider.billing_template.return_value = "provider-image"
    provider.confirm_platform_allocation.return_value = True
    spec = BoxSpec(
        session_id="global",
        backend="opensandbox",
        credential_source="platform",
        sandbox_config_revision=7,
        platform_connection_id="a" * 64,
    )
    start = 1_800_000_000.0
    stamp = dt.datetime.fromtimestamp(start, tz=dt.timezone.utc)
    generation = "d" * 32
    info = BoxSessionInfo(
        session_id=spec.session_id,
        session_generation=generation,
        backend_name="opensandbox",
        backend_session_id="allocation",
        credential_source="platform",
        image="base",
        network=spec.network,
        created_at=stamp,
        last_used_at=stamp,
    )
    outbox = SandboxUsageOutbox(tmp_path, "instance")
    meter = SessionMeter(provider, spec, info, "workspace", outbox, start)
    async with meter.lock:
        assert await meter.confirm(start + 1.2344)
        with monkeypatch.context() as patch:
            failed = MagicMock(side_effect=OSError("disk full"))
            patch.setattr(outbox, "append", failed)
            with pytest.raises(OSError):
                await meter.emit(final=True)
        assert not outbox.peek(10, 0)
        await meter.emit(final=True)
        assert outbox.peek(10, 0) == [failed.call_args.args[0].model_dump()]
        # 1.2344 s + 8.7656 s is exactly 10 s despite two independent roundings.
        assert await meter.resume(start + 100)
        assert await meter.confirm(start + 108.7656)
        await meter.emit(final=True)
        assert await meter.resume(start + 200)
        assert await meter.confirm(start + 260.375)
        await meter.emit()
        await meter.emit(final=True)
        await meter.emit(final=True)

    rows = SandboxUsageOutbox(tmp_path, "instance").peek(10, 0)
    assert [r["duration_seconds"] for r in rows] == [2, 9, 60, 1]
    assert [r["cumulative_active_ms"] for r in rows] == [1235, 10000, 70000, 70375]
    for index, row in enumerate(rows):
        assert row["backend"] == "opensandbox"
        assert row["session_generation"] == generation
        assert row["event_id"] == f"sbx:{generation}:{index}"
        assert row["window_index"] == index


async def test_usage_checkpoint_does_not_drop_pausing_opensandbox(cloud, monkeypatch):
    runtime = cloud.runtime
    created = await cloud.acquire()
    sid = created["session_id"]
    session = runtime._sessions[sid]
    session.managed_turns.clear()
    started = session.meter.started_at
    sandbox = next(iter(cloud.live.values()))
    row = sandbox.get_info.return_value
    entering, allow_finish = asyncio.Event(), asyncio.Event()

    async def slow_pause():
        # Provider transitions to Pausing/Paused before returning pause ACK.
        row.status.state = "Paused"
        entering.set()
        await asyncio.wait_for(allow_finish.wait(), timeout=2)

    sandbox.pause.side_effect = slow_pause
    monkeypatch.setattr("langbot_plugin.box.runtime.time.time", lambda: started + 65)
    pause_task = asyncio.create_task(runtime._pause_managed_session(session))
    await asyncio.wait_for(entering.wait(), timeout=2)
    assert session.pause_state == "pausing"

    # Concurrent usage checkpoint during active pause must neither confirm-false nor drop.
    await runtime.emit_active_usage_checkpoints(now=started + 65)
    assert runtime._sessions.get(sid) is session
    assert not session.closing
    assert session.pause_state == "pausing"

    allow_finish.set()
    await asyncio.wait_for(pause_task, timeout=2)
    assert session.pause_state == "paused"
    assert sid in runtime._paused_session_ids
    assert [r["duration_seconds"] for r in runtime.peek_usage_records()] == [65]


async def test_pause_finalizes_usage_before_publishing_paused_state(cloud):
    runtime = cloud.runtime
    created = await cloud.acquire()
    sid = created["session_id"]
    session = runtime._sessions[sid]
    session.managed_turns.clear()
    original_emit = session.meter.emit
    emit_started, allow_emit = asyncio.Event(), asyncio.Event()

    async def slow_emit(*, final: bool = False):
        if final:
            emit_started.set()
            await asyncio.wait_for(allow_emit.wait(), timeout=2)
        return await original_emit(final=final)

    session.meter.emit = slow_emit
    pause_task = asyncio.create_task(runtime._pause_managed_session(session))
    await asyncio.wait_for(emit_started.wait(), timeout=2)
    # Waiters on _paused_session_ids must not observe the session before final
    # usage emission finishes and session.lock is ready to be released.
    assert sid not in runtime._paused_session_ids
    assert session.pause_state == "pausing"

    allow_emit.set()
    await asyncio.wait_for(pause_task, timeout=2)
    assert sid in runtime._paused_session_ids
    assert session.pause_state == "paused"
    assert not session.lock.locked()

    # An outbox write failure during final pause metering must still mark the
    # confirmed-paused session as paused so capacity and reaping remain consistent.
    failing = await cloud.acquire(1)
    fail_sid = failing["session_id"]
    fail_session = runtime._sessions[fail_sid]
    fail_session.managed_turns.clear()
    orig_fail_emit = fail_session.meter.emit
    fail_session.meter.emit = AsyncMock(side_effect=OSError("disk full"))
    try:
        await runtime._pause_managed_session(fail_session)
    finally:
        fail_session.meter.emit = orig_fail_emit
    assert fail_sid in runtime._paused_session_ids
    assert fail_session.pause_state == "paused"
    assert not fail_session.lock.locked()
    assert runtime.event_counts.snapshot().get("pause.usage_failed", 0) >= 1
