"""Exercise platform compute accounting with the real E2B client and a local API."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from e2b import AsyncSandbox

from langbot_plugin.box import e2b_backend
from langbot_plugin.box.actions import LangBotToBoxAction
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxError,
    BoxQueueFullError,
    BoxQueueTimeoutError,
    BoxSessionConflictError,
    BoxSessionNotFoundError,
)
from langbot_plugin.box.models import BoxSpec, SandboxAdmissionGrant
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.server import BoxServerHandler
from langbot_plugin.entities.io.context import ActionContext


_LOG = logging.getLogger(__name__)
_CONTEXT = ActionContext(
    instance_uuid="host-a", workspace_uuid="ws-1", placement_generation=1
)


@pytest.fixture
async def provider(monkeypatch):
    monkeypatch.setattr(e2b_backend, "_AsyncSandbox", AsyncSandbox)
    monkeypatch.setattr(e2b_backend, "_e2b_available", True)
    state = {"cpuCount": 2, "memoryMB": 4096, "state": "running"}
    calls = []
    sandbox = dict(
        templateID="base", sandboxID="test-sbx", clientID="client", envdVersion="0.3.1"
    )

    async def handle(request):
        calls.append(
            (request.method, await request.json() if request.method == "POST" else None)
        )
        if request.method == "GET" and request.path == "/v2/sandboxes":
            if state.get("list_error"):
                return web.Response(status=503)
            return web.json_response([])
        if request.path.endswith("/connect") and state.get("missing_on_resume"):
            return web.json_response({"code": 404, "message": "gone"}, status=404)
        if request.method == "POST":
            if "next_id" in state and request.path.removeprefix("/v2") == "/sandboxes":
                sandbox["sandboxID"] = state.pop("next_id")
            if request.path.removeprefix("/v2") == "/sandboxes" and state.get(
                "missing_on_resume"
            ):
                sandbox["sandboxID"] = "replacement"
                state["state"] = "running"
            # CubeSandbox omits endAt unless the client supplies a timeout.
            if calls[-1][1].get("timeout") and not state.pop("omit_end_at", False):
                state["endAt"] = "2026-01-01T01:00:00Z"
            else:
                state.pop("endAt", None)
            return web.json_response(sandbox, status=201)
        if request.method == "DELETE":
            state.update(state.pop("next_size", {}))
            return web.Response(status=204)
        if state["state"] == "gone":
            return web.json_response({"code": 404, "message": "gone"}, status=404)
        return web.json_response(
            dict(
                **sandbox,
                **state,
                startedAt="2026-01-01T00:00:00Z",
                diskSizeMB=1024,
                pausedRetentionSeconds=None,
                expiresAt=None,
            )
        )

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    async with TestServer(app) as server:
        base = str(server.make_url("/")).rstrip("/")
        spec = BoxSpec(
            session_id="s",
            backend="e2b",
            image="base",
            cpus=2.0,
            memory_mb=4096,
            credential_source="platform",
            sandbox_config_revision=9,
            e2b_config={"api_url": base, "sandbox_url": base, "api_key": "test-key"},
        )
        yield state, calls, spec


async def test_usage_survives_restart_and_rpc_finalization(
    provider, tmp_path, monkeypatch
):
    _, calls, spec = provider
    runtime = BoxRuntime(_LOG, data_dir=tmp_path)
    await runtime.create_session(spec, action_context=_CONTEXT)
    assert calls[0][0] == "POST"
    if "cpu_count" in inspect.signature(AsyncSandbox.create).parameters:
        assert calls[0][1]["cpuCount"] == 2
        assert calls[0][1]["memoryMB"] == 4096
    assert calls[1][0] == "GET"

    started = runtime._sessions["s"].meter.started_at
    await runtime.emit_active_usage_checkpoints(now=started + 62.25)
    await runtime.create_session(
        spec.model_copy(update={"sandbox_config_revision": 10}), action_context=_CONTEXT
    )
    monkeypatch.setattr("langbot_plugin.box.runtime.time.time", lambda: started + 67.5)

    handler = BoxServerHandler(
        MagicMock(),
        runtime,
        host_control_authenticated=True,
        trusted_instance_uuid="host-a",
    )

    async def call(action, data, **kwargs):
        handler.validate_inbound_action_context(action.value, kwargs["action_context"])
        return (await handler.actions[action.value](data)).data

    client = ActionRPCBoxClient(_LOG)
    client.set_handler(MagicMock(call_action=AsyncMock(side_effect=call)))
    await client.finalize_usage()
    assert calls[-1][0] == "DELETE"
    first, last = await client.peek_usage_records()
    assert [first["duration_seconds"], last["duration_seconds"]] == [62, 6]
    for row in (first, last):
        assert (
            not {"backend", "session_generation", "cumulative_active_ms"} & row.keys()
        )
    assert first["sandbox_config_revision"] == last["sandbox_config_revision"] == 9
    assert await client.peek_usage_records(limit=1, offset=1) == [last]
    assert await client.ack_usage_records([last["event_id"]]) == 1
    await runtime.shutdown()

    recovered = BoxRuntime(_LOG, data_dir=tmp_path)
    assert recovered.peek_usage_records() == [first]
    other = BoxRuntime(_LOG, data_dir=tmp_path, instance_id="other")
    assert other.peek_usage_records() == []
    assert recovered.ack_usage_records([last["event_id"]]) == 0
    assert recovered.ack_usage_records([first["event_id"]]) == 1
    assert recovered.peek_usage_records() == []


@pytest.mark.parametrize(
    "field,value",
    [("cpuCount", 1), ("memoryMB", 2048), ("state", "gone"), ("omit_end_at", True)],
)
async def test_unverified_size_is_retired_before_use(provider, tmp_path, field, value):
    state, calls, spec = provider
    state[field] = value
    runtime = BoxRuntime(_LOG, data_dir=tmp_path)
    with pytest.raises(BoxError):
        await runtime.create_session(spec, action_context=_CONTEXT)
    assert [method for method, _ in calls] == ["POST", "GET", "DELETE"]
    assert runtime.get_sessions() == []
    assert runtime.peek_usage_records() == []


@pytest.mark.parametrize("state_name", ["gone", "paused"])
async def test_retired_provider_session_stops_billing(provider, tmp_path, state_name):
    state, calls, spec = provider
    runtime = BoxRuntime(_LOG, data_dir=tmp_path)
    await runtime.create_session(spec, action_context=_CONTEXT)
    session = runtime._sessions["s"]
    await runtime.emit_active_usage_checkpoints(now=session.meter.started_at + 60)
    state["state"] = state_name
    await runtime.emit_active_usage_checkpoints(now=session.meter.started_at + 120)
    await runtime.finalize_usage()
    assert [row["duration_seconds"] for row in runtime.peek_usage_records()] == [60]
    assert calls[-1][0] == "DELETE"


async def test_bound_session_is_not_recreated_when_provider_loses_it(
    provider, tmp_path
):
    state, calls, spec = provider
    runtime = BoxRuntime(_LOG, data_dir=tmp_path)
    await runtime.create_session(spec, action_context=_CONTEXT)
    session = runtime._sessions["s"]
    session.liveness_checked_at = None
    state["state"] = "gone"
    bound = spec.model_copy(
        update={"expected_session_generation": session.info.session_generation}
    )
    with pytest.raises(BoxSessionNotFoundError):
        await runtime.create_session(bound, action_context=_CONTEXT)
    assert sum(method == "POST" for method, _ in calls) == 1
    assert runtime.peek_usage_records() == []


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


async def managed_runtime(tmp_path, *, sessions=1, units=8, scoped=False):
    runtime = BoxRuntime(_LOG, data_dir=tmp_path)
    runtime.init(
        {"backend": "e2b", "admission": {"required": True, "required_backend": "e2b"}}
    )
    assert (await runtime.get_backend_info())["sandbox_billing_version"] == 1
    await runtime.initialize()
    await runtime.upsert_sandbox_admission_grant(
        SandboxAdmissionGrant(
            instance_uuid=_CONTEXT.instance_uuid,
            workspace_uuid=_CONTEXT.workspace_uuid,
            execution_generation=1,
            entitlement_revision=1,
            expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=180),
            max_sessions=sessions,
            max_units=units,
            custom_scope=scoped,
            max_managed_processes=0,
        )
    )
    return runtime


async def test_scoped_sessions_meter_separately_and_reclaim_oldest_before_queue(
    provider, tmp_path
):
    state, _, spec = provider
    runtime = await managed_runtime(tmp_path, sessions=16, units=16, scoped=True)

    async def create(name):
        state["next_id"] = name
        return (
            await runtime.create_session(
                spec.model_copy(update={"session_id": name}), _CONTEXT
            )
        )["session_id"]

    try:
        first = await create("first")
        second = await create("second")
        assert runtime._units_used() == 16
        now = (
            max(session.meter.started_at for session in runtime._sessions.values()) + 61
        )
        await runtime.emit_active_usage_checkpoints(now=now)
        records = runtime.peek_usage_records()
        assert {row["session_id"] for row in records} == {first, second}
        assert len({row["event_id"] for row in records}) == 2
        runtime._sessions[first].info.last_used_at -= dt.timedelta(
            seconds=runtime.reclaim_idle_sec + 1
        )
        third = await create("third")
        assert set(runtime._sessions) == {second, third}
        assert runtime._workspace_queue.facts()["enqueued"] == 0
    finally:
        await runtime.shutdown()


@pytest.mark.parametrize("resume_first", [True, False])
async def test_resume_and_create_share_unit_queue(
    provider, tmp_path, monkeypatch, resume_first
):
    state, _, spec = provider
    runtime = await managed_runtime(tmp_path, sessions=16, units=8, scoped=True)

    async def create(name):
        return (
            await runtime.create_session(
                spec.model_copy(update={"session_id": name}), _CONTEXT
            )
        )["session_id"]

    async def queued(length):
        async def wait():
            while runtime._workspace_queue.facts()["length"] != length:
                await asyncio.sleep(0.005)

        await asyncio.wait_for(wait(), timeout=2)

    try:
        paused_id = await create("paused")
        paused = runtime._sessions[paused_id]
        paused.managed_turns = set()
        monkeypatch.setattr(paused.backend, "pause_managed_session", AsyncMock())
        monkeypatch.setattr(paused.backend, "resume_managed_session", AsyncMock())
        await runtime._pause_managed_session(paused)
        state["next_id"] = "busy-sbx"
        busy = await create("busy")
        runtime.queue_timeout = 0.1
        with pytest.raises(BoxQueueTimeoutError):
            await create("paused")
        assert busy in runtime._sessions
        runtime.queue_timeout = 3
        runtime.queue_length = 1
        cancelled = asyncio.create_task(create("paused"))
        await queued(1)
        assert not paused.lock.locked()
        with pytest.raises(BoxQueueFullError):
            await create("paused")
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        await queued(0)
        assert paused_id in runtime._paused_session_ids

        runtime.queue_length = 2
        first, second = ("paused", "new") if resume_first else ("new", "paused")
        first_task = asyncio.create_task(create(first))
        await queued(1)
        second_task = asyncio.create_task(create(second))
        await queued(2)
        await runtime.delete_session(busy)
        first_id = await first_task
        assert not second_task.done()
        await runtime.delete_session(first_id)
        await second_task
        assert runtime._units_used() == 8
        paused.backend.resume_managed_session.assert_awaited_once()
    finally:
        await runtime.shutdown()


@pytest.mark.parametrize(
    "source,runtime_ttl,explicit,expected",
    [
        ("platform", 300, None, 450),
        ("platform", 120, None, 270),
        ("platform", 86400, None, 86400),
        ("platform", 300, 87, 87),
        ("workspace", 300, None, None),
    ],
)
async def test_managed_create_timeout(
    provider, tmp_path, source, runtime_ttl, explicit, expected
):
    _, calls, spec = provider
    runtime = await managed_runtime(tmp_path)
    runtime.session_ttl_sec = runtime_ttl
    spec = spec.model_copy(
        update={"idle_ttl_sec": explicit, "credential_source": source}
    )
    try:
        created = await runtime.create_session(spec, _CONTEXT)
        assert calls[0][1].get("timeout") == expected
        session = runtime._sessions[created["session_id"]]
        assert session.info._e2b_timeout_sec == expected
        assert session.idle_ttl_sec == (
            runtime_ttl if source == "platform" and explicit is None else explicit
        )
        assert spec.idle_ttl_sec == explicit
    finally:
        await runtime.shutdown()


async def test_platform_reaper_owns_default_expiry(
    provider, tmp_path, monkeypatch, caplog
):
    _, calls, spec = provider
    runtime = await managed_runtime(tmp_path)
    try:
        created = await runtime.create_session(spec, _CONTEXT)
        session = runtime._sessions[created["session_id"]]
        session.managed_turns = set()
        monkeypatch.setattr(session.backend, "pause_managed_session", AsyncMock())
        await runtime._pause_managed_session(session)
        before = runtime.peek_usage_records()
        session.info.last_used_at -= dt.timedelta(seconds=280)
        async with runtime._lock:
            assert not await runtime._reap_expired_sessions_locked()
        session.info.last_used_at -= dt.timedelta(seconds=21)
        with caplog.at_level(logging.INFO):
            async with runtime._lock:
                jobs = await runtime._reap_expired_sessions_locked()
        assert "box_e2b_idle_expiry sandbox_ref=" in caplog.text
        assert "runtime_ttl_sec=300 provider_timeout_sec=450" in caplog.text
        assert len(jobs) == 1
        await runtime._wait_for_session_cleanups(jobs)
        assert not runtime.get_sessions()
        assert [method for method, _ in calls][-2:] == ["DELETE", "GET"]
        assert runtime.peek_usage_records() == before
    finally:
        await runtime.shutdown()


@pytest.mark.parametrize("case", ["unbound", "bound", "uncertain"])
async def test_platform_resume_missing(provider, tmp_path, monkeypatch, caplog, case):
    state, calls, spec = provider
    runtime = await managed_runtime(tmp_path)
    try:
        first = await runtime.create_session(spec, _CONTEXT)
        session = runtime._sessions[first["session_id"]]
        session.managed_turns = set()
        monkeypatch.setattr(session.backend, "pause_managed_session", AsyncMock())
        await runtime._pause_managed_session(session)
        before = runtime.peek_usage_records()
        state.update(
            state="gone", missing_on_resume=True, list_error=case == "uncertain"
        )
        with caplog.at_level(logging.INFO):
            if case == "unbound":
                second = await runtime.create_session(spec, _CONTEXT)
                assert second["session_generation"] != first["session_generation"]
                assert (
                    runtime._sessions[first["session_id"]].info.backend_session_id
                    == "replacement"
                )
                assert [method for method, _ in calls][-7:] == [
                    "POST",
                    "GET",
                    "GET",
                    "DELETE",
                    "GET",
                    "POST",
                    "GET",
                ]
            else:
                if case == "bound":
                    spec = spec.model_copy(
                        update={
                            "expected_session_generation": first["session_generation"]
                        }
                    )
                with pytest.raises(
                    BoxSessionNotFoundError if case == "bound" else BoxError
                ):
                    await runtime.create_session(spec, _CONTEXT)
                assert runtime._sessions[first["session_id"]] is session
                assert sum(method == "POST" for method, _ in calls) == 2
                assert not any(method == "DELETE" for method, _ in calls)
        assert runtime.peek_usage_records() == before
        events = [r.message for r in caplog.records if "box_e2b_resume " in r.message]
        assert len(events) == 1 and "sandbox_ref=" in events[0]
        assert "test-sbx" not in events[0] and "test-key" not in events[0]
        assert ("outcome=confirmed_missing" in events[0]) == (case != "uncertain")
    finally:
        state.pop("list_error", None)
        await runtime.shutdown()


async def test_managed_pause_excludes_sleep_from_usage(provider, tmp_path, monkeypatch):
    state, _, spec = provider
    runtime = await managed_runtime(tmp_path)
    created = await runtime.create_session(spec, _CONTEXT)
    session = runtime._sessions[created["session_id"]]
    session.managed_turns = set()
    monkeypatch.setattr(session.backend, "pause_managed_session", AsyncMock())
    monkeypatch.setattr(session.backend, "resume_managed_session", AsyncMock())
    start = session.meter.started_at
    clock = "langbot_plugin.box.runtime.time.time"
    monkeypatch.setattr(clock, lambda: start + 10)
    await runtime._pause_managed_session(session)
    state["state"] = "paused"
    await runtime.emit_active_usage_checkpoints(now=start + 100)
    assert runtime._sessions[created["session_id"]] is session and session.needs_resume
    state["state"] = "running"
    monkeypatch.setattr(clock, lambda: start + 105)
    await runtime.create_session(spec, _CONTEXT)
    monkeypatch.setattr(clock, lambda: start + 110)
    await runtime.finalize_usage()
    assert [r["duration_seconds"] for r in runtime.peek_usage_records()] == [10, 5]
    await runtime.shutdown()


async def test_resize_replaces_only_unbound_managed_sandbox(
    provider, tmp_path, monkeypatch
):
    state, calls, spec = provider
    runtime = await managed_runtime(tmp_path)
    initial = await runtime.create_session(spec, _CONTEXT)
    # Exercise both price revisions even on a coarse wall clock.
    start = runtime._sessions[initial["session_id"]].meter.started_at
    clock = "langbot_plugin.box.runtime.time.time"
    monkeypatch.setattr(clock, lambda: start + 1)
    resized = spec.model_copy(
        update={"cpus": 1.0, "memory_mb": 2048, "sandbox_config_revision": 10}
    )
    with pytest.raises(BoxSessionConflictError):
        await runtime.create_session(
            resized.model_copy(
                update={"expected_session_generation": initial["session_generation"]}
            ),
            _CONTEXT,
        )
    assert sum(method == "POST" for method, _ in calls) == 1
    state["next_size"] = {"cpuCount": 1, "memoryMB": 2048}
    current = await runtime.create_session(resized, _CONTEXT)
    assert current["session_generation"] != initial["session_generation"]
    monkeypatch.setattr(clock, lambda: start + 2)
    await runtime.finalize_usage()
    assert [row["sandbox_config_revision"] for row in runtime.peek_usage_records()] == [
        9,
        10,
    ]


async def test_outbox_write_failure_does_not_advance_window(
    provider, tmp_path, monkeypatch
):
    _, _, spec = provider
    runtime = BoxRuntime(_LOG, data_dir=tmp_path)
    await runtime.create_session(spec, _CONTEXT)
    session = runtime._sessions["s"]
    started = session.meter.started_at
    with monkeypatch.context() as m:
        m.setattr(
            runtime._usage_outbox, "append", MagicMock(side_effect=OSError("disk full"))
        )
        await runtime.emit_active_usage_checkpoints(now=started + 63)
    assert runtime.peek_usage_records() == []
    assert session.meter.billed_up_to == started
    await runtime.emit_active_usage_checkpoints(now=started + 75)
    assert [
        (r["window_index"], r["duration_seconds"]) for r in runtime.peek_usage_records()
    ] == [(0, 75)]
    await runtime.finalize_usage()


@pytest.mark.parametrize("backend", ["docker", "nsjail", "opensandbox", "host"])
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
