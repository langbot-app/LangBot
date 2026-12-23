"""A fresh Box Runtime must reconcile only its own managed E2B resources."""

from __future__ import annotations

import asyncio
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import e2b
import httpx
import pytest

from tests.helpers.fake_e2b import SandboxStore, page

from langbot_plugin.box import e2b_backend, e2b_recovery, managed_recovery
from langbot_plugin.box.errors import BoxError
from langbot_plugin.box.models import (
    BoxSpec,
    E2BConnectionConfig,
    SandboxAdmissionRevocation,
)
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id
from langbot_plugin.workspace import workspace_namespace

from .test_admission import _context, _grant

_OWNER = "langbot-managed-owner"
_CONTROL_TOKEN = "fixture-only-control-token-for-restart-0123456789"
_LOG = logging.getLogger(__name__)

_CONNECTION = {"api_url": "https://provider.invalid", "api_key": "fixture-key"}
_WORKSPACE = ("instance", "workspace")
_SCOPE = workspace_namespace(*_WORKSPACE)


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("LANGBOT_BOX_CONTROL_TOKEN", _CONTROL_TOKEN)
    return managed_recovery.ManagedSandboxRecovery(tmp_path, "instance", _LOG)


def _receipt(owner="owner", sandbox="target"):
    return managed_recovery._Receipt(
        owner=owner,
        runtime="instance",
        scope=_SCOPE,
        placement=1,
        connection=_CONNECTION.copy(),
        created=1000,
        sandbox=sandbox,
        provider="e2b",
    )


def _listing(monkeypatch, *pages):
    """Bound requests even if an unsupported state keeps getting retried."""
    queries = []

    async def send(client, request, **kwargs):
        assert len(queries) < len(pages), "unexpected listing retry"
        assert request.extensions["timeout"]["read"] == 10
        assert request.url.path == "/v2/sandboxes"
        assert request.url.params["metadata"] == f"{_OWNER}=owner"
        queries.append(dict(request.url.params))
        status, rows, token = pages[len(queries) - 1]
        headers = {"x-next-token": token} if token else {}
        return httpx.Response(status, json=rows, headers=headers, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return queries


def _row(sandbox="target", state="running", owner="owner"):
    return {"sandboxID": sandbox, "state": state, "metadata": {_OWNER: owner}}


@pytest.mark.parametrize("status", [400, 422])
async def test_pausing_fallback_preserves_pagination(monkeypatch, status):
    queries = _listing(
        monkeypatch,
        (status, {}, None),
        (200, [_row(), _row("other", owner="foreign")], "cursor"),
        (200, [_row(), _row("second", "paused")], None),
    )
    states = await e2b_recovery.managed_sandbox_states(
        _CONNECTION, "owner", include_pausing=True, expected_id="target"
    )
    assert states == {"target": "running", "second": "paused"}
    assert [(q["state"], q.get("nextToken")) for q in queries] == [
        ("running,paused,pausing", None),
        ("running,paused", None),
        ("running,paused", "cursor"),
    ]


@pytest.mark.parametrize(
    "pausing, first, status",
    [(False, None, 400), (True, None, 503), (True, 200, 422), (True, 400, 400)],
)
async def test_listing_never_retries_other_errors(monkeypatch, pausing, first, status):
    pages = [] if first is None else [(first, [], "cursor" if first == 200 else None)]
    queries = _listing(monkeypatch, *pages, (status, {}, None))
    with pytest.raises(httpx.HTTPStatusError) as error:
        await e2b_recovery.managed_sandbox_states(
            _CONNECTION, "owner", include_pausing=pausing
        )
    assert error.value.response.status_code == status
    assert len(queries) == len(pages) + 1


async def test_owned_ids_filters_foreign_rows_across_pages(recovery, monkeypatch):
    _listing(
        monkeypatch,
        (200, [{}, _row(42, owner="foreign"), _row()], "next"),
        (200, [_row("second")], None),
    )
    assert await recovery._owned_ids(_receipt()) == {"target", "second"}


@pytest.mark.parametrize(
    "rows, message",
    [
        ({}, "Invalid E2B sandbox listing"),
        ([_row(42)], "Invalid E2B sandbox ID"),
        ([_row("")], "Invalid E2B sandbox ID"),
        ([_row(), _row(state="paused")], "Inconsistent E2B sandbox state"),
        ([_row(owner="foreign")], "E2B sandbox owner changed"),
    ],
)
async def test_unreliable_listing_cannot_prove_absence(monkeypatch, rows, message):
    _listing(monkeypatch, (200, rows, None))
    with pytest.raises(BoxError, match=message):
        await e2b_recovery.managed_sandbox_states(
            _CONNECTION, "owner", expected_id="target"
        )


async def test_unidentified_owned_row_keeps_receipt_pending(recovery, monkeypatch):
    _listing(monkeypatch, (200, [{"metadata": {_OWNER: "owner"}}], None))
    recovery._save(_receipt(sandbox=None))
    await recovery.restore()
    await recovery._worker
    assert recovery.workspace_slots(_WORKSPACE) == 1
    assert recovery._owners() == {"owner": _SCOPE}


@pytest.mark.parametrize("age, expired", [(299.99, False), (300, True)])
async def test_unmatched_create_grace(recovery, monkeypatch, age, expired):
    record = _receipt(sandbox=None)
    monkeypatch.setattr(
        managed_recovery, "time", SimpleNamespace(time=lambda: record.created + age)
    )
    monkeypatch.setattr(recovery, "_owned_ids", AsyncMock(return_value=set()))
    assert await recovery._remove(record) is expired


@pytest.mark.parametrize(
    "sandbox, message",
    [(None, "Ambiguous sandbox creation"), ("target", "different sandbox")],
)
async def test_conflicting_markers_never_authorize_cleanup(
    recovery, monkeypatch, sandbox, message
):
    monkeypatch.setattr(
        e2b_recovery,
        "managed_sandbox_states",
        AsyncMock(return_value={"a": "running", "b": "running"}),
    )
    with pytest.raises(BoxError, match=message):
        await recovery._remove(_receipt(sandbox=sandbox))


@pytest.mark.parametrize(
    "result", ["missing", "verified", "wrong_id", "wrong_owner", "untagged"]
)
async def test_list_miss_requires_provider_confirmation(recovery, monkeypatch, result):
    info = SimpleNamespace(
        sandbox_id="other" if result == "wrong_id" else "target",
        metadata=None
        if result == "untagged"
        else {_OWNER: "other" if result == "wrong_owner" else "owner"},
    )
    lookup = AsyncMock(return_value=info)
    if result == "missing":
        lookup.side_effect = e2b.SandboxNotFoundException("not found")
    kill = AsyncMock(return_value=True)
    monkeypatch.setattr(e2b.AsyncSandbox, "get_info", lookup)
    monkeypatch.setattr(e2b.AsyncSandbox, "kill", kill)
    monkeypatch.setattr(
        e2b_recovery, "managed_sandbox_states", AsyncMock(return_value={})
    )
    options = dict(sandbox_id="target", request_timeout=10, debug=False, **_CONNECTION)
    if result in ("missing", "verified"):
        assert await recovery._remove(_receipt()) is True
    else:
        with pytest.raises(BoxError, match="ownership could not be verified"):
            await recovery._remove(_receipt())
    lookup.assert_awaited_once_with(**options)
    if result == "verified":
        kill.assert_awaited_once_with(**options)
    else:
        kill.assert_not_awaited()


@pytest.mark.parametrize("deleted", [False, True])
async def test_unconfirmed_deletion_retains_sandbox(recovery, monkeypatch, deleted):
    listing = AsyncMock(return_value={"target": "running"})
    monkeypatch.setattr(e2b_recovery, "managed_sandbox_states", listing)
    monkeypatch.setattr(e2b.AsyncSandbox, "kill", AsyncMock(return_value=deleted))
    monkeypatch.setattr(e2b.AsyncSandbox, "get_info", AsyncMock(return_value=_row()))
    with pytest.raises(BoxError, match="deletion has not been confirmed"):
        await recovery._remove(_receipt())
    assert listing.await_count == (2 if deleted else 1)


async def test_empty_journal_does_not_create_worker_or_db(recovery):
    await recovery.restore()
    assert not recovery.db.exists()
    assert recovery.pending_count == 0
    assert recovery._worker is None


@pytest.mark.parametrize("field", ["runtime", "owner", "scope"])
async def test_mismatched_receipt_cannot_release_capacity(recovery, monkeypatch, field):
    record = _receipt()
    setattr(record, field, "other")
    recovery._save(record)
    with recovery._journal() as db:
        db.execute("UPDATE sessions SET owner = ?, scope = ?", ("owner", _SCOPE))
    remove = AsyncMock()
    monkeypatch.setattr(recovery, "_remove", remove)
    await recovery.restore()
    await recovery._worker
    remove.assert_not_awaited()
    assert recovery.workspace_slots(_WORKSPACE) == 1
    assert recovery._owners() == {"owner": _SCOPE}


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_tokenless_journal_is_private(recovery, monkeypatch):
    monkeypatch.delenv("LANGBOT_BOX_CONTROL_TOKEN")
    record = _receipt()
    assert _CONNECTION["api_key"] not in repr(record)
    recovery._save(record)
    assert recovery.root.stat().st_mode & 0o777 == 0o700
    assert (recovery.root / "recovery.key").stat().st_mode & 0o777 == 0o600
    assert recovery._load("owner", _SCOPE) == record


async def test_retry_deadline_and_slot_accounting(recovery, monkeypatch):
    clock = Mock()
    clock.monotonic.return_value = 100
    monkeypatch.setattr(managed_recovery, "time", clock)
    remove = AsyncMock(return_value=False)
    monkeypatch.setattr(recovery, "_remove", remove)
    for owner in ("first", "second"):
        recovery._save(_receipt(owner))
    await recovery.restore()
    worker = recovery._worker
    await worker
    assert recovery.workspace_slots(_WORKSPACE) == 2
    await recovery.forget("unknown")
    assert dict(recovery._slots) == {_SCOPE: 2}
    await recovery.forget("first")
    assert recovery.workspace_slots(_WORKSPACE) == 1
    clock.monotonic.return_value = 114.99
    recovery.retry()
    assert recovery._worker is worker
    clock.monotonic.return_value = 115
    remove.return_value = True
    recovery.retry()
    await recovery._worker
    assert remove.await_count == 3
    assert recovery.pending_count == 0
    assert not recovery._slots
    assert not recovery._owners()


async def test_recovery_wait_limits_and_concurrency(recovery, monkeypatch):
    for i in range(5):
        recovery._save(_receipt(str(i)))
    waits = []
    active = peak = 0

    async def inline(func, *args):
        # Keep journal reads from introducing scheduling gaps between workers.
        return func(*args)

    async def wait_for(operation, timeout):
        waits.append(timeout)
        return await operation

    async def remove(record):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return False

    monkeypatch.setattr(managed_recovery, "run_blocking_with_backpressure", inline)
    monkeypatch.setattr(
        managed_recovery, "asyncio", Mock(wraps=asyncio, wait_for=wait_for)
    )
    monkeypatch.setattr(recovery, "_remove", remove)
    monkeypatch.setattr(recovery, "_owned_ids", AsyncMock(return_value=set()))
    await recovery.restore()
    await recovery._worker
    assert peak == 4
    assert waits == [30] * 5
    await recovery.confirm_stopped("0", _WORKSPACE)
    assert waits == [30] * 5 + [15]


async def test_stop_joins_cancelled_worker(recovery):
    recovery._worker = asyncio.create_task(asyncio.sleep(60))
    worker = recovery._worker
    await recovery.stop()
    assert worker.cancelled()
    assert recovery._worker is None


class _Provider(SandboxStore):
    """Exercise pagination including responses missing optional SDK fields."""

    def __init__(self, monkeypatch):
        super().__init__()
        self.calls = []
        self.created = []
        for key in (
            "E2B_API_KEY",
            "E2B_API_URL",
            "E2B_SANDBOX_URL",
            "LANGBOT_BOX_CONFIG",
            "LANGBOT_BOX_INSTANCE_ID",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("LANGBOT_BOX_CONTROL_TOKEN", _CONTROL_TOKEN)
        monkeypatch.setattr(e2b_backend, "_AsyncSandbox", None)
        monkeypatch.setattr(e2b_backend, "_e2b_available", None)
        monkeypatch.setattr(e2b_backend, "_CommandResult", None)
        monkeypatch.setattr(httpx.AsyncClient, "send", self.list)
        for operation in ("create", "get_info", "kill"):
            monkeypatch.setattr(e2b.AsyncSandbox, operation, getattr(self, operation))

    async def create(self, *, metadata=None, **options):
        self.calls.append(("create", None, options))
        row = self.add(uuid4().hex, dict(metadata or {}), e2b.SandboxState.RUNNING)
        self.created.append(row)
        return row

    async def list(self, request, **kwargs):
        assert request.method == "GET" and request.url.path == "/v2/sandboxes"
        params = request.url.params
        self.calls.append(
            (
                "list",
                params,
                {
                    "api_url": str(request.url).split("/v2/")[0],
                    "api_key": request.headers["x-api-key"],
                },
            )
        )
        # The provider may return unrelated rows even with a metadata filter.
        items, headers = page(
            [row.summary() for row in self.rows.values()], params, page_size=1
        )
        return httpx.Response(200, json=items, headers=headers, request=request)

    async def get_info(self, sandbox_id, **options):
        self.calls.append(("get_info", sandbox_id, options))
        return self.rows[sandbox_id]

    async def kill(self, sandbox_id, **options):
        self.calls.append(("kill", sandbox_id, options))
        return self.rows.pop(sandbox_id, None) is not None


def _cloud_config():
    return {
        "backend": "opensandbox",
        "admission": {
            "required": True,
            "required_backend": "opensandbox",
            "workspace_backends": ["e2b"],
            "workspace_e2b_allowed_hosts": ["*.e2b.app", "*.example.invalid"],
            "read_only_rootfs": False,
        },
    }


async def _start(root):
    runtime = BoxRuntime(
        _LOG, backends=[e2b_backend.E2BSandboxBackend(_LOG)], data_dir=root
    )
    runtime.init(_cloud_config())
    runtime.get_readiness = AsyncMock(
        return_value={"mode": "grant_enforced", "ready": True}
    )
    await runtime.initialize()
    worker = runtime._managed_recovery._worker
    if worker is not None:
        await asyncio.wait_for(worker, timeout=5)
    return runtime


async def _stop(runtime, *, crash=False):
    await runtime.stop_background_reaper()
    await runtime.event_loop_monitor.stop()
    if crash:
        # Simulate process exit: release the data-dir lock without session shutdown.
        runtime._identity.release()
    else:
        await runtime.shutdown()


async def _create(runtime, ctx, connection=None):
    await runtime.upsert_sandbox_admission_grant(_grant(ctx))
    spec = BoxSpec(
        session_id=namespace_session_id(ctx, "global"),
        backend="e2b",
        e2b_config=connection or E2BConnectionConfig(api_key="workspace-test-key"),
        credential_source="workspace",
    )
    await runtime.create_session(spec, ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [e2b.SandboxState.RUNNING, e2b.SandboxState.PAUSED])
async def test_crash_recovers_only_the_recorded_byo_sandbox(
    tmp_path, monkeypatch, state
):
    provider = _Provider(monkeypatch)
    root = tmp_path / "crashed"
    key = "byo-secret-" + uuid4().hex
    first = await _start(root)
    try:
        await _create(
            first,
            _context(),
            E2BConnectionConfig(
                api_key=key,
                api_url="https://byo.example.invalid",
                sandbox_url="https://data.example.invalid",
            ),
        )
        (row,) = provider.created
        sandbox_id, metadata = row.sandbox_id, row.metadata
    finally:
        await _stop(first, crash=True)
    del first
    provider.rows.pop(sandbox_id)
    provider.created.clear()
    owner = metadata[_OWNER]
    assert UUID(owner).version == 4
    for path in root.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert key.encode() not in data and _CONTROL_TOKEN.encode() not in data

    other = await _start(tmp_path / "active")
    try:
        await _create(other, _context())
        await _create(other, _context(workspace="workspace-b"))
        active_ids = {row.sandbox_id for row in provider.created}
        assert len(active_ids) == 2
        assert len({owner, *(row.metadata[_OWNER] for row in provider.created)}) == 3
        provider.add("untagged", {})
        provider.add("different-owner", {_OWNER: uuid4().hex})
        provider.add("different-id", metadata.copy())
        provider.add(sandbox_id, metadata, state)
        provider.calls.clear()
        # No BYO config, grant, or session is supplied to the replacement process.
        replacement = await _start(root)
        try:
            assert set(provider.rows) == {
                *active_ids,
                "untagged",
                "different-owner",
                "different-id",
            }
            listed = [query for method, query, _ in provider.calls if method == "list"]
            assert any(
                query["metadata"] == f"{_OWNER}={owner}"
                and query["state"] == "running,paused"
                for query in listed
            )
            assert [
                value for method, value, _ in provider.calls if method == "kill"
            ] == [sandbox_id]
            for method, _, options in provider.calls:
                if method in ("list", "kill"):
                    assert options["api_key"] == key
                    assert options["api_url"] == "https://byo.example.invalid"
        finally:
            await _stop(replacement)
        provider.calls.clear()
        await _stop(await _start(root))
        assert provider.calls == []
    finally:
        await _stop(other)


@pytest.mark.asyncio
async def test_workspace_revoke_is_not_repeated_after_restart(tmp_path, monkeypatch):
    provider = _Provider(monkeypatch)
    runtime = await _start(tmp_path)
    ctx = _context()
    try:
        await _create(runtime, ctx)
        (row,) = provider.created
        assert UUID(row.metadata[_OWNER]).version == 4
        await runtime.revoke_sandbox_admission_grant(
            SandboxAdmissionRevocation(
                instance_uuid=ctx.instance_uuid,
                workspace_uuid=ctx.workspace_uuid,
                entitlement_revision=2,
            )
        )
        assert not provider.rows
        assert [value for method, value, _ in provider.calls if method == "kill"] == [
            row.sandbox_id
        ]
    finally:
        await _stop(runtime)
    provider.calls.clear()
    restarted = await _start(tmp_path)
    await _stop(restarted)
    assert provider.calls == []


@pytest.mark.asyncio
async def test_a_known_id_with_different_ownership_cannot_be_reaped(
    tmp_path, monkeypatch
):
    provider = _Provider(monkeypatch)
    runtime = await _start(tmp_path)
    try:
        await _create(runtime, _context())
    finally:
        await _stop(runtime, crash=True)

    (row,) = provider.created
    row.metadata[_OWNER] = uuid4().hex
    provider.calls.clear()
    await _stop(await _start(tmp_path))
    assert row.sandbox_id in provider.rows
    assert any(method == "list" for method, _, _ in provider.calls)
    assert not any(method == "kill" for method, _, _ in provider.calls)


async def test_lost_create_reply_recovers_by_unique_marker(tmp_path, monkeypatch):
    provider = _Provider(monkeypatch)
    runtime = await _start(tmp_path)

    async def lose_reply(**kwargs):
        await provider.create(**kwargs)
        raise TimeoutError("response lost after creation")

    monkeypatch.setattr(e2b.AsyncSandbox, "create", lose_reply)
    # Simulate process death before the failed request can initiate recovery.
    monkeypatch.setattr(runtime._managed_recovery, "retry", lambda: None)
    runtime.queue_timeout = 0.1
    with pytest.raises(BoxError):
        await _create(runtime, _context())
    assert (await runtime.get_capacity(_context()))["used"] == 1
    await _stop(runtime, crash=True)
    assert len(provider.rows) == 1
    provider.add("legacy", {})
    restarted = await _start(tmp_path)
    try:
        assert list(provider.rows) == ["legacy"]
    finally:
        await _stop(restarted)


async def test_recovery_retries_without_exposing_or_reusing_a_slot(
    tmp_path, monkeypatch, caplog
):
    from langbot_plugin.box.errors import BoxQueueTimeoutError

    provider = _Provider(monkeypatch)
    first = await _start(tmp_path)
    ctx = _context()
    await _create(first, ctx)
    await _stop(first, crash=True)

    async def busy(**kwargs):
        raise RuntimeError("sensitive response " + kwargs["api_key"])

    monkeypatch.setattr(e2b.AsyncSandbox, "kill", busy)
    restarted = await _start(tmp_path)
    try:
        assert "workspace-test-key" not in caplog.text
        await restarted.upsert_sandbox_admission_grant(_grant(ctx))
        assert (await restarted.get_capacity(ctx))["used"] == 1
        restarted.queue_timeout = 0.15
        with pytest.raises(BoxQueueTimeoutError):
            await _create(restarted, ctx)
        # Unrelated work can proceed even if this account is unavailable.
        other = _context(workspace="other")
        await _create(restarted, other)
        old, new = provider.created
        monkeypatch.setattr(e2b.AsyncSandbox, "kill", provider.kill)
        recovery = restarted._managed_recovery
        recovery._retry_at = 0
        recovery.retry()
        await asyncio.wait_for(recovery._worker, timeout=5)
        assert old.sandbox_id not in provider.rows
        assert new.sandbox_id in provider.rows
        assert (await restarted.get_capacity(ctx))["used"] == 0
        assert (await restarted.get_capacity(other))["used"] == 1
    finally:
        await _stop(restarted)


@pytest.mark.parametrize("outcome", ["timeout", "still_listed"])
async def test_failed_online_delete_is_retried_by_reaper(
    tmp_path, monkeypatch, outcome
):
    provider = _Provider(monkeypatch)
    runtime = await _start(tmp_path)
    ctx = _context()
    await _create(runtime, ctx)

    async def busy(**kwargs):
        if outcome == "still_listed":
            return True
        raise TimeoutError

    monkeypatch.setattr(e2b.AsyncSandbox, "kill", busy)
    try:
        with pytest.raises(BoxError):
            await runtime.revoke_sandbox_admission_grant(
                SandboxAdmissionRevocation(
                    instance_uuid=ctx.instance_uuid,
                    workspace_uuid=ctx.workspace_uuid,
                    entitlement_revision=2,
                )
            )
        assert (await runtime.get_status())["active_sessions"] == 1
        monkeypatch.setattr(e2b.AsyncSandbox, "kill", provider.kill)
        async with runtime._lock:
            tasks = await runtime._reap_expired_sessions_locked()
        await asyncio.gather(*tasks)
        assert not provider.rows
        assert (await runtime.get_status())["active_sessions"] == 0
    finally:
        await _stop(runtime)


async def test_control_token_rotation_cannot_redirect_deletion(tmp_path, monkeypatch):
    provider = _Provider(monkeypatch)
    first = await _start(tmp_path)
    await _create(first, _context())
    await _stop(first, crash=True)
    provider.calls.clear()
    monkeypatch.setenv(
        "LANGBOT_BOX_CONTROL_TOKEN", "other-runtime-token-12345678901234567890"
    )
    locked = await _start(tmp_path)
    try:
        assert (await locked.get_status())["active_sessions"] == 1
    finally:
        await _stop(locked)
    assert not provider.calls
    assert len(provider.rows) == 1
    monkeypatch.setenv("LANGBOT_BOX_CONTROL_TOKEN", _CONTROL_TOKEN)
    await _stop(await _start(tmp_path))
    assert not provider.rows


async def test_unknown_create_never_guesses_between_multiple_ids(tmp_path, monkeypatch):
    provider = _Provider(monkeypatch)
    first = await _start(tmp_path)

    async def ambiguous(**kwargs):
        row = await provider.create(**kwargs)
        provider.add("other", row.metadata)
        raise TimeoutError

    monkeypatch.setattr(e2b.AsyncSandbox, "create", ambiguous)
    monkeypatch.setattr(first._managed_recovery, "retry", lambda: None)
    first.queue_timeout = 0.15
    with pytest.raises(BoxError):
        await _create(first, _context())
    await _stop(first, crash=True)
    restarted = await _start(tmp_path)
    try:
        assert len(provider.rows) == 2
        assert not any(method == "kill" for method, *_ in provider.calls)
        assert (await restarted.get_status())["active_sessions"] == 1
    finally:
        await _stop(restarted)


async def test_concurrent_tokenless_runtime_uses_one_private_key(tmp_path, monkeypatch):
    provider = _Provider(monkeypatch)
    monkeypatch.delenv("LANGBOT_BOX_CONTROL_TOKEN")
    runtime = await _start(tmp_path)
    await asyncio.gather(
        *(_create(runtime, _context(workspace=str(i))) for i in range(4))
    )
    await _stop(runtime, crash=True)
    assert len(provider.rows) == 4
    await _stop(await _start(tmp_path))
    assert not provider.rows


@pytest.mark.parametrize(
    "error",
    [e2b.AuthenticationException("unauthorized"), e2b.SandboxException("403: denied")],
)
async def test_rejected_key_does_not_block_the_corrected_key(
    tmp_path, monkeypatch, error
):
    provider = _Provider(monkeypatch)
    runtime = await _start(tmp_path)
    ctx = _context()

    async def reject(**kwargs):
        raise error

    try:
        monkeypatch.setattr(e2b.AsyncSandbox, "create", reject)
        with pytest.raises(BoxError, match="Failed to create"):
            await _create(runtime, ctx, E2BConnectionConfig(api_key="wrong-key"))
        assert (await runtime.get_capacity(ctx))["used"] == 0
        assert not runtime._managed_recovery._owners()
        assert not provider.calls
        monkeypatch.setattr(e2b.AsyncSandbox, "create", provider.create)
        await _create(runtime, ctx, E2BConnectionConfig(api_key="corrected"))
        assert (await runtime.get_capacity(ctx))["used"] == 1
    finally:
        await _stop(runtime)
