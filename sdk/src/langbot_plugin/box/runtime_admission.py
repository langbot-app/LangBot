from __future__ import annotations

import asyncio
import datetime as dt
import heapq
import posixpath
from typing import TYPE_CHECKING

import pydantic

from langbot_plugin.entities.io.context import ActionContext

from .backend import managed_lifecycle_for
from .errors import BoxAdmissionError, BoxReadinessError
from .managed_files import QUOTA_MB
from .models import (
    DEFAULT_BOX_IMAGE,
    DEFAULT_BOX_MOUNT_PATH,
    BoxHostMountMode,
    BoxNetworkMode,
    BoxSpec,
    E2BConnectionConfig,
    SandboxAdmissionGrant,
    SandboxAdmissionPolicy,
    SandboxAdmissionRevocation,
)
from .tenancy import namespace_session_id

if TYPE_CHECKING:
    from . import runtime

_UTC = dt.timezone.utc


class RuntimeAdmissionManager:
    def __init__(self, owner: runtime.BoxRuntime) -> None:
        self._runtime = owner
        self._policy = SandboxAdmissionPolicy()
        self._config_error: str | None = None
        self._grants: dict[tuple[str, str], SandboxAdmissionGrant] = {}
        self._expiry_heap: list[tuple[float, tuple[str, str], int, int]] = []
        self._revisions: dict[tuple[str, str], int] = {}
        self._generations: dict[tuple[str, str], int] = {}
        self._limit_fingerprints: dict[tuple[str, str], tuple[int, int]] = {}
        self._revoked_revisions: dict[tuple[str, str], int] = {}

    def _refresh_admission_policy(self) -> None:
        raw_policy = self._runtime._box_config.get("admission")
        if raw_policy is None:
            self._policy = SandboxAdmissionPolicy()
            self._config_error = None
            return
        try:
            self._policy = SandboxAdmissionPolicy.model_validate(raw_policy)
            self._config_error = None
        except (pydantic.ValidationError, TypeError, ValueError) as exc:
            # Merely having a malformed admission section must never downgrade
            # the runtime to unrestricted OSS behavior.
            self._policy = SandboxAdmissionPolicy(required=True)
            self._config_error = str(exc)

    @staticmethod
    def _grant_context(grant: SandboxAdmissionGrant) -> ActionContext:
        return ActionContext(
            instance_uuid=grant.instance_uuid,
            workspace_uuid=grant.workspace_uuid,
            placement_generation=grant.execution_generation,
        )

    def _public_assistant_scope(self, context, session_id, spec=None) -> bool:
        if session_id != namespace_session_id(context, "assistant"):
            return False
        if spec is None:
            session = self._runtime._sessions.get(session_id)
            return bool(
                session
                and session.backend.managed_lifecycle.supports_public_assistant
                and session.info.credential_source == "platform"
            )
        return (
            managed_lifecycle_for(spec.backend).supports_public_assistant
            and spec.credential_source == "platform"
            and spec.managed_assistant
        )

    def _allows_workspace_e2b(self, config: E2BConnectionConfig | None) -> bool:
        policy = self._runtime.admission_policy
        return (
            "e2b" in policy.workspace_backends
            and config is not None
            and policy.allows_workspace_endpoint(config.api_url)
            and policy.allows_workspace_endpoint(config.sandbox_url)
        )

    def _normalize_admitted_spec(
        self,
        spec: BoxSpec,
        action_context: ActionContext,
        grant: SandboxAdmissionGrant | None = None,
    ) -> BoxSpec:
        context = ActionContext.model_validate(action_context).without_installation()
        policy = self._policy
        # A Workspace-owned (BYO) E2B sandbox runs on the tenant's own E2B
        # account: it keeps the Host's profile network and resource defaults.
        byo_e2b = (
            spec.backend == "e2b"
            and self._runtime._allows_workspace_e2b(spec.e2b_config)
            and spec.credential_source != "platform"
        )
        if not byo_e2b and (
            spec.backend not in (None, policy.required_backend)
            or spec.e2b_config is not None
            or spec.backend == "e2b"
        ):
            raise BoxAdmissionError(
                "policy_restricted: Backend is restricted by managed sandbox policy"
            )
        assistant = (
            spec.managed_assistant
            and policy.required_backend == spec.backend
            and managed_lifecycle_for(spec.backend).supports_public_assistant
            and spec.credential_source == "platform"
            and spec.session_id == "assistant"
        )
        public = (
            assistant
            and policy.assistant_public_network
            and spec.network == BoxNetworkMode.ON
        )
        if (
            not byo_e2b
            and managed_lifecycle_for(policy.required_backend).supports_public_assistant
            and not assistant
            and namespace_session_id(context, spec.session_id)
            == namespace_session_id(context, "assistant")
        ):
            raise BoxAdmissionError("The assistant session is reserved")
        if spec.network != BoxNetworkMode.OFF and not (byo_e2b or public):
            raise BoxAdmissionError("Managed sandbox network access is disabled")
        if spec.mount_path != DEFAULT_BOX_MOUNT_PATH:
            raise BoxAdmissionError("Managed sandbox mount_path is runtime-owned")
        if spec.host_path is not None:
            raise BoxAdmissionError("Managed sandbox host_path is runtime-owned")
        if spec.extra_mounts:
            raise BoxAdmissionError("Managed sandbox does not support host mounts")
        workspace_workdir = (
            spec.workdir == DEFAULT_BOX_MOUNT_PATH
            or spec.workdir.startswith(f"{DEFAULT_BOX_MOUNT_PATH}/")
        )
        artifact_workdir = (
            posixpath.normpath(spec.workdir) == spec.workdir
            and "\\" not in spec.workdir
            and "\x00" not in spec.workdir
            and all(part not in {"", ".", ".."} for part in spec.workdir.split("/")[1:])
            and any(
                spec.workdir == mount.mount_path
                or spec.workdir.startswith(mount.mount_path + "/")
                for mount in spec.artifact_mounts
            )
        )
        if not workspace_workdir and not artifact_workdir:
            raise BoxAdmissionError(
                "Managed sandbox workdir must stay under /workspace or a referenced artifact"
            )

        update = {
            "session_id": namespace_session_id(
                context,
                spec.session_id
                if assistant or (grant and grant.custom_scope)
                else policy.logical_session_id,
            ),
            "backend": "e2b" if byo_e2b else policy.required_backend,
            "image": DEFAULT_BOX_IMAGE,
            "host_path": None,
            "host_path_mode": BoxHostMountMode.READ_WRITE,
            "mount_path": DEFAULT_BOX_MOUNT_PATH,
            "extra_mounts": [],
            "persistent": True,
            "timeout_sec": min(spec.timeout_sec, policy.max_timeout_sec),
            "workspace_quota_mb": QUOTA_MB
            if self._runtime._managed_files
            and self._runtime._managed_policy.uses_file_pool
            and not byo_e2b
            else policy.workspace_quota_mb,
        }
        if not byo_e2b:
            non_byo_update = {
                "network": spec.network if public else BoxNetworkMode.OFF,
                "pids_limit": policy.pids_limit,
                "read_only_rootfs": policy.read_only_rootfs,
            }
            # Platform resources come from the pinned price revision. The
            # provider must attest the allocation before it can be metered.
            if spec.credential_source != "platform":
                non_byo_update.update(
                    {
                        "cpus": policy.cpus,
                        "memory_mb": policy.memory_mb,
                    }
                )
            update.update(non_byo_update)
        return spec.model_copy(update=update)

    def _workspace_session_ids_locked(self, context: ActionContext) -> list[str]:
        context = ActionContext.model_validate(context).without_installation()
        return list(
            self._runtime._session_ids_by_workspace.get(
                (context.instance_uuid, context.workspace_uuid),
                (),
            )
        )

    def _drop_workspace_sessions_locked(
        self, context: ActionContext
    ) -> list[asyncio.Task[None]]:
        cleanup_tasks: list[asyncio.Task[None]] = []
        for session_id in self._workspace_session_ids_locked(context):
            cleanup_task = self._runtime._drop_session_locked(session_id)
            if cleanup_task is not None:
                cleanup_tasks.append(cleanup_task)
        return cleanup_tasks

    def _reap_expired_admissions_locked(
        self, now: dt.datetime | None = None
    ) -> list[asyncio.Task[None]]:
        current_time = now or dt.datetime.now(_UTC)
        cleanup_tasks: list[asyncio.Task[None]] = []
        deadline = current_time.timestamp()
        while self._expiry_heap and self._expiry_heap[0][0] <= deadline:
            expires_at, key, revision, generation = heapq.heappop(self._expiry_heap)
            grant = self._grants.get(key)
            if grant is None:
                continue
            if (
                grant.expires_at.timestamp() != expires_at
                or grant.entitlement_revision != revision
                or grant.execution_generation != generation
                or not grant.is_expired(current_time)
            ):
                # A renewed/replaced grant owns a newer heap entry.
                continue
            self._grants.pop(key, None)
            cleanup_tasks.extend(
                self._drop_workspace_sessions_locked(self._grant_context(grant))
            )
        return cleanup_tasks

    def _index_admission_expiry_locked(
        self,
        grant: SandboxAdmissionGrant,
    ) -> None:
        heapq.heappush(
            self._expiry_heap,
            (
                grant.expires_at.timestamp(),
                grant.workspace_key,
                grant.entitlement_revision,
                grant.execution_generation,
            ),
        )
        compact_limit = len(self._grants) * 2 + 1_024
        if len(self._expiry_heap) <= compact_limit:
            return
        self._expiry_heap = [
            (
                current.expires_at.timestamp(),
                current.workspace_key,
                current.entitlement_revision,
                current.execution_generation,
            )
            for current in self._grants.values()
        ]
        heapq.heapify(self._expiry_heap)

    def _require_admission_locked(
        self, action_context: ActionContext
    ) -> SandboxAdmissionGrant:
        if not self._runtime.admission_required:
            raise BoxAdmissionError("Sandbox admission enforcement is not enabled")
        if self._config_error:
            raise BoxReadinessError(
                f"Invalid sandbox admission configuration: {self._config_error}"
            )
        context = ActionContext.model_validate(action_context).without_installation()
        grant = self._grants.get((context.instance_uuid, context.workspace_uuid))
        if grant is None:
            raise BoxAdmissionError("Sandbox admission grant is missing")
        if grant.is_expired():
            raise BoxAdmissionError("Sandbox admission grant has expired")
        if grant.execution_generation != context.placement_generation:
            raise BoxAdmissionError(
                "Sandbox admission grant belongs to another execution generation"
            )
        if grant.max_sessions <= 0:
            raise BoxAdmissionError("Sandbox admission grant does not permit sessions")
        if (
            grant.max_sessions > self._policy.max_sessions
            or grant.max_managed_processes > self._policy.max_managed_processes
        ):
            raise BoxAdmissionError(
                "Sandbox admission grant exceeds the active runtime policy"
            )
        return grant

    async def require_sandbox_admission(
        self, action_context: ActionContext
    ) -> SandboxAdmissionGrant:
        await self._runtime._ensure_managed_readiness()
        async with self._runtime._lock:
            self._reap_expired_admissions_locked()
            return self._require_admission_locked(action_context)

    async def upsert_sandbox_admission_grant(
        self, grant: SandboxAdmissionGrant
    ) -> dict:
        grant = SandboxAdmissionGrant.model_validate(grant)
        if not self._runtime.admission_required:
            raise BoxAdmissionError("Sandbox admission enforcement is not enabled")
        if self._config_error:
            raise BoxReadinessError(
                f"Invalid sandbox admission configuration: {self._config_error}"
            )

        policy = self._policy
        now = dt.datetime.now(_UTC)
        if grant.is_expired(now):
            raise BoxAdmissionError("Cannot install an expired sandbox admission grant")
        if grant.expires_at > now + dt.timedelta(seconds=policy.max_grant_ttl_sec):
            raise BoxAdmissionError(
                "Sandbox admission grant lifetime exceeds the configured maximum"
            )
        if grant.max_sessions > policy.max_sessions:
            raise BoxAdmissionError("Sandbox admission grant exceeds the session cap")
        if grant.max_managed_processes > policy.max_managed_processes:
            raise BoxAdmissionError(
                "Sandbox admission grant exceeds the managed-process cap"
            )

        key = grant.workspace_key
        context = self._grant_context(grant)
        cleanup_tasks: list[asyncio.Task[None]] = []
        installed_grant = grant
        async with self._runtime._lock:
            cleanup_tasks.extend(self._reap_expired_admissions_locked(now))
            if (
                key not in self._revisions
                and len(self._revisions) >= self._runtime.max_admission_records
            ):
                raise BoxAdmissionError(
                    "Sandbox admission record capacity reached; "
                    "refusing an unbounded Workspace fence allocation"
                )
            revoked_revision = self._revoked_revisions.get(key, 0)
            if grant.entitlement_revision <= revoked_revision:
                raise BoxAdmissionError("Sandbox admission grant revision was revoked")

            highest_revision = self._revisions.get(key, 0)
            if grant.entitlement_revision < highest_revision:
                raise BoxAdmissionError("Sandbox admission grant revision is stale")
            highest_generation = self._generations.get(key, 0)
            if grant.execution_generation < highest_generation:
                raise BoxAdmissionError(
                    "Sandbox admission execution generation is stale"
                )

            limit_fingerprint = (
                grant.max_sessions,
                grant.max_managed_processes,
                grant.max_units,
                grant.custom_scope,
            )
            previous_fingerprint = self._limit_fingerprints.get(key)
            if (
                grant.entitlement_revision == highest_revision
                and previous_fingerprint is not None
                and previous_fingerprint != limit_fingerprint
            ):
                raise BoxAdmissionError(
                    "Sandbox admission limits changed without a new entitlement revision"
                )

            current = self._grants.get(key)
            if (
                current is not None
                and grant.entitlement_revision == current.entitlement_revision
                and grant.execution_generation == current.execution_generation
                and grant.expires_at < current.expires_at
            ):
                # Two Core replicas can renew the same immutable entitlement
                # with slightly different wall clocks. A shorter duplicate is
                # idempotent; rejecting it would invite the losing replica to
                # revoke a grant that remains valid for the whole Workspace.
                installed_grant = current
            else:
                self._grants[key] = grant
                self._index_admission_expiry_locked(grant)
                self._revisions[key] = grant.entitlement_revision
                self._generations[key] = grant.execution_generation
                self._limit_fingerprints[key] = limit_fingerprint

                if (
                    current is None
                    or current.execution_generation != grant.execution_generation
                    or grant.max_sessions == 0
                ):
                    cleanup_tasks.extend(self._drop_workspace_sessions_locked(context))
                elif not grant.custom_scope:
                    canonical_session_id = namespace_session_id(
                        context, policy.logical_session_id
                    )
                    for session_id in self._workspace_session_ids_locked(context):
                        if (
                            session_id == canonical_session_id
                            or self._public_assistant_scope(context, session_id)
                        ):
                            continue
                        cleanup_task = self._runtime._drop_session_locked(session_id)
                        if cleanup_task is not None:
                            cleanup_tasks.append(cleanup_task)

        await self._runtime._wait_for_session_cleanups(cleanup_tasks)
        return {
            "installed": True,
            "workspace_uuid": installed_grant.workspace_uuid,
            "execution_generation": installed_grant.execution_generation,
            "entitlement_revision": installed_grant.entitlement_revision,
            "max_sessions": installed_grant.max_sessions,
            "max_managed_processes": installed_grant.max_managed_processes,
            "expires_at": installed_grant.expires_at.isoformat(),
        }

    async def revoke_sandbox_admission_grant(
        self, revocation: SandboxAdmissionRevocation
    ) -> dict:
        revocation = SandboxAdmissionRevocation.model_validate(revocation)
        if not self._runtime.admission_required:
            raise BoxAdmissionError("Sandbox admission enforcement is not enabled")
        key = revocation.workspace_key
        cleanup_tasks: list[asyncio.Task[None]] = []
        async with self._runtime._lock:
            # The Runtime owns grant history across Core restarts and replicas.
            if revocation.only_if_installed and key not in self._revisions:
                return {
                    "revoked": False,
                    "workspace_uuid": revocation.workspace_uuid,
                    "entitlement_revision": revocation.entitlement_revision,
                }
            if (
                key not in self._revisions
                and len(self._revisions) >= self._runtime.max_admission_records
            ):
                raise BoxAdmissionError(
                    "Sandbox admission record capacity reached; "
                    "refusing an unbounded Workspace fence allocation"
                )
            highest_revision = self._revisions.get(key, 0)
            revoked_revision = self._revoked_revisions.get(key, 0)
            if revocation.entitlement_revision < max(
                highest_revision, revoked_revision
            ):
                raise BoxAdmissionError("Sandbox admission revocation is stale")

            active = self._grants.pop(key, None)
            self._revisions[key] = max(
                highest_revision, revocation.entitlement_revision
            )
            if not revocation.only_if_installed:
                self._revoked_revisions[key] = max(
                    revoked_revision, revocation.entitlement_revision
                )
            context = (
                self._grant_context(active)
                if active is not None
                else ActionContext(
                    instance_uuid=revocation.instance_uuid,
                    workspace_uuid=revocation.workspace_uuid,
                    placement_generation=max(self._generations.get(key, 1), 1),
                )
            )
            cleanup_tasks.extend(self._drop_workspace_sessions_locked(context))

        await self._runtime._wait_for_session_cleanups(cleanup_tasks)
        return {
            "revoked": True,
            "workspace_uuid": revocation.workspace_uuid,
            "entitlement_revision": revocation.entitlement_revision,
        }
