"""Session generation, allocation and renewable turn contracts at the Runtime seam."""

import asyncio
import logging
import time
from unittest.mock import Mock

import pytest

from langbot_plugin.box import runtime, session_acquisition
from langbot_plugin.box.errors import (
    BoxCapacityExceededError,
    BoxError,
    BoxSessionNotFoundError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxExecutionStatus
from langbot_plugin.box.runtime import BoxRuntime

from . import test_durable_workspace, test_opensandbox_capacity
from .test_admission import _context, _grant
from .test_opensandbox_capacity import wait_until
from .test_runtime import FakeBackend, _make_spec

account = test_opensandbox_capacity.account
cloud = test_opensandbox_capacity.cloud
LOG = logging.getLogger(__name__)


async def test_cached_reuse_claims_execution_without_a_probe_lease(
    tmp_path, monkeypatch
):
    backend = FakeBackend(LOG)
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    ctx = _context()
    spec = _make_spec()
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 1000.0
    monkeypatch.setattr(runtime, "time", clock)
    monkeypatch.setattr(session_acquisition, "time", clock)
    try:
        assert (await rt.execute(spec, ctx)).ok
        session = rt._sessions[spec.session_id]
        bound = spec.model_copy(
            update={"expected_session_generation": session.info.session_generation}
        )
        lease = Mock(wraps=rt._registry.lease)
        execute = backend.exec

        async def check_execution(info, request):
            assert session.active_exec_count == 1
            assert session.lease_count == 0
            return await execute(info, request)

        monkeypatch.setattr(rt._registry, "lease", lease)
        monkeypatch.setattr(backend, "exec", check_execution)
        stale = spec.model_copy(update={"expected_session_generation": "retired"})
        with pytest.raises(BoxSessionNotFoundError):
            await rt.execute(stale, ctx)

        clock.monotonic.return_value += (
            session_acquisition._SESSION_LIVENESS_RECHECK_SEC - 0.01
        )
        assert (await rt.execute(bound, ctx)).ok
        lease.assert_not_called()
        backend.is_session_alive.assert_not_awaited()
        assert not session.active_exec_count

        # A successful command refreshes the probe timestamp.
        clock.monotonic.return_value += (
            session_acquisition._SESSION_LIVENESS_RECHECK_SEC
        )
        assert (await rt.execute(bound, ctx)).ok
        lease.assert_called_once_with(spec.session_id)
        backend.is_session_alive.assert_awaited_once()
        assert not session.active_exec_count and not session.lease_count
        assert backend.started_sessions == 1
    finally:
        await rt.shutdown()


async def test_reuse_projects_provider_settings_without_changing_the_request(
    monkeypatch,
):
    backend = FakeBackend(LOG)
    original = _make_spec(image="resolved", memory_mb=1024)
    info = await backend.start_session(original)
    request = original.model_copy(
        update={"image": "alias", "host_path": "/caller", "memory_mb": 512}
    )
    monkeypatch.setattr(backend, "resolve_image", lambda spec: "resolved")
    monkeypatch.setattr(
        backend,
        "session_spec",
        lambda spec: spec.model_copy(update={"memory_mb": 1024}),
    )
    environment = backend.reuse_environment(request, info)
    environment.require_compatible(info)
    assert environment.host_path is None
    assert request.host_path == "/caller"
    assert request.image == "alias" and request.memory_mb == 512


async def test_durable_quota_error_cannot_reopen_an_unconfirmed_delete(
    tmp_path, monkeypatch
):
    rt = await test_durable_workspace.start(tmp_path, monkeypatch)
    ctx = test_durable_workspace.context()
    spec = test_durable_workspace.spec(ctx)
    sid = spec.session_id
    deletion = None

    async def check_quota(session, request, phase):
        nonlocal deletion
        if phase == "after execution":
            deletion = asyncio.create_task(rt.delete_session(sid))
            await wait_until(lambda: session.closing)
            raise BoxValidationError("workspace over quota")

    monkeypatch.setattr(rt, "_enforce_network_workspace_quota", check_quota)
    rt._backend.stop_session.side_effect = BoxError("unconfirmed stop")
    try:
        with pytest.raises(BoxValidationError, match="over quota"):
            await rt.execute(spec, ctx)
        with pytest.raises(BoxError, match="unconfirmed stop"):
            await deletion

        session = rt._sessions[sid]
        assert session.closing and not session.active_exec_count
        assert rt._occupied_session_slots() == 1
        with pytest.raises(BoxSessionNotFoundError):
            await rt.execute(
                spec.model_copy(
                    update={
                        "expected_session_generation": session.info.session_generation
                    }
                ),
                ctx,
            )
        assert len(rt._backend.exec_calls) == 1
        rt._backend.stop_session.side_effect = rt._backend._stop_session
        await rt.delete_session(sid)
        assert not rt._occupied_session_slots()
    finally:
        rt._backend.stop_session.side_effect = rt._backend._stop_session
        await test_durable_workspace.stop(rt)


async def test_conditional_delete_preserves_retirement_and_replacement(tmp_path):
    backend = FakeBackend(LOG)
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    ctx = _context()
    try:
        first = await rt.create_session(_make_spec(), ctx)
        old = first["session_generation"]
        backend.exec_status = BoxExecutionStatus.TIMED_OUT
        await rt.execute(_make_spec(expected_session_generation=old), ctx)

        # Already retired. A late release must not invalidate recovery evidence.
        with pytest.raises(BoxSessionNotFoundError):
            await rt.delete_session("s1", expected_session_generation=old)
        recovery = _make_spec(recover_from_generation=old)
        second = await rt.create_session(recovery, ctx)
        new = second["session_generation"]
        assert new != old

        with pytest.raises(BoxSessionNotFoundError):
            await rt.delete_session("s1", expected_session_generation=old)
        assert (await rt.create_session(recovery, ctx))["session_generation"] == new
        assert backend.started_sessions == 2 and backend.stopped_sessions == 1
        await rt.delete_session("s1", expected_session_generation=new)
        assert backend.stopped_sessions == 2
        with pytest.raises(BoxSessionNotFoundError):
            await rt.create_session(recovery, ctx)
    finally:
        await rt.shutdown()


async def test_conditional_delete_serializes_with_creation(tmp_path, monkeypatch):
    backend = FakeBackend(LOG)
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    ctx = _context()
    ready, release = asyncio.Event(), asyncio.Event()
    start = backend.start_session

    async def slow_create(spec):
        ready.set()
        await release.wait()
        return await start(spec)

    monkeypatch.setattr(backend, "start_session", slow_create)
    creating = asyncio.create_task(rt.create_session(_make_spec(), ctx))
    try:
        await asyncio.wait_for(ready.wait(), timeout=3)
        stale = asyncio.create_task(
            rt.delete_session("s1", expected_session_generation="retired")
        )
        await asyncio.sleep(0)
        assert not stale.done()
        release.set()
        current = await creating
        with pytest.raises(BoxSessionNotFoundError):
            await stale
        assert (
            rt.get_session("s1")["session_generation"] == current["session_generation"]
        )
        assert backend.stopped_sessions == 0
    finally:
        release.set()
        await rt.shutdown()


async def test_capacity_preserves_global_pressure_until_stop_confirmed(tmp_path):
    backend = FakeBackend(LOG)
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path, max_sessions=1)
    owner, peer = _context(), _context(workspace="peer")
    stopping, release = asyncio.Event(), asyncio.Event()

    async def stop(session):
        stopping.set()
        await release.wait()
        await backend._stop_session(session)

    backend.stop_session.side_effect = stop
    try:
        row = await rt.create_session(_make_spec(), owner)
        deletion = asyncio.create_task(
            rt.delete_session(
                "s1", expected_session_generation=row["session_generation"]
            )
        )
        await asyncio.wait_for(stopping.wait(), 3)
        assert await rt.get_capacity(peer) == {"limit": 1, "used": 0, "remaining": 0}
        assert (await rt.get_capacity(owner))["used"] == 1
        with pytest.raises(BoxCapacityExceededError):
            await rt.create_session(_make_spec("peer"), peer)
        release.set()
        await deletion
        assert (await rt.get_capacity(peer))["remaining"] == 1
    finally:
        release.set()
        await rt.shutdown()


@pytest.mark.parametrize("invalid", [0, -1, True, 301, 1.2, "60"])
async def test_invalid_lease_fails_before_allocating(cloud, invalid):
    with pytest.raises(BoxValidationError):
        await cloud.runtime.create_session(
            cloud.spec, cloud.contexts[0], managed_turn_lease_sec=invalid
        )
    assert not cloud.opened


async def test_lease_renewal_never_creates_a_hold_or_touches_another_generation(cloud):
    rt, ctx = cloud.runtime, cloud.contexts[0]
    row = await rt.create_session(cloud.spec, ctx, managed_turn_lease_sec=1)
    sid, gen = row["session_id"], row["session_generation"]
    turn = cloud.spec.managed_turn_id
    assert row["managed_turn_tracked"]
    session = rt._sessions[sid]
    expiry = session.turns.next_expiry
    assert expiry is not None
    assert not await rt.renew_managed_turn(
        sid, "stale", turn, ctx, managed_turn_lease_sec=5
    )
    assert not await rt.renew_managed_turn(
        sid, gen, "c" * 32, ctx, managed_turn_lease_sec=5
    )
    assert await rt.renew_managed_turn(sid, gen, turn, ctx, managed_turn_lease_sec=60)
    assert session.turns.next_expiry > expiry
    await cloud.finish(row)
    assert session.turns.expiry_timer is None
    assert not await rt.renew_managed_turn(
        sid, gen, turn, ctx, managed_turn_lease_sec=60
    )
    await wait_until(lambda: sid in rt._paused_session_ids)


async def test_expiry_is_per_turn_and_legacy_retain_is_unchanged(cloud):
    rt, ctx = cloud.runtime, cloud.contexts[0]
    first = await cloud.acquire()
    sid, gen = first["session_id"], first["session_generation"]
    leased = cloud.spec.model_copy(update={"managed_turn_id": "b" * 32})
    second = await rt.create_session(leased, ctx, managed_turn_lease_sec=1)
    assert second["session_generation"] == gen
    await wait_until(lambda: rt.event_counts.snapshot().get("turn.lease_expired") == 1)
    assert not await rt.renew_managed_turn(
        sid, gen, leased.managed_turn_id, ctx, managed_turn_lease_sec=60
    )
    assert not await rt.renew_managed_turn(
        sid, gen, cloud.spec.managed_turn_id, ctx, managed_turn_lease_sec=60
    )
    assert rt._sessions[sid].managed_turns == {cloud.spec.managed_turn_id}
    assert rt._occupied_session_slots() == 1
    await cloud.finish(first)
    await wait_until(lambda: sid in rt._paused_session_ids)


@pytest.mark.parametrize("cloud", [{"max_units": 2}], indirect=True)
async def test_lost_holder_cannot_pin_paused_memory_via_peer_grant_renewal(cloud):
    rt, ctx = cloud.runtime, cloud.contexts[0]
    row = await cloud.pause()
    sid, gen = row["session_id"], row["session_generation"]
    assert await rt.retain_managed_turn(
        sid, gen, "b" * 32, ctx, managed_turn_lease_sec=1
    )
    await rt.upsert_sandbox_admission_grant(
        _grant(ctx).model_copy(update={"max_units": 2})
    )
    assert rt._occupied_session_slots() == 0 and rt._units_used() == 2
    assert sid in rt._paused_session_ids
    peer = asyncio.create_task(cloud.acquire(1))
    await wait_until(lambda: rt._global_queue.facts()["length"] == 1)
    assert not peer.done()
    await asyncio.wait_for(peer, 5)
    assert rt.event_counts.snapshot()["turn.lease_expired"] == 1
    assert row["backend_session_id"] not in cloud.live
    assert len(cloud.live) == 1 and rt._units_used() == 2
    assert not await rt.renew_managed_turn(
        sid, gen, "b" * 32, ctx, managed_turn_lease_sec=1
    )


async def test_old_process_calls_cannot_reach_replacement_with_same_name(tmp_path):
    from langbot_plugin.box.models import BoxManagedProcessSpec

    backend = FakeBackend(LOG)
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    ctx = _context()
    spec = BoxManagedProcessSpec(process_id="mcp", command="daemon")
    try:
        old = (await rt.create_session(_make_spec(), ctx))["session_generation"]
        await rt.start_managed_process("s1", spec, expected_session_generation=old)
        await rt.delete_session("s1", expected_session_generation=old)
        new = (await rt.create_session(_make_spec(), ctx))["session_generation"]
        await rt.start_managed_process("s1", spec, expected_session_generation=new)
        process = backend.last_process

        with pytest.raises(BoxSessionNotFoundError):
            await rt.start_managed_process("s1", spec, expected_session_generation=old)
        with pytest.raises(BoxSessionNotFoundError):
            rt.get_managed_process("s1", "mcp", expected_session_generation=old)
        with pytest.raises(BoxSessionNotFoundError):
            await rt.stop_managed_process("s1", "mcp", expected_session_generation=old)
        assert backend.last_process is process and process.returncode is None
        assert (
            rt.get_managed_process("s1", "mcp", expected_session_generation=new)[
                "status"
            ]
            == "running"
        )
        await rt.stop_managed_process("s1", "mcp", expected_session_generation=new)
        assert process.returncode is not None
    finally:
        await rt.shutdown()


async def test_queued_stop_cannot_kill_new_process_in_same_session(tmp_path):
    from langbot_plugin.box.errors import BoxManagedProcessNotFoundError
    from langbot_plugin.box.models import BoxManagedProcessSpec

    backend = FakeBackend(LOG)
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    ctx = _context()
    try:
        gen = (await rt.create_session(_make_spec(), ctx))["session_generation"]
        first = BoxManagedProcessSpec(command="first")
        second = BoxManagedProcessSpec(command="second")
        await rt.start_managed_process("s1", first, expected_session_generation=gen)

        # A reconnect and an old stop queue behind another operation.
        async with rt._sessions["s1"].lock:
            reconnect = asyncio.create_task(
                rt.start_managed_process("s1", second, expected_session_generation=gen)
            )
            stop = asyncio.create_task(
                rt.stop_managed_process("s1", expected_session_generation=gen)
            )
            await asyncio.sleep(0)
            assert not reconnect.done() and not stop.done()
        await reconnect
        with pytest.raises(BoxManagedProcessNotFoundError):
            await stop
        assert (
            rt.get_managed_process("s1", expected_session_generation=gen)["command"]
            == "second"
        )
        assert backend.last_process.returncode is None
    finally:
        await rt.shutdown()


async def test_workspace_timeout_retention_tracks_storage_not_session_name(
    tmp_path, monkeypatch
):
    from . import test_durable_workspace as durable

    rt = await durable.start(tmp_path, monkeypatch)
    ctx = durable.context()
    try:
        for name, volume in (("assistant", "assistant"), ("ordinary", None)):
            spec = durable.spec(ctx, name, durable_workspace=volume)
            row = await rt.create_session(spec, ctx)
            assert row["retains_workspace_on_timeout"] is bool(volume)
            assert rt.get_session(row["session_id"])[
                "retains_workspace_on_timeout"
            ] is bool(volume)
        listed = rt.get_sessions_for_workspace(ctx)
        assert sorted(row["retains_workspace_on_timeout"] for row in listed) == [
            False,
            True,
        ]
    finally:
        await durable.stop(rt)


async def test_managed_timeout_retention_distinguishes_an_actual_file_pool(
    cloud, monkeypatch
):
    rt = cloud.runtime
    row = await cloud.acquire()
    assert row["retains_workspace_on_timeout"] is False
    with monkeypatch.context() as patch:
        patch.setattr(rt, "_managed_files", object())
        assert rt.get_session(row["session_id"])["retains_workspace_on_timeout"] is True
        usage = (await rt.get_storage_analysis(cloud.contexts[0]))["workspace_usage"]
        assert set(usage) == {"managed_pool"}
        assert usage["managed_pool"]["sessions"] == 1


async def test_managed_process_rpc_negotiates_and_enforces_generation(
    tmp_path, monkeypatch
):
    from langbot_plugin.box.errors import BoxError, BoxRuntimeCompatibilityError
    from langbot_plugin.box.models import BoxManagedProcessSpec
    from langbot_plugin.box.protocol import CAP_MANAGED_PROCESS_GENERATION
    from .test_managed_turn_rpc import _rpc_client

    backend = FakeBackend(LOG, name="docker")
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path / "box")
    ctx = _context()
    rt.init({"backend": "docker"})
    await rt.initialize()
    try:
        async with _rpc_client(rt, ctx, tmp_path) as client:
            spec = BoxManagedProcessSpec(command="server", process_id="mcp")
            row = await client.create_session(_make_spec(), ctx)
            current = row["session_generation"]
            assert CAP_MANAGED_PROCESS_GENERATION in client.capabilities
            await client.start_managed_process(
                "s1", spec, ctx, expected_session_generation=current
            )
            with pytest.raises(BoxError):
                await client.start_managed_process(
                    "s1", spec, ctx, expected_session_generation="stale"
                )
            with pytest.raises(BoxError):
                await client.stop_managed_process(
                    "s1", "mcp", ctx, expected_session_generation="stale"
                )
            with pytest.raises(BoxError):
                await client.get_managed_process(
                    "s1", "mcp", ctx, expected_session_generation="stale"
                )
            result = await client.get_managed_process(
                "s1", "mcp", ctx, expected_session_generation=current
            )
            assert (
                result.command == "server" and backend.last_process.returncode is None
            )
            with monkeypatch.context() as patch:
                patch.setattr(client, "capabilities", frozenset())
                with pytest.raises(BoxRuntimeCompatibilityError):
                    await client.stop_managed_process(
                        "s1", "mcp", ctx, expected_session_generation=current
                    )
                # Legacy callers can still inspect their process by logical name.
                assert (
                    await client.get_managed_process("s1", "mcp", ctx)
                ).command == "server"
            await client.stop_managed_process(
                "s1", "mcp", ctx, expected_session_generation=current
            )
            assert backend.last_process.returncode is not None
    finally:
        await rt.stop_background_reaper()
        await rt.shutdown()


async def test_relay_checks_session_generation_before_process_lookup(tmp_path):
    from aiohttp import ClientSession
    from aiohttp.test_utils import TestServer
    from langbot_plugin.box.security import (
        BOX_CONTROL_TOKEN_HEADER,
        BOX_INSTANCE_HEADER,
        BOX_PLACEMENT_GENERATION_HEADER,
        BOX_SESSION_GENERATION_HEADER,
        BOX_WORKSPACE_HEADER,
    )
    from langbot_plugin.box.server import BoxGenerationFence, create_app
    from langbot_plugin.box.tenancy import namespace_session_id

    ctx = _context()
    token = "local-session-lifecycle-control-fixture"
    rt = BoxRuntime(LOG, backends=[FakeBackend(LOG)], data_dir=tmp_path)
    placements = BoxGenerationFence()
    placements.observe(ctx)
    app = create_app(
        rt,
        control_token=token,
        trusted_instance_uuid=ctx.instance_uuid,
        generation_fence=placements,
    )
    sid = namespace_session_id(ctx, "relay")
    headers = {
        BOX_CONTROL_TOKEN_HEADER: token,
        BOX_INSTANCE_HEADER: ctx.instance_uuid,
        BOX_WORKSPACE_HEADER: ctx.workspace_uuid,
        BOX_PLACEMENT_GENERATION_HEADER: str(ctx.placement_generation),
    }
    try:
        current = (await rt.create_session(_make_spec(sid), ctx))["session_generation"]
        async with (
            TestServer(app, host="127.0.0.1") as server,
            ClientSession() as client,
        ):
            url = server.make_url(f"/v1/sessions/{sid}/managed-process/mcp/ws")
            for generation, expected in (
                ("old", "BoxSessionNotFoundError"),
                (current, "BoxManagedProcessNotFoundError"),
                (None, "BoxManagedProcessNotFoundError"),
            ):
                options = (
                    {BOX_SESSION_GENERATION_HEADER: generation}
                    if generation is not None
                    else {}
                )
                async with client.get(url, headers={**headers, **options}) as response:
                    assert response.status == 400
                    assert (await response.json())["error"]["code"] == expected
    finally:
        await rt.shutdown()


@pytest.mark.parametrize("leased", [True, False])
async def test_idle_reaping_respects_renewable_holds_only(cloud, leased):
    import datetime as dt

    rt, ctx = cloud.runtime, cloud.contexts[0]
    row = await rt.create_session(
        cloud.spec.model_copy(update={"idle_ttl_sec": 30}),
        ctx,
        managed_turn_lease_sec=120 if leased else None,
    )
    sid, gen = row["session_id"], row["session_generation"]
    session = rt._sessions[sid]
    if leased:
        assert await rt.renew_managed_turn(
            sid, gen, cloud.spec.managed_turn_id, ctx, managed_turn_lease_sec=120
        )
    async with rt._lock:
        session.info.last_used_at -= dt.timedelta(seconds=60)
        cleanup = await rt._reap_expired_sessions_locked()
    await asyncio.gather(*cleanup)
    assert (sid in rt._sessions) is leased
    if leased:
        assert rt._occupied_session_slots() == 1
        await cloud.finish(row)
        await wait_until(
            lambda: sid in rt._paused_session_ids or sid not in rt._sessions
        )
    else:
        assert rt._occupied_session_slots() == 0
