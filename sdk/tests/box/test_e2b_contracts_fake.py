"""Cross-check E2B pause_unknown, kill_confirmed, and recovery against FakeE2B."""

import asyncio
from unittest.mock import AsyncMock, Mock

from aiohttp import web
import pytest

from langbot_plugin.box import e2b_backend
from langbot_plugin.box.errors import (
    BoxBackendUnavailableError,
    BoxError,
    BoxExecutionOutcomeUnknownError,
    BoxQueueTimeoutError,
    BoxSessionNotFoundError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxExecutionResult, BoxExecutionStatus, BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id
from langbot_plugin.entities.io.context import ActionContext
from tests.helpers.fake_e2b import FakeE2B, page

from .test_admission import _grant
from .test_managed_e2b_recovery import _start, _stop
from .test_runtime import _wait_until

_CTX = ActionContext(
    instance_uuid="host-a", workspace_uuid="ws-1", placement_generation=1
)
_CONTEXT = _CTX


def test_provider_windows_and_metadata_pages():
    now = 10
    fake = FakeE2B(clock=lambda: now, page_size=1)
    tags = {"langbot-managed-owner": "receipt", "workspace": "a"}
    vm = fake.add("first", tags)
    vm.transition("pausing", 15)
    vm.transition("paused", 16)
    vm.transition("running", 30)
    vm.transition("running", 31)
    fake.add("foreign", {**tags, "workspace": "b"})
    fake.add("last", tags, "paused")
    query = {"metadata": "langbot-managed-owner=receipt&workspace=a"}
    rows = fake.listing(query)
    first, headers = page(rows, query, fake.page_size)
    last, tail = page(rows, {"nextToken": headers["x-next-token"]}, fake.page_size)
    assert [r["sandboxID"] for r in first + last] == ["first", "last"]
    assert tail == {}
    vm.transition("stopped", 40)
    assert vm.billed_active_windows == [(10, 16), (30, 40)]
    assert [r["sandboxID"] for r in fake.listing(query)] == ["last"]


@pytest.fixture
async def provider(monkeypatch):
    monkeypatch.delenv("E2B_DEBUG", raising=False)
    fake = FakeE2B(page_size=1)
    async with fake.serve() as options:
        spec = BoxSpec(
            session_id=f"{_CTX.instance_uuid}:{_CTX.workspace_uuid}:global",
            backend="e2b",
            image="base",
            credential_source="workspace",
            e2b_config=options,
        )
        yield fake, spec


@pytest.fixture
async def managed(provider, tmp_path, monkeypatch):
    fake, spec = provider
    runtime = await _start(tmp_path)
    monkeypatch.setattr(
        runtime._providers, "allows_workspace_connection", lambda _profile, _cfg: True
    )
    try:
        await runtime.upsert_sandbox_admission_grant(_grant(_CTX))
        created = await runtime.create_session(spec, _CTX)
        session = runtime._sessions[created["session_id"]]
        session.turns.managed = set()
        yield runtime, session, fake.rows[session.info.backend_session_id]
    finally:
        fake.errors.clear()
        fake.lost_ack.clear()
        await _stop(runtime)


async def test_failed_pause_keeps_slot_and_resumes_workspace_e2b(managed, provider):
    runtime, session, vm = managed
    fake, spec = provider
    fake.errors["pause"] = 500
    await runtime._pause_managed_session(session)
    assert session.pause_state == "pause_unknown" and vm.state == "running"
    assert runtime.event_counts.snapshot()["pause.unconfirmed"] == 1
    assert runtime._occupied_session_slots() == 1
    assert session.info.session_id not in runtime._paused_session_ids

    fake.errors.clear()
    await runtime.create_session(spec, _CTX)
    assert session.pause_state == "active"
    assert runtime._occupied_session_slots() == 1


@pytest.mark.parametrize("purge", [False, True])
async def test_false_delete_requires_detail_not_found(managed, provider, purge):
    _, session, vm = managed
    fake, _ = provider
    session.info._admission_required = not purge
    session.info._durable_purge = purge
    fake.errors["kill"] = 404
    with pytest.raises(BoxError, match="E2B deletion has not been confirmed"):
        await session.backend.stop_session(session.info)
    assert vm.state == "running"
    fake.disappear(vm.sandbox_id)
    await session.backend.stop_session(session.info)
    assert fake.calls[-1] == ("GET", f"/sandboxes/{vm.sandbox_id}")


@pytest.mark.parametrize(
    "status,message",
    [(404, "deletion has not been confirmed"), (500, "Failed to stop E2B sandbox")],
)
async def test_byok_timeout_requires_confirmed_delete(
    provider, tmp_path, monkeypatch, status, message
):
    fake, spec = provider
    runtime = BoxRuntime(Mock(), data_dir=tmp_path)
    monkeypatch.setattr(
        runtime._providers, "allows_workspace_connection", lambda _profile, _cfg: True
    )
    runtime.init({"backend": "e2b"})
    await runtime.initialize()
    try:
        spec = spec.model_copy(update={"credential_source": "workspace"})
        created = await runtime.create_session(spec, _CONTEXT)
        sid = created["session_id"]
        session = runtime._sessions[sid]
        info = session.info
        assert not info._admission_required and not info._durable_purge
        assert info._durable_owner is None and session.recovery_owner is None
        vm = fake.rows[info.backend_session_id]
        fake.errors["kill"] = status
        async with runtime._lock:
            runtime._registry.fence(session, timed_out=True)
            cleanup = runtime._drop_session_locked(sid)
        with pytest.raises(BoxError, match=message):
            await cleanup
        assert vm.state == "running"
        assert runtime._sessions[sid] is session and session.closing
        assert runtime._occupied_session_slots() == 1
        assert session.timed_out is False and info._require_confirmed_stop is True
        with pytest.raises(BoxError, match=message):
            await runtime.delete_session(sid)
        assert vm.state == "running"
        assert runtime._occupied_session_slots() == 1
        assert session.timed_out is False and info._require_confirmed_stop is True
        assert (
            runtime._timeout_retirements.match(
                session.workspace_key,
                session.placement_generation,
                sid,
                info.session_generation,
            )
            is None
        )

        fake.errors.clear()
        await runtime.delete_session(sid)
        assert vm.state == "stopped"
        assert runtime._occupied_session_slots() == 0
    finally:
        fake.errors.clear()
        await runtime.shutdown()


@pytest.fixture
async def byok_runtime(provider, tmp_path, monkeypatch):
    _, spec = provider
    runtime = BoxRuntime(Mock(), data_dir=tmp_path)
    monkeypatch.setattr(
        runtime._providers, "allows_workspace_connection", lambda _profile, _cfg: True
    )
    runtime.init({"backend": "e2b"})
    await runtime.initialize()
    try:
        yield (
            runtime,
            spec.model_copy(
                update={
                    "credential_source": "workspace",
                    "sandbox_config_revision": None,
                    "cmd": "slow",
                }
            ),
        )
    finally:
        await runtime.shutdown()


@pytest.fixture
async def byok_probe(byok_runtime, provider):
    runtime, spec = byok_runtime
    fake, _ = provider
    created = await runtime.create_session(spec, _CTX)
    session = runtime._sessions[created["session_id"]]
    bound = spec.model_copy(
        update={"expected_session_generation": session.info.session_generation}
    )
    session.liveness_checked_at = None
    fake.calls.clear()
    return runtime, bound, session, fake, fake.rows[session.info.backend_session_id]


async def test_byok_reuses_only_its_live_sandbox_when_detail_disabled(byok_probe):
    runtime, bound, session, fake, vm = byok_probe
    fake.errors["info"] = 404
    fake.add("other", {})
    result = await runtime.create_session(bound, _CTX)
    assert result["backend_session_id"] == vm.sandbox_id
    assert runtime._sessions[bound.session_id] is session
    assert fake.calls == [("GET", "/sandboxes")]
    marker = vm.metadata["langbot-session"]
    assert fake.queries[-1]["metadata"] == f"langbot-session={marker}"
    assert marker and marker not in str(result)


@pytest.mark.parametrize(
    "fault",
    [
        "owner",
        "untagged",
        "id",
        "duplicate",
        "paused",
        "managed",
        "durable",
        "denied",
        "list-404",
        "empty",
        "disabled",
        "timeout",
    ],
)
async def test_byok_uncertain_probe_preserves_bound_generation(
    byok_probe, fault, monkeypatch
):
    runtime, bound, session, fake, vm = byok_probe
    row = fake.detail(vm)
    if fault == "owner":
        row["metadata"] = {"langbot-session": "another-generation"}
    elif fault == "untagged":
        row["metadata"] = {}
    elif fault == "id":
        row["sandboxID"] = "foreign"
    elif fault == "paused":
        row["state"] = "paused"
    elif fault in ("managed", "durable"):
        key = (
            "langbot-managed-owner"
            if fault == "managed"
            else "langbot-durable-workspace"
        )
        row["metadata"][key] = "other"
    elif fault in ("denied", "list-404"):
        fake.errors["list"] = 403 if fault == "denied" else 404
    elif fault in ("empty", "disabled"):
        fake.errors["info"] = 401 if fault == "empty" else 404
        if fault == "disabled":
            # Some providers omit the error code required by the E2B SDK.
            monkeypatch.setattr(
                fake,
                "error",
                lambda status: web.json_response(
                    {"error": "route disabled"}, status=status
                ),
            )
    elif fault == "timeout":
        monkeypatch.setattr(
            e2b_backend._AsyncSandbox,
            "list",
            Mock(side_effect=TimeoutError(fake.api_key)),
        )
    rows = [row, row] if fault == "duplicate" else [row]
    fake.listings.append([] if fault in ("empty", "disabled") else rows)
    with pytest.raises(BoxBackendUnavailableError) as error:
        await runtime.create_session(bound, _CTX)
    assert fake.api_key not in str(error.value)
    assert all(method == "GET" for method, _ in fake.calls)
    assert runtime._sessions[bound.session_id] is session and not session.closing
    assert session.lease_count == 0 and vm.state == "running"


async def test_byok_list_miss_needs_explicit_confirmation(byok_probe):
    runtime, bound, session, fake, vm = byok_probe
    fake.listings.append([])
    await runtime.create_session(bound, _CTX)
    assert fake.calls == [("GET", "/sandboxes"), ("GET", f"/sandboxes/{vm.sandbox_id}")]
    session.liveness_checked_at = None
    fake.disappear(vm.sandbox_id)
    with pytest.raises(BoxSessionNotFoundError):
        await runtime.create_session(bound, _CTX)
    assert all(method != "POST" for method, _ in fake.calls)


async def test_cleanup_timeout_requires_stop_without_command_recovery(
    byok_runtime, provider, monkeypatch
):
    runtime, spec = byok_runtime
    fake, _ = provider
    sid = namespace_session_id(_CONTEXT, "cleanup")
    await runtime.create_session(spec.model_copy(update={"session_id": sid}), _CONTEXT)
    session = runtime._sessions[sid]
    result = BoxExecutionResult(
        session_id=sid,
        backend_name="e2b",
        status=BoxExecutionStatus.TIMED_OUT,
        exit_code=None,
        duration_ms=1000,
    )
    monkeypatch.setattr(session.backend, "exec", AsyncMock(return_value=result))
    fake.errors["kill"] = 404
    try:
        with pytest.raises(BoxError, match="cleanup failed"):
            await runtime.cleanup_run_files(sid, "current", _CONTEXT)
        await _wait_until(lambda: not runtime._closing_session_tasks)
        assert runtime._sessions.get(sid) is session and session.closing
        assert session.info._require_confirmed_stop and not session.timed_out
        assert runtime._occupied_session_slots() == 1
    finally:
        fake.errors.clear()
    await runtime.delete_session(sid)
    assert runtime._occupied_session_slots() == 0


async def _retire_by_timeout(runtime, spec, monkeypatch):
    created = await runtime.create_session(spec, _CONTEXT)
    session = runtime._sessions[created["session_id"]]
    result = BoxExecutionResult(
        session_id=spec.session_id,
        backend_name="e2b",
        status=BoxExecutionStatus.TIMED_OUT,
        exit_code=None,
        duration_ms=1000,
    )
    monkeypatch.setattr(session.backend, "exec", AsyncMock(return_value=result))
    monkeypatch.setattr(session.backend, "check_workspace_quota", AsyncMock())
    assert (
        await runtime.execute(spec, _CONTEXT)
    ).status == BoxExecutionStatus.TIMED_OUT
    assert (
        spec.session_id not in runtime._sessions
        and spec.session_id not in runtime._closing_sessions
    )
    return created["session_generation"]


async def test_byok_timeout_recovery_requires_same_connection(
    byok_runtime, monkeypatch
):
    runtime, spec = byok_runtime
    old = await _retire_by_timeout(runtime, spec, monkeypatch)
    recovery = spec.model_copy(update={"recover_from_generation": old})
    changed = recovery.model_copy(
        update={
            "e2b_config": spec.e2b_config.model_copy(
                update={"api_key": "different-key"}
            ),
        }
    )
    with pytest.raises(BoxSessionNotFoundError, match="timeout recovery generation"):
        await runtime.create_session(changed, _CONTEXT)
    replacement = await runtime.create_session(recovery, _CONTEXT)
    assert replacement["session_generation"] != old
    with pytest.raises(BoxSessionNotFoundError, match="timeout recovery generation"):
        await runtime.create_session(changed, _CONTEXT)


@pytest.mark.parametrize(
    "original,requested",
    [
        ("assistant", "other"),
        ("assistant", None),
        (None, "assistant"),
        ("assistant", "assistant"),
    ],
)
async def test_timeout_recovery_requires_same_durable_owner(
    byok_runtime, monkeypatch, original, requested
):
    runtime, spec = byok_runtime
    spec = spec.model_copy(update={"durable_workspace": original})
    old = await _retire_by_timeout(runtime, spec, monkeypatch)
    recovery = spec.model_copy(
        update={"recover_from_generation": old, "durable_workspace": requested}
    )
    if original != requested:
        with pytest.raises(
            BoxSessionNotFoundError, match="timeout recovery generation"
        ):
            await runtime.create_session(recovery, _CONTEXT)
    else:
        replacement = await runtime.create_session(recovery, _CONTEXT)
        assert replacement["session_generation"] != old
        assert runtime._sessions[spec.session_id].info.durable_workspace == original


@pytest.mark.parametrize("reset_id", [None, "s-new-limits"])
async def test_delete_sleeping_workspace_revokes_timeout_recovery(
    byok_runtime, monkeypatch, reset_id
):
    runtime, spec = byok_runtime
    spec = spec.model_copy(update={"durable_workspace": "assistant"})
    old = await _retire_by_timeout(runtime, spec, monkeypatch)
    key = (_CONTEXT.instance_uuid, _CONTEXT.workspace_uuid)
    proof = (key, _CONTEXT.placement_generation, spec.session_id, old)
    assert runtime._timeout_retirements.match(*proof) is not None
    assert await runtime.delete_durable_workspace(
        spec.model_copy(update={"session_id": reset_id or spec.session_id}), _CONTEXT
    )
    assert runtime._timeout_retirements.match(*proof) is None
    with pytest.raises(BoxSessionNotFoundError, match="timeout recovery generation"):
        await runtime.create_session(
            spec.model_copy(update={"recover_from_generation": old}), _CONTEXT
        )


async def test_byok_exec_timeout_with_failed_cleanup_is_not_retryable(
    provider, tmp_path, monkeypatch
):
    fake, spec = provider
    runtime = BoxRuntime(Mock(), data_dir=tmp_path)
    monkeypatch.setattr(
        runtime._providers, "allows_workspace_connection", lambda _profile, _cfg: True
    )
    runtime.init({"backend": "e2b"})
    await runtime.initialize()
    try:
        spec = spec.model_copy(update={"credential_source": "workspace", "cmd": "slow"})
        created = await runtime.create_session(spec, _CONTEXT)
        sid = created["session_id"]
        session = runtime._sessions[sid]
        result = BoxExecutionResult(
            session_id=sid,
            backend_name="e2b",
            status=BoxExecutionStatus.TIMED_OUT,
            exit_code=None,
            duration_ms=1000,
        )
        monkeypatch.setattr(session.backend, "exec", AsyncMock(return_value=result))
        monkeypatch.setattr(session.backend, "check_workspace_quota", AsyncMock())
        fake.errors["kill"] = 500
        with pytest.raises(
            BoxExecutionOutcomeUnknownError,
            match="timed out and session cleanup failed: .*Failed to stop E2B sandbox",
        ):
            await runtime.execute(spec, _CONTEXT)
        assert runtime._sessions[sid] is session and session.closing
        assert runtime._occupied_session_slots() == 1
        assert (
            runtime._timeout_retirements.match(
                session.workspace_key,
                session.placement_generation,
                sid,
                session.info.session_generation,
            )
            is None
        )
    finally:
        fake.errors.clear()
        await runtime.shutdown()


@pytest.mark.parametrize(
    "concurrent_delete", [False, True], ids=["post-quota", "explicit-delete"]
)
async def test_byok_timeout_requires_stop_without_retirement(
    provider, tmp_path, monkeypatch, concurrent_delete
):
    fake, spec = provider
    runtime = BoxRuntime(Mock(), data_dir=tmp_path)
    monkeypatch.setattr(
        runtime._providers, "allows_workspace_connection", lambda _profile, _cfg: True
    )
    runtime.init({"backend": "e2b"})
    await runtime.initialize()
    try:
        spec = spec.model_copy(update={"credential_source": "workspace", "cmd": "slow"})
        sid = (await runtime.create_session(spec, _CONTEXT))["session_id"]
        session = runtime._sessions[sid]
        vm = fake.rows[session.info.backend_session_id]
        fake.errors["kill"] = 404
        result = BoxExecutionResult(
            session_id=sid,
            backend_name="e2b",
            status=BoxExecutionStatus.TIMED_OUT,
            exit_code=None,
            duration_ms=1000,
        )
        started, closing = asyncio.Event(), asyncio.Event()

        async def execute(info, spec):
            started.set()
            if concurrent_delete:
                await asyncio.wait_for(closing.wait(), 2)
                assert session.closing
            return result

        async def quota(session, spec, phase):
            if phase == "after execution" and not concurrent_delete:
                raise BoxValidationError("quota exceeded")

        monkeypatch.setattr(session.backend, "exec", execute)
        monkeypatch.setattr(runtime, "_enforce_network_workspace_quota", quota)
        if concurrent_delete:
            drop = runtime._drop_session_locked

            def drop_and_signal(session_id):
                task = drop(session_id)
                closing.set()
                return task

            monkeypatch.setattr(runtime, "_drop_session_locked", drop_and_signal)
            execution = asyncio.create_task(runtime.execute(spec, _CONTEXT))
            await asyncio.wait_for(started.wait(), 2)
            with pytest.raises(BoxError, match="deletion has not been confirmed"):
                await runtime.delete_session(sid)
            assert (await execution).status == BoxExecutionStatus.TIMED_OUT
        else:
            with pytest.raises(BoxError, match="deletion has not been confirmed"):
                await runtime.execute(spec, _CONTEXT)

        assert session.info._require_confirmed_stop and not session.timed_out
        assert (
            runtime._sessions[sid] is session and runtime._occupied_session_slots() == 1
        )
        assert vm.state == "running"
        assert (
            runtime._timeout_retirements.match(
                session.workspace_key,
                session.placement_generation,
                sid,
                session.info.session_generation,
            )
            is None
        )
        fake.errors.clear()
        await runtime.delete_session(sid)
        assert vm.state == "stopped" and runtime._occupied_session_slots() == 0
    finally:
        fake.errors.clear()
        await runtime.shutdown()


async def test_failed_delete_retains_capacity_until_retry(managed, provider):
    runtime, session, vm = managed
    fake, _ = provider
    fake.errors["kill"] = 404
    fake.listings.append([])
    with pytest.raises(BoxError, match="deletion has not been confirmed"):
        await runtime.delete_session(session.info.session_id)
    assert runtime._occupied_session_slots() == 1
    assert vm.state == "running"
    fake.errors.clear()
    await runtime.delete_session(session.info.session_id)
    assert vm.state == "stopped"
    assert runtime._occupied_session_slots() == 0


async def test_confirmation_error_retains_receipt_and_cause(managed, provider):
    runtime, session, _ = managed
    fake, _ = provider
    recovery = runtime._managed_recovery
    with pytest.raises(BoxError) as error:
        await recovery.confirm_stopped(session.recovery_owner, session.workspace_key)
    assert isinstance(error.value.__cause__, BoxError)
    assert fake.api_key not in str(error.value)
    assert runtime.event_counts.snapshot()["recovery.confirm_stopped_failed"] == 1


@pytest.mark.parametrize("operation", ["create", "kill"])
async def test_lost_ack_restart_rechecks_paginated_listing(
    provider, tmp_path, monkeypatch, operation
):
    fake, spec = provider
    first = await _start(tmp_path)
    monkeypatch.setattr(
        first._providers, "allows_workspace_connection", lambda _profile, _cfg: True
    )
    try:
        await first.upsert_sandbox_admission_grant(_grant(_CTX))
        # Simulate a crash before the online worker can consume the receipt.
        monkeypatch.setattr(first._managed_recovery, "retry", lambda: None)
        fake.lost_ack[operation] = 500
        if operation == "create":
            # Bound the retry deadline so the test exercises uncertain-start tracking
            # and retry gating without sleeping for the 60s production queue window.
            monkeypatch.setattr(first, "queue_timeout", 0.35)
            with pytest.raises(BoxQueueTimeoutError):
                await first.create_session(spec, _CTX)
            (vm,) = fake.rows.values()
            assert vm.state == "running"
        else:
            created = await first.create_session(spec, _CTX)
            session = first._sessions[created["session_id"]]
            vm = fake.rows[session.info.backend_session_id]
            with pytest.raises(BoxError) as error:
                await session.backend.stop_session(session.info)
            assert error.value.__cause__ is not None
            assert fake.api_key not in str(error.value)
            assert vm.state == "stopped"
        other = fake.add("unrelated", {"workspace": "another"})
        stale = [other.summary(), {**vm.summary(), "state": "running"}]
    finally:
        await _stop(first, crash=True)
    fake.lost_ack.clear()
    fake.listings.extend([stale, stale])
    second = await _start(tmp_path)
    monkeypatch.setattr(
        second._providers, "allows_workspace_connection", lambda _profile, _cfg: True
    )
    try:
        recovery = second._managed_recovery
        await asyncio.wait_for(recovery._worker, timeout=5)
        assert any(q.get("nextToken") == "1" for q in fake.queries)
        if operation == "kill":
            assert ("GET", f"/sandboxes/{vm.sandbox_id}") in fake.calls
        assert vm.state == "stopped"
        assert recovery.pending_count == 0
        assert other.state == "running"
    finally:
        await _stop(second)


async def test_durable_workspace_offline_delete_requires_confirmed_stop(
    managed, provider, monkeypatch
):
    _, session, _ = managed
    fake, _ = provider
    vm = fake.add("durable-offline", {e2b_backend._DURABLE_METADATA: "owner-1"})
    monkeypatch.setattr(e2b_backend, "_check_e2b_available", lambda: True)
    fake.errors["kill"] = 404
    with pytest.raises(BoxError, match="E2B deletion has not been confirmed"):
        await session.backend.delete_durable_workspace("owner-1")
    assert ("GET", f"/sandboxes/{vm.sandbox_id}") in fake.calls
    assert vm.state == "running"
    fake.disappear(vm.sandbox_id)
    await session.backend.delete_durable_workspace("owner-1")
    assert vm.state == "stopped"
