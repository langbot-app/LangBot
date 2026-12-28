"""Grant-enforced multi-Workspace admission tests for the Box Runtime."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from unittest import mock

import pytest

from langbot_plugin.box.nsjail_backend import NsjailBackend
from langbot_plugin.box.backend import BaseSandboxBackend
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxReadinessError,
)
from langbot_plugin.box.models import (
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxHostMountMode,
    BoxManagedProcessSpec,
    BoxMountSpec,
    BoxNetworkMode,
    BoxSessionInfo,
    BoxSpec,
    SandboxAdmissionGrant,
    SandboxAdmissionRevocation,
)
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id
from langbot_plugin.entities.io.context import ActionContext


_UTC = dt.timezone.utc


async def test_workspace_queue_fifo_and_atomic_unit_reservation(tmp_path):
    from langbot_plugin.box.errors import BoxQueueFullError, BoxQueueTimeoutError

    runtime, _ = _runtime(tmp_path)
    ctx = _context()
    await runtime.upsert_sandbox_admission_grant(
        _grant(ctx, max_sessions=16).model_copy(
            update={"custom_scope": True, "max_units": 2}
        )
    )
    runtime.queue_length = 2
    key = (ctx.instance_uuid, ctx.workspace_uuid)
    order = []

    async def reserve(name):
        sid = namespace_session_id(ctx, name)
        await runtime._reserve_managed_start(
            BoxSpec(session_id=sid, credential_source="platform", memory_mb=768), ctx
        )
        order.append(name)
        return sid

    def release(sid):
        runtime._creating_session_tasks.pop(sid)
        runtime._release_workspace_slot_locked(key, sid)

    holder = await reserve("holder")
    assert runtime._units_used(key) == 2
    first = asyncio.create_task(reserve("first"))
    cancelled = asyncio.create_task(reserve("cancelled"))
    await asyncio.sleep(0)
    with pytest.raises(BoxQueueFullError):
        await reserve("full")
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    second = asyncio.create_task(reserve("second"))
    await asyncio.sleep(0)
    assert runtime.peek_usage_records() == []
    release(holder)
    release(await first)
    release(await second)
    assert order == ["holder", "first", "second"]
    runtime.queue_timeout = 0.1
    holder = await reserve("last")
    with pytest.raises(BoxQueueTimeoutError):
        await reserve("expired")
    release(holder)
    assert runtime._workspace_queue.facts()["length"] == runtime._units_used() == 0
    await runtime.shutdown()


async def test_provider_open_circuit_blocks_creation_until_cooldown(tmp_path):
    from langbot_plugin.box.e2b_recovery import E2BCreateBusy
    from langbot_plugin.box.errors import BoxQueueTimeoutError

    runtime, backend = _runtime(tmp_path)
    ctx = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(ctx))
    runtime.provider_threshold = 1
    runtime.provider_cooldown = 0.5
    start = mock.AsyncMock(side_effect=[E2BCreateBusy("capacity"), "started"])
    runtime._managed_recovery.start = start
    spec = BoxSpec(session_id="global")

    async def acquire(budget):
        return await runtime._start_managed_provider(
            backend, spec, ctx, time.monotonic() + budget, lambda: False
        )

    retry = asyncio.create_task(acquire(2))
    await asyncio.sleep(0)
    with pytest.raises(BoxQueueTimeoutError):
        await acquire(0.1)
    assert start.await_count == 1
    assert await retry == "started"
    assert start.await_count == 2 and runtime._provider_retries == 1
    await runtime.shutdown()


async def test_scope_downgrade_while_starting_retires_scoped_session(
    tmp_path, monkeypatch
):
    runtime, backend = _runtime(tmp_path)
    ctx = _context()
    await runtime.upsert_sandbox_admission_grant(
        _grant(ctx).model_copy(update={"custom_scope": True})
    )
    start = backend.start_session

    async def downgrade(spec):
        await runtime.upsert_sandbox_admission_grant(_grant(ctx, revision=2))
        return await start(spec)

    monkeypatch.setattr(backend, "start_session", downgrade)
    with pytest.raises(BoxAdmissionError, match="scope changed"):
        await runtime.create_session(BoxSpec(session_id="chat"), ctx)
    assert not runtime.get_sessions()
    assert backend.stopped_sessions == [namespace_session_id(ctx, "chat")]
    await runtime.shutdown()


class AdmissionBackend(BaseSandboxBackend):
    strict_readiness_checks = NsjailBackend.strict_readiness_checks
    requires_workspace_mount = True
    name = "nsjail"

    def __init__(self, logger: logging.Logger):
        super().__init__(logger)
        self.started_specs: list[BoxSpec] = []
        self.stopped_sessions: list[str] = []
        self.exec_calls = 0
        self.readiness = {
            "available": True,
            "cgroup_v2": True,
            "namespace_isolation": True,
            "mount_isolation": True,
            "network_isolation": True,
            "hard_workspace_quota": True,
            "hard_read_only_mount_quota": True,
            "bounded_ephemeral_storage": True,
            "inode_quota": True,
        }

    async def is_available(self) -> bool:
        return True

    async def get_readiness(self, *, workspace_path=None, strict=False) -> dict:
        return dict(self.readiness)

    async def start_session(self, spec: BoxSpec) -> BoxSessionInfo:
        self.started_specs.append(spec)
        now = dt.datetime.now(_UTC)
        return BoxSessionInfo(
            session_id=spec.session_id,
            backend_name=self.name,
            backend_session_id=f"sandbox-{len(self.started_specs)}",
            image=spec.image,
            network=spec.network,
            host_path=spec.host_path,
            host_path_mode=spec.host_path_mode,
            mount_path=spec.mount_path,
            persistent=spec.persistent,
            cpus=spec.cpus,
            memory_mb=spec.memory_mb,
            pids_limit=spec.pids_limit,
            read_only_rootfs=spec.read_only_rootfs,
            workspace_quota_mb=spec.workspace_quota_mb,
            created_at=now,
            last_used_at=now,
        )

    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        self.exec_calls += 1
        await asyncio.sleep(0)
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=self.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_ms=1,
        )

    async def stop_session(self, session: BoxSessionInfo):
        self.stopped_sessions.append(session.session_id)


def _context(*, workspace: str = "workspace-a", generation: int = 1) -> ActionContext:
    return ActionContext(
        instance_uuid="instance-a",
        workspace_uuid=workspace,
        placement_generation=generation,
    )


def _grant(
    context: ActionContext,
    *,
    revision: int = 1,
    max_sessions: int = 1,
    max_managed_processes: int = 0,
    expires_in: float = 60,
) -> SandboxAdmissionGrant:
    return SandboxAdmissionGrant(
        instance_uuid=context.instance_uuid,
        workspace_uuid=context.workspace_uuid,
        execution_generation=context.placement_generation,
        entitlement_revision=revision,
        expires_at=dt.datetime.now(_UTC) + dt.timedelta(seconds=expires_in),
        max_sessions=max_sessions,
        max_managed_processes=max_managed_processes,
    )


def _runtime(
    tmp_path,
    *,
    readiness_cache_sec: int = 0,
    unsafe_soft_storage_limits: bool = False,
):
    logger = logging.getLogger("test.box.admission")
    backend = AdmissionBackend(logger)
    unsafe_value = "true" if unsafe_soft_storage_limits else ""
    with mock.patch(
        "os.getenv",
        side_effect=lambda name, default="": (
            unsafe_value
            if name == "LANGBOT_BOX_ALLOW_UNSAFE_SOFT_STORAGE_LIMITS"
            else default
        ),
    ):
        runtime = BoxRuntime(logger, backends=[backend], data_dir=tmp_path / "box")
    runtime.init(
        {
            "backend": "nsjail",
            "admission": {
                "required": True,
                "readiness_cache_sec": readiness_cache_sec,
            },
        }
    )
    return runtime, backend


@pytest.mark.anyio
async def test_managed_fifo_bound_cancel_timeout_and_workspace_rotation(tmp_path):
    from langbot_plugin.box.errors import BoxQueueFullError, BoxQueueTimeoutError

    runtime, _ = _runtime(tmp_path)
    contexts = [_context(workspace=name) for name in ("one", "two")]
    for context in contexts:
        grant = _grant(context, max_sessions=16).model_copy(
            update={"custom_scope": True, "max_units": 8}
        )
        await runtime.upsert_sandbox_admission_grant(grant)
    runtime.create_limit = 1
    runtime.queue_length = 2
    order = []

    async def reserve(name, context, hold=None):
        sid = namespace_session_id(context, name)
        await runtime._reserve_managed_start(
            BoxSpec(session_id=sid, credential_source="platform"), context
        )
        order.append(name)
        try:
            if hold:
                await hold.wait()
        finally:
            runtime._creating_session_tasks.pop(sid)
            runtime._release_workspace_slot_locked(
                (context.instance_uuid, context.workspace_uuid), sid
            )

    gate = asyncio.Event()
    holder = asyncio.create_task(reserve("holder", contexts[1], gate))
    await asyncio.sleep(0)
    first, second, third = [
        asyncio.create_task(reserve(name, contexts[index]))
        for name, index in [("first", 0), ("second", 0), ("third", 1)]
    ]
    await asyncio.sleep(0)
    with pytest.raises(BoxQueueFullError):
        await reserve("rejected", contexts[0])
    gate.set()
    await asyncio.gather(holder, first, second, third)
    assert order == ["holder", "first", "third", "second"]
    runtime.queue_timeout = 0.1
    runtime.max_units = 0
    cancelled = asyncio.create_task(reserve("cancelled", contexts[0]))
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    with pytest.raises(BoxQueueTimeoutError):
        await reserve("expired", contexts[0])
    assert runtime._global_queue.facts()["length"] == 0
    assert runtime._global_queue.facts()["timeout"] == 1
    await runtime.shutdown()


@pytest.mark.anyio
async def test_scoped_workspace_session_reuse_is_namespaced(tmp_path):
    runtime, _ = _runtime(tmp_path)
    for workspace in ("left", "right"):
        ctx = _context(workspace=workspace)
        grant = _grant(ctx, max_sessions=2).model_copy(update={"custom_scope": True})
        await runtime.upsert_sandbox_admission_grant(grant)
        first = await runtime.create_session(
            BoxSpec(session_id="chat"), action_context=ctx
        )
        assert first["session_id"] == namespace_session_id(ctx, "chat")
        again = await runtime.create_session(
            BoxSpec(session_id="chat"), action_context=ctx
        )
        assert first["session_generation"] == again["session_generation"]
    assert len(runtime._sessions) == 2
    await runtime.shutdown()


@pytest.mark.anyio
async def test_managed_rejects_caller_extra_mounts_and_host_path(tmp_path):
    runtime, backend = _runtime(tmp_path)
    context = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(context))
    with pytest.raises(BoxAdmissionError, match="does not support host mounts"):
        await runtime.execute(
            BoxSpec(
                session_id="global",
                cmd="true",
                extra_mounts=[
                    BoxMountSpec(
                        host_path=str(tmp_path / "artifact"),
                        mount_path="/workspace/.skills/demo",
                        mode=BoxHostMountMode.READ_ONLY,
                    )
                ],
            ),
            context,
        )
    assert backend.started_specs == []


@pytest.mark.anyio
async def test_missing_and_zero_session_grants_fail_closed(tmp_path):
    runtime, backend = _runtime(tmp_path)
    context = _context()

    with pytest.raises(BoxAdmissionError, match="grant is missing"):
        await runtime.execute(BoxSpec(session_id="anything", cmd="true"), context)

    await runtime.upsert_sandbox_admission_grant(_grant(context, max_sessions=0))
    with pytest.raises(BoxAdmissionError, match="does not permit sessions"):
        await runtime.execute(BoxSpec(session_id="anything", cmd="true"), context)
    assert backend.started_specs == []


@pytest.mark.anyio
async def test_revocation_during_session_start_retires_new_session(
    tmp_path, monkeypatch
):
    runtime, backend = _runtime(tmp_path)
    context = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(context))
    start = backend.start_session

    async def revoked_during_start(spec):
        await runtime.revoke_sandbox_admission_grant(
            SandboxAdmissionRevocation(
                instance_uuid=context.instance_uuid,
                workspace_uuid=context.workspace_uuid,
                entitlement_revision=2,
            )
        )
        return await start(spec)

    monkeypatch.setattr(backend, "start_session", revoked_during_start)
    with pytest.raises(BoxAdmissionError, match="grant is missing"):
        await runtime.create_session(BoxSpec(session_id="global"), context)
    assert runtime.get_sessions() == []
    assert len(backend.stopped_sessions) == 1


@pytest.mark.anyio
async def test_expired_grant_is_rejected_and_cleans_persistent_session(tmp_path):
    runtime, backend = _runtime(tmp_path)
    context = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(context, expires_in=0.03))
    await runtime.execute(BoxSpec(session_id="first", cmd="true"), context)

    await asyncio.sleep(0.04)
    with pytest.raises(BoxAdmissionError, match="grant is missing"):
        await runtime.execute(BoxSpec(session_id="second", cmd="true"), context)
    await asyncio.sleep(0)

    assert runtime.get_sessions() == []
    assert len(backend.stopped_sessions) == 1


def test_admission_expiry_uses_bounded_heap_without_global_grant_scan(tmp_path):
    class NoGlobalItemsScan(dict):
        def items(self):
            raise AssertionError("admission reap scanned every Workspace grant")

        def values(self):
            raise AssertionError("admission reap scanned every Workspace grant")

    runtime, _ = _runtime(tmp_path)
    now = dt.datetime.now(_UTC)
    last_grant = None
    for index in range(1_000):
        context = _context(workspace=f"workspace-{index}")
        last_grant = _grant(context, expires_in=3_600)
        runtime._admission_grants[last_grant.workspace_key] = last_grant
        runtime._index_admission_expiry_locked(last_grant)

    expired_context = _context(workspace="expired-workspace")
    expired = _grant(expired_context, expires_in=-1)
    runtime._admission_grants[expired.workspace_key] = expired
    runtime._index_admission_expiry_locked(expired)
    runtime._admission_grants = NoGlobalItemsScan(runtime._admission_grants)

    assert runtime._reap_expired_admissions_locked(now) == []
    assert expired.workspace_key not in runtime._admission_grants
    assert len(runtime._admission_grants) == 1_000

    assert last_grant is not None
    runtime._admission_grants = {last_grant.workspace_key: last_grant}
    runtime._admission_expiry_heap = []
    for _ in range(3_000):
        runtime._index_admission_expiry_locked(last_grant)
    assert len(runtime._admission_expiry_heap) <= 1_026


@pytest.mark.anyio
async def test_concurrent_requests_create_one_global_persistent_offline_session(
    tmp_path,
):
    runtime, backend = _runtime(tmp_path)
    context = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(context))

    results = await asyncio.gather(
        *(
            runtime.execute(
                BoxSpec(session_id=f"caller-{index}", cmd=f"echo {index}"),
                context,
            )
            for index in range(20)
        )
    )

    expected_session_id = namespace_session_id(context, "global")
    assert {result.session_id for result in results} == {expected_session_id}
    assert len(backend.started_specs) == 1
    effective_spec = backend.started_specs[0]
    assert effective_spec.session_id == expected_session_id
    assert effective_spec.persistent is True
    assert effective_spec.network is BoxNetworkMode.OFF
    assert effective_spec.extra_mounts == []
    assert effective_spec.host_path is not None
    assert ".langbot-network-workspaces" in effective_spec.host_path
    assert effective_spec.host_path.startswith(
        str((tmp_path / "box" / "workspaces").resolve())
    )
    assert runtime.get_sessions()[0]["persistent"] is True
    assert runtime.get_sessions()[0]["host_path"] is None


@pytest.mark.anyio
async def test_same_global_id_is_isolated_between_workspaces(tmp_path):
    runtime, backend = _runtime(tmp_path)
    first = _context(workspace="workspace-a")
    second = _context(workspace="workspace-b")
    await runtime.upsert_sandbox_admission_grant(_grant(first))
    await runtime.upsert_sandbox_admission_grant(_grant(second))

    first_result, second_result = await asyncio.gather(
        runtime.execute(BoxSpec(session_id="global", cmd="true"), first),
        runtime.execute(BoxSpec(session_id="global", cmd="true"), second),
    )

    assert first_result.session_id != second_result.session_id
    assert len(backend.started_specs) == 2
    assert backend.started_specs[0].host_path != backend.started_specs[1].host_path
    assert {spec.network for spec in backend.started_specs} == {BoxNetworkMode.OFF}


@pytest.mark.anyio
async def test_network_and_arbitrary_host_mount_requests_fail_closed(tmp_path):
    runtime, backend = _runtime(tmp_path)
    context = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(context))

    with pytest.raises(BoxAdmissionError, match="network access is disabled"):
        await runtime.execute(
            BoxSpec(session_id="global", cmd="true", network=BoxNetworkMode.ON),
            context,
        )
    with pytest.raises(BoxAdmissionError, match="host_path is runtime-owned"):
        await runtime.execute(
            BoxSpec(session_id="global", cmd="true", host_path="/tmp/escape"),
            context,
        )
    assert backend.started_specs == []


@pytest.mark.anyio
async def test_managed_rejects_all_caller_extra_mounts(tmp_path):
    runtime, backend = _runtime(tmp_path)
    assert not hasattr(runtime, "skill_store")
    context = _context(workspace="workspace-a")
    allowed_source = tmp_path / "box" / "artifacts" / "allowed"
    allowed_source.mkdir(parents=True)
    outside_source = tmp_path / "outside"
    outside_source.mkdir()
    await runtime.upsert_sandbox_admission_grant(_grant(context))

    for source, mode in (
        (allowed_source, BoxHostMountMode.READ_ONLY),
        (allowed_source, BoxHostMountMode.READ_WRITE),
        (outside_source, BoxHostMountMode.READ_ONLY),
    ):
        with pytest.raises(BoxAdmissionError, match="does not support host mounts"):
            await runtime.execute(
                BoxSpec(
                    session_id="global",
                    cmd="true",
                    extra_mounts=[
                        BoxMountSpec(
                            host_path=str(source),
                            mount_path="/workspace/artifact",
                            mode=mode,
                        )
                    ],
                ),
                context,
            )

    assert backend.started_specs == []


@pytest.mark.anyio
async def test_managed_process_is_denied_before_backend_process_start(tmp_path):
    runtime, _ = _runtime(tmp_path)
    context = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(context))
    await runtime.create_session(BoxSpec(session_id="ignored", cmd=""), context)

    with pytest.raises(BoxAdmissionError, match="does not permit managed processes"):
        await runtime.start_managed_process(
            namespace_session_id(context, "global"),
            BoxManagedProcessSpec(command="python"),
            context,
        )


@pytest.mark.anyio
async def test_generation_advance_retires_old_session_and_rejects_old_context(
    tmp_path,
):
    runtime, backend = _runtime(tmp_path)
    old_context = _context(generation=1)
    new_context = _context(generation=2)
    await runtime.upsert_sandbox_admission_grant(_grant(old_context, revision=1))
    await runtime.execute(BoxSpec(session_id="old", cmd="true"), old_context)

    await runtime.upsert_sandbox_admission_grant(_grant(new_context, revision=1))
    with pytest.raises(BoxAdmissionError, match="another execution generation"):
        await runtime.execute(BoxSpec(session_id="old", cmd="true"), old_context)
    await runtime.execute(BoxSpec(session_id="new", cmd="true"), new_context)

    assert len(backend.started_specs) == 2
    assert backend.stopped_sessions == [namespace_session_id(old_context, "global")]
    assert runtime.get_sessions()[0]["session_id"] == namespace_session_id(
        new_context, "global"
    )


@pytest.mark.anyio
async def test_revocation_closes_session_and_tombstones_revision(tmp_path):
    runtime, backend = _runtime(tmp_path)
    context = _context()
    grant = _grant(context, revision=3)
    await runtime.upsert_sandbox_admission_grant(grant)
    await runtime.execute(BoxSpec(session_id="global", cmd="true"), context)

    await runtime.revoke_sandbox_admission_grant(
        SandboxAdmissionRevocation(
            instance_uuid=context.instance_uuid,
            workspace_uuid=context.workspace_uuid,
            entitlement_revision=3,
        )
    )

    assert runtime.get_sessions() == []
    assert backend.stopped_sessions == [namespace_session_id(context, "global")]
    with pytest.raises(BoxAdmissionError, match="revision was revoked"):
        await runtime.upsert_sandbox_admission_grant(grant)


@pytest.mark.anyio
async def test_same_entitlement_revision_cannot_change_limits(tmp_path):
    runtime, _ = _runtime(tmp_path)
    context = _context()
    await runtime.upsert_sandbox_admission_grant(
        _grant(context, revision=7, max_sessions=1)
    )
    with pytest.raises(BoxAdmissionError, match="without a new entitlement revision"):
        await runtime.upsert_sandbox_admission_grant(
            _grant(context, revision=7, max_sessions=0)
        )


@pytest.mark.anyio
async def test_admission_fence_records_are_bounded_without_blocking_renewal(tmp_path):
    runtime, _ = _runtime(tmp_path)
    runtime.max_admission_records = 1
    first = _context(workspace="workspace-a")
    second = _context(workspace="workspace-b")

    await runtime.upsert_sandbox_admission_grant(_grant(first, revision=1))
    await runtime.upsert_sandbox_admission_grant(_grant(first, revision=2))

    with pytest.raises(BoxAdmissionError, match="record capacity reached"):
        await runtime.upsert_sandbox_admission_grant(_grant(second, revision=1))

    status = await runtime.get_status()
    assert status["limits"]["max_admission_records"] == 1


@pytest.mark.anyio
async def test_admission_revocation_cannot_bypass_fence_record_capacity(tmp_path):
    runtime, _ = _runtime(tmp_path)
    runtime.max_admission_records = 1
    first = _context(workspace="workspace-a")
    second = _context(workspace="workspace-b")

    await runtime.upsert_sandbox_admission_grant(_grant(first, revision=1))

    with pytest.raises(BoxAdmissionError, match="record capacity reached"):
        await runtime.revoke_sandbox_admission_grant(
            SandboxAdmissionRevocation(
                instance_uuid=second.instance_uuid,
                workspace_uuid=second.workspace_uuid,
                entitlement_revision=1,
            )
        )


@pytest.mark.anyio
async def test_same_revision_shorter_replica_renewal_is_idempotent(tmp_path):
    runtime, _ = _runtime(tmp_path)
    context = _context()
    longer = _grant(context, revision=9, expires_in=240)
    shorter = _grant(context, revision=9, expires_in=120)

    first = await runtime.upsert_sandbox_admission_grant(longer)
    second = await runtime.upsert_sandbox_admission_grant(shorter)

    assert second == first


@pytest.mark.anyio
async def test_strict_readiness_blocks_execution_when_cgroup_is_unavailable(
    tmp_path,
):
    runtime, backend = _runtime(tmp_path)
    context = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(context))
    backend.readiness["cgroup_v2"] = False

    readiness = await runtime.get_readiness(force=True)
    assert readiness["ready"] is False
    assert readiness["checks"]["cgroup_v2"] is False
    with pytest.raises(BoxReadinessError, match="cgroup_v2"):
        await runtime.execute(BoxSpec(session_id="global", cmd="true"), context)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "capability",
    [
        "hard_workspace_quota",
        "hard_read_only_mount_quota",
        "bounded_ephemeral_storage",
        "inode_quota",
    ],
)
async def test_managed_readiness_fails_closed_without_hard_storage_capability(
    tmp_path, capability
):
    runtime, backend = _runtime(tmp_path)
    context = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(context))
    backend.readiness[capability] = False

    readiness = await runtime.get_readiness(force=True)

    assert readiness["ready"] is False
    assert readiness["checks"][capability] is False
    with pytest.raises(BoxReadinessError, match=capability):
        await runtime.execute(BoxSpec(session_id="global", cmd="true"), context)


@pytest.mark.anyio
async def test_explicit_nonproduction_override_only_relaxes_storage_checks(tmp_path):
    runtime, backend = _runtime(tmp_path, unsafe_soft_storage_limits=True)
    for capability in (
        "hard_workspace_quota",
        "hard_read_only_mount_quota",
        "bounded_ephemeral_storage",
        "inode_quota",
    ):
        backend.readiness[capability] = False

    readiness = await runtime.get_readiness(force=True)

    assert readiness["ready"] is True, [
        name for name, passed in readiness["checks"].items() if not passed
    ]
    assert readiness["unsafe_soft_storage_limits"] is True
    backend.readiness["cgroup_v2"] = False
    readiness = await runtime.get_readiness(force=True)
    assert readiness["ready"] is False
    assert readiness["checks"]["cgroup_v2"] is False


def test_admission_enforcement_cannot_be_disabled_in_process(tmp_path):
    runtime, _ = _runtime(tmp_path)

    runtime.init({"admission": {"required": False}})

    assert runtime.admission_required is True
    assert "cannot be disabled" in str(runtime._admission_config_error)


def test_grant_requires_timezone_and_rejects_boolean_limits():
    context = _context()
    payload = _grant(context).model_dump()
    payload["expires_at"] = dt.datetime.now()
    with pytest.raises(ValueError, match="timezone"):
        SandboxAdmissionGrant.model_validate(payload)

    payload["expires_at"] = dt.datetime.now(_UTC) + dt.timedelta(seconds=60)
    payload["max_sessions"] = True
    with pytest.raises(ValueError, match="integer"):
        SandboxAdmissionGrant.model_validate(payload)

    payload = _grant(context).model_dump()
    payload["plan"] = "pro"
    with pytest.raises(ValueError, match="Extra inputs"):
        SandboxAdmissionGrant.model_validate(payload)


async def test_workspace_backend_selection_cannot_override_managed_policy(tmp_path):
    runtime, _ = _runtime(tmp_path)
    items = {item["name"]: item for item in await runtime.get_backends(refresh=True)}
    assert items["docker"]["reason"] == items["e2b"]["reason"] == "policy_restricted"
    with pytest.raises(BoxAdmissionError, match="restricted"):
        runtime._normalize_admitted_spec(
            BoxSpec(session_id="global", backend="docker"), _context()
        )


def _e2b_policy_runtime(tmp_path):
    runtime, _ = _runtime(tmp_path)
    runtime._admission_policy = runtime._admission_policy.model_copy(
        update={"required_backend": "opensandbox", "workspace_backends": ["e2b"]}
    )
    return runtime


def test_byo_e2b_sandbox_keeps_profile_network_and_resources(tmp_path):
    from langbot_plugin.box.models import E2BConnectionConfig

    runtime = _e2b_policy_runtime(tmp_path)
    policy = runtime._admission_policy
    spec = runtime._normalize_admitted_spec(
        BoxSpec(
            session_id="global",
            cmd="true",
            network=BoxNetworkMode.ON,
            cpus=1.0,
            memory_mb=512,
            backend="e2b",
            e2b_config=E2BConnectionConfig(api_key="e2b_workspace_key"),
        ),
        _context(),
    )
    assert spec.network == BoxNetworkMode.ON
    assert (spec.cpus, spec.memory_mb) == (1.0, 512)
    assert spec.backend == "e2b"
    assert spec.workspace_quota_mb == policy.workspace_quota_mb
    assert spec.host_path is None and spec.extra_mounts == []


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.e2b.app.attacker.com",
        "https://E2B.APP.EVIL.",
        "https://api.e2b.app:18090",
    ],
)
async def test_workspace_e2b_rejected_before_probe_or_start(tmp_path, url):
    from langbot_plugin.box.models import E2BConnectionConfig

    runtime = _e2b_policy_runtime(tmp_path)
    config = E2BConnectionConfig(api_key="test", sandbox_url=url)
    assert (await runtime._probe_backend("e2b", config))[
        "reason"
    ] == "policy_restricted"
    with pytest.raises(BoxAdmissionError, match="restricted"):
        runtime._normalize_admitted_spec(
            BoxSpec(session_id="global", backend="e2b", e2b_config=config), _context()
        )
    with pytest.raises(BoxAdmissionError, match="restricted"):
        await runtime._get_backend("e2b", config)


def test_workspace_e2b_rejects_platform_credentials(tmp_path):
    from langbot_plugin.box.models import E2BConnectionConfig

    runtime = _e2b_policy_runtime(tmp_path)
    with pytest.raises(BoxAdmissionError, match="restricted"):
        runtime._normalize_admitted_spec(
            BoxSpec(
                session_id="global",
                backend="e2b",
                credential_source="platform",
                e2b_config=E2BConnectionConfig(api_key="test"),
            ),
            _context(),
        )


def test_platform_sandbox_still_fails_closed_on_network(tmp_path):
    runtime = _e2b_policy_runtime(tmp_path)
    with pytest.raises(BoxAdmissionError, match="network access is disabled"):
        runtime._normalize_admitted_spec(
            BoxSpec(session_id="global", cmd="true", network=BoxNetworkMode.ON),
            _context(),
        )
    spec = runtime._normalize_admitted_spec(
        BoxSpec(session_id="global", cmd="true"), _context()
    )
    assert spec.network == BoxNetworkMode.OFF
    assert spec.cpus == runtime._admission_policy.cpus


async def test_acquire_session_cancel_stops_provider_busy_retries(tmp_path):
    from langbot_plugin.box.e2b_backend import E2BSandboxBackend
    from langbot_plugin.box.e2b_recovery import E2BCreateBusy
    from langbot_plugin.box.models import E2BConnectionConfig

    logger = logging.getLogger("test.box.admission")
    e2b = E2BSandboxBackend(logger)
    e2b._check_available = lambda: None
    runtime = BoxRuntime(logger, backends=[e2b], data_dir=tmp_path / "box")
    runtime.init(
        {
            "backend": "opensandbox",
            "admission": {
                "required": True,
                "required_backend": "opensandbox",
                "workspace_backends": ["e2b"],
            },
        }
    )
    await runtime.initialize()
    runtime.provider_backoff = 0.05
    runtime.provider_max_backoff = 0.05
    ctx = _context()
    await runtime.upsert_sandbox_admission_grant(_grant(ctx))
    runtime._providers.allows_workspace_connection = lambda _profile, _cfg: True

    async def ready(*args, **kwargs):
        return {"ready": True, "mode": "grant_enforced"}

    runtime.get_readiness = ready
    entered = asyncio.Event()

    async def busy(*args, **kwargs):
        entered.set()
        raise E2BCreateBusy("capacity")

    start = mock.AsyncMock(side_effect=busy)
    runtime._managed_recovery.start = start
    spec = BoxSpec(
        session_id="global",
        backend="e2b",
        credential_source="workspace",
        e2b_config=E2BConnectionConfig(api_key="test-key", template="base"),
    )

    task = asyncio.create_task(runtime.create_session(spec, ctx))
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Ensure waiting slightly past one backoff interval triggers zero extra start attempts.
    await asyncio.sleep(0.1)
    assert start.await_count == 1
    assert runtime._occupied_session_slots() == 0
    await runtime.shutdown()
