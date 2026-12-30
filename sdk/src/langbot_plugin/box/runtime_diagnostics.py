from __future__ import annotations

import asyncio
import collections
import datetime as dt

from langbot_plugin.entities.io.context import ActionContext

from . import runtime
from .backend import BaseSandboxBackend, MeteredSandboxBackend
from .errors import BoxReadinessError
from .managed_files import QUOTA_MB
from .workspace_binding import SessionWorkspace
from .models import E2BConnectionConfig
from .provider_registry import profile_for


class RuntimeDiagnostics:
    def __init__(self, owner: runtime.BoxRuntime) -> None:
        self._runtime = owner

    async def get_runtime_facts(self) -> dict:
        """Return aggregate operator facts without Workspace or sandbox identifiers."""

        from ..version import __version__

        now = dt.datetime.now(dt.timezone.utc)
        sessions = [session for session in self._runtime._sessions.values()]
        by_source: collections.Counter[str] = collections.Counter()
        by_backend: collections.Counter[str] = collections.Counter()
        by_network: collections.Counter[str] = collections.Counter()
        oldest_age = 0.0
        max_idle = 0.0
        cpus_total = 0.0
        memory_total = 0
        platform_units = self._runtime._capacity.reported_units(sessions)
        needs_resume = persistent = closing = recovering = 0
        for session in sessions:
            info = session.info
            by_source[info.credential_source] += 1
            by_backend[info.backend_name] += 1
            by_network[str(getattr(info.network, "value", info.network))] += 1
            oldest_age = max(oldest_age, (now - info.created_at).total_seconds())
            max_idle = max(max_idle, (now - info.last_used_at).total_seconds())
            cpus_total += float(info.cpus or 0)
            memory_total += int(info.memory_mb or 0)
            needs_resume += int(session.needs_resume)
            persistent += int(info.persistent)
            closing += int(session.closing)
            recovering += int(session.recovery_owner is not None)

        outbox_pending: int | None
        outbox_error: str | None = None
        try:
            outbox_pending = await asyncio.to_thread(
                self._runtime._usage_outbox.pending_count
            )
        except Exception as exc:
            outbox_pending = None
            outbox_error = type(exc).__name__

        grant_expiries = [
            grant.expires_at for grant in self._runtime._admission_grants.values()
        ]
        policy = self._runtime._admission_policy
        backend = self._runtime._backend
        return {
            "sdk_version": __version__,
            "started_at": self._runtime.started_at.isoformat(),
            "uptime_sec": round((now - self._runtime.started_at).total_seconds(), 1),
            "backend": backend.name if backend is not None else None,
            "session_ttl_sec": self._runtime.session_ttl_sec,
            "limits": {
                "max_sessions": self._runtime.max_sessions,
                "max_managed_processes": self._runtime.max_managed_processes,
                "max_completed_processes": self._runtime.max_completed_processes,
                "max_admission_records": self._runtime.max_admission_records,
                "max_rpc_file_bytes": self._runtime.max_rpc_file_bytes,
                "max_workspace_entries": self._runtime.max_workspace_entries,
            },
            "admission": {
                "required": bool(policy.required),
                "required_backend": policy.required_backend
                if policy.required
                else None,
                "max_sessions_per_grant": policy.max_sessions,
                "max_managed_processes_per_grant": policy.max_managed_processes,
                "max_grant_ttl_sec": policy.max_grant_ttl_sec,
                "max_timeout_sec": policy.max_timeout_sec,
                "cpus": policy.cpus,
                "memory_mb": policy.memory_mb,
                "pids_limit": policy.pids_limit,
                "workspace_quota_mb": policy.workspace_quota_mb,
                "config_error": self._runtime._admission_config_error is not None,
                "grants": len(self._runtime._admission_grants),
                "grants_expiring_within_60s": sum(
                    1
                    for expires in grant_expiries
                    if (expires - now).total_seconds() <= 60
                ),
                "revoked_records": len(self._runtime._revoked_admission_revisions),
            },
            "sessions": {
                "total": len(sessions),
                "by_credential_source": dict(by_source),
                "by_backend": dict(by_backend),
                "by_network": dict(by_network),
                "needs_resume": needs_resume,
                "persistent": persistent,
                "closing": closing,
                "recovering": recovering,
                "oldest_age_sec": round(oldest_age, 1),
                "max_idle_sec": round(max_idle, 1),
                "cpus_allocated": round(cpus_total, 3),
                "memory_mb_allocated": memory_total,
                "platform_units_used": platform_units,
                "platform_units_limit": self._runtime.max_units,
            },
            "queues": {
                "workspace": self._runtime._workspace_queue.facts(),
                "global": self._runtime._global_queue.facts(),
            },
            "provider": {
                "circuit_open": runtime.time.monotonic()
                < self._runtime._provider_open_until,
                "retries": self._runtime._provider_retries,
            },
            "creation": {
                "active": len(self._runtime._creating_session_tasks),
                "limit": self._runtime.create_limit,
            },
            "usage_outbox": {"pending": outbox_pending, "error": outbox_error},
            "counters": self._runtime.event_counts.snapshot(),
            "backend_counters": self._runtime.backend_event_counts.snapshot(),
        }

    async def get_readiness(self, *, force: bool = False) -> dict:
        """Return process readiness, including strict managed-mode guarantees."""

        config = self._runtime._box_config
        cache_ttl = self._runtime._admission_policy.readiness_cache_sec
        now_monotonic = runtime.time.monotonic()
        if (
            not force
            and self._runtime._readiness_cache is not None
            and now_monotonic - self._runtime._readiness_cache[0] <= cache_ttl
        ):
            return dict(self._runtime._readiness_cache[1])

        backend = self._runtime._backend
        if backend is None:
            backend = await self._runtime._providers.default()

        strict = self._runtime.admission_required
        checks = {}
        readiness_error = self._runtime._admission_config_error
        workspace_path = None
        if strict:
            checks.update(
                configuration=self._runtime._admission_config_error is None,
                required_backend=backend is not None
                and backend.name == self._runtime.admission_policy.required_backend,
                session_cap=self._runtime.admission_policy.max_sessions > 0,
                managed_process_cap=self._runtime.admission_policy.max_managed_processes
                == 0,
            )
        details = {}
        if backend is not None and (not strict or checks["required_backend"]):
            if strict and backend.requires_workspace_mount:
                try:
                    workspace_path = self._runtime._managed_workspace_root()
                except BoxReadinessError as exc:
                    readiness_error = str(exc)
                checks["workspace_mount"] = workspace_path is not None
            try:
                details = await backend.get_readiness(
                    workspace_path=workspace_path, strict=strict
                )
                if strict and self._runtime.admission_policy.assistant_public_network:
                    checks["assistant_public_network"] = False
                    await backend.verify_public_egress()
                    checks["assistant_public_network"] = True
            except Exception as exc:
                readiness_error = str(exc)
            if strict:
                checks["backend_attestation"] = bool(backend.strict_readiness_checks)
                for name in backend.strict_readiness_checks:
                    checks[name] = details.get(name) is True
                if self._runtime._unsafe_soft_storage_limits:
                    for name in (
                        "hard_workspace_quota",
                        "hard_read_only_mount_quota",
                        "bounded_ephemeral_storage",
                        "inode_quota",
                    ):
                        if name in checks:
                            checks[name] = True
        checks["backend_available"] = details.get("available") is True
        backend_info = {
            "name": backend.name if backend else None,
            "available": checks["backend_available"],
        }
        result = {
            "ready": all(checks.values()),
            "mode": "grant_enforced" if strict else "standard",
            "backend": backend_info,
            "checks": checks,
        }
        if strict:
            backend_info["details"] = details
            result["unsafe_soft_storage_limits"] = (
                self._runtime._unsafe_soft_storage_limits
            )
        elif getattr(backend, "unsafe_direct_execution", False):
            backend_info["unsafe_direct_execution"] = True
        readiness_error = details.get("error") or readiness_error
        if readiness_error:
            result["error"] = readiness_error
        self._runtime._providers.require_current(config)
        self._runtime._readiness_cache = (now_monotonic, result)
        return dict(result)

    async def _ensure_managed_readiness(self) -> None:
        if not self._runtime.admission_required:
            return
        readiness = await self._runtime.get_readiness()
        if readiness.get("ready"):
            return
        failed_checks = [
            name
            for name, passed in (readiness.get("checks") or {}).items()
            if not passed
        ]
        detail = ", ".join(failed_checks) or "unknown"
        raise BoxReadinessError(
            f"Managed sandbox isolation is not ready (failed checks: {detail})"
        )

    def _limit_capabilities(
        self, name: str, backend: BaseSandboxBackend | None = None
    ) -> dict:
        return profile_for(name).limits(backend)

    async def _probe_backend(
        self,
        name: str,
        e2b_config: E2BConnectionConfig | None = None,
        *,
        validate: bool = False,
        workspace_uuid: str | None = None,
    ) -> dict:
        providers = self._runtime._providers
        profile = profile_for(name)
        if reason := providers.restriction(name, e2b_config):
            return {
                "name": name,
                "available": False,
                "reason": reason,
                "limit_capabilities": profile.limits(None),
            }
        backend = providers.registered(name)
        try:

            async def check():
                nonlocal backend
                backend = await self._runtime._get_backend(name, e2b_config)
                backend = backend.for_workspace(workspace_uuid)
                if backend.supports_template_inspection and (
                    e2b_config is not None or not self._runtime.admission_required
                ):
                    return await backend.inspect_template(validate=validate)
                available = (
                    bool((await self._runtime.get_readiness()).get("ready"))
                    if self._runtime.admission_required
                    else await backend.probe_available()
                )
                return available

            available = (
                await check()
                if validate
                else await asyncio.wait_for(check(), timeout=8)
            )
            if isinstance(available, dict):
                return {
                    **available,
                    "limit_capabilities": self._limit_capabilities(name, backend),
                }
            return {
                "name": name,
                "available": available,
                "reason": None if available else backend.unavailable_reason(),
                **(
                    {"capabilities": capabilities}
                    if (capabilities := backend.capabilities())
                    else {}
                ),
                "limit_capabilities": self._limit_capabilities(name, backend),
                "managed_processes": backend.supports_managed_processes,
            }
        except asyncio.TimeoutError:
            reason = "probe_timeout"
        except Exception as exc:
            if (
                getattr(exc, "status_code", None) in (401, 403)
                or type(exc).__name__ == "AuthenticationException"
            ):
                reason = "authentication_failed"
            elif backend is not None:
                reason = backend.unavailable_reason()
            else:
                reason = (
                    "sdk_missing"
                    if profile.workspace_factory
                    else "environment_unavailable"
                )
        return {
            "name": name,
            "available": False,
            "reason": reason,
            "limit_capabilities": self._limit_capabilities(name, backend),
        }

    async def get_backends(
        self,
        *,
        refresh: bool = False,
        e2b_config: E2BConnectionConfig | None = None,
        validate_e2b_template: bool = False,
        workspace_uuid: str | None = None,
    ) -> list[dict]:
        """Probe on the execution host; draft E2B config never changes live backends."""
        scoped = workspace_uuid and any(
            b is not None and b.scoped for b in self._runtime.backends
        )
        cacheable = e2b_config is None and not validate_e2b_template and not scoped

        async def probe_all():
            config = self._runtime._box_config
            rows = await asyncio.gather(
                *(
                    self._probe_backend(
                        profile.name,
                        e2b_config if profile.workspace_factory else None,
                        validate=bool(profile.workspace_factory)
                        and validate_e2b_template,
                        workspace_uuid=workspace_uuid,
                    )
                    for profile in self._runtime._providers.probes()
                )
            )

            self._runtime._providers.require_current(config)
            return rows

        if not cacheable:
            return await probe_all()
        async with self._runtime._backends_probe_lock:
            if (
                not refresh
                and self._runtime._backends_cache is not None
                and runtime.time.monotonic() - self._runtime._backends_cache[0] < 15
            ):
                return [dict(item) for item in self._runtime._backends_cache[1]]
            results = await probe_all()
            self._runtime._backends_cache = (runtime.time.monotonic(), results)
            return [dict(item) for item in results]

    async def get_backend_info(self) -> dict:
        if self._runtime.admission_required:
            readiness = await self._runtime.get_readiness()
            details = readiness.get("backend", {}).get("details", {})
            return {
                **({"shell": details["shell"]} if "shell" in details else {}),
                **(
                    {"sandbox_billing_version": self._runtime._backend.billing_version}
                    if isinstance(self._runtime._backend, MeteredSandboxBackend)
                    else {}
                ),
                "name": readiness.get("backend", {}).get("name"),
                "available": bool(readiness.get("ready", False)),
                "readiness": readiness,
            }
        config = self._runtime._box_config
        backend = self._runtime._backend
        if backend is None:
            backend = await self._runtime._providers.default()
        if backend is None:
            return {"name": None, "available": False}
        try:
            available = await backend.is_available()
        except Exception:
            available = False
        result = {"name": backend.name, "available": available}
        if getattr(backend, "unsafe_direct_execution", False):
            result["unsafe_direct_execution"] = True
        if capabilities := backend.capabilities():
            result["capabilities"] = capabilities
            result["workspace_scoped"] = backend.scoped
        if backend.reports_host_shell:
            result["shell"] = (await backend.get_readiness())["shell"]
        self._runtime._providers.require_current(config)
        return result

    async def get_capacity(self, action_context: ActionContext) -> dict:
        """Return effective capacity; admission still runs atomically during create."""
        if self._runtime.admission_required:
            await self._runtime.require_sandbox_admission(action_context)
        async with self._runtime._lock:
            workspace = (action_context.instance_uuid, action_context.workspace_uuid)
            limit = None
            if self._runtime.admission_required:
                limit = self._runtime._require_admission_locked(
                    action_context
                ).max_sessions
            return self._runtime._capacity.snapshot(workspace, limit)

    async def get_status(self, action_context: ActionContext | None = None) -> dict:
        backend_info = await self._runtime.get_backend_info()
        attempts = self._runtime._failed_start_workspaces.values()
        if action_context is None:
            failed_starts = attempts
        else:
            workspace = (action_context.instance_uuid, action_context.workspace_uuid)
            failed_starts = [
                item for item in attempts if item.workspace_key == workspace
            ]
        now = runtime.time.monotonic()
        return {
            "backend": backend_info,
            "failed_start_pending": len(failed_starts),
            "failed_start_oldest_age_sec": max(
                (now - item.failed_at for item in failed_starts),
                default=0.0,
            ),
            "active_sessions": self._runtime._occupied_session_slots(),
            "managed_processes": sum(
                1
                for session_id in self._runtime._managed_process_session_ids
                if (runtime_session := self._runtime._sessions.get(session_id))
                is not None
                for mp in runtime_session.managed_processes.values()
                if mp.is_running
            ),
            "session_ttl_sec": self._runtime.session_ttl_sec,
            "opensandbox_pause_ttl_sec": self._runtime.opensandbox_pause_ttl_sec,
            **(
                {
                    "managed_workspace_ttl_sec": self._runtime.file_ttl,
                    "workspace_quota_mb": QUOTA_MB,
                    "workspace_disk_quota_mb": self._runtime.workspace_disk_mb,
                    "node_disk_quota_mb": self._runtime.node_disk_mb,
                }
                if self._runtime._managed_files
                and self._runtime._managed_policy.uses_file_pool
                else {}
            ),
            "features": [
                "durable_workspace",
                "durable_turn_release",
                "agent_workspace_turn",
            ]
            + self._runtime._storage.features()
            if self._runtime.network_workspace and not self._runtime.admission_required
            else (
                (["managed_turn_release"] if self._runtime.managed_turn_release else [])
                + (
                    ["managed_workspace_checkpoints"]
                    if SessionWorkspace.managed_checkpoints(self._runtime)
                    else []
                )
            ),
            "limits": {
                "max_sessions": self._runtime.max_sessions,
                "max_managed_processes": self._runtime.max_managed_processes,
                "max_completed_processes": self._runtime.max_completed_processes,
                "max_admission_records": self._runtime.max_admission_records,
                "max_rpc_file_bytes": self._runtime.max_rpc_file_bytes,
            },
        }
