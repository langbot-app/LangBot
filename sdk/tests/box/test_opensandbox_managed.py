"""Exercise the managed OpenSandbox policy independently of self-hosted storage."""

import asyncio
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from opensandbox import Sandbox, SandboxManager

from langbot_plugin.box.managed_recovery import ManagedSandboxRecovery
from langbot_plugin.box.errors import BoxAdmissionError, BoxError, BoxValidationError
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend
from langbot_plugin.box.opensandbox_managed import (
    OWNER,
    confirm,
    connection_id,
    owned_ids,
)
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id

from .test_admission import _context, _grant

LOG = logging.getLogger(__name__)
POLICY = {
    "backend": "opensandbox",
    "managed_turn_idle_sec": 0,
    "admission": {
        "required": True,
        "required_backend": "opensandbox",
        "workspace_quota_mb": 32,
        "read_only_rootfs": False,
    },
}


def allocation(backend):
    return BoxSpec(
        session_id=namespace_session_id(_context(), "global"),
        backend="opensandbox",
        network="off",
        read_only_rootfs=False,
        cpus=1.0,
        memory_mb=1024,
        credential_source="platform",
        sandbox_config_revision=9,
        platform_connection_id=connection_id(backend._connection(), backend.image),
        managed_turn_id="a" * 32,
    )


@pytest.fixture
def account(monkeypatch, tmp_path):
    path = tmp_path / "key"
    path.write_text("fixture-key")
    for key, value in {
        "URL": "https://sandbox.example",
        "API_KEY_FILE": str(path),
        "IMAGE": "sandbox:qa",
        "CLOUD": "1",
        "EGRESS_MODE": "dns+nft",
    }.items():
        monkeypatch.setenv("LANGBOT_OPENSANDBOX_" + key, value)
    return OpenSandboxBackend(LOG)


async def test_managed_backend_discovery_is_read_only_and_restricted(
    account, tmp_path, monkeypatch
):
    monkeypatch.setattr(account, "is_available", AsyncMock(return_value=True))
    create = AsyncMock()
    monkeypatch.setattr(Sandbox, "create", create)
    runtime = BoxRuntime(LOG, backends=[account], data_dir=tmp_path)
    runtime.init(POLICY)
    await runtime.initialize()
    try:
        entries = await runtime.get_backends(refresh=True)
        (active,) = [b for b in entries if b["available"]]
        assert active["name"] == "opensandbox"
        assert active["capabilities"]["execution_probe"] is False
        assert all(
            b["reason"] == "policy_restricted" for b in entries if not b["available"]
        )
        create.assert_not_awaited()
    finally:
        await runtime.shutdown()


async def test_only_matching_managed_account_admits_platform(account, tmp_path):
    spec = allocation(account)
    account.validate_platform_connection(spec)
    for update in (
        {"platform_connection_id": None},
        {"platform_connection_id": "b" * 64},
        {"cpus": 0.5},
        {"credential_source": "workspace"},
        {"read_only_rootfs": True},
    ):
        with pytest.raises(BoxAdmissionError):
            account.validate_platform_connection(spec.model_copy(update=update))
    with pytest.raises(BoxAdmissionError):
        await account.start_session(spec)
    (tmp_path / "key").write_text("rotated-key")
    with pytest.raises(BoxAdmissionError):
        account.validate_platform_connection(spec)
    fresh = allocation(account)
    assert fresh.platform_connection_id != spec.platform_connection_id
    account.egress_enforced = False
    assert not (await account.get_readiness(strict=True))["available"]
    with pytest.raises(BoxAdmissionError):
        account.validate_platform_connection(fresh)


def info():
    return SimpleNamespace(
        id="id",
        metadata={OWNER: "owner"},
        image=SimpleNamespace(image="sandbox:qa"),
        status=SimpleNamespace(state="Running"),
    )


def test_free_grant_separates_public_assistant_and_offline_global(account, tmp_path):
    from langbot_plugin.box.models import BoxNetworkMode

    runtime = BoxRuntime(LOG, backends=[account], data_dir=tmp_path)
    runtime.init(
        {
            **POLICY,
            "admission": {**POLICY["admission"], "assistant_public_network": True},
        }
    )
    context = _context()
    grant = _grant(context).model_copy(update={"custom_scope": False})
    spec = allocation(account).model_copy(
        update={
            "session_id": "assistant",
            "network": BoxNetworkMode.ON,
            "managed_assistant": True,
        }
    )
    public = runtime._normalize_admitted_spec(spec, context, grant)
    assert public.session_id == namespace_session_id(context, "assistant")
    assert public.network == BoxNetworkMode.ON
    with pytest.raises(BoxAdmissionError, match="network access"):
        runtime._normalize_admitted_spec(
            spec.model_copy(update={"session_id": "global"}), context, grant
        )
    offline = runtime._normalize_admitted_spec(
        spec.model_copy(update={"network": BoxNetworkMode.OFF}), context, grant
    )
    assert offline.session_id == namespace_session_id(context, "assistant")
    with pytest.raises(BoxAdmissionError, match="reserved"):
        runtime._normalize_admitted_spec(
            spec.model_copy(update={"managed_assistant": False}), context, grant
        )
    assert offline.network == BoxNetworkMode.OFF


async def test_public_assistant_requires_node_and_complete_readback(
    account, monkeypatch
):
    from opensandbox.models.sandboxes import NetworkPolicy
    from langbot_plugin.box.models import BoxNetworkMode

    spec = allocation(account).model_copy(
        update={"session_id": "assistant", "network": BoxNetworkMode.ON}
    )
    monkeypatch.delenv("LANGBOT_OPENSANDBOX_NODE_IPS", raising=False)
    with pytest.raises(BoxAdmissionError, match="node addresses"):
        account.validate_platform_connection(spec)
    monkeypatch.setenv("LANGBOT_OPENSANDBOX_NODE_IPS", "8.8.4.4")
    account.validate_platform_connection(spec)
    expected = account._network_policy(spec.network)
    assert expected.default_action == "allow"
    assert {
        "10.0.0.0/8",
        "172.16.0.0/12",
        "fc00::/7",
        "169.254.0.0/16",
        "8.8.4.4/32",
    } <= {r.target for r in expected.egress if r.action == "deny"}
    sandbox = AsyncMock()
    sandbox.get_egress_policy.return_value = NetworkPolicy(
        default_action="allow", egress=[]
    )
    with pytest.raises(BoxValidationError):
        await account._verify_network_policy(sandbox, expected)
    sandbox.get_egress_policy.return_value = expected
    await account._verify_network_policy(sandbox, expected)


async def test_ownership_state_image_and_allocation_must_match():
    sandbox = AsyncMock()
    sandbox.id = "id"
    sandbox.get_info.return_value = info()
    sandbox.get_metrics.return_value = SimpleNamespace(
        cpu_count=1, memory_total_in_mib=1024
    )
    assert await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)
    for args in (
        ("other", "sandbox:qa", 1, 1024),
        ("owner", "wrong", 1, 1024),
        ("owner", "sandbox:qa", 2, 1024),
        ("owner", "sandbox:qa", 1, 512),
    ):
        with pytest.raises(BoxValidationError):
            await confirm(sandbox, *args)
    sandbox.get_info.return_value.status.state = "Paused"
    assert not await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)


CGROUP = "/sys/fs/cgroup"


def limited_sandbox(files):
    async def read(path, *, offset, limit):
        assert offset == 1 and limit in (1, 256)
        return files[path]

    sandbox = SimpleNamespace(
        id="id",
        get_info=AsyncMock(return_value=info()),
        files=SimpleNamespace(read_file=AsyncMock(side_effect=read)),
        get_metrics=AsyncMock(
            return_value=SimpleNamespace(cpu_count=1, memory_total_in_mib=1024)
        ),
    )
    return sandbox


def unified_limits():
    return {
        "/proc/self/cgroup": "0::/",
        "/proc/self/mountinfo": f"20 1 0:1 / {CGROUP} ro - cgroup2 cgroup ro",
        f"{CGROUP}/cpu.max": "100000 100000",
        f"{CGROUP}/memory.max": str(1024**3),
    }


async def test_v1_limits_checked_again_without_sampling_or_rounding():
    cpu = f"{CGROUP}/cpu,cpuacct"
    memory = f"{CGROUP}/memory"
    files = {
        "/proc/self/cgroup": "9:cpu,cpuacct:/box\n5:memory:/box\n0::/",
        "/proc/self/mountinfo": (
            f"31 1 0:1 /box {cpu} ro,nosuid - cgroup cgroup rw,cpu,cpuacct\n"
            f"32 1 0:2 /box {memory} ro - cgroup cgroup rw,memory"
        ),
        f"{cpu}/cpu.cfs_quota_us": "50000",
        f"{cpu}/cpu.cfs_period_us": "50000",
        f"{memory}/memory.limit_in_bytes": str(1024**3),
    }
    sandbox = limited_sandbox(files)
    assert await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)
    files[f"{cpu}/cpu.cfs_quota_us"] = "49999"
    with pytest.raises(BoxValidationError, match="size mismatch"):
        await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)
    sandbox.get_metrics.assert_not_awaited()


async def test_v2_limits_only_after_identity_check():
    files = unified_limits()
    sandbox = limited_sandbox(files)
    with pytest.raises(BoxValidationError, match="ownership"):
        await confirm(sandbox, "other", "sandbox:qa", 1, 1024)
    sandbox.files.read_file.assert_not_awaited()
    assert await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)
    files[f"{CGROUP}/memory.max"] = str(1024**3 - 1)
    with pytest.raises(BoxValidationError, match="size mismatch"):
        await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)
    sandbox.get_metrics.assert_not_awaited()


@pytest.mark.parametrize(
    "overrides",
    [
        {"/proc/self/cgroup": "0::/child"},
        {"/proc/self/mountinfo": f"20 1 0:1 / {CGROUP} rw - cgroup2 cgroup rw"},
        {f"{CGROUP}/memory.max": "max"},
        {f"{CGROUP}/cpu.max": "bad data"},
        {f"{CGROUP}/cpu.max": "100000 0"},
    ],
)
async def test_inconclusive_limits_require_provider_confirmation(overrides):
    sandbox = limited_sandbox(unified_limits() | overrides)
    assert await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)
    sandbox.get_metrics.assert_awaited_once()
    sandbox.get_metrics.return_value.cpu_count = 2
    with pytest.raises(BoxValidationError, match="size mismatch"):
        await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)


async def test_slow_file_reads_are_cancelled_before_metrics_fallback():
    pending = set()

    async def read(path, **kwargs):
        pending.add(path)
        try:
            await asyncio.Event().wait()
        finally:
            pending.remove(path)

    sandbox = limited_sandbox({})
    sandbox.files.read_file.side_effect = read
    assert await asyncio.wait_for(confirm(sandbox, "owner", "sandbox:qa", 1, 1024), 3)
    assert sandbox.files.read_file.await_count == 2 and not pending
    sandbox.get_metrics.assert_awaited_once()


async def test_unavailable_files_preserve_metrics_failure_and_cancellation():
    sandbox = limited_sandbox({})
    sandbox.get_metrics.side_effect = TimeoutError
    with pytest.raises(BoxError, match="Cannot verify"):
        await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)
    sandbox.files.read_file.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await confirm(sandbox, "owner", "sandbox:qa", 1, 1024)
    sandbox.get_metrics.assert_awaited_once()


async def test_recovery_never_kills_another_owners_sandbox(account, monkeypatch):
    manager = AsyncMock()
    manager.__aenter__.return_value = manager
    monkeypatch.setattr(SandboxManager, "create", AsyncMock(return_value=manager))
    manager.get_sandbox_info.return_value = info()
    record = SimpleNamespace(
        sandbox="id", owner="another", connection=account.recovery_connection()
    )
    with pytest.raises(BoxError, match="ownership"):
        await owned_ids(record, remove=True)
    manager.kill_sandbox.assert_not_awaited()


async def test_failed_attestation_destroys_before_user_command(account, monkeypatch):
    remote = AsyncMock()
    remote.id = "id"
    remote.get_info.return_value = info()
    remote.get_metrics.return_value = SimpleNamespace(
        cpu_count=1, memory_total_in_mib=768
    )
    monkeypatch.setattr(Sandbox, "create", AsyncMock(return_value=remote))
    with pytest.raises(BoxValidationError, match="size mismatch"):
        await account.start_managed_session(allocation(account), "owner")
    remote.commands.run.assert_not_awaited()
    remote.destroy.assert_awaited_once()
    assert not account._clients


live = pytest.mark.skipif(
    os.getenv("LANGBOT_TEST_OPENSANDBOX_BILLING") != "1",
    reason="requires isolated OpenSandbox",
)


@live
async def test_live_managed_reuse_pause_and_resume(tmp_path):
    backend = OpenSandboxBackend(LOG)
    runtime = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    runtime.init(POLICY)
    await runtime.initialize()
    try:
        ctx = _context()
        spec = allocation(backend)
        # A 1 GiB allocation consumes two 512 MiB units.
        await runtime.upsert_sandbox_admission_grant(
            _grant(ctx).model_copy(update={"max_units": 2})
        )
        first = await runtime.create_session(spec, ctx)
        assert first["managed_turn_tracked"]
        generation = first["session_generation"]
        await runtime.finish_managed_turn(
            spec.session_id, generation, spec.managed_turn_id, ctx
        )

        async def paused():
            while runtime.get_session(spec.session_id)["status"] != "paused":
                await asyncio.sleep(0.05)

        await asyncio.wait_for(paused(), 20)
        assert len(runtime.peek_usage_records()) == 1
        await asyncio.sleep(1)
        second = await runtime.create_session(
            spec.model_copy(update={"managed_turn_id": "b" * 32}), ctx
        )
        assert second["session_generation"] == generation
        assert second["backend_session_id"] == first["backend_session_id"]
        await runtime.delete_session(spec.session_id)
        records = runtime.peek_usage_records()
        assert [r["window_index"] for r in records] == [0, 1]
        assert records[0]["ended_at"] < records[1]["started_at"]
        assert not runtime._managed_recovery._owners()
    finally:
        await runtime.shutdown()


@live
@pytest.mark.skipif(
    not os.getenv("LANGBOT_MANAGED_WORKSPACE_POOL"),
    reason="requires a dedicated QA file pool",
)
@pytest.mark.parametrize("initial_network", ["off", "on"])
async def test_live_assistant_files_across_compute_expiry(tmp_path, initial_network):
    import time
    import uuid
    from langbot_plugin.box.models import BoxNetworkMode

    backend = OpenSandboxBackend(LOG)
    runtime = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path)
    runtime.init(
        {
            **POLICY,
            "admission": {
                **POLICY["admission"],
                "assistant_public_network": initial_network == "on",
            },
            "limits": {
                "managed_workspace_ttl_sec": 240,
                "opensandbox_pause_ttl_sec": 120,
            },
        }
    )
    ctx = _context(workspace="qa-files-" + uuid.uuid4().hex)
    spec = allocation(backend).model_copy(
        update={
            "session_id": "assistant",
            "managed_assistant": True,
            "network": BoxNetworkMode(initial_network),
        }
    )
    await runtime.initialize()
    try:
        await runtime.upsert_sandbox_admission_grant(
            _grant(ctx, expires_in=290).model_copy(update={"max_units": 2})
        )
        first = await runtime.create_session(spec, ctx)
        sid = first["session_id"]
        await runtime.upload_file(sid, "/workspace/note", b"kept", ctx)
        started = time.monotonic()
        await runtime.finish_managed_turn(
            sid, first["session_generation"], spec.managed_turn_id, ctx
        )

        async def removed():
            while sid in runtime._sessions or runtime._managed_recovery._owners():
                await asyncio.sleep(1)

        await asyncio.wait_for(removed(), 180)
        assert time.monotonic() - started >= 120
        offline = spec.model_copy(
            update={"network": BoxNetworkMode.OFF, "managed_turn_id": uuid.uuid4().hex}
        )
        second = await runtime.create_session(offline, ctx)
        assert second["backend_session_id"] != first["backend_session_id"]
        assert await runtime.download_file(sid, "/workspace/note", ctx) == b"kept"
        check = await runtime.execute(
            offline.model_copy(
                update={
                    "cmd": """python3 - <<'PY'
import errno, os, socket
with open('/workspace/full', 'wb') as output:
    try: os.posix_fallocate(output.fileno(), 0, 4096*1024**2+1)
    except OSError as error: assert error.errno == errno.ENOSPC
    else: raise AssertionError('quota not enforced')
try: socket.create_connection(('1.1.1.1',443), 3).close()
except OSError: pass
else: raise AssertionError('offline sandbox reached the public network')
PY"""
                }
            ),
            ctx,
        )
        assert check.ok
        await runtime.delete_session(sid)
        from pathlib import Path

        leases = list(
            Path(os.environ["LANGBOT_MANAGED_WORKSPACE_POOL"]).glob(
                "langbot-slot-*/*/note"
            )
        )
        assert len(leases) == 1
        await runtime.shutdown()
        runtime = BoxRuntime(
            LOG,
            backends=[OpenSandboxBackend(LOG)],
            data_dir=tmp_path,
            instance_id=runtime.instance_id,
        )
        runtime.init({**POLICY, "limits": {"managed_workspace_ttl_sec": 1}})
        await runtime.initialize()
        await runtime.upsert_sandbox_admission_grant(
            _grant(ctx).model_copy(update={"max_units": 2})
        )
        await asyncio.sleep(1.1)
        runtime._reaper_wakeup.set()

        async def expired():
            while (await runtime.managed_assistant_files(ctx))["exists"]:
                await asyncio.sleep(0.25)

        await asyncio.wait_for(expired(), 30)
        assert not leases[0].parent.exists()
    finally:
        try:
            await runtime.managed_assistant_files(ctx, reset=True)
        finally:
            await runtime.shutdown()


@live
async def test_live_restart_reaps_sealed_receipt(tmp_path):
    backend = OpenSandboxBackend(LOG)
    first = ManagedSandboxRecovery(tmp_path, "restart-fixture", LOG)
    session, owner = await first.start(backend, allocation(backend), _context())
    try:
        assert owner in first._owners()
        replacement = ManagedSandboxRecovery(tmp_path, "restart-fixture", LOG)
        await replacement.restore()
        try:
            await asyncio.wait_for(replacement._worker, 30)
            assert not replacement.pending_count and not replacement._owners()
            assert not await backend.is_session_alive(session)
        finally:
            await replacement.stop()
    finally:
        await backend.stop_session(session)
