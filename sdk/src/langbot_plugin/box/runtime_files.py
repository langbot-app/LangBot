from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.runtime.bounded_executor import (
    blocking_work_scope,
    run_blocking_with_backpressure,
)
from langbot_plugin.storage import collect_storage_directories, storage_total_bytes

from .artifact_cache import ArtifactCache
from .async_utils import await_shielded_deferred_cancel
from .execution import ExecutionRequest
from .errors import (
    BoxError,
    BoxExecutionInterruptedError,
    BoxReadinessError,
    BoxSessionConflictError,
    BoxSessionNotFoundError,
    BoxValidationError,
)
from .models import (
    DEFAULT_BOX_MOUNT_PATH,
    BoxArtifactDescriptor,
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxHostMountMode,
    BoxRunFilesCleanupRequest,
    BoxSpec,
)
from .tenancy import box_namespace, box_runtime_namespace, namespace_session_id
from .session_registry import PauseState
from .workspace_binding import SessionWorkspace
from .workspace_storage import MountedWorkspace

if TYPE_CHECKING:
    from . import runtime

MAX_ADMITTED_READ_ONLY_MOUNTS = 256


class RuntimeFiles:
    def __init__(self, owner: runtime.BoxRuntime) -> None:
        self._runtime = owner

    def _validate_network_spec(
        self, spec: BoxSpec, context: ActionContext | None
    ) -> None:
        self._runtime._providers.validate_funding(spec)
        if spec.durable_workspace and (
            self._runtime.admission_required or context is None
        ):
            raise BoxValidationError(
                "Durable workspaces require a self-hosted Box with private network workspaces"
            )
        if context is None:
            raise BoxValidationError(
                "Network workspaces require a trusted Workspace context"
            )
        if spec.host_path is not None or spec.extra_mounts:
            raise BoxValidationError(
                "Network workspaces accept Runtime artifact references, not host paths"
            )
        if spec.mount_path != DEFAULT_BOX_MOUNT_PATH:
            raise BoxValidationError("Network workspace mount_path must be /workspace")

    def _allocate_network_workspace(
        self, context: ActionContext, session_id: str
    ) -> tuple[str, int, int]:
        root = (
            self._managed_workspace_root()
            if self._runtime.admission_required
            else self._runtime._runtime_workspace_root()
        )
        parent = (
            Path(root)
            / ".langbot-network-workspaces"
            / self._runtime.instance_id.replace(":", "%3A")
        )
        parent.mkdir(parents=True, exist_ok=True)
        resolved = parent.resolve()
        if not self._path_is_under(str(resolved), os.path.realpath(root)):
            raise BoxValidationError(
                "Runtime workspace directory escapes its configured root"
            )
        prefix = (
            hashlib.sha256(
                (box_runtime_namespace(context) + ":" + session_id).encode()
            ).hexdigest()[:24]
            + "-"
        )
        path = tempfile.mkdtemp(prefix=prefix, dir=resolved)
        info = os.stat(path, follow_symlinks=False)
        return path, info.st_dev, info.st_ino

    @staticmethod
    def _path_is_under(path: str, root: str) -> bool:
        try:
            return os.path.commonpath((path, root)) == root
        except ValueError:
            return False

    def _managed_workspace_root(self) -> str:
        root = self._runtime._runtime_workspace_root()
        try:
            os.makedirs(root, exist_ok=True)
        except OSError as exc:
            raise BoxReadinessError(
                f"Managed sandbox workspace path could not be created: {exc}"
            ) from exc
        if not os.path.isdir(root):
            raise BoxReadinessError("Managed sandbox workspace path is not a directory")
        if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            raise BoxReadinessError("Managed sandbox workspace path is not writable")
        return root

    async def get_storage_analysis(self, action_context: ActionContext) -> dict:
        """Measure host-persistent and backend-internal Workspace storage."""

        context = ActionContext.model_validate(action_context).without_installation()
        host_roots: list[tuple[str, Path, str, str | None]] = []
        async with self._runtime._lock:
            sessions = [
                self._runtime._sessions[session_id]
                for session_id in self._runtime._workspace_session_ids_locked(context)
                if session_id in self._runtime._sessions
                and self._runtime._sessions[session_id].placement_generation
                == context.placement_generation
            ]
            managed_processes = sum(
                len(session.managed_processes) for session in sessions
            )
            failed_workspaces = [
                attempt.owned_workspace
                for attempt in self._runtime._failed_start_workspaces.values()
                if attempt.workspace_key
                == (context.instance_uuid, context.workspace_uuid)
            ]
        remote = [s for s in sessions if isinstance(s.volume, MountedWorkspace)]
        local = [s for s in sessions if not isinstance(s.volume, MountedWorkspace)]
        hosted = [s for s in local if s.owned_workspace is not None]
        owners = [s.owned_workspace for s in hosted]
        for index, owner in enumerate([*owners, *failed_workspaces]):
            host_roots.append((f"workspace-{index}", Path(owner[0]), "root", None))

        directories = await asyncio.to_thread(collect_storage_directories, host_roots)
        for directory in directories:
            directory["scope"] = "runtime_host"

        # Reuse the measured roots. Never count a host-mounted directory a
        # second time through /workspace, or attribute failed starts to a session.
        measurements = {
            s.info.session_id: row["size_bytes"]
            for s, row in zip(hosted, directories)
            if row["exists"] and not row["error_count"]
        }
        for index, session in enumerate(remote):
            async with session.lock:
                if session.closing:
                    continue
                measured = await self._runtime._mount_usage(session)
                assert measured is not None
                used, entries = measured
                measurements[session.info.session_id] = used
                directories.append(
                    {
                        "key": f"{self._runtime.workspace_storage}-{index}",
                        "path": DEFAULT_BOX_MOUNT_PATH,
                        "kind": "root",
                        "exists": True,
                        "size_bytes": used,
                        "file_count": entries,
                        "error_count": 0,
                        "scope": "sandbox_sessions",
                    }
                )
        sandbox_reports = await asyncio.gather(
            *(self._sandbox_session_storage(s) for s in local),
            return_exceptions=True,
        )
        directories.extend(self._aggregate_sandbox_storage(local, sandbox_reports))
        for session, report in zip(local, sandbox_reports, strict=True):
            if session.info.host_path is None and isinstance(report, dict):
                workspace = report.get("session_workspaces")
                if workspace and workspace.get("exists"):
                    measurements[session.info.session_id] = workspace["size_bytes"]
        return {
            "size_bytes": storage_total_bytes(directories),
            "workspace_usage": self._workspace_usage(sessions, measurements),
            "directories": directories,
            "active_sessions": sum(
                s.info.session_id not in self._runtime._paused_session_ids
                for s in sessions
            ),
            "managed_processes": managed_processes,
        }

    def _workspace_usage(
        self, sessions: list[runtime._RuntimeSession], measurements: dict[str, int]
    ) -> dict[str, dict[str, int]]:
        """Group attached directories by lifetime, independently of compute TTL."""
        usage = {}
        for session in sessions:
            info = session.info
            if info.durable_workspace:
                kind = "durable"
            elif SessionWorkspace.has_file_lease(self._runtime, session):
                kind = "managed_pool"
            else:
                kind = "temporary"
            row = usage.setdefault(
                kind,
                {
                    "sessions": 0,
                    "unmeasured_sessions": 0,
                    "measured_bytes": 0,
                    "configured_quota_bytes": 0,
                    "sessions_without_quota": 0,
                },
            )
            row["sessions"] += 1
            if info.session_id in measurements:
                row["measured_bytes"] += measurements[info.session_id]
            else:
                row["unmeasured_sessions"] += 1
            if info.workspace_quota_mb:
                row["configured_quota_bytes"] += info.workspace_quota_mb * 1024**2
            else:
                row["sessions_without_quota"] += 1
        return usage

    async def _sandbox_session_storage(
        self,
        runtime_session: runtime._RuntimeSession,
    ) -> dict[str, dict[str, int | bool]]:
        command = """
for item in 'session_workspaces|/workspace' 'session_caches|/root/.cache' 'session_temp|/tmp'; do
  key=${item%%|*}
  path=${item#*|}
  if [ -e "$path" ]; then
    set -- $(du -sk "$path" 2>/dev/null)
    kb=${1:-0}
    files=$(find "$path" -type f 2>/dev/null | wc -l)
    printf '%s\t1\t%s\t%s\n' "$key" "$kb" "$files"
  else
    printf '%s\t0\t0\t0\n' "$key"
  fi
done
""".strip()
        spec = BoxSpec(
            session_id=runtime_session.info.session_id,
            cmd=command,
            workdir="/",
            timeout_sec=15,
        )
        if runtime_session.owned_workspace is not None:
            spec = spec.model_copy(
                update={
                    field: getattr(runtime_session.info, field)
                    for field in (
                        "host_path",
                        "host_path_mode",
                        "mount_path",
                        "network",
                        "cpus",
                        "memory_mb",
                        "pids_limit",
                        "read_only_rootfs",
                    )
                }
            )
        async with runtime_session.lock:
            if runtime_session.pause_state != PauseState.ACTIVE:
                return {}  # Storage diagnostics must never wake a sandbox.
            if runtime_session.closing:
                raise BoxSessionNotFoundError(
                    f"session {runtime_session.info.session_id} is being deleted"
                )
            environment, request = ExecutionRequest.split(spec)
            result = await runtime_session.backend.execute(
                runtime_session.info, request, environment
            )
        if not result.ok:
            raise BoxError(result.stderr or "Sandbox storage probe failed")

        report: dict[str, dict[str, int | bool]] = {}
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 4 or fields[0] not in {
                "session_workspaces",
                "session_caches",
                "session_temp",
            }:
                continue
            try:
                report[fields[0]] = {
                    "exists": fields[1] == "1",
                    "size_bytes": max(int(fields[2]), 0) * 1024,
                    "file_count": max(int(fields[3]), 0),
                }
            except ValueError:
                continue
        return report

    @staticmethod
    def _aggregate_sandbox_storage(
        sessions: list[runtime._RuntimeSession],
        reports: list[dict[str, dict[str, int | bool]] | BaseException],
    ) -> list[dict]:
        keys = ("session_workspaces", "session_caches", "session_temp")
        totals = {
            key: {"exists": False, "size_bytes": 0, "file_count": 0} for key in keys
        }
        managed_workspaces = {"exists": False, "size_bytes": 0, "file_count": 0}
        error_count = 0
        included_sessions = 0
        managed_sessions = 0
        for runtime_session, report in zip(sessions, reports, strict=True):
            if isinstance(report, BaseException):
                error_count += 1
                continue
            included_sessions += 1
            workspace_is_host_mounted = runtime_session.info.host_path is not None
            has_managed_process = bool(runtime_session.managed_processes)
            for key in keys:
                if key == "session_workspaces" and workspace_is_host_mounted:
                    continue
                value = report.get(key) or {}
                totals[key]["exists"] = totals[key]["exists"] or bool(
                    value.get("exists")
                )
                totals[key]["size_bytes"] += int(value.get("size_bytes") or 0)
                totals[key]["file_count"] += int(value.get("file_count") or 0)
            if has_managed_process and not workspace_is_host_mounted:
                managed_sessions += 1
                value = report.get("session_workspaces") or {}
                managed_workspaces["exists"] = managed_workspaces["exists"] or bool(
                    value.get("exists")
                )
                managed_workspaces["size_bytes"] += int(value.get("size_bytes") or 0)
                managed_workspaces["file_count"] += int(value.get("file_count") or 0)

        if not sessions:
            return []
        directories = []
        paths = {
            "session_workspaces": "/workspace",
            "session_caches": "/root/.cache",
            "session_temp": "/tmp",
        }
        for key in keys:
            value = totals[key]
            directories.append(
                {
                    "key": key,
                    "path": f"{paths[key]} ({included_sessions} sandbox sessions)",
                    "kind": "root",
                    "exists": value["exists"],
                    "size_bytes": value["size_bytes"],
                    "file_count": value["file_count"],
                    "error_count": error_count,
                    "scope": "sandbox_sessions",
                }
            )
        if managed_sessions:
            directories.append(
                {
                    "key": "managed_process_workspaces",
                    "path": f"/workspace ({managed_sessions} managed-process sessions)",
                    "kind": "detail",
                    "parent_key": "session_workspaces",
                    "exists": managed_workspaces["exists"],
                    "size_bytes": managed_workspaces["size_bytes"],
                    "file_count": managed_workspaces["file_count"],
                    "error_count": error_count,
                    "scope": "sandbox_sessions",
                }
            )
        return directories

    def _artifact_cache_root(self) -> Path:
        return (
            self._runtime._identity.data_dir
            / "artifacts"
            / self._runtime.instance_id.replace(":", "%3A")
        ).absolute()

    async def _artifact_work(self, function, *args):
        return await await_shielded_deferred_cancel(
            run_blocking_with_backpressure(function, *args)
        )

    async def _get_artifact_cache(self) -> ArtifactCache:
        if (
            not hasattr(os, "O_NOFOLLOW")
            or not hasattr(os, "geteuid")
            or os.open not in os.supports_dir_fd
        ):
            raise BoxValidationError(
                "Artifact caching requires a POSIX Runtime with descriptor-relative no-follow file IO"
            )
        if not self._runtime._can_cleanup_orphans:
            raise BoxValidationError(
                "Artifact cache requires an exclusive Runtime identity lock"
            )
        async with self._runtime._artifact_cache_init_lock:
            if self._runtime._artifact_cache is None:
                root = self._artifact_cache_root()
                workspace = self._runtime._runtime_workspace_root()
                if self._path_is_under(os.path.realpath(root), workspace):
                    raise BoxValidationError(
                        "Artifact cache must stay outside the writable sandbox Workspace"
                    )

                def create():
                    return ArtifactCache(
                        root,
                        max_bytes=self._runtime.max_artifact_cache_bytes,
                        idle_ttl_sec=self._runtime.artifact_cache_ttl_sec,
                    )

                self._runtime._artifact_cache = await self._artifact_work(create)
                self._runtime.start_background_reaper()
            return self._runtime._artifact_cache

    async def reap_artifact_cache(self) -> None:
        cache = self._runtime._artifact_cache
        if cache is not None:
            await self._artifact_work(cache.reap)

    async def prepare_artifact(
        self,
        descriptor: BoxArtifactDescriptor,
        content: bytes | None,
        action_context: ActionContext,
    ) -> dict:
        context = ActionContext.model_validate(action_context).without_installation()
        descriptor = BoxArtifactDescriptor.model_validate(descriptor)
        if self._runtime.admission_required:
            await self._runtime.require_sandbox_admission(context)
        with blocking_work_scope(box_namespace(context)):
            cache = await self._get_artifact_cache()
            ready = await self._artifact_work(cache.probe, context, descriptor)
            if not ready and content is not None:
                await self._artifact_work(cache.prepare, context, descriptor, content)
                ready = True
        if self._runtime.admission_required:
            await self._runtime.require_sandbox_admission(context)
        return {
            "ready": ready,
            "content_digest": descriptor.content_digest,
            "mount_path": descriptor.mount_path,
        }

    @contextlib.asynccontextmanager
    async def _resolved_artifact_spec(
        self, spec: BoxSpec, action_context: ActionContext | None
    ):
        if not spec.artifact_mounts:
            yield spec, [], None
            return
        if action_context is None:
            raise BoxValidationError(
                "Artifact mounts require a trusted Workspace context"
            )
        context = ActionContext.model_validate(action_context).without_installation()
        if (
            len(spec.extra_mounts) + len(spec.artifact_mounts)
            > MAX_ADMITTED_READ_ONLY_MOUNTS
        ):
            raise BoxValidationError("Too many read-only mounts")
        paths = {mount.mount_path for mount in spec.extra_mounts}
        if any(mount.mount_path in paths for mount in spec.artifact_mounts):
            raise BoxValidationError(
                "Artifact mount targets conflict with additional mounts"
            )
        owner = "pending-" + uuid.uuid4().hex
        digests = [mount.content_digest for mount in spec.artifact_mounts]
        with blocking_work_scope(box_namespace(context)):
            cache = await self._get_artifact_cache()
            try:
                mounts = await self._artifact_work(
                    cache.acquire, context, digests, owner
                )
                yield (
                    spec.model_copy(
                        update={
                            "extra_mounts": [*spec.extra_mounts, *mounts],
                            "artifact_mounts": [],
                        }
                    ),
                    digests,
                    owner,
                )
            finally:
                await self._artifact_work(cache.release, owner)

    async def _pin_session_artifacts(
        self,
        session_id: str,
        context: ActionContext | None,
        digests: list[str],
        source_owner: str | None,
    ) -> None:
        if digests:
            if context is None or source_owner is None:
                raise BoxValidationError(
                    "Artifact pin requires a verified execution lease"
                )
            cache = await self._get_artifact_cache()
            await self._artifact_work(
                cache.pin_from_owner, context, digests, source_owner, session_id
            )

    async def upload_file(
        self,
        session_id: str,
        path: str,
        content: bytes,
        action_context: ActionContext,
        *,
        expected_session_generation: str | None = None,
    ) -> None:
        if len(content) > self._runtime.max_rpc_file_bytes:
            raise BoxValidationError("File exceeds the configured transfer size limit")
        await self._transfer_file(
            session_id,
            path,
            action_context,
            content=content,
            expected_session_generation=expected_session_generation,
        )

    async def download_file(
        self,
        session_id: str,
        path: str,
        action_context: ActionContext,
        *,
        directory_archive: bool = False,
        expected_session_generation: str | None = None,
    ) -> bytes:
        return await self._transfer_file(
            session_id,
            path,
            action_context,
            directory_archive=directory_archive,
            expected_session_generation=expected_session_generation,
        )

    async def _enforce_network_workspace_quota(
        self, session: runtime._RuntimeSession, spec: BoxSpec, phase: str
    ) -> None:
        if await self._runtime._mount_usage(session) is not None:
            return
        if spec.workspace_quota_mb <= 0:
            return
        limit = spec.workspace_quota_mb * 1024 * 1024
        if session.info.durable_workspace and phase == "before execution":
            # What was kept can only be tidied up by running something; far beyond
            # the limit nothing but deleting the workspace helps.
            limit *= 2
        if (
            session.owned_workspace is None
            and session.backend.handles_workspace_quota_natively
        ):
            await session.backend.check_workspace_quota(
                session.info, limit, self._runtime.max_workspace_entries, phase
            )
            return
        if session.owned_workspace is None:
            return
        from .file_io import workspace_usage

        try:
            used, entries, exceeded = await self._artifact_work(
                workspace_usage,
                session.owned_workspace[0],
                limit,
                self._runtime.max_workspace_entries,
            )
        except OSError as exc:
            # Commands may run as another user than the Runtime and keep it out.
            measured = (
                await self._usage_from_inside(session)
                if session.info.durable_workspace
                else None
            )
            if measured is None:
                raise BoxValidationError(
                    f"Cannot measure workspace quota {phase}: {exc}"
                ) from exc
            used, entries = measured
            exceeded = entries > self._runtime.max_workspace_entries
        if exceeded:
            raise BoxValidationError(
                f"workspace entry limit exceeded {phase}: entries>{self._runtime.max_workspace_entries}"
            )
        if used > limit:
            raise BoxValidationError(
                f"workspace quota exceeded {phase}: used={used} bytes limit={limit} bytes entries={entries}"
            )

    async def _run_inside(
        self, session: runtime._RuntimeSession, command: str, timeout_sec: int
    ) -> BoxExecutionResult | None:
        """Run something of the Runtime's own in a session the caller holds."""
        try:
            spec = BoxSpec(
                session_id=session.info.session_id,
                cmd=command,
                workdir=session.info.mount_path,
                timeout_sec=timeout_sec,
                **{
                    field: getattr(session.info, field)
                    for field in (
                        "host_path",
                        "host_path_mode",
                        "mount_path",
                        "network",
                        "cpus",
                        "memory_mb",
                        "pids_limit",
                        "read_only_rootfs",
                    )
                },
            )
            environment, request = ExecutionRequest.split(spec)
            result = await session.backend.execute(session.info, request, environment)
        except (BoxError, ValueError):
            return None
        return result if result.ok else None

    async def _usage_from_inside(
        self, session: runtime._RuntimeSession
    ) -> tuple[int, int] | None:
        """Bytes and entries of a workspace as its own commands see them.

        What runs there can only misreport its own.
        """
        limit = self._runtime.max_workspace_entries + 2
        result = await self._run_inside(
            session,
            "du -skx /workspace 2>/dev/null | cut -f1; "
            f"find /workspace -xdev 2>/dev/null | head -n {limit} | wc -l",
            30,
        )
        try:
            kilobytes, entries = (int(value) for value in result.stdout.split())
        except (AttributeError, ValueError):
            return None
        return kilobytes * 1024, entries - 1

    async def cleanup_run_files(
        self,
        session_id: str,
        io_scope: str,
        action_context: ActionContext,
        *,
        expected_session_generation: str | None = None,
    ) -> None:
        from .file_io import run_files_cleanup_script, run_files_present
        from .tenancy import session_belongs_to_placement

        request = BoxRunFilesCleanupRequest(session_id=session_id, io_scope=io_scope)
        if not session_belongs_to_placement(action_context, session_id):
            raise BoxValidationError(
                "Run cleanup session does not belong to this Workspace placement"
            )
        if self._runtime.admission_required:
            await self._runtime.require_sandbox_admission(action_context)
        async with self._runtime._lock:
            session = self._runtime._registry.lease(
                session_id, expected_session_generation
            )
            if session is None:
                if expected_session_generation is not None:
                    return  # The old incarnation is gone; never clean its replacement.
                raise BoxSessionNotFoundError(f"session {session_id} not found")
        async with self._runtime._session_lease(session):
            async with session.lock:
                if (
                    session.closing
                    or self._runtime._sessions.get(session_id) is not session
                    or (
                        expected_session_generation is not None
                        and session.info.session_generation
                        != expected_session_generation
                    )
                ):
                    if expected_session_generation is not None:
                        return
                    raise BoxSessionNotFoundError(
                        f"session {session_id} is being deleted"
                    )
                await self._runtime._mount_usage(session)
                if self._runtime.admission_required:
                    await self._runtime.require_sandbox_admission(action_context)
                if session.info.host_path_mode == BoxHostMountMode.READ_ONLY:
                    raise BoxValidationError("Cannot clean a read-only workspace")
                if (
                    os.name == "nt"
                    and session.backend.uses_host_windows_cleanup
                    and session.owned_workspace is not None
                ):
                    from .windows_file_io import run_files

                    await self._artifact_work(
                        run_files, session.owned_workspace, request.io_scope, True
                    )
                    return
                if (
                    session.owned_workspace is not None
                    and not await self._artifact_work(
                        run_files_present, session.owned_workspace, request.io_scope
                    )
                ):
                    return
                fields = (
                    "image",
                    "network",
                    "host_path",
                    "host_path_mode",
                    "mount_path",
                    "cpus",
                    "memory_mb",
                    "pids_limit",
                    "read_only_rootfs",
                    "workspace_quota_mb",
                )
                spec = BoxSpec(
                    session_id=session_id,
                    cmd="python3 - <<'LBPY'\n"
                    + run_files_cleanup_script(request.io_scope)
                    + "\nLBPY",
                    timeout_sec=min(30, self._runtime.admission_policy.max_timeout_sec)
                    if self._runtime.admission_required
                    else 30,
                    workdir=DEFAULT_BOX_MOUNT_PATH,
                    **{field: getattr(session.info, field) for field in fields},
                )
            await self._runtime._resume_managed_session(session, action_context)
            async with session.lock:
                if session.closing:
                    raise BoxSessionNotFoundError(
                        f"session {session_id} is being deleted"
                    )
                try:
                    environment, request = ExecutionRequest.split(spec)
                    result = await session.backend.execute(
                        session.info, request, environment
                    )
                except (BoxExecutionInterruptedError, asyncio.CancelledError):
                    await self._retire_interrupted_cleanup(session)
                    raise
                if result.status == BoxExecutionStatus.TIMED_OUT:
                    await self._retire_interrupted_cleanup(session)
                if not result.ok:
                    raise BoxError(f"Run IO cleanup failed: {result.stderr[-1000:]}")
        await self._touch_managed_files(session)

    async def _retire_interrupted_cleanup(
        self, session: runtime._RuntimeSession
    ) -> None:
        # The command may still be mutating the workspace. Fence queued callers
        # before releasing session.lock. Only wait for stop registration here,
        # since the stop task itself needs the same lock.
        self._runtime._registry.fence(session)
        # Require confirmation without granting timeout recovery for a user command.
        session.info._require_confirmed_stop = True
        await await_shielded_deferred_cancel(
            self._runtime._retire_unconfirmed_session(session)
        )

    async def _touch_managed_files(self, session):
        if SessionWorkspace.has_file_lease(self._runtime, session):
            await run_blocking_with_backpressure(
                self._runtime._managed_files.touch, session.recovery_owner
            )

    async def _transfer_file(
        self,
        session_id: str,
        path: str,
        action_context: ActionContext,
        *,
        content: bytes | None = None,
        directory_archive: bool = False,
        expected_session_generation: str | None = None,
    ):
        from .file_io import workspace_relative_path
        from .tenancy import session_belongs_to_placement

        if not session_belongs_to_placement(action_context, session_id):
            raise BoxValidationError(
                "File transfer session does not belong to this Workspace placement"
            )
        if self._runtime.admission_required:
            await self._runtime.require_sandbox_admission(action_context)
        async with self._runtime._lock:
            session = self._runtime._registry.lease(
                session_id, expected_session_generation
            )
            if session is None:
                raise BoxSessionNotFoundError(f"session {session_id} not found")
        async with self._runtime._session_lease(session, touch=True):
            try:
                async with session.lock:
                    if (
                        session.closing
                        or self._runtime._sessions.get(session_id) is not session
                        or (
                            expected_session_generation is not None
                            and session.info.session_generation
                            != expected_session_generation
                        )
                    ):
                        raise BoxSessionNotFoundError(
                            f"session {session_id} is being deleted"
                        )
                    await self._runtime._mount_usage(session)
                    if self._runtime.admission_required:
                        await self._runtime.require_sandbox_admission(action_context)
                    if not (directory_archive and path == session.info.mount_path):
                        workspace_relative_path(session.info.mount_path, path)
                    for _, mount_path, _, _, _ in session.extra_mounts_key:
                        if (
                            path == mount_path
                            or path.startswith(mount_path.rstrip("/") + "/")
                            or (
                                directory_archive
                                and mount_path.startswith(path.rstrip("/") + "/")
                            )
                        ):
                            raise BoxValidationError(
                                "File transfer cannot access additional mounts"
                            )
                await self._runtime._resume_managed_session(session, action_context)
                async with session.lock:
                    if session.closing:
                        raise BoxSessionNotFoundError(
                            f"session {session_id} is being deleted"
                        )
                    backend = session.backend
                    if directory_archive:
                        return await backend.download_directory(
                            session.info,
                            path,
                            min(self._runtime.max_rpc_file_bytes, 20 * 1024 * 1024),
                        )
                    if content is not None:
                        await backend.upload_file(
                            session.info,
                            path,
                            content,
                            self._runtime.max_rpc_file_bytes,
                        )
                        return None
                    return await backend.download_file(
                        session.info, path, self._runtime.max_rpc_file_bytes
                    )
            except (ValueError, OSError) as exc:
                raise BoxValidationError(str(exc)) from exc

    async def managed_assistant_files(self, context, *, reset=False):
        await self._runtime.require_sandbox_admission(context)
        if (
            not self._runtime._managed_files
            or not self._runtime._managed_policy.uses_file_pool
            or not self._runtime._can_cleanup_orphans
        ):
            raise BoxValidationError("managed_workspace_unavailable")
        scope = box_namespace(context)
        if reset:

            async def mark_reset():
                await run_blocking_with_backpressure(
                    self._runtime._managed_files.mark_reset, scope
                )

            with contextlib.suppress(BoxSessionNotFoundError):
                await self._runtime.delete_session(
                    namespace_session_id(context, "assistant"), before_delete=mark_reset
                )
            await run_blocking_with_backpressure(
                self._runtime._managed_files.reap, self._runtime.file_ttl
            )
        state = await run_blocking_with_backpressure(
            self._runtime._managed_files.describe,
            scope,
            self._runtime.workspace_disk_mb,
        )
        if reset and state["exists"]:
            raise BoxSessionConflictError("managed_workspace_pending_cleanup")
        return state
