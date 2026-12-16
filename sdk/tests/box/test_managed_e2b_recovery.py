"""A fresh Box Runtime must reconcile only its own managed E2B resources."""

from __future__ import annotations

from unittest.mock import AsyncMock

import asyncio
import logging
from types import SimpleNamespace
from uuid import UUID, uuid4

import e2b
import httpx
import pytest

from langbot_plugin.box import e2b_backend
from langbot_plugin.box.models import (
    BoxSpec,
    E2BConnectionConfig,
    SandboxAdmissionRevocation,
)
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id

from .test_admission import _context, _grant

_OWNER = "langbot-managed-owner"
_CONTROL_TOKEN = "fixture-only-control-token-for-restart-0123456789"
_LOG = logging.getLogger(__name__)


class _Provider:
    """Exercise pagination including responses missing optional SDK fields."""

    def __init__(self, monkeypatch):
        self.rows = {}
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

    def add(self, sandbox_id, metadata, state=e2b.SandboxState.RUNNING):
        row = SimpleNamespace(sandbox_id=sandbox_id, metadata=metadata, state=state)
        self.rows[sandbox_id] = row
        return row

    async def create(self, *, metadata=None, **options):
        self.calls.append(("create", None, options))
        row = self.add(uuid4().hex, dict(metadata or {}))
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
        index = int(params.get("nextToken", 0))
        rows = list(self.rows.values())
        items = [
            {
                "sandboxID": row.sandbox_id,
                "metadata": row.metadata,
                "state": row.state.value,
            }
            for row in rows[index : index + 1]
        ]
        headers = {"x-next-token": str(index + 1)} if index + 1 < len(rows) else {}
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
    from langbot_plugin.box.errors import BoxError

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
    from langbot_plugin.box.errors import BoxError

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
    from langbot_plugin.box.errors import BoxError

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
    from langbot_plugin.box.errors import BoxError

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
