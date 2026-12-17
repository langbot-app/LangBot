from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
import datetime as dt
import hashlib
import heapq
import json
import logging
import math
import os
from pathlib import Path
import posixpath
import re
import tempfile
import time
import uuid
import weakref
from typing import TYPE_CHECKING, Literal

import pydantic

from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.runtime.event_loop_monitor import EventLoopLagMonitor
from langbot_plugin.runtime.bounded_executor import (
    blocking_work_scope,
    run_blocking_cleanup,
    run_blocking_with_backpressure,
)
from langbot_plugin.utils import perf

from .backend import (
    BaseSandboxBackend,
    DockerBackend,
    MeteredSandboxBackend,
    VolumeSandboxBackend,
)
from .artifact_cache import ArtifactCache
from .host_backend import HostProcessBackend
from .identity import BoxIdentity
from .start_recovery import FailedStartAttempt, StartProbeResult
from .workspace_storage import (
    DurableWorkspace,
    LocalWorkspace,
    MountedWorkspace,
    durable_owner,
    workspace_provider,
)
from .e2b_recovery import E2BCreateBusy, E2BCreateUnconfirmed
from .managed_recovery import ManagedSandboxRecovery
from .managed_files import ManagedFiles, QUOTA_MB
from .nsjail_backend import NsjailBackend
from .opensandbox_backend import OpenSandboxBackend
from .timeout_retirement import TimeoutRetirementRegistry
from .async_utils import (
    await_shielded_deferred_cancel,
    await_shielded_background_detach,
    await_shielded_bounded_cleanup,
    wait_shielded_completion,
)
from .errors import (
    BoxAdmissionError,
    BoxBackendUnavailableError,
    BoxCapacityExceededError,
    BoxError,
    BoxExecutionInterruptedError,
    BoxManagedProcessNotFoundError,
    BoxReadinessError,
    BoxSessionConflictError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxRuntimeUnavailableError,
    BoxValidationError,
)
from .models import (
    BoxArtifactDescriptor,
    DEFAULT_BOX_IMAGE,
    DEFAULT_BOX_MOUNT_PATH,
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxManagedProcessInfo,
    BoxManagedProcessSpec,
    BoxManagedProcessStatus,
    BoxRunFilesCleanupRequest,
    BoxSessionInfo,
    BoxSpec,
    E2BConnectionConfig,
    BoxHostMountMode,
    BoxNetworkMode,
    SandboxAdmissionGrant,
    SandboxAdmissionPolicy,
    SandboxAdmissionRevocation,
)
from .usage import SandboxUsageOutbox, SessionMeter
from .admission_queue import AdmissionQueue, platform_units
from .errors import BoxQueueTimeoutError
from .facts import BoundedCounter
from .tenancy import (
    box_namespace,
    box_runtime_namespace,
    session_belongs_to_placement,
    namespace_session_id,
)
from langbot_plugin.storage import collect_storage_directories, storage_total_bytes

if TYPE_CHECKING:
    from .e2b_backend import E2BSandboxBackend

_UTC = dt.timezone.utc
_MANAGED_PROCESS_STDERR_PREVIEW_LIMIT = 4000
_MANAGED_PROCESS_STDERR_READ_BYTES = 64 * 1024
_MANAGED_PROCESS_STDERR_LOG_CHUNKS_PER_WINDOW = 4
_MANAGED_PROCESS_STDERR_LOG_WINDOW_SEC = 1.0
_MANAGED_PROCESS_STDERR_LOG_EXCERPT_CHARS = 512
_REAPER_INTERVAL_SEC = 30
_MAX_FAILED_START_PROBES = 4
# shortcut: a 5-second freshness window can surface one stale exec failure, lower only with an explicit backend health protocol.
_SESSION_LIVENESS_RECHECK_SEC = 5.0
_UNSAFE_SOFT_STORAGE_LIMITS_ENV = "LANGBOT_BOX_ALLOW_UNSAFE_SOFT_STORAGE_LIMITS"
MAX_RUNTIME_SESSIONS = 5_000
MAX_RUNTIME_MANAGED_PROCESSES = 1_024
MAX_RUNTIME_COMPLETED_PROCESSES = 10_000
MAX_RUNTIME_ADMISSION_RECORDS = 250_000
MAX_RUNTIME_RPC_FILE_BYTES = 100 * 1024 * 1024
MAX_RUNTIME_COMPLETED_RETENTION_SEC = 86_400
MAX_ADMITTED_READ_ONLY_MOUNTS = 256
_DEPRECATED_TOP_LEVEL_BOX_KEYS = (
    "file_transfer_mode",
    "workspace_mode",
    "local_mounts",
)
_DEPRECATED_LOCAL_BOX_KEYS = (
    "host_root",
    "default_workspace",
    "allowed_mount_roots",
    "skills_root",
)


def _unsafe_soft_storage_limits_enabled() -> bool:
    return os.getenv(_UNSAFE_SOFT_STORAGE_LIMITS_ENV, "").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _bounded_runtime_limit(
    limits: dict,
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    value = limits.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"box.limits.{name} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"box.limits.{name} must be between {minimum} and {maximum}")
    return value


def _resolve_local_path(path_value: str, *, base: str | None = None) -> str:
    path = Path(path_value).expanduser()
    if not path.is_absolute():
        path = (Path(base).expanduser() / path) if base else (Path.cwd() / path)
    return str(path.resolve())


@dataclasses.dataclass(slots=True)
class _ManagedProcess:
    spec: BoxManagedProcessSpec
    process: asyncio.subprocess.Process
    started_at: dt.datetime
    attach_lock: asyncio.Lock
    stderr_chunks: collections.deque[str]
    stderr_total_len: int = 0
    exit_code: int | None = None
    exited_at: dt.datetime | None = None

    @property
    def is_running(self) -> bool:
        return self.exit_code is None and self.process.returncode is None


@dataclasses.dataclass(slots=True)
class _RuntimeSession:
    info: BoxSessionInfo
    lock: asyncio.Lock
    backend: BaseSandboxBackend | None = None
    workspace_key: tuple[str, str] | None = None
    placement_generation: int | None = None
    lease_count: int = 0
    active_exec_count: int = 0
    timed_out: bool = False
    managed_processes: dict[str, _ManagedProcess] = dataclasses.field(
        default_factory=dict
    )
    # Signature of the extra bind mounts the container was created with. Used
    # to detect when a reused session would be missing newly-requested mounts.
    extra_mounts_key: frozenset[tuple[str, str, str, str, str]] = frozenset()
    liveness_checked_at: float | None = None
    closing: bool = False
    idle_ttl_sec: int | None = None
    owned_workspace: tuple[str, int, int] | None = None
    volume: DurableWorkspace | None = None
    # Status reads must not wait for a guest command, but must finish before detach.
    volume_lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    meter: SessionMeter | None = None
    durable_turns: set[str] | None = None
    recovery_owner: str | None = None
    managed_turns: set[str] | None = None
    pause_timer: asyncio.TimerHandle | None = None
    # OpenSandbox retains the allocation while paused. Wall-clock changes
    # must not extend its retention deadline.
    sandbox_config_revision: int | None = None
    paused_at: float | None = None
    pause_state: Literal["active", "pausing", "paused", "pause_unknown"] = "active"

    @property
    def needs_resume(self) -> bool:
        return self.pause_state == "paused"

    def cancel_pause(self) -> None:
        if self.pause_timer is not None:
            self.pause_timer.cancel()
            self.pause_timer = None

    def register_managed_turn(self, turn_id: str | None) -> None:
        if self.managed_turns is None:
            return
        self.cancel_pause()
        if not turn_id or (
            turn_id not in self.managed_turns and len(self.managed_turns) >= 256
        ):
            # A legacy caller has no matching release. Keep TTL semantics until deletion.
            self.managed_turns = None
        else:
            self.managed_turns.add(turn_id)

    def register_turn(self, turn_id: str | None) -> None:
        if self.durable_turns is None or turn_id in self.durable_turns:
            return
        # Legacy users do not announce when they finish. Unreleased turn IDs
        # (e.g. a lost Core) are bounded; the regular idle timeout still applies.
        if not turn_id or len(self.durable_turns) >= 256:
            self.durable_turns = None
        else:
            self.durable_turns.add(turn_id)


def _compute_extra_mounts_key(
    spec: BoxSpec,
    *,
    content_addressed_mounts: bool = False,
) -> frozenset[tuple[str, str, str, str, str]]:
    """Signature of a spec's effective extra bind mounts.

    Mirrors the backend's mount filtering (``mode == "none"`` mounts are not
    bind-mounted; see ``DockerBackend.start_session``) so two specs that produce
    the same set of ``-v`` flags compare equal. A bind mount cannot be added to
    an already-running container, so this is used to detect when a reused
    session would be missing newly-requested mounts and must reject reuse.
    """
    key: set[tuple[str, str, str, str, str]] = set()
    for mount in spec.extra_mounts:
        mode_val = mount.mode.value if hasattr(mount.mode, "value") else str(mount.mode)
        if mode_val == "none" or (
            content_addressed_mounts and mount.is_content_addressed
        ):
            continue
        key.add(
            (
                mount.host_path,
                mount.mount_path,
                mode_val,
                str(mount.content_digest or ""),
                str(mount.manifest_path or ""),
            )
        )
    return frozenset(key)


# Optional providers remain invisible unless installed and configured or
# explicitly selected. Local auto-detection and managed admission stay separate.
_OPTIONAL_BACKENDS = (OpenSandboxBackend,)


class BoxRuntime:
    def __init__(
        self,
        logger: logging.Logger,
        backends: list[BaseSandboxBackend] | None = None,
        session_ttl_sec: int = 300,
        max_sessions: int = 64,
        max_managed_processes: int = 64,
        max_completed_processes: int = 256,
        completed_process_retention_sec: int = 300,
        instance_id: str | None = None,
        data_dir: str | Path | None = None,
    ):
        self.logger = logger
        self._unsafe_soft_storage_limits = _unsafe_soft_storage_limits_enabled()
        if self._unsafe_soft_storage_limits:
            logger.warning(
                "%s is enabled: managed sandboxes do not have hard byte/inode "
                "storage quotas; use only in disposable non-production environments",
                _UNSAFE_SOFT_STORAGE_LIMITS_ENV,
            )

        # Load configuration from environment variable (passed by LangBot)
        self._warned_deprecated_keys: set[str] = set()
        self._warned_legacy_workspaces: set[str] = set()
        self._legacy_workspace_candidates: list[str] = []
        raw_box_config: dict = {}
        config_json = os.getenv("LANGBOT_BOX_CONFIG", "")
        if config_json:
            try:
                parsed = json.loads(config_json)
                if isinstance(parsed, dict):
                    raw_box_config = parsed
                else:
                    logger.warning("LANGBOT_BOX_CONFIG must be a JSON object")
            except json.JSONDecodeError:
                logger.warning(
                    f"Failed to parse LANGBOT_BOX_CONFIG: {config_json[:100]}"
                )

        self._box_config: dict = self._sanitize_box_config(raw_box_config)
        self._storage = workspace_provider(self._box_config)
        self._storage.validate_runtime(self._box_config)
        self._storage_initialized = False

        # Build backend list
        if backends is None:
            backends = [
                DockerBackend(logger),
                NsjailBackend(logger),
                self._create_e2b_backend(logger),
                HostProcessBackend(logger),
            ]
            for provider in _OPTIONAL_BACKENDS:
                if provider.configured():
                    backends.append(provider(logger, session_ttl_sec))

        self.backends = backends
        self.session_ttl_sec = session_ttl_sec
        limits = self._box_config.get("limits") or {}
        if not isinstance(limits, dict):
            raise ValueError("box.limits must be an object")
        self.max_sessions = _bounded_runtime_limit(
            limits,
            "max_sessions",
            max_sessions,
            minimum=0,
            maximum=MAX_RUNTIME_SESSIONS,
        )
        self.max_managed_processes = _bounded_runtime_limit(
            limits,
            "max_managed_processes",
            max_managed_processes,
            minimum=0,
            maximum=MAX_RUNTIME_MANAGED_PROCESSES,
        )
        self.max_completed_processes = _bounded_runtime_limit(
            limits,
            "max_completed_processes",
            max_completed_processes,
            minimum=0,
            maximum=MAX_RUNTIME_COMPLETED_PROCESSES,
        )
        self.max_admission_records = _bounded_runtime_limit(
            limits,
            "max_admission_records",
            100_000,
            minimum=1,
            maximum=MAX_RUNTIME_ADMISSION_RECORDS,
        )
        self.max_rpc_file_bytes = _bounded_runtime_limit(
            limits,
            "max_rpc_file_bytes",
            20 * 1024 * 1024,
            minimum=1,
            maximum=MAX_RUNTIME_RPC_FILE_BYTES,
        )
        self.max_workspace_entries = _bounded_runtime_limit(
            limits, "max_workspace_entries", 100_000, minimum=1, maximum=1_000_000
        )
        self.completed_process_retention_sec = _bounded_runtime_limit(
            limits,
            "completed_process_retention_sec",
            completed_process_retention_sec,
            minimum=0,
            maximum=MAX_RUNTIME_COMPLETED_RETENTION_SEC,
        )
        self._backend: BaseSandboxBackend | None = None
        self._backend_lock = asyncio.Lock()
        self._backends_cache: tuple[float, list[dict]] | None = None
        self._backends_probe_lock = asyncio.Lock()
        self._initialized_backends: set[str] = set()
        self._can_cleanup_orphans = False
        self._sessions: dict[str, _RuntimeSession] = {}
        self._timeout_retirements = TimeoutRetirementRegistry()
        self._expirable_session_ids: set[str] = set()
        self._managed_process_session_ids: set[str] = set()
        self._session_ids_by_workspace: dict[tuple[str, str], set[str]] = {}
        self._workspace_reserved_sessions: dict[tuple[str, str], set[str]] = {}
        self._lock = asyncio.Lock()
        self._session_operation_locks: weakref.WeakValueDictionary[
            str, asyncio.Lock
        ] = weakref.WeakValueDictionary()
        # Per-attempt immutable metadata only; never keep file bytes between RPCs.
        self._checkpoint_plans: dict[str, tuple[str, int, bytes]] = {}
        self._durable_owner_locks: weakref.WeakValueDictionary[tuple, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._closing_sessions: dict[str, _RuntimeSession] = {}
        self._paused_session_ids: set[str] = set()
        self._creating_session_tasks: dict[str, asyncio.Task] = {}
        self._unit_reservations = {}
        self._workspace_queue = AdmissionQueue()
        self._global_queue = AdmissionQueue()
        self._provider_failures = 0
        self._provider_open_until = 0.0
        self._provider_retries = 0
        self._configure_queue(limits, self.max_sessions)
        # Keep the operator's explicit ceilings separate from Core's INIT
        # payload. Each connecting Core sends a full set of its own defaults.
        self._opensandbox_ceilings = {
            name: limits[name]
            for name in (
                "max_units",
                "max_sessions",
                "opensandbox_pause_ttl_sec",
                "managed_workspace_ttl_sec",
                "workspace_disk_quota_mb",
                "node_disk_quota_mb",
            )
            if name in limits
        }
        self._failed_start_workspaces: dict[str, FailedStartAttempt] = {}
        self._managed_starting_count = 0
        self._shutdown_in_progress = False
        self._reaper_task: asyncio.Task | None = None
        self._reaper_wakeup = asyncio.Event()
        self._closing_session_tasks: dict[str, asyncio.Task[None]] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._checkpoint_task: asyncio.Task | None = None
        self._identity = BoxIdentity(
            logger,
            instance_id
            if instance_id is not None
            else (
                os.environ.get("LANGBOT_BOX_INSTANCE_ID")
                or self._box_config.get("instance_id")
            ),
            data_dir,
        )
        self.instance_id = self._identity.instance_id
        self.event_counts = BoundedCounter()
        self._managed_recovery = ManagedSandboxRecovery(
            self._identity.data_dir, self.instance_id, logger, self.event_counts
        )
        pool = os.environ.get("LANGBOT_MANAGED_WORKSPACE_POOL")
        self._managed_files = (
            ManagedFiles(
                Path(pool),
                self._managed_recovery.root / "files.sqlite3",
                self._managed_recovery._owners,
            )
            if pool
            else None
        )
        self._usage_outbox = SandboxUsageOutbox(
            self._identity.data_dir, self.instance_id
        )
        self._artifact_cache: ArtifactCache | None = None
        self._artifact_cache_init_lock = asyncio.Lock()
        self.max_artifact_cache_bytes = _bounded_runtime_limit(
            limits,
            "max_artifact_cache_bytes",
            256 * 1024 * 1024,
            minimum=1,
            maximum=256 * 1024 * 1024,
        )
        self.artifact_cache_ttl_sec = _bounded_runtime_limit(
            limits,
            "artifact_cache_ttl_sec",
            300,
            minimum=1,
            maximum=86_400,
        )
        for backend in self.backends:
            if backend is not None:
                backend.instance_id = self.instance_id
                if getattr(backend, "supports_artifact_cache_mount", False):
                    backend.artifact_cache_parent = self._docker_artifact_cache_parent()
        self._admission_policy = SandboxAdmissionPolicy()
        self._admission_config_error: str | None = None
        self._admission_grants: dict[tuple[str, str], SandboxAdmissionGrant] = {}
        self._admission_expiry_heap: list[tuple[float, tuple[str, str], int, int]] = []
        self._admission_revisions: dict[tuple[str, str], int] = {}
        self._admission_generations: dict[tuple[str, str], int] = {}
        self._admission_limit_fingerprints: dict[tuple[str, str], tuple[int, int]] = {}
        self._revoked_admission_revisions: dict[tuple[str, str], int] = {}
        self._readiness_cache: tuple[float, dict] | None = None
        self.event_loop_monitor = EventLoopLagMonitor()
        self.started_at = dt.datetime.now(dt.timezone.utc)
        # Shared by every backend instance, including the per-session E2B
        # backends created for Workspace or platform connection configs.
        self.backend_event_counts = BoundedCounter()
        for candidate in self.backends:
            if hasattr(candidate, "event_counts"):
                candidate.event_counts = self.backend_event_counts
        self._refresh_admission_policy()

    def _create_e2b_backend(self, logger: logging.Logger) -> "E2BSandboxBackend | None":
        """Create E2B backend if package is installed."""
        try:
            from .e2b_backend import E2BSandboxBackend

            return E2BSandboxBackend(logger)
        except ImportError:
            logger.debug("e2b package not installed, E2B backend unavailable")
            return None

    async def initialize(self):
        # Apply configuration from env var to all backends
        self._apply_config_to_backends(self._box_config)
        self._warn_legacy_shared_workspace_once()

        self._backend = await self._select_backend()
        self._can_cleanup_orphans = self._identity.acquire()
        if self._backend is not None:
            self._initialized_backends.add(self._backend.name)
            if self._can_cleanup_orphans:
                try:
                    await self._backend.cleanup_orphaned_containers(self.instance_id)
                except Exception as exc:
                    self.logger.warning(
                        f"LangBot Box orphan container cleanup failed: {exc}"
                    )
                except BaseException:
                    self._identity.release()
                    raise

        root = self._artifact_cache_root()
        if (
            self._can_cleanup_orphans
            and root.exists()
            and hasattr(os, "O_NOFOLLOW")
            and hasattr(os, "geteuid")
            and os.open in os.supports_dir_fd
        ):

            def cleanup_staging():
                cache = ArtifactCache(
                    root,
                    max_bytes=self.max_artifact_cache_bytes,
                    idle_ttl_sec=self.artifact_cache_ttl_sec,
                )
                cache.cleanup_staging()

            await self._artifact_work(cleanup_staging)

        if self._can_cleanup_orphans:
            try:
                await self._managed_recovery.restore()
            except BaseException:
                self._identity.release()
                raise
        self.start_background_reaper()
        self.event_loop_monitor.start()

    def init(self, config: dict) -> None:
        """Initialize with full box configuration from LangBot.

        Called via RPC (INIT action) when connecting over WebSocket.
        """
        if "instance_id" in config and config["instance_id"] != self.instance_id:
            raise ValueError(
                "Box instance_id is fixed at startup; configure it before launching the runtime"
            )
        previous_admission_policy = self._admission_policy
        sanitized_incoming = self._sanitize_box_config(config)
        candidate_config = dict(self._box_config)
        candidate_config.update(sanitized_incoming)
        if "local" in sanitized_incoming or "local" in self._box_config:
            candidate_config["local"] = {
                **(self._box_config.get("local") or {}),
                **(sanitized_incoming.get("local") or {}),
            }
        limits = candidate_config.get("limits") or {}
        if not isinstance(limits, dict):
            raise ValueError("box.limits must be an object")
        admission = candidate_config.get("admission") or {}
        if (
            isinstance(admission, dict)
            and admission.get("required")
            and admission.get("required_backend") == "opensandbox"
        ):
            limits = dict(limits)
            for name, ceiling in self._opensandbox_ceilings.items():
                requested = _bounded_runtime_limit(
                    limits, name, ceiling, minimum=0, maximum=1048576
                )
                limits[name] = min(ceiling, requested)
            candidate_config["limits"] = limits
        max_sessions = _bounded_runtime_limit(
            limits,
            "max_sessions",
            self.max_sessions,
            minimum=0,
            maximum=MAX_RUNTIME_SESSIONS,
        )
        max_managed_processes = _bounded_runtime_limit(
            limits,
            "max_managed_processes",
            self.max_managed_processes,
            minimum=0,
            maximum=MAX_RUNTIME_MANAGED_PROCESSES,
        )
        max_completed_processes = _bounded_runtime_limit(
            limits,
            "max_completed_processes",
            self.max_completed_processes,
            minimum=0,
            maximum=MAX_RUNTIME_COMPLETED_PROCESSES,
        )
        max_admission_records = _bounded_runtime_limit(
            limits,
            "max_admission_records",
            self.max_admission_records,
            minimum=1,
            maximum=MAX_RUNTIME_ADMISSION_RECORDS,
        )
        max_rpc_file_bytes = _bounded_runtime_limit(
            limits,
            "max_rpc_file_bytes",
            self.max_rpc_file_bytes,
            minimum=1,
            maximum=MAX_RUNTIME_RPC_FILE_BYTES,
        )
        max_workspace_entries = _bounded_runtime_limit(
            limits,
            "max_workspace_entries",
            self.max_workspace_entries,
            minimum=1,
            maximum=1_000_000,
        )
        completed_process_retention_sec = _bounded_runtime_limit(
            limits,
            "completed_process_retention_sec",
            self.completed_process_retention_sec,
            minimum=0,
            maximum=MAX_RUNTIME_COMPLETED_RETENTION_SEC,
        )
        max_artifact_cache_bytes = _bounded_runtime_limit(
            limits,
            "max_artifact_cache_bytes",
            self.max_artifact_cache_bytes,
            minimum=1,
            maximum=256 * 1024 * 1024,
        )
        artifact_cache_ttl_sec = _bounded_runtime_limit(
            limits,
            "artifact_cache_ttl_sec",
            self.artifact_cache_ttl_sec,
            minimum=1,
            maximum=86_400,
        )
        if self._artifact_cache is not None and (
            max_artifact_cache_bytes != self.max_artifact_cache_bytes
            or artifact_cache_ttl_sec != self.artifact_cache_ttl_sec
        ):
            raise ValueError(
                "Artifact cache limits require a Box Runtime restart after first use"
            )
        provider = workspace_provider(candidate_config)
        provider.validate_runtime(candidate_config)
        if provider is not self._storage and (
            self._storage_initialized
            or self._storage is not LocalWorkspace
            or self._sessions
            or self._creating_session_tasks
            or self._closing_sessions
        ):
            raise ValueError(
                "Changing workspace storage requires restarting Box Runtime"
            )
        self._storage = provider
        self._storage_initialized = True
        self._box_config = candidate_config
        self.max_sessions = max_sessions
        self._configure_queue(limits, max_sessions)
        self.max_managed_processes = max_managed_processes
        self.max_completed_processes = max_completed_processes
        self.max_admission_records = max_admission_records
        self.max_rpc_file_bytes = max_rpc_file_bytes
        self.max_workspace_entries = max_workspace_entries
        self.completed_process_retention_sec = completed_process_retention_sec
        self.max_artifact_cache_bytes = max_artifact_cache_bytes
        self.artifact_cache_ttl_sec = artifact_cache_ttl_sec
        self._apply_config_to_backends(sanitized_incoming)
        self._refresh_admission_policy()
        if previous_admission_policy.required and not self._admission_policy.required:
            self._admission_policy = previous_admission_policy
            self._admission_config_error = (
                "Sandbox admission enforcement cannot be disabled without "
                "restarting the Box Runtime"
            )
        self._readiness_cache = None
        self._backends_cache = None
        if self._managed_opensandbox and self._paused_session_ids:
            self._reaper_wakeup.set()
        self._warn_legacy_shared_workspace_once()
        if not self._sessions:
            self._backend = None

    def _sanitize_box_config(self, raw_config: dict) -> dict:
        """Warn and strip deprecated shared-filesystem and local-mount config keys."""
        if not isinstance(raw_config, dict):
            return {}
        sanitized = dict(raw_config)
        idle = sanitized.get("managed_turn_idle_sec", 2)
        if type(idle) is not int or not -1 <= idle <= 300:
            raise ValueError(
                "box.managed_turn_idle_sec must be an integer between -1 and 300"
            )
        for key in _DEPRECATED_TOP_LEVEL_BOX_KEYS:
            if key in sanitized:
                sanitized.pop(key, None)
                self._warn_deprecated_config_key(f"box.{key}")
        raw_local = sanitized.get("local")
        if isinstance(raw_local, dict):
            local_copy = dict(raw_local)
            legacy_host_root = str(local_copy.get("host_root", "") or "").strip()
            legacy_default_ws = str(
                local_copy.get("default_workspace", "") or ""
            ).strip()
            if legacy_default_ws:
                resolved_base = (
                    _resolve_local_path(legacy_host_root) if legacy_host_root else None
                )
                self._legacy_workspace_candidates.append(
                    os.path.join(
                        _resolve_local_path(legacy_default_ws, base=resolved_base),
                        "tenants",
                    )
                )
            elif legacy_host_root:
                self._legacy_workspace_candidates.append(
                    os.path.join(
                        _resolve_local_path(legacy_host_root), "default", "tenants"
                    )
                )
            for key in _DEPRECATED_LOCAL_BOX_KEYS:
                if key in local_copy:
                    local_copy.pop(key, None)
                    self._warn_deprecated_config_key(f"box.local.{key}")
            sanitized["local"] = local_copy
        return sanitized

    def _warn_deprecated_config_key(self, full_key: str) -> None:
        if full_key in self._warned_deprecated_keys:
            return
        self._warned_deprecated_keys.add(full_key)
        self.logger.warning(
            "Box config key '%s' is deprecated and ignored; Box now runs "
            "exclusively in network private workspace mode.",
            full_key,
        )

    def _warn_legacy_shared_workspace_once(self) -> None:
        """Warn once if a non-empty legacy shared tenants directory exists on disk."""
        candidates = [
            *self._legacy_workspace_candidates,
            str(self._identity.data_dir / "default" / "tenants"),
            _resolve_local_path("data/box/default/tenants"),
        ]
        for candidate in candidates:
            try:
                resolved = os.path.realpath(candidate)
            except OSError:
                continue
            if resolved in self._warned_legacy_workspaces:
                continue
            try:
                with os.scandir(resolved) as entries:
                    has_entries = next(entries, None) is not None
            except OSError:
                continue
            if has_entries:
                self._warned_legacy_workspaces.add(resolved)
                self.logger.warning(
                    "Detected non-empty legacy shared Box workspace directory at %s. "
                    "Box now uses Runtime-private workspaces under %s; existing files "
                    "were not deleted. Migrate needed files manually into a new session.",
                    resolved,
                    self._runtime_workspace_root(),
                )

    def _runtime_workspace_root(self) -> str:
        return str((self._identity.data_dir / "workspaces").resolve())

    def _docker_artifact_cache_parent(self) -> str:
        return str((self._identity.data_dir / "docker-artifacts").resolve())

    @property
    def admission_required(self) -> bool:
        return bool(self._admission_policy.required)

    @property
    def _managed_opensandbox(self) -> bool:
        return (
            self.admission_required
            and self.admission_policy.required_backend == "opensandbox"
        )

    @property
    def managed_turn_release(self) -> bool:
        return (
            self.admission_required
            and any(
                backend.name
                in (
                    self.admission_policy.required_backend,
                    *self.admission_policy.workspace_backends,
                )
                and backend.supports_managed_remote_lifecycle
                for backend in self.backends
                if backend is not None
            )
            and self._box_config.get("managed_turn_idle_sec", 2) >= 0
        )

    @property
    def network_workspace(self) -> bool:
        return True

    def _validate_network_spec(
        self, spec: BoxSpec, context: ActionContext | None
    ) -> None:
        provider = next(
            (b for b in self.backends if b is not None and b.name == spec.backend),
            None,
        )
        if (
            isinstance(provider, MeteredSandboxBackend)
            and provider.requires_platform_account
        ):
            if self.admission_required != (spec.credential_source == "platform"):
                raise BoxAdmissionError(
                    "Platform sandbox requires a versioned, ephemeral metered connection"
                )
        if spec.credential_source == "platform":
            if (
                not isinstance(provider, MeteredSandboxBackend)
                or spec.sandbox_config_revision is None
                or spec.durable_workspace is not None
            ):
                raise BoxAdmissionError(
                    "Platform usage requires a versioned, ephemeral metered connection"
                )
            provider.validate_platform_connection(spec)
        if spec.durable_workspace and (self.admission_required or context is None):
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
            if self.admission_required
            else self._runtime_workspace_root()
        )
        parent = (
            Path(root)
            / ".langbot-network-workspaces"
            / self.instance_id.replace(":", "%3A")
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

    def _durable_owner(self, context: ActionContext, name: str) -> str:
        # Placements and sessions come and go; the Workspace and the name stay.
        return durable_owner(context, name)

    @property
    def workspace_storage(self) -> str:
        return self._storage.provider

    @property
    def workspace_storage_feature(self) -> str | None:
        return self._storage.feature

    def _local_candidate(self, context: ActionContext, name: str) -> Path:
        return (
            Path(self._runtime_workspace_root())
            / ".langbot-durable-workspaces"
            / self._durable_owner(context, name)
        )

    def _durable_volume(self, context: ActionContext, name: str) -> DurableWorkspace:
        return self._storage.for_owner(
            self._local_candidate(context, name),
            context.placement_generation,
            locked=self._can_cleanup_orphans and not self.admission_required,
            checkpoints=self._box_config.get("assistant_workspace_checkpoints") is True,
        )

    async def _mount_usage(self, session: _RuntimeSession) -> tuple[int, int] | None:
        """Recheck mounted volumes on every guest access. Local quotas use the directory scan."""
        volume = session.volume
        if not isinstance(volume, MountedWorkspace):
            return None
        return await self._artifact_work(
            volume.usage, session.info.workspace_quota_mb, self.max_workspace_entries
        )

    def _durable_path(self, context: ActionContext, name: str) -> Path:
        # Local checkpoint staging needs the parent even before first acquisition.
        return LocalWorkspace.checked_path(
            self._local_candidate(context, name), create_parent=True
        )

    @property
    def admission_policy(self) -> SandboxAdmissionPolicy:
        return self._admission_policy

    def _refresh_admission_policy(self) -> None:
        raw_policy = self._box_config.get("admission")
        if raw_policy is None:
            self._admission_policy = SandboxAdmissionPolicy()
            self._admission_config_error = None
            return
        try:
            self._admission_policy = SandboxAdmissionPolicy.model_validate(raw_policy)
            self._admission_config_error = None
        except (pydantic.ValidationError, TypeError, ValueError) as exc:
            # Merely having a malformed admission section must never downgrade
            # the runtime to unrestricted OSS behavior.
            self._admission_policy = SandboxAdmissionPolicy(required=True)
            self._admission_config_error = str(exc)

    @staticmethod
    def _grant_context(grant: SandboxAdmissionGrant) -> ActionContext:
        return ActionContext(
            instance_uuid=grant.instance_uuid,
            workspace_uuid=grant.workspace_uuid,
            placement_generation=grant.execution_generation,
        )

    @staticmethod
    def _path_is_under(path: str, root: str) -> bool:
        try:
            return os.path.commonpath((path, root)) == root
        except ValueError:
            return False

    def _managed_workspace_root(self) -> str:
        root = self._runtime_workspace_root()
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
        async with self._lock:
            sessions = [
                self._sessions[session_id]
                for session_id in self._workspace_session_ids_locked(context)
                if session_id in self._sessions
            ]
            managed_processes = sum(
                len(session.managed_processes) for session in sessions
            )
            failed_workspaces = [
                attempt.owned_workspace
                for attempt in self._failed_start_workspaces.values()
                if attempt.workspace_key
                == (context.instance_uuid, context.workspace_uuid)
            ]
        remote = [s for s in sessions if isinstance(s.volume, MountedWorkspace)]
        local = [s for s in sessions if not isinstance(s.volume, MountedWorkspace)]
        owners = [s.owned_workspace for s in local if s.owned_workspace is not None]
        for index, owner in enumerate([*owners, *failed_workspaces]):
            host_roots.append((f"workspace-{index}", Path(owner[0]), "root", None))

        directories = await asyncio.to_thread(collect_storage_directories, host_roots)
        for directory in directories:
            directory["scope"] = "runtime_host"

        for index, session in enumerate(remote):
            async with session.lock:
                if session.closing:
                    continue
                measured = await self._mount_usage(session)
                assert measured is not None
                used, entries = measured
                directories.append(
                    {
                        "key": f"{self.workspace_storage}-{index}",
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
        return {
            "size_bytes": storage_total_bytes(directories),
            "directories": directories,
            "active_sessions": sum(
                s.info.session_id not in self._paused_session_ids for s in sessions
            ),
            "managed_processes": managed_processes,
        }

    async def _sandbox_session_storage(
        self,
        runtime_session: _RuntimeSession,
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
            if runtime_session.pause_state != "active":
                return {}  # Storage diagnostics must never wake a sandbox.
            if runtime_session.closing:
                raise BoxSessionNotFoundError(
                    f"session {runtime_session.info.session_id} is being deleted"
                )
            result = await runtime_session.backend.exec(runtime_session.info, spec)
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
        sessions: list[_RuntimeSession],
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

    def _public_assistant_scope(self, context, session_id, spec=None) -> bool:
        if session_id != namespace_session_id(context, "assistant"):
            return False
        if spec is None:
            session = self._sessions.get(session_id)
            return bool(
                session
                and session.info.backend_name == "opensandbox"
                and session.info.credential_source == "platform"
            )
        return (
            spec.backend == "opensandbox"
            and spec.credential_source == "platform"
            and spec.managed_assistant
        )

    def _normalize_admitted_spec(
        self,
        spec: BoxSpec,
        action_context: ActionContext,
        grant: SandboxAdmissionGrant | None = None,
    ) -> BoxSpec:
        context = ActionContext.model_validate(action_context).without_installation()
        policy = self._admission_policy
        # A Workspace-owned (BYO) E2B sandbox runs on the tenant's own E2B
        # account: it keeps the Host's profile network and resource defaults.
        byo_e2b = (
            spec.backend == "e2b"
            and self._allows_workspace_e2b(spec.e2b_config)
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
            and policy.required_backend == spec.backend == "opensandbox"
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
            and policy.required_backend == "opensandbox"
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
            if self._managed_files and self._managed_opensandbox and not byo_e2b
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
            self._session_ids_by_workspace.get(
                (context.instance_uuid, context.workspace_uuid),
                (),
            )
        )

    def _drop_workspace_sessions_locked(
        self, context: ActionContext
    ) -> list[asyncio.Task[None]]:
        cleanup_tasks: list[asyncio.Task[None]] = []
        for session_id in self._workspace_session_ids_locked(context):
            cleanup_task = self._drop_session_locked(session_id)
            if cleanup_task is not None:
                cleanup_tasks.append(cleanup_task)
        return cleanup_tasks

    def _reap_expired_admissions_locked(
        self, now: dt.datetime | None = None
    ) -> list[asyncio.Task[None]]:
        current_time = now or dt.datetime.now(_UTC)
        cleanup_tasks: list[asyncio.Task[None]] = []
        deadline = current_time.timestamp()
        while (
            self._admission_expiry_heap
            and self._admission_expiry_heap[0][0] <= deadline
        ):
            expires_at, key, revision, generation = heapq.heappop(
                self._admission_expiry_heap
            )
            grant = self._admission_grants.get(key)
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
            self._admission_grants.pop(key, None)
            cleanup_tasks.extend(
                self._drop_workspace_sessions_locked(self._grant_context(grant))
            )
        return cleanup_tasks

    def _index_admission_expiry_locked(
        self,
        grant: SandboxAdmissionGrant,
    ) -> None:
        heapq.heappush(
            self._admission_expiry_heap,
            (
                grant.expires_at.timestamp(),
                grant.workspace_key,
                grant.entitlement_revision,
                grant.execution_generation,
            ),
        )
        compact_limit = len(self._admission_grants) * 2 + 1_024
        if len(self._admission_expiry_heap) <= compact_limit:
            return
        self._admission_expiry_heap = [
            (
                current.expires_at.timestamp(),
                current.workspace_key,
                current.entitlement_revision,
                current.execution_generation,
            )
            for current in self._admission_grants.values()
        ]
        heapq.heapify(self._admission_expiry_heap)

    def _require_admission_locked(
        self, action_context: ActionContext
    ) -> SandboxAdmissionGrant:
        if not self.admission_required:
            raise BoxAdmissionError("Sandbox admission enforcement is not enabled")
        if self._admission_config_error:
            raise BoxReadinessError(
                f"Invalid sandbox admission configuration: {self._admission_config_error}"
            )
        context = ActionContext.model_validate(action_context).without_installation()
        grant = self._admission_grants.get(
            (context.instance_uuid, context.workspace_uuid)
        )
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
            grant.max_sessions > self._admission_policy.max_sessions
            or grant.max_managed_processes
            > self._admission_policy.max_managed_processes
        ):
            raise BoxAdmissionError(
                "Sandbox admission grant exceeds the active runtime policy"
            )
        return grant

    async def require_sandbox_admission(
        self, action_context: ActionContext
    ) -> SandboxAdmissionGrant:
        await self._ensure_managed_readiness()
        async with self._lock:
            self._reap_expired_admissions_locked()
            return self._require_admission_locked(action_context)

    async def upsert_sandbox_admission_grant(
        self, grant: SandboxAdmissionGrant
    ) -> dict:
        grant = SandboxAdmissionGrant.model_validate(grant)
        if not self.admission_required:
            raise BoxAdmissionError("Sandbox admission enforcement is not enabled")
        if self._admission_config_error:
            raise BoxReadinessError(
                f"Invalid sandbox admission configuration: {self._admission_config_error}"
            )

        policy = self._admission_policy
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
        async with self._lock:
            cleanup_tasks.extend(self._reap_expired_admissions_locked(now))
            if (
                key not in self._admission_revisions
                and len(self._admission_revisions) >= self.max_admission_records
            ):
                raise BoxAdmissionError(
                    "Sandbox admission record capacity reached; "
                    "refusing an unbounded Workspace fence allocation"
                )
            revoked_revision = self._revoked_admission_revisions.get(key, 0)
            if grant.entitlement_revision <= revoked_revision:
                raise BoxAdmissionError("Sandbox admission grant revision was revoked")

            highest_revision = self._admission_revisions.get(key, 0)
            if grant.entitlement_revision < highest_revision:
                raise BoxAdmissionError("Sandbox admission grant revision is stale")
            highest_generation = self._admission_generations.get(key, 0)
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
            previous_fingerprint = self._admission_limit_fingerprints.get(key)
            if (
                grant.entitlement_revision == highest_revision
                and previous_fingerprint is not None
                and previous_fingerprint != limit_fingerprint
            ):
                raise BoxAdmissionError(
                    "Sandbox admission limits changed without a new entitlement revision"
                )

            current = self._admission_grants.get(key)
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
                self._admission_grants[key] = grant
                self._index_admission_expiry_locked(grant)
                self._admission_revisions[key] = grant.entitlement_revision
                self._admission_generations[key] = grant.execution_generation
                self._admission_limit_fingerprints[key] = limit_fingerprint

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
                        cleanup_task = self._drop_session_locked(session_id)
                        if cleanup_task is not None:
                            cleanup_tasks.append(cleanup_task)

        await self._wait_for_session_cleanups(cleanup_tasks)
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
        if not self.admission_required:
            raise BoxAdmissionError("Sandbox admission enforcement is not enabled")
        key = revocation.workspace_key
        cleanup_tasks: list[asyncio.Task[None]] = []
        async with self._lock:
            # The Runtime owns grant history across Core restarts and replicas.
            if revocation.only_if_installed and key not in self._admission_revisions:
                return {
                    "revoked": False,
                    "workspace_uuid": revocation.workspace_uuid,
                    "entitlement_revision": revocation.entitlement_revision,
                }
            if (
                key not in self._admission_revisions
                and len(self._admission_revisions) >= self.max_admission_records
            ):
                raise BoxAdmissionError(
                    "Sandbox admission record capacity reached; "
                    "refusing an unbounded Workspace fence allocation"
                )
            highest_revision = self._admission_revisions.get(key, 0)
            revoked_revision = self._revoked_admission_revisions.get(key, 0)
            if revocation.entitlement_revision < max(
                highest_revision, revoked_revision
            ):
                raise BoxAdmissionError("Sandbox admission revocation is stale")

            active = self._admission_grants.pop(key, None)
            self._admission_revisions[key] = max(
                highest_revision, revocation.entitlement_revision
            )
            if not revocation.only_if_installed:
                self._revoked_admission_revisions[key] = max(
                    revoked_revision, revocation.entitlement_revision
                )
            context = (
                self._grant_context(active)
                if active is not None
                else ActionContext(
                    instance_uuid=revocation.instance_uuid,
                    workspace_uuid=revocation.workspace_uuid,
                    placement_generation=max(
                        self._admission_generations.get(key, 1), 1
                    ),
                )
            )
            cleanup_tasks.extend(self._drop_workspace_sessions_locked(context))

        await self._wait_for_session_cleanups(cleanup_tasks)
        return {
            "revoked": True,
            "workspace_uuid": revocation.workspace_uuid,
            "entitlement_revision": revocation.entitlement_revision,
        }

    def _apply_config_to_backends(self, config: dict) -> None:
        """Apply configuration sections to corresponding backends."""
        for backend in self.backends:
            if backend is None:
                continue
            if getattr(backend, "supports_artifact_cache_mount", False):
                backend.artifact_cache_parent = self._docker_artifact_cache_parent()
            backend_config = config.get(backend.name, {})
            if backend_config:
                backend.configure(backend_config)

    @property
    def artifact_cache(self) -> ArtifactCache | None:
        return self._artifact_cache

    def _artifact_cache_root(self) -> Path:
        return (
            self._identity.data_dir / "artifacts" / self.instance_id.replace(":", "%3A")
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
        if not self._can_cleanup_orphans:
            raise BoxValidationError(
                "Artifact cache requires an exclusive Runtime identity lock"
            )
        async with self._artifact_cache_init_lock:
            if self._artifact_cache is None:
                root = self._artifact_cache_root()
                workspace = self._runtime_workspace_root()
                if self._path_is_under(os.path.realpath(root), workspace):
                    raise BoxValidationError(
                        "Artifact cache must stay outside the writable sandbox Workspace"
                    )

                def create():
                    return ArtifactCache(
                        root,
                        max_bytes=self.max_artifact_cache_bytes,
                        idle_ttl_sec=self.artifact_cache_ttl_sec,
                    )

                self._artifact_cache = await self._artifact_work(create)
                self.start_background_reaper()
            return self._artifact_cache

    async def reap_artifact_cache(self) -> None:
        cache = self._artifact_cache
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
        if self.admission_required:
            await self.require_sandbox_admission(context)
        with blocking_work_scope(box_namespace(context)):
            cache = await self._get_artifact_cache()
            ready = await self._artifact_work(cache.probe, context, descriptor)
            if not ready and content is not None:
                await self._artifact_work(cache.prepare, context, descriptor, content)
                ready = True
        if self.admission_required:
            await self.require_sandbox_admission(context)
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

    async def execute(
        self,
        spec: BoxSpec,
        action_context: ActionContext | None = None,
    ) -> BoxExecutionResult:
        if not spec.cmd:
            raise BoxValidationError("cmd must not be empty")
        if self.admission_required:
            if action_context is None:
                raise BoxAdmissionError(
                    "Managed sandbox execution requires a trusted Workspace context"
                )
            grant = await self.require_sandbox_admission(action_context)
            spec = self._normalize_admitted_spec(spec, action_context, grant)
        self._validate_network_spec(spec, action_context)
        async with self._resolved_artifact_spec(spec, action_context) as (
            resolved,
            digests,
            owner,
        ):
            return await self._execute_resolved(
                resolved, action_context, digests, owner
            )

    async def _execute_resolved(
        self,
        spec: BoxSpec,
        action_context: ActionContext | None,
        artifact_digests: list[str],
        artifact_owner: str | None,
    ) -> BoxExecutionResult:
        execute_started = time.perf_counter()
        with perf.span("box.session", operation="execute"):
            session = await self._get_or_create_session(
                spec,
                track_active_exec=True,
                action_context=action_context,
            )
        session_acquire_ms = (time.perf_counter() - execute_started) * 1000
        spec = spec.model_copy(update={"host_path": session.info.host_path})

        result: BoxExecutionResult | None = None
        cleanup_task: asyncio.Task[None] | None = None
        execution_cancelled = False
        runtime_started = time.perf_counter()
        lock_wait_started = runtime_started
        lock_wait_ms = 0.0
        backend_exec_ms = 0.0
        lock_start = perf.start()
        try:
            async with session.lock:
                lock_wait_ms = (time.perf_counter() - lock_wait_started) * 1000
                if lock_start:
                    perf.record("box.lock_wait", lock_start)
                    lock_start = 0
                if session.closing:
                    raise BoxSessionNotFoundError(
                        f"session {spec.session_id} is being deleted"
                    )
                await self._pin_session_artifacts(
                    spec.session_id, action_context, artifact_digests, artifact_owner
                )
                if session.closing:
                    raise BoxSessionNotFoundError(
                        f"session {spec.session_id} is being deleted"
                    )
                self.logger.info(
                    "LangBot Box execute: "
                    f"session_id={spec.session_id} "
                    f"backend_session_id={session.info.backend_session_id} "
                    f"backend={session.info.backend_name} "
                    f"workdir={spec.workdir} "
                    f"timeout_sec={spec.timeout_sec}"
                )
                try:
                    await self._enforce_network_workspace_quota(
                        session, spec, "before execution"
                    )
                    backend_started = time.perf_counter()
                    backend_start = perf.start()
                    try:
                        result = await session.backend.exec(session.info, spec)
                    except asyncio.CancelledError:
                        perf.record("box.backend", backend_start, outcome="cancelled")
                        raise
                    except Exception:
                        perf.record("box.backend", backend_start, outcome="error")
                        raise
                    backend_exec_ms = (time.perf_counter() - backend_started) * 1000
                    if backend_start:
                        outcome = "ok" if result.ok else "error"
                        if result.status == BoxExecutionStatus.TIMED_OUT:
                            outcome = "timeout"
                        perf.record("box.backend", backend_start, outcome=outcome)
                    try:
                        # Some transports cannot confirm that a timed-out command stopped.
                        if (
                            result.status != BoxExecutionStatus.TIMED_OUT
                            or session.backend.check_quota_after_timeout
                        ):
                            await self._enforce_network_workspace_quota(
                                session, spec, "after execution"
                            )
                    except BoxValidationError:
                        # A durable workspace would be just as full in a new session.
                        session.closing = session.info.durable_workspace is None
                        raise
                except BoxExecutionInterruptedError:
                    session.closing = True
                    raise
                except asyncio.CancelledError:
                    execution_cancelled = True
                    session.closing = True
                    raise
                except Exception:
                    session.liveness_checked_at = None
                    raise
                if (
                    result.status == BoxExecutionStatus.COMPLETED
                    and result.exit_code == 0
                ):
                    session.liveness_checked_at = time.monotonic()
                else:
                    session.liveness_checked_at = None
                if result.status == BoxExecutionStatus.TIMED_OUT:
                    # A concurrent explicit delete takes precedence over timeout.
                    session.timed_out = not session.closing
                    # Fence queued callers before releasing the execution lock.
                    session.closing = True
            self.logger.info(
                "box_execute_timing "
                f"session_id={spec.session_id} lock_wait_ms={lock_wait_ms:.3f} "
                f"session_acquire_ms={session_acquire_ms:.3f} "
                f"backend_exec_ms={backend_exec_ms:.3f} "
                f"runtime_ms={(time.perf_counter() - runtime_started) * 1000:.3f}"
            )
            return result
        except asyncio.CancelledError:
            if lock_start:
                perf.record("box.lock_wait", lock_start, outcome="cancelled")
            raise
        finally:
            async with self._lock:
                if self._sessions.get(spec.session_id) is session:
                    session.info.last_used_at = dt.datetime.now(_UTC)
                    session.active_exec_count -= 1
                    if not session.active_exec_count:
                        self._schedule_managed_pause(session)

                    if (
                        session.closing
                        or execution_cancelled
                        or (
                            result is not None
                            and result.status == BoxExecutionStatus.TIMED_OUT
                        )
                    ):
                        cleanup_task = self._drop_session_locked(spec.session_id)
            await self._touch_managed_files(session)
            if cleanup_task is not None:
                try:
                    await self._wait_for_session_cleanup(spec.session_id, cleanup_task)
                except Exception:
                    if not execution_cancelled:
                        raise

    async def upload_file(
        self,
        session_id: str,
        path: str,
        content: bytes,
        action_context: ActionContext,
        *,
        expected_session_generation: str | None = None,
    ) -> None:
        if len(content) > self.max_rpc_file_bytes:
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
        self, session: _RuntimeSession, spec: BoxSpec, phase: str
    ) -> None:
        if await self._mount_usage(session) is not None:
            return
        if spec.workspace_quota_mb <= 0:
            return
        limit = spec.workspace_quota_mb * 1024 * 1024
        if session.info.durable_workspace and phase == "before execution":
            # What was kept can only be tidied up by running something; far beyond
            # the limit nothing but deleting the workspace helps.
            limit *= 2
        if session.owned_workspace is None and session.backend.handles_workspace_quota_natively:
            await session.backend.check_workspace_quota(
                session.info, limit, self.max_workspace_entries, phase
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
                self.max_workspace_entries,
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
            exceeded = entries > self.max_workspace_entries
        if exceeded:
            raise BoxValidationError(
                f"workspace entry limit exceeded {phase}: entries>{self.max_workspace_entries}"
            )
        if used > limit:
            raise BoxValidationError(
                f"workspace quota exceeded {phase}: used={used} bytes limit={limit} bytes entries={entries}"
            )

    async def _run_inside(
        self, session: _RuntimeSession, command: str, timeout_sec: int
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
            result = await session.backend.exec(session.info, spec)
        except (BoxError, ValueError):
            return None
        return result if result.ok else None

    async def _usage_from_inside(
        self, session: _RuntimeSession
    ) -> tuple[int, int] | None:
        """Bytes and entries of a workspace as its own commands see them.

        What runs there can only misreport its own.
        """
        limit = self.max_workspace_entries + 2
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

    @contextlib.asynccontextmanager
    async def _session_lease(
        self,
        session: _RuntimeSession,
        session_id: str,
        *,
        touch: bool = False,
        schedule_pause: bool = True,
    ):
        """Release a lease reserved under the registry lock during lookup."""
        try:
            yield
        finally:
            async with self._lock:
                if self._sessions.get(session_id) is session:
                    if touch:
                        session.info.last_used_at = dt.datetime.now(_UTC)
                    session.lease_count -= 1
                    if schedule_pause and not session.lease_count:
                        self._schedule_managed_pause(session)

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
        if self.admission_required:
            await self.require_sandbox_admission(action_context)
        async with self._lock:
            session = self._sessions.get(session_id)
            if (
                session is None
                or session.closing
                or (
                    expected_session_generation is not None
                    and session.info.session_generation != expected_session_generation
                )
            ):
                if expected_session_generation is not None:
                    return  # The old incarnation is gone; never clean its replacement.
                raise BoxSessionNotFoundError(f"session {session_id} not found")
            session.lease_count += 1
        async with self._session_lease(session, session_id):
            async with session.lock:
                if (
                    session.closing
                    or self._sessions.get(session_id) is not session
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
                await self._mount_usage(session)
                if self.admission_required:
                    await self.require_sandbox_admission(action_context)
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
                    timeout_sec=min(30, self.admission_policy.max_timeout_sec)
                    if self.admission_required
                    else 30,
                    workdir=DEFAULT_BOX_MOUNT_PATH,
                    **{field: getattr(session.info, field) for field in fields},
                )
            await self._resume_managed_session(session, action_context)
            async with session.lock:
                if session.closing:
                    raise BoxSessionNotFoundError(
                        f"session {session_id} is being deleted"
                    )
                result = await session.backend.exec(session.info, spec)
                if not result.ok:
                    raise BoxError(f"Run IO cleanup failed: {result.stderr[-1000:]}")
        await self._touch_managed_files(session)

    async def _touch_managed_files(self, session):
        if (
            self._managed_files
            and session.recovery_owner
            and session.info.backend_name == "opensandbox"
        ):
            await run_blocking_with_backpressure(
                self._managed_files.touch, session.recovery_owner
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
        if self.admission_required:
            await self.require_sandbox_admission(action_context)
        async with self._lock:
            session = self._sessions.get(session_id)
            if (
                session is None
                or session.closing
                or (
                    expected_session_generation is not None
                    and session.info.session_generation != expected_session_generation
                )
            ):
                raise BoxSessionNotFoundError(f"session {session_id} not found")
            session.lease_count += 1
        async with self._session_lease(session, session_id, touch=True):
            try:
                async with session.lock:
                    if (
                        session.closing
                        or self._sessions.get(session_id) is not session
                        or (
                            expected_session_generation is not None
                            and session.info.session_generation
                            != expected_session_generation
                        )
                    ):
                        raise BoxSessionNotFoundError(
                            f"session {session_id} is being deleted"
                        )
                    await self._mount_usage(session)
                    if self.admission_required:
                        await self.require_sandbox_admission(action_context)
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
                await self._resume_managed_session(session, action_context)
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
                            min(self.max_rpc_file_bytes, 20 * 1024 * 1024),
                        )
                    if content is not None:
                        await backend.upload_file(
                            session.info, path, content, self.max_rpc_file_bytes
                        )
                        return None
                    return await backend.download_file(
                        session.info, path, self.max_rpc_file_bytes
                    )
            except (ValueError, OSError) as exc:
                raise BoxValidationError(str(exc)) from exc


    async def _reconcile_failed_starts(self) -> None:
        async with self._lock:
            now = time.monotonic()
            records = self._failed_start_workspaces.values()
            available = _MAX_FAILED_START_PROBES - sum(item.probing for item in records)
            due = heapq.nsmallest(
                available,
                (
                    item
                    for item in records
                    if not item.probing and item.next_probe_at <= now
                ),
                key=lambda item: item.next_probe_at,
            )
            if not due:
                return
            for attempt in due:
                attempt.probing = True
        try:
            await asyncio.gather(*(self._probe_failed_start(item) for item in due))
        finally:
            async with self._lock:
                for attempt in due:
                    attempt.probing = False

    async def _probe_failed_start(self, attempt: FailedStartAttempt) -> None:
        from .file_io import remove_owned_workspace

        result = StartProbeResult.UNKNOWN
        error = None
        reclaimed = False
        try:
            result = StartProbeResult(
                await asyncio.wait_for(
                    attempt.backend.probe_failed_start(attempt), timeout=15
                )
            )
            if result in (StartProbeResult.NEVER_STARTED, StartProbeResult.STOPPED):
                if attempt.volume is None:
                    await run_blocking_cleanup(
                        remove_owned_workspace, attempt.owned_workspace
                    )
                else:
                    # Durable files survive. Only retire this start's ownership marker.
                    await self._artifact_work(attempt.volume.close, True)
                reclaimed = True
        except Exception as exc:
            error = type(exc).__name__

        async with self._lock:
            current = self._failed_start_workspaces.get(attempt.session_id)
            if current is None or current.attempt_id != attempt.attempt_id:
                return
            self.event_counts.add(f"box.failed_start.probe_{result.value}")
            if reclaimed:
                del self._failed_start_workspaces[attempt.session_id]
                self._release_workspace_slot_locked(
                    attempt.workspace_key, attempt.session_id
                )
                self.event_counts.add("box.failed_start.reclaimed")
                return
            if error:
                self.event_counts.add(
                    "box.failed_start.probe_error"
                    if result == StartProbeResult.UNKNOWN
                    else "box.failed_start.cleanup_error"
                )
            if result in (StartProbeResult.LIVE, StartProbeResult.STOPPED):
                attempt.start_resolved = True
            attempt.last_probe_result = result
            attempt.last_error = error
            attempt.probe_attempts += 1
            delay = min(300, 2 ** min(9, attempt.probe_attempts - 1))
            attempt.next_probe_at = time.monotonic() + delay

    def start_background_reaper(self) -> None:
        if (
            self.session_ttl_sec <= 0
            and not self.admission_required
            and not self._managed_recovery.pending_count
            and not self._failed_start_workspaces
            and self._artifact_cache is None
            and not any(
                session.idle_ttl_sec is not None for session in self._sessions.values()
            )
        ):
            return
        if self._reaper_task is not None and not self._reaper_task.done():
            self._reaper_wakeup.set()
            return
        self._reaper_task = asyncio.create_task(self._reaper_loop())

    async def stop_background_reaper(self) -> None:
        task = self._reaper_task
        self._reaper_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.event_loop_monitor.stop()

    async def _reaper_loop(self) -> None:
        while (
            self.session_ttl_sec > 0
            or self.admission_required
            or self._managed_recovery.pending_count
            or self._failed_start_workspaces
            or self._artifact_cache is not None
            or any(
                session.idle_ttl_sec is not None for session in self._sessions.values()
            )
        ):
            self._reaper_wakeup.clear()
            intervals: list[float] = [_REAPER_INTERVAL_SEC]
            if self._artifact_cache is not None:
                intervals.append(self.artifact_cache_ttl_sec)
            if self.session_ttl_sec > 0:
                intervals.append(self.session_ttl_sec)
            intervals.extend(
                session.idle_ttl_sec
                for session in self._sessions.values()
                if session.idle_ttl_sec is not None
            )
            intervals.extend(
                max(0.1, self._pause_remaining(session))
                for sid in self._paused_session_ids
                if (session := self._sessions.get(sid))
                and session.paused_at is not None
                and not session.closing
                and not session.managed_turns
            )
            now = time.monotonic()
            intervals.extend(
                max(0.0, attempt.next_probe_at - now)
                for attempt in self._failed_start_workspaces.values()
                if not attempt.probing
            )
            interval = min(intervals)
            try:
                await asyncio.wait_for(self._reaper_wakeup.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            # On Python 3.10/3.11 a simultaneous wakeup can make wait_for
            # swallow cancellation. A stopped or replaced reaper must exit.
            if self._reaper_task is not asyncio.current_task():
                return
            try:
                self._managed_recovery.retry()
                cleanup_tasks: list[asyncio.Task[None]]
                async with self._lock:
                    cleanup_tasks = self._reap_expired_admissions_locked()
                    cleanup_tasks.extend(await self._reap_expired_sessions_locked())
                # Provider calls must not block admission expiry or hold the registry lock.
                if self._checkpoint_task is None or self._checkpoint_task.done():
                    self._checkpoint_task = asyncio.create_task(
                        self.emit_active_usage_checkpoints()
                    )
                    self._track_background_task(self._checkpoint_task)
                await self._reconcile_failed_starts()
                await self._wait_for_session_cleanups(cleanup_tasks)
                await self.reap_artifact_cache()
                if (
                    self._managed_files
                    and self._can_cleanup_orphans
                    and self._managed_opensandbox
                ):
                    await run_blocking_with_backpressure(
                        self._managed_files.reap, self.file_ttl
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.event_counts.add("reaper.failed")
                self.logger.warning(
                    f"LangBot Box background reaper failed: {exc}",
                    exc_info=not isinstance(exc, BoxError),
                )

    async def finalize_usage(self) -> None:
        """Stop sessions and commit final windows while the control channel is still available."""
        await self.shutdown(release_identity=False)

    async def shutdown(self, *, release_identity: bool = True):
        self._shutdown_in_progress = True
        try:
            while True:
                async with self._lock:
                    creating = [
                        task
                        for task in self._creating_session_tasks.values()
                        if task is not asyncio.current_task()
                    ]
                if not creating:
                    break
                await asyncio.gather(*creating, return_exceptions=True)

            async with self._lock:
                cleanup_tasks = list(self._closing_session_tasks.values())
                for session_id in list(self._sessions):
                    cleanup_task = self._drop_session_locked(session_id)
                    if cleanup_task is not None:
                        cleanup_tasks.append(cleanup_task)
            await self._wait_for_session_cleanups(cleanup_tasks)

            tasks = list(self._background_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._background_tasks.clear()
        finally:
            if release_identity:
                await self._managed_recovery.stop()
                self._identity.release()
            self._shutdown_in_progress = False

    async def create_session(
        self,
        spec: BoxSpec,
        action_context: ActionContext | None = None,
    ) -> dict:
        if self.admission_required:
            if action_context is None:
                raise BoxAdmissionError(
                    "Managed sandbox session creation requires a trusted Workspace context"
                )
            grant = await self.require_sandbox_admission(action_context)
            spec = self._normalize_admitted_spec(spec, action_context, grant)
        self._validate_network_spec(spec, action_context)
        async with self._resolved_artifact_spec(spec, action_context) as (
            resolved,
            digests,
            owner,
        ):
            with perf.span("box.session", operation="create"):
                session = await self._get_or_create_session(
                    resolved, action_context=action_context, register_turn=True
                )
            async with session.lock:
                if session.closing:
                    raise BoxSessionNotFoundError(
                        f"session {resolved.session_id} is being deleted"
                    )
                await self._pin_session_artifacts(
                    resolved.session_id, action_context, digests, owner
                )
                result = self._session_to_dict(session.info)
                if spec.managed_turn_id and spec.managed_turn_id in (
                    session.managed_turns or ()
                ):
                    result["managed_turn_tracked"] = True
                if spec.durable_turn_id and spec.durable_turn_id in (
                    session.durable_turns or ()
                ):
                    result["durable_turn_tracked"] = True
                return result

    def _managed_turn_session_locked(
        self, session_id: str, generation: str, turn_id: str, context: ActionContext
    ) -> _RuntimeSession | None:
        grant = self._require_admission_locked(context)
        if (
            not grant.custom_scope
            and not self._public_assistant_scope(context, session_id)
            and session_id
            != namespace_session_id(context, self.admission_policy.logical_session_id)
        ):
            raise BoxAdmissionError("Managed sandbox session_id is runtime-owned")
        if not session_belongs_to_placement(context, session_id):
            raise BoxAdmissionError("Invalid managed turn placement")
        if (
            not isinstance(turn_id, str)
            or len(turn_id) != 32
            or any(c not in "0123456789abcdef" for c in turn_id)
        ):
            raise BoxValidationError("Invalid managed turn ID")
        session = self._sessions.get(session_id)
        if (
            session is None
            or session.closing
            or session.info.session_generation != generation
            or session.managed_turns is None
        ):
            return None
        return session

    async def retain_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
    ) -> bool:
        """Claim an existing generation without waking it just for a binding."""
        async with self._lock:
            session = self._managed_turn_session_locked(
                session_id, generation, turn_id, action_context
            )
            if session is None:
                return False
            session.register_managed_turn(turn_id)
            return True

    async def finish_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
    ) -> bool:
        """Acknowledge only the caller's release. Provider I/O runs off the reply path."""
        async with self._lock:
            session = self._managed_turn_session_locked(
                session_id, generation, turn_id, action_context
            )
            if (
                session is None
                or not session.managed_turns
                or turn_id not in session.managed_turns
            ):
                return False
            session.managed_turns.remove(turn_id)
            if session.paused_at is not None:
                self._reaper_wakeup.set()
            self._schedule_managed_pause(session)
        await self._touch_managed_files(session)
        return True

    def _can_pause_managed(self, session: _RuntimeSession) -> bool:
        sid = session.info.session_id
        return (
            session.managed_turns == set()
            and not session.closing
            and session.pause_state == "active"
            and session.pause_timer is None
            and self.managed_turn_release
            and not self._shutdown_in_progress
            and self._sessions.get(sid) is session
            and not session.active_exec_count
            and not session.lease_count
            and not any(mp.is_running for mp in session.managed_processes.values())
        )

    def _schedule_managed_pause(self, session: _RuntimeSession) -> None:
        if not self._can_pause_managed(session):
            return

        def on_idle() -> None:
            session.pause_timer = None
            self._track_background_task(
                asyncio.create_task(self._pause_managed_session(session))
            )

        session.pause_timer = asyncio.get_running_loop().call_later(
            self._box_config.get("managed_turn_idle_sec", 2), on_idle
        )

    async def _pause_managed_session(self, session: _RuntimeSession) -> None:
        sid = session.info.session_id
        opensandbox = session.info.backend_name == "opensandbox"
        async with session.lock:
            async with self._lock:
                grant = self._admission_grants.get(session.workspace_key)
                if (
                    not self._can_pause_managed(session)
                    or grant is None
                    or grant.is_expired()
                ):
                    return
                if opensandbox and not self.opensandbox_pause_ttl_sec:
                    self._drop_session_locked(sid)
                    return
                session.liveness_checked_at = None
                # Fence concurrent acquires while keeping an in-flight pause distinct
                # from an unconfirmed failure so usage checkpoints do not drop it.
                session.pause_state = "pausing"
            try:
                if session.meter is not None:
                    async with session.meter.lock:
                        running = await session.meter.confirm(time.time())
                        if opensandbox and not running:
                            raise BoxError("Cannot confirm OpenSandbox before pause")
                pause = (
                    session.backend.pause_managed_session(
                        session.info, retain_sec=self.opensandbox_pause_ttl_sec
                    )
                    if opensandbox
                    else session.backend.pause_managed_session(session.info)
                )
                await asyncio.wait_for(pause, timeout=35)
            except (Exception, asyncio.CancelledError) as exc:
                if self._sessions.get(sid) is session and not session.closing:
                    session.pause_state = "pause_unknown"
                self.event_counts.add("pause.unconfirmed")
                if opensandbox:
                    await self._retire_unconfirmed_session(session)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                self.logger.warning(
                    "Managed sandbox pause unconfirmed, retaining slot (%s)",
                    type(exc).__name__,
                )
                return
            await self._record_managed_pause(session, opensandbox=opensandbox)

    def _publish_managed_pause_locked(
        self, session: _RuntimeSession, *, opensandbox: bool
    ) -> None:
        sid = session.info.session_id
        session.pause_state = "paused"
        if self._sessions.get(sid) is session and not session.closing:
            self._paused_session_ids.add(sid)
            if opensandbox:
                session.paused_at = time.monotonic()
                self._expirable_session_ids.add(sid)
                self._reaper_wakeup.set()

    async def _record_managed_pause(
        self, session: _RuntimeSession, *, opensandbox: bool
    ) -> None:
        if session.meter is not None:
            try:
                async with session.meter.lock:
                    await session.meter.emit(final=True)
            except asyncio.CancelledError:
                self._publish_managed_pause_locked(session, opensandbox=opensandbox)
                raise
            except Exception as exc:
                self.event_counts.add("pause.usage_failed")
                self.logger.warning(
                    "Failed to finalize paused usage (%s)", type(exc).__name__
                )
        async with self._lock:
            self._publish_managed_pause_locked(session, opensandbox=opensandbox)

    async def _retire_unconfirmed_session(self, session: _RuntimeSession) -> None:
        # A lost pause or resume response may leave compute running outside a
        # verified billing interval. Fence it until provider deletion succeeds.
        async with self._lock:
            sid = session.info.session_id
            if self._sessions.get(sid) is session:
                self._drop_session_locked(sid)

    def _pause_remaining(self, session: _RuntimeSession) -> float:
        assert session.paused_at is not None
        remaining = (
            session.paused_at + self.opensandbox_pause_ttl_sec - time.monotonic()
        )
        # A paused allocation is not billed, so only the file retention limit
        # applies. The Runtime-wide session_ttl_sec bounds running idle time;
        # an explicit per-session idle_ttl_sec still wins when it is shorter.
        if session.idle_ttl_sec:
            idle = (dt.datetime.now(_UTC) - session.info.last_used_at).total_seconds()
            remaining = min(remaining, session.idle_ttl_sec - idle)
        return remaining

    async def _resume_managed_session(
        self, session: _RuntimeSession, context: ActionContext
    ) -> None:
        if session.pause_state != "active":
            await self._reserve_managed_start(session.info, context, resume=session)

    async def _connect_managed_session(self, session, context):
        sid = session.info.session_id
        if session.meter is not None:
            async with session.meter.lock:
                # Retry a failed outbox commit before starting another window.
                await session.meter.emit(final=True)
                await session.backend.resume_managed_session(session.info)
                if not await session.meter.resume(time.time()):
                    raise BoxError("Cannot verify resumed platform sandbox")
        else:
            await session.backend.resume_managed_session(session.info)
        async with self._lock:
            self._require_admission_locked(context)
            if self._sessions.get(sid) is not session or session.closing:
                raise BoxSessionNotFoundError("Managed session is no longer available")
            session.pause_state = "active"
            session.liveness_checked_at = time.monotonic()

    def _durable_session_busy(self, session: _RuntimeSession) -> bool:
        return bool(
            session.lock.locked()
            or session.active_exec_count
            or session.lease_count
            or any(p.is_running for p in session.managed_processes.values())
        )

    async def finish_durable_turn(
        self, session_id: str, generation: str, turn_id: str
    ) -> bool:
        """Release this turn's interest and sleep only an exclusively tracked, quiescent workspace."""
        async with self._lock:
            session = self._sessions.get(session_id)
            if (
                session is None
                or session.info.session_generation != generation
                or not session.durable_turns
                or turn_id not in session.durable_turns
            ):
                return False
            session.durable_turns.remove(turn_id)
            if (
                session.durable_turns
                or session.closing
                or self._durable_session_busy(session)
            ):
                return False
            cleanup = self._drop_session_locked(session_id)
        if cleanup is None:
            return False
        await self._wait_for_session_cleanup(session_id, cleanup)
        return True

    async def delete_session(self, session_id: str, *, before_delete=None) -> None:
        # Serialize against a session that is still being created. Otherwise a
        # delete can return "not found" while start_session is in flight and
        # leave the just-created backend resource alive.
        operation_lock = await self._get_session_operation_lock(session_id)
        async with operation_lock:
            if before_delete is not None:
                await before_delete()
            cleanup_task: asyncio.Task[None] | None
            async with self._lock:
                self._timeout_retirements.discard(session_id)
                retiring = self._closing_sessions.get(session_id) or self._sessions.get(
                    session_id
                )
                if retiring is not None:
                    retiring.timed_out = False
                cleanup_task = self._closing_session_tasks.get(session_id)
                if cleanup_task is None and session_id not in self._sessions:
                    raise BoxSessionNotFoundError(f"session {session_id} not found")
                if cleanup_task is None:
                    cleanup_task = self._drop_session_locked(session_id)
            if cleanup_task is not None:
                await self._wait_for_session_cleanup(session_id, cleanup_task)

    def _durable_owner_key(
        self, backend: BaseSandboxBackend, context: ActionContext, name: str
    ) -> tuple:
        config = getattr(backend, "connection_config", None)
        # Templates and sandbox proxies share the service/account owner namespace.
        return (
            backend.durable_owner_namespace(),
            config.api_url
            if config is not None
            else getattr(backend, "_api_url", None),
            config.api_key
            if config is not None
            else getattr(backend, "_api_key", None),
            self._durable_owner(context, name),
        )

    def _durable_owner_lock(self, key: tuple) -> asyncio.Lock:
        lock = self._durable_owner_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._durable_owner_locks[key] = lock
        return lock

    async def workspace_checkpoint(
        self,
        spec,
        context,
        known,
        payload=None,
        *,
        identity=False,
        attempt="",
        first=True,
        last=True,
        abort=False,
        verify=False,
    ):
        """Capture or hydrate a sleeping local durable workspace under its acquisition lock."""
        if not self._storage.supports_checkpoints:
            raise BoxValidationError(
                f"Workspace checkpoints cannot access {self._storage.label} volumes"
            )
        from . import workspace_checkpoint as snapshots

        if (
            not spec.durable_workspace
            or os.name != "posix"
            or not self._can_cleanup_orphans
        ):
            raise BoxValidationError(
                "Checkpoint requires an exclusively owned POSIX Box data directory"
            )
        self._validate_network_spec(spec, context)
        backend = await self._get_backend(
            spec.backend, spec.e2b_config, credential_source=spec.credential_source
        )
        if not backend.supports_workspace_checkpoints:
            raise BoxValidationError(
                "Checkpoint requires a Docker or nsjail durable workspace"
            )
        key = self._durable_owner_key(backend, context, spec.durable_workspace)
        async with self._durable_owner_lock(key):
            active = any(
                s.workspace_key == (context.instance_uuid, context.workspace_uuid)
                and s.info.durable_workspace == spec.durable_workspace
                for sessions in (self._sessions, self._closing_sessions)
                for s in sessions.values()
            )
            if active and not (identity or abort):
                raise BoxValidationError(
                    "Wait for the durable workspace to sleep before checkpoint or restore"
                )
            path = self._durable_path(context, spec.durable_workspace)
            limit = min(self.max_rpc_file_bytes, snapshots.MAX_CHECKPOINT_BYTES)
            quota = (spec.workspace_quota_mb or 64) * 1024 * 1024

            plan = self._checkpoint_plans.get(path.name)
            capturing = not (identity or abort or payload is not None)
            frozen = None
            if capturing:
                if attempt and not first:
                    if not plan or plan[:2] != (attempt, context.placement_generation):
                        raise BoxValidationError(
                            "Checkpoint capture expired or the workspace was reopened; retry capture"
                        )
                    frozen = plan[2] or None
                self._checkpoint_plans.pop(path.name, None)
            elif abort:
                if plan and plan[0] == attempt:
                    self._checkpoint_plans.pop(path.name, None)
            elif not identity:
                self._checkpoint_plans.pop(path.name, None)
            pending = None

            def transfer():
                nonlocal pending
                # This token belongs to the private Runtime volume, outside the mounted workspace.
                stamp = path.with_suffix(".checkpoint-writer")
                writer = snapshots.read_writer(stamp)
                if len(writer) != 32:
                    raise BoxError("Invalid checkpoint writer identity")
                if abort:
                    snapshots.discard_stage(path, attempt)
                if identity or abort:
                    activity = path.with_suffix(".checkpoint-activity")
                    return writer, dict(
                        limit=limit,
                        verify_existing=True,
                        awake=active,
                        exists=path.is_dir(),
                        activity=activity.read_text() if activity.is_file() else None,
                    )
                if payload is None:
                    archive, pending = snapshots.capture_page(
                        path,
                        set(known),
                        limit,
                        quota,
                        self.max_workspace_entries,
                        frozen,
                    )
                    return writer, archive
                if verify:
                    entries, blobs = snapshots.decode(
                        payload, limit, quota, self.max_workspace_entries
                    )
                    if blobs:
                        raise ValueError(
                            "Workspace verification only accepts a manifest"
                        )
                    snapshots.verify_tree(
                        path, entries, limit, quota, self.max_workspace_entries
                    )
                    return writer, None
                snapshots.hydrate(
                    path,
                    payload,
                    limit,
                    quota,
                    self.max_workspace_entries,
                    attempt,
                    first,
                    last,
                )
                return writer, None

            result = await self._artifact_work(transfer)
            if attempt and pending is not None:
                # A stalled caller cannot retain unbounded manifests. Evicted clients retry
                # with a fresh scan; insertion order gives oldest-first eviction.
                if len(pending) > snapshots.MAX_CHECKPOINT_BYTES:
                    # A near-limit manifest plus inode metadata may exceed the cache budget.
                    # Keep a cursor but fall back to scanning for these exceptional trees.
                    pending = b""
                while self._checkpoint_plans and (
                    len(self._checkpoint_plans) >= max(1, self.max_sessions)
                    or sum(len(x[2]) for x in self._checkpoint_plans.values())
                    + len(pending)
                    > snapshots.MAX_CHECKPOINT_BYTES
                ):
                    self._checkpoint_plans.pop(next(iter(self._checkpoint_plans)))
                self._checkpoint_plans[path.name] = (
                    attempt,
                    context.placement_generation,
                    pending,
                )
            return result

    async def delete_durable_workspace(
        self,
        spec: BoxSpec,
        action_context: ActionContext,
        *,
        only_if_asleep=False,
    ) -> bool:
        """Delete a durable workspace with everything in it.

        Remote backends can delete directly; local backends remove files in a session.
        """
        if not spec.durable_workspace:
            raise BoxValidationError("durable_workspace is required")
        self._validate_network_spec(spec, action_context)
        context = ActionContext.model_validate(action_context).without_installation()
        backend = await self._get_backend(
            spec.backend, spec.e2b_config, credential_source=spec.credential_source
        )
        backend = backend.for_workspace(context.workspace_uuid)
        owner_key = self._durable_owner_key(backend, context, spec.durable_workspace)
        async with self._durable_owner_lock(owner_key):
            if only_if_asleep and any(
                s.workspace_key == (context.instance_uuid, context.workspace_uuid)
                and s.info.durable_workspace == spec.durable_workspace
                for sessions in (self._sessions, self._closing_sessions)
                for s in sessions.values()
            ):
                return False
            self._checkpoint_plans.pop(owner_key[-1], None)
            await self._delete_durable_workspace(spec, context, backend, owner_key)
            if (
                self._storage.supports_checkpoints
                and backend.supports_workspace_checkpoints
            ):
                from .workspace_checkpoint import discard_stage

                path = self._durable_path(context, spec.durable_workspace)
                await self._artifact_work(discard_stage, path, None)
                path.with_suffix(".checkpoint-activity").unlink(missing_ok=True)
            return True

    async def _delete_durable_workspace(
        self,
        spec: BoxSpec,
        context: ActionContext,
        backend: BaseSandboxBackend,
        owner_key: tuple,
    ) -> None:
        self._storage.require_backend(backend.name)
        if issubclass(self._storage, MountedWorkspace):
            volume = self._durable_volume(context, spec.durable_workspace)
            if not await self._artifact_work(volume.needs_reset):
                return
        remote_volume = None
        if isinstance(backend, VolumeSandboxBackend):
            remote_volume = self._durable_volume(context, spec.durable_workspace)
            backend.require_volume(remote_volume)
        provider_delete = backend.supports_durable_workspace_deletion
        delete_after_stop = remote_volume is not None or provider_delete
        async with self._lock:
            matching = {
                session_id: session
                for session_id, session in {
                    **self._sessions,
                    **self._closing_sessions,
                }.items()
                if session.info.durable_workspace == spec.durable_workspace
                and session.workspace_key
                == (context.instance_uuid, context.workspace_uuid)
                and self._durable_owner_key(
                    session.backend, context, spec.durable_workspace
                )
                == owner_key
            }
            if any(
                s.volume is not None
                and s.volume.generation > context.placement_generation
                for s in matching.values()
            ):
                raise BoxSessionConflictError(
                    f"Cannot reset a newer {self._storage.label} placement"
                )
            if delete_after_stop:
                for session in matching.values():
                    session.info._durable_purge = True
        for session_id in matching:
            if delete_after_stop or session_id != spec.session_id:
                with contextlib.suppress(BoxSessionNotFoundError):
                    await self.delete_session(session_id)
        if remote_volume is not None:
            await backend.delete_volume(remote_volume, self._artifact_work)
            return
        if provider_delete:
            await backend.delete_durable_workspace(self._durable_owner(context, spec.durable_workspace))
            return
        session = await self._acquire_session(spec, backend, action_context=context)
        async with session.lock:
            if not session.closing and session.owned_workspace is not None:
                await self._mount_usage(session)
                # Files of another user go most surely the way they came.
                await self._run_inside(
                    session, "find /workspace -xdev -mindepth 1 -delete", 120
                )
        session.info._durable_purge = True
        with contextlib.suppress(BoxSessionNotFoundError):
            await self.delete_session(spec.session_id)

    async def get_durable_workspace(
        self, name: str, action_context: ActionContext
    ) -> dict:
        """Whether there is one and how large it is, as far as this Runtime can see."""
        context = ActionContext.model_validate(action_context).without_installation()
        async with self._lock:
            session = next(
                (
                    item
                    for session_id in self._workspace_session_ids_locked(context)
                    if (item := self._sessions.get(session_id)) is not None
                    and item.info.durable_workspace == name
                ),
                None,
            )
            awake = session is not None and not session.closing
            running = session is not None and session.active_exec_count > 0
        result = {"awake": awake, "running": running, "exists": awake}
        if not self.network_workspace or self.admission_required:
            return result
        # Reuse the live handle for current native usage. Sleeping volumes
        # expose only the metadata that is available without mounting.
        if (
            session is not None
            and isinstance(session.volume, MountedWorkspace)
            and awake
        ):
            if session.volume.generation > context.placement_generation:
                raise BoxSessionConflictError(
                    f"Cannot inspect a newer {self._storage.label} placement"
                )
            async with session.volume_lock:
                if not session.closing:
                    result.update(
                        await self._artifact_work(
                            session.volume.describe, self.max_workspace_entries
                        )
                    )
                    return result
        volume = self._durable_volume(context, name)
        try:
            result.update(
                await self._artifact_work(volume.describe, self.max_workspace_entries)
            )
        except OSError:
            if not isinstance(volume, LocalWorkspace):
                raise
            # A local directory may only be readable by the sandbox user.
            result["exists"] = True
            if session is None or not awake or running:
                return result
            async with session.lock:
                measured = (
                    None if session.closing else await self._usage_from_inside(session)
                )
            if measured is not None:
                used, entries = measured
                result.update(
                    size_bytes=used,
                    entries=entries,
                    partial=entries > self.max_workspace_entries,
                )
        return result

    async def start_managed_process(
        self,
        session_id: str,
        spec: BoxManagedProcessSpec,
        action_context: ActionContext | None = None,
    ) -> dict:
        if self.admission_required:
            if action_context is None:
                raise BoxAdmissionError(
                    "Managed process creation requires a trusted Workspace context"
                )
            grant = await self.require_sandbox_admission(action_context)
            if grant.max_managed_processes <= 0:
                raise BoxAdmissionError(
                    "Sandbox admission grant does not permit managed processes"
                )
            expected_session_id = namespace_session_id(
                action_context, self._admission_policy.logical_session_id
            )
            if session_id != expected_session_id:
                raise BoxAdmissionError("Managed sandbox session_id is runtime-owned")
        async with self._lock:
            if self.admission_required:
                assert action_context is not None
                grant = self._require_admission_locked(action_context)
            runtime_session = self._sessions.get(session_id)
            if runtime_session is None:
                raise BoxSessionNotFoundError(f"session {session_id} not found")

        async with runtime_session.lock:
            await self._mount_usage(runtime_session)
            if self.admission_required:
                active_processes = sum(
                    1
                    for managed_process in runtime_session.managed_processes.values()
                    if managed_process.is_running
                )
                if active_processes >= grant.max_managed_processes:
                    raise BoxAdmissionError(
                        "Sandbox admission managed-process limit reached"
                    )
            process_id = spec.process_id
            async with self._lock:
                self._reap_completed_processes()
                if (
                    runtime_session.closing
                    or self._sessions.get(session_id) is not runtime_session
                ):
                    raise BoxSessionNotFoundError(
                        f"session {session_id} is being deleted"
                    )
                running = sum(
                    1
                    for session_id in self._managed_process_session_ids
                    if (session := self._sessions.get(session_id)) is not None
                    for managed_id, managed in session.managed_processes.items()
                    if managed.is_running
                    and not (session is runtime_session and managed_id == process_id)
                )
                if running + self._managed_starting_count >= self.max_managed_processes:
                    raise BoxCapacityExceededError(
                        "Box managed process capacity reached "
                        f"({self.max_managed_processes})"
                    )
                self._managed_starting_count += 1
            try:
                existing = runtime_session.managed_processes.get(process_id)
                if existing is not None and existing.is_running:
                    # A reconnect may legitimately replace the old generation.
                    self.logger.info(
                        "LangBot Box terminating stale managed process before restart: "
                        f"session_id={session_id} process_id={process_id}"
                    )
                    await self._terminate_managed_process(existing)
                    del runtime_session.managed_processes[process_id]
                    self._sync_managed_process_session_index(
                        session_id,
                        runtime_session,
                    )

                backend = runtime_session.backend
                process = await backend.start_managed_process(
                    runtime_session.info, spec
                )
            finally:
                async with self._lock:
                    self._managed_starting_count -= 1
            managed_process = _ManagedProcess(
                spec=spec,
                process=process,
                started_at=dt.datetime.now(_UTC),
                attach_lock=asyncio.Lock(),
                stderr_chunks=collections.deque(),
            )
            runtime_session.managed_processes[process_id] = managed_process
            self._managed_process_session_ids.add(session_id)
            runtime_session.info.last_used_at = dt.datetime.now(_UTC)
            self._track_background_task(
                asyncio.create_task(
                    self._drain_managed_process_stderr(
                        runtime_session.info.session_id, process_id, managed_process
                    )
                )
            )
            self._track_background_task(
                asyncio.create_task(
                    self._watch_managed_process(
                        runtime_session.info.session_id, process_id, managed_process
                    )
                )
            )
            return self._managed_process_to_dict(
                runtime_session.info.session_id, process_id, managed_process
            )

    def get_managed_process(self, session_id: str, process_id: str = "default") -> dict:
        runtime_session = self._sessions.get(session_id)
        if runtime_session is None:
            raise BoxSessionNotFoundError(f"session {session_id} not found")
        managed_process = runtime_session.managed_processes.get(process_id)
        if managed_process is None:
            raise BoxManagedProcessNotFoundError(
                f"session {session_id} has no managed process with process_id={process_id}"
            )
        return self._managed_process_to_dict(session_id, process_id, managed_process)

    async def stop_managed_process(
        self, session_id: str, process_id: str = "default"
    ) -> None:
        runtime_session = self._sessions.get(session_id)
        if runtime_session is None:
            raise BoxSessionNotFoundError(f"session {session_id} not found")

        async with runtime_session.lock:
            managed_process = runtime_session.managed_processes.pop(process_id, None)
            if managed_process is None:
                raise BoxManagedProcessNotFoundError(
                    f"session {session_id} has no managed process with process_id={process_id}"
                )
            await self._terminate_managed_process(managed_process)
            self._sync_managed_process_session_index(
                session_id,
                runtime_session,
            )
            runtime_session.info.last_used_at = dt.datetime.now(_UTC)
            self.logger.info(
                f"LangBot Box managed process stopped: session_id={session_id} process_id={process_id}"
            )

    # ── Observability ─────────────────────────────────────────────────

    async def get_runtime_facts(self) -> dict:
        """Return aggregate operator facts without Workspace or sandbox identifiers."""

        from ..version import __version__

        now = dt.datetime.now(dt.timezone.utc)
        sessions = [session for session in self._sessions.values()]
        by_source: collections.Counter[str] = collections.Counter()
        by_backend: collections.Counter[str] = collections.Counter()
        by_network: collections.Counter[str] = collections.Counter()
        oldest_age = 0.0
        max_idle = 0.0
        cpus_total = 0.0
        memory_total = 0
        platform_units = 0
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
            if (
                info.credential_source == "platform"
                and info.session_id not in self._paused_session_ids
            ):
                platform_units += max(
                    math.ceil(info.cpus), (info.memory_mb + 511) // 512
                )
            needs_resume += int(session.needs_resume)
            persistent += int(info.persistent)
            closing += int(session.closing)
            recovering += int(session.recovery_owner is not None)

        outbox_pending: int | None
        outbox_error: str | None = None
        try:
            outbox_pending = await asyncio.to_thread(self._usage_outbox.pending_count)
        except Exception as exc:
            outbox_pending = None
            outbox_error = type(exc).__name__

        grant_expiries = [grant.expires_at for grant in self._admission_grants.values()]
        policy = self._admission_policy
        backend = self._backend
        return {
            "sdk_version": __version__,
            "started_at": self.started_at.isoformat(),
            "uptime_sec": round((now - self.started_at).total_seconds(), 1),
            "backend": backend.name if backend is not None else None,
            "session_ttl_sec": self.session_ttl_sec,
            "limits": {
                "max_sessions": self.max_sessions,
                "max_managed_processes": self.max_managed_processes,
                "max_completed_processes": self.max_completed_processes,
                "max_admission_records": self.max_admission_records,
                "max_rpc_file_bytes": self.max_rpc_file_bytes,
                "max_workspace_entries": self.max_workspace_entries,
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
                "config_error": self._admission_config_error is not None,
                "grants": len(self._admission_grants),
                "grants_expiring_within_60s": sum(
                    1
                    for expires in grant_expiries
                    if (expires - now).total_seconds() <= 60
                ),
                "revoked_records": len(self._revoked_admission_revisions),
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
                "platform_units_used": self._units_used()
                if self._managed_opensandbox
                else platform_units,
                "platform_units_limit": self.max_units,
            },
            "queues": {
                "workspace": self._workspace_queue.facts(),
                "global": self._global_queue.facts(),
            },
            "provider": {
                "circuit_open": time.monotonic() < self._provider_open_until,
                "retries": self._provider_retries,
            },
            "creation": {
                "active": len(self._creating_session_tasks),
                "limit": self.create_limit,
            },
            "usage_outbox": {"pending": outbox_pending, "error": outbox_error},
            "counters": self.event_counts.snapshot(),
            "backend_counters": self.backend_event_counts.snapshot(),
        }

    async def get_readiness(self, *, force: bool = False) -> dict:
        """Return process readiness, including strict managed-mode guarantees."""

        cache_ttl = self._admission_policy.readiness_cache_sec
        now_monotonic = time.monotonic()
        if (
            not force
            and self._readiness_cache is not None
            and now_monotonic - self._readiness_cache[0] <= cache_ttl
        ):
            return dict(self._readiness_cache[1])

        if self._backend is None:
            self._backend = await self._select_backend()
        backend = self._backend

        strict = self.admission_required
        checks = {}
        readiness_error = self._admission_config_error
        workspace_path = None
        if strict:
            checks.update(
                configuration=self._admission_config_error is None,
                required_backend=backend is not None
                and backend.name == self.admission_policy.required_backend,
                session_cap=self.admission_policy.max_sessions > 0,
                managed_process_cap=self.admission_policy.max_managed_processes == 0,
            )
        details = {}
        if backend is not None and (not strict or checks["required_backend"]):
            if strict and backend.requires_workspace_mount:
                try:
                    workspace_path = self._managed_workspace_root()
                except BoxReadinessError as exc:
                    readiness_error = str(exc)
                checks["workspace_mount"] = workspace_path is not None
            try:
                details = await backend.get_readiness(
                    workspace_path=workspace_path, strict=strict
                )
                if strict and self.admission_policy.assistant_public_network:
                    checks["assistant_public_network"] = False
                    await backend.verify_public_egress()
                    checks["assistant_public_network"] = True
            except Exception as exc:
                readiness_error = str(exc)
            if strict:
                checks["backend_attestation"] = bool(backend.strict_readiness_checks)
                for name in backend.strict_readiness_checks:
                    checks[name] = details.get(name) is True
                if self._unsafe_soft_storage_limits:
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
            result["unsafe_soft_storage_limits"] = self._unsafe_soft_storage_limits
        elif getattr(backend, "unsafe_direct_execution", False):
            backend_info["unsafe_direct_execution"] = True
        readiness_error = details.get("error") or readiness_error
        if readiness_error:
            result["error"] = readiness_error
        self._readiness_cache = (now_monotonic, result)
        return dict(result)

    async def _ensure_managed_readiness(self) -> None:
        if not self.admission_required:
            return
        readiness = await self.get_readiness()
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
        # Keep the legacy response for unconfigured accounts and older
        # injected backends. Actual enforcement is owned by each provider.
        if backend is None:
            hard_resources = name in self._LOCAL_BACKEND_NAMES
            workspace_quota = hard_resources or name == "e2b"
        else:
            hard_resources = getattr(backend, "supports_hard_resource_limits", False)
            workspace_quota = getattr(
                backend, "supports_durable_local_workspace", False
            ) or getattr(backend, "handles_workspace_quota_natively", False)
        return {
            "timeout_sec": True,
            "idle_ttl_sec": True,
            "max_sessions": True,
            "cpus": hard_resources,
            "memory_mb": hard_resources,
            "pids_limit": hard_resources,
            "workspace_quota_mb": workspace_quota,
            **(backend.resource_limits if backend is not None else {}),
        }

    def _allows_workspace_e2b(self, config: E2BConnectionConfig | None) -> bool:
        policy = self.admission_policy
        return (
            "e2b" in policy.workspace_backends
            and config is not None
            and policy.allows_workspace_endpoint(config.api_url)
            and policy.allows_workspace_endpoint(config.sandbox_url)
        )

    async def _probe_backend(
        self,
        name: str,
        e2b_config: E2BConnectionConfig | None = None,
        *,
        validate: bool = False,
        workspace_uuid: str | None = None,
    ) -> dict:
        if (
            self.admission_required
            and name != self.admission_policy.required_backend
            and not (
                name == "e2b"
                and "e2b" in self.admission_policy.workspace_backends
                and (e2b_config is None or self._allows_workspace_e2b(e2b_config))
            )
        ):
            return {
                "name": name,
                "available": False,
                "reason": "policy_restricted",
                "limit_capabilities": self._limit_capabilities(name),
            }
        if name == "e2b" and self.admission_required and e2b_config is None:
            return {
                "name": name,
                "available": False,
                "reason": "missing_credentials",
                "limit_capabilities": self._limit_capabilities(name),
            }
        backend = next(
            (b for b in self.backends if b is not None and b.name == name), None
        )
        try:

            async def check():
                nonlocal backend
                backend = await self._get_backend(name, e2b_config)
                backend = backend.for_workspace(workspace_uuid)
                if backend.supports_template_inspection and (
                    e2b_config is not None or not self.admission_required
                ):
                    return await backend.inspect_template(validate=validate)
                available = (
                    bool((await self.get_readiness()).get("ready"))
                    if self.admission_required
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
                reason = "sdk_missing" if name == "e2b" else "environment_unavailable"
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
            b is not None and b.scoped for b in self.backends
        )
        cacheable = e2b_config is None and not validate_e2b_template and not scoped

        async def probe_all():
            probes = [
                self._probe_backend("docker"),
                self._probe_backend("e2b", e2b_config, validate=validate_e2b_template),
                self._probe_backend("nsjail"),
            ]
            registered = {b.name for b in self.backends if b is not None}
            for provider in _OPTIONAL_BACKENDS:
                if (
                    self.admission_required
                    and self.admission_policy.required_backend != provider.name
                ):
                    continue
                if (
                    provider.name in registered
                    or self._box_config.get("backend") == provider.name
                ):
                    probes.append(
                        self._probe_backend(
                            provider.name, workspace_uuid=workspace_uuid
                        )
                    )
            return await asyncio.gather(*probes)

        if not cacheable:
            return await probe_all()
        async with self._backends_probe_lock:
            if (
                not refresh
                and self._backends_cache is not None
                and time.monotonic() - self._backends_cache[0] < 15
            ):
                return [dict(item) for item in self._backends_cache[1]]
            results = await probe_all()
            self._backends_cache = (time.monotonic(), results)
            return [dict(item) for item in results]

    async def get_backend_info(self) -> dict:
        if self.admission_required:
            readiness = await self.get_readiness()
            details = readiness.get("backend", {}).get("details", {})
            return {
                **({"shell": details["shell"]} if "shell" in details else {}),
                **(
                    {"sandbox_billing_version": self._backend.billing_version}
                    if isinstance(self._backend, MeteredSandboxBackend)
                    else {}
                ),
                "name": readiness.get("backend", {}).get("name"),
                "available": bool(readiness.get("ready", False)),
                "readiness": readiness,
            }
        if self._backend is None:
            async with self._backend_lock:
                if self._backend is None:
                    self._backend = await self._select_backend()
        backend = self._backend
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
        return result

    def get_sessions(self) -> list[dict]:
        return [self._session_to_dict(s.info) for s in self._sessions.values()]

    def get_sessions_for_workspace(
        self,
        action_context: ActionContext,
    ) -> list[dict]:
        """Return sessions using the Workspace index instead of a global scan."""

        return [
            self._session_to_dict(self._sessions[session_id].info)
            for session_id in self._workspace_session_ids_locked(action_context)
            if session_id in self._sessions
        ]

    def get_session(self, session_id: str) -> dict:
        runtime_session = self._sessions.get(session_id)
        if runtime_session is None:
            raise BoxSessionNotFoundError(f"session {session_id} not found")
        result = self._session_to_dict(runtime_session.info)
        if runtime_session.managed_processes:
            managed_processes = {
                pid: self._managed_process_to_dict(session_id, pid, mp)
                for pid, mp in runtime_session.managed_processes.items()
            }
            result["managed_processes"] = managed_processes
            if "default" in managed_processes:
                result["managed_process"] = managed_processes["default"]
        return result

    @property
    def _active_exec_counts(self) -> collections.Counter[str]:
        """Compatibility snapshot of current incarnations only."""
        return collections.Counter(
            {
                sid: session.active_exec_count
                for sid, session in self._sessions.items()
                if session.active_exec_count
            }
        )

    @property
    def _session_leases(self) -> collections.Counter[str]:
        """Compatibility snapshot of current incarnations only."""
        return collections.Counter(
            {
                sid: session.lease_count
                for sid, session in self._sessions.items()
                if session.lease_count
            }
        )

    def _occupied_session_slots(self) -> int:
        # A start task outlives publication of its session or cleanup fence.
        starting = sum(
            sid not in self._sessions
            and sid not in self._closing_session_tasks
            and sid not in self._failed_start_workspaces
            for sid in self._creating_session_tasks
        )
        return (
            len(self._sessions)
            - len(self._paused_session_ids)
            + len(self._closing_session_tasks)
            + len(self._failed_start_workspaces)
            + self._managed_recovery.pending_count
            + starting
        )

    def _configure_queue(self, limits, max_sessions):
        def setting(name, default, minimum=1):
            return _bounded_runtime_limit(
                limits, name, default, minimum=minimum, maximum=65536
            )

        self.max_units = setting("max_units", max_sessions, 0)
        self.opensandbox_pause_ttl_sec = _bounded_runtime_limit(
            limits, "opensandbox_pause_ttl_sec", 120, minimum=0, maximum=3600
        )
        self.file_ttl = _bounded_runtime_limit(
            limits, "managed_workspace_ttl_sec", 3600, minimum=1, maximum=86400
        )
        self.workspace_disk_mb = setting("workspace_disk_quota_mb", 40960, QUOTA_MB)
        self.node_disk_mb = _bounded_runtime_limit(
            limits, "node_disk_quota_mb", 65536, minimum=QUOTA_MB, maximum=1048576
        )
        self.create_limit = setting("create_concurrency", 8)
        self.queue_timeout = setting("queue_wait_sec", 60)
        self.reclaim_idle_sec = setting("reclaim_idle_sec", 30)
        self.queue_length = setting("workspace_queue_length", 20)
        self.provider_threshold = setting("provider_failure_threshold", 3)
        self.provider_cooldown = setting("provider_cooldown_sec", 10)

    def _units_used(self, key=None):
        if key is None and self._managed_opensandbox:
            # Grants cover active compute. The operator's global ceiling also
            # covers retained memory, pending starts and unconfirmed deletion.
            pending = self._managed_recovery.pending_opensandbox_units
            if pending is None:
                return self.max_units
            return pending + sum(units for _, units in self._unit_reservations.values())
        return sum(
            units
            for sid, (owner, units) in self._unit_reservations.items()
            if sid not in self._paused_session_ids and (key is None or key == owner)
        )

    def _reclaim_paused_locked(self, shortage: int) -> asyncio.Task | None:
        # Wait for an in-flight cleanup before evicting another Workspace.
        if self._closing_session_tasks:
            return None
        candidates = [
            session
            for sid in self._paused_session_ids
            if (session := self._sessions.get(sid))
            and session.paused_at is not None
            and not session.closing
            and not session.managed_turns
            and not self._durable_session_busy(session)
        ]
        if sum(platform_units(s.info) for s in candidates) < shortage:
            return None
        oldest = min(candidates, key=lambda s: s.paused_at or 0.0)
        return self._drop_session_locked(oldest.info.session_id)

    async def _reserve_managed_start(self, spec, context, *, resume=None):
        ticket = (time.monotonic(), object())
        key = (context.instance_uuid, context.workspace_uuid)
        units = platform_units(spec)
        workspace, shared = self._workspace_queue, self._global_queue

        def try_admit_locked():
            cleanup = None
            grant = self._require_admission_locked(context)
            if self._shutdown_in_progress:
                raise BoxRuntimeUnavailableError("Box runtime is shutting down")
            if (
                not grant.custom_scope
                and not self._public_assistant_scope(context, spec.session_id, spec)
                and spec.session_id
                != namespace_session_id(
                    context, self.admission_policy.logical_session_id
                )
            ):
                raise BoxAdmissionError("Sandbox scope changed; retry acquisition")
            if resume is not None:
                if self._sessions.get(spec.session_id) is not resume or resume.closing:
                    raise BoxSessionNotFoundError(
                        "Managed session is no longer available"
                    )
                if spec.session_id not in self._paused_session_ids:
                    return True, None
            # A cold start may be waiting for this retained allocation to
            # finish. A resume uses no extra memory and must not wait behind it.
            retained = self._managed_opensandbox and resume is not None
            reserved = self._workspace_reserved_sessions.get(key, ())
            count_full = resume is None and (
                len(reserved) + self._managed_recovery.workspace_slots(key)
                >= grant.max_sessions
            )
            units_full = units > 0 and self._units_used(key) + units > grant.max_units
            local = workspace.waiters.get(key, ())
            if (
                units_full
                or count_full
                or (
                    local
                    and not retained
                    and units > 0
                    and local[0] != ticket
                    and ticket not in shared.waiters.get(key, ())
                )
            ):
                layer = workspace
                shared.leave(key, ticket)
                if (not local or local[0] == ticket) and (units_full or count_full):
                    idle_before = dt.datetime.now(_UTC) - dt.timedelta(
                        seconds=self.reclaim_idle_sec
                    )
                    candidates = [
                        s
                        for sid in reserved
                        if (s := self._sessions.get(sid))
                        and not self._durable_session_busy(s)
                        and not s.managed_turns
                        and not s.durable_turns
                        and (
                            (count_full and sid in self._paused_session_ids)
                            or (
                                units_full
                                and units <= grant.max_units
                                and platform_units(s.info)
                                and s.info.last_used_at <= idle_before
                                and sid not in self._paused_session_ids
                            )
                        )
                    ]
                    if candidates and not any(
                        sid in self._closing_session_tasks for sid in reserved
                    ):
                        cleanup = self._drop_session_locked(
                            min(
                                candidates, key=lambda s: s.info.last_used_at
                            ).info.session_id
                        )
            else:
                layer = shared
                workspace.leave(key, ticket)
                if (
                    (
                        retained
                        or not units
                        or not shared.rotation
                        or (
                            shared.rotation[0] == key
                            and shared.waiters[key][0] == ticket
                        )
                    )
                    and self._occupied_session_slots() < self.max_sessions
                    and (
                        resume is not None
                        or len(self._creating_session_tasks) < self.create_limit
                    )
                ):
                    shortage = self._units_used() + units - self.max_units
                    if retained or not units or shortage <= 0:
                        shared.leave(key, ticket, served=True)
                        if resume is not None:
                            self._paused_session_ids.discard(spec.session_id)
                            if resume.paused_at is not None:
                                resume.paused_at = None
                                if (
                                    resume.info.persistent
                                    and resume.idle_ttl_sec is None
                                ):
                                    self._expirable_session_ids.discard(spec.session_id)
                            return True, None
                        self._unit_reservations[spec.session_id] = key, units
                        self._workspace_reserved_sessions.setdefault(key, set()).add(
                            spec.session_id
                        )
                        self._creating_session_tasks[spec.session_id] = (
                            asyncio.current_task()
                        )
                        return True, None
                    if (
                        self._managed_opensandbox
                        and self._managed_recovery.pending_opensandbox_units is not None
                    ):
                        shared.enter(key, ticket, self.queue_length)
                        cleanup = self._reclaim_paused_locked(shortage)
            remaining = self.queue_timeout - (time.monotonic() - ticket[0])
            if remaining <= 0:
                layer.counts["timeout"] += 1
                raise BoxQueueTimeoutError("Sandbox is busy; try again later")
            if cleanup is None:
                layer.enter(key, ticket, self.queue_length)
            return False, cleanup

        try:
            while True:
                async with (
                    resume.lock if resume is not None else contextlib.nullcontext()
                ):
                    async with self._lock:
                        admitted, cleanup = try_admit_locked()
                    if admitted:
                        if resume is not None and resume.pause_state != "active":
                            try:
                                await self._connect_managed_session(resume, context)
                            except BaseException:
                                if resume.info.backend_name == "opensandbox":
                                    await self._retire_unconfirmed_session(resume)
                                raise
                        return ticket[0] + self.queue_timeout
                remaining = max(0, ticket[0] + self.queue_timeout - time.monotonic())
                if cleanup is None:
                    await asyncio.sleep(min(0.05, remaining))
                else:
                    await asyncio.wait({cleanup}, timeout=remaining)
        finally:
            workspace.leave(key, ticket)
            shared.leave(key, ticket)

    async def _start_managed_provider(
        self, backend, spec, context, deadline, cancelled
    ):
        delay = 0.25
        uncertain = None
        while True:
            if cancelled():
                raise asyncio.CancelledError
            self._require_admission_locked(context)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BoxQueueTimeoutError("Sandbox is busy; try again later")
            if uncertain and self._managed_recovery.pending_owner(uncertain):
                self._managed_recovery.retry()
                await asyncio.sleep(min(remaining, delay))
                continue
            cooldown = self._provider_open_until - time.monotonic()
            if cooldown > 0:
                await asyncio.sleep(min(cooldown, remaining, 0.25))
                continue
            try:
                if self._managed_files and backend.name == "opensandbox":
                    from .tenancy import logical_session_id

                    def prepare_files(owner):
                        return self._managed_files.acquire(
                            box_namespace(context),
                            logical_session_id(context, spec.session_id),
                            owner,
                            self.file_ttl,
                            self.workspace_disk_mb,
                            self.node_disk_mb,
                        )

                    result = await self._managed_recovery.start(
                        backend, spec, context, prepare_files=prepare_files
                    )
                else:
                    result = await self._managed_recovery.start(backend, spec, context)
            except (E2BCreateBusy, E2BCreateUnconfirmed) as exc:
                uncertain = getattr(exc, "owner", None)
                self._provider_failures += 1
                if self._provider_failures >= self.provider_threshold:
                    self._provider_open_until = (
                        time.monotonic() + self.provider_cooldown
                    )
                    self._provider_failures = 0
                self._provider_retries += 1
                await asyncio.sleep(min(remaining, delay))
                delay = min(2, delay * 2)
            else:
                self._provider_failures = 0
                return result

    async def get_capacity(self, action_context: ActionContext) -> dict:
        """Return effective capacity; admission still runs atomically during create."""
        if self.admission_required:
            await self.require_sandbox_admission(action_context)
        async with self._lock:
            workspace = (action_context.instance_uuid, action_context.workspace_uuid)
            reserved = self._workspace_reserved_sessions.get(workspace, ())
            used = (
                len(reserved)
                - len(self._paused_session_ids.intersection(reserved))
                + self._managed_recovery.workspace_slots(workspace)
            )
            limit = self.max_sessions
            if self.admission_required:
                limit = min(
                    limit, self._require_admission_locked(action_context).max_sessions
                )
            remaining = max(
                0,
                min(
                    limit - used,
                    self.max_sessions - self._occupied_session_slots(),
                ),
            )
            return {"limit": limit, "used": used, "remaining": remaining}

    async def get_status(self) -> dict:
        backend_info = await self.get_backend_info()
        now = time.monotonic()
        return {
            "backend": backend_info,
            "failed_start_pending": len(self._failed_start_workspaces),
            "failed_start_oldest_age_sec": max(
                (
                    now - item.failed_at
                    for item in self._failed_start_workspaces.values()
                ),
                default=0.0,
            ),
            "active_sessions": self._occupied_session_slots(),
            "managed_processes": sum(
                1
                for session_id in self._managed_process_session_ids
                if (runtime_session := self._sessions.get(session_id)) is not None
                for mp in runtime_session.managed_processes.values()
                if mp.is_running
            ),
            "session_ttl_sec": self.session_ttl_sec,
            "opensandbox_pause_ttl_sec": self.opensandbox_pause_ttl_sec,
            **(
                {
                    "managed_workspace_ttl_sec": self.file_ttl,
                    "workspace_quota_mb": QUOTA_MB,
                    "workspace_disk_quota_mb": self.workspace_disk_mb,
                    "node_disk_quota_mb": self.node_disk_mb,
                }
                if self._managed_files and self._managed_opensandbox
                else {}
            ),
            "features": [
                "durable_workspace",
                "durable_turn_release",
                "agent_workspace_turn",
            ]
            + self._storage.features()
            if self.network_workspace and not self.admission_required
            else (["managed_turn_release"] if self.managed_turn_release else []),
            "limits": {
                "max_sessions": self.max_sessions,
                "max_managed_processes": self.max_managed_processes,
                "max_completed_processes": self.max_completed_processes,
                "max_admission_records": self.max_admission_records,
                "max_rpc_file_bytes": self.max_rpc_file_bytes,
            },
        }

    async def managed_assistant_files(self, context, *, reset=False):
        await self.require_sandbox_admission(context)
        if (
            not self._managed_files
            or not self._managed_opensandbox
            or not self._can_cleanup_orphans
        ):
            raise BoxValidationError("managed_workspace_unavailable")
        scope = box_namespace(context)
        if reset:

            async def mark_reset():
                await run_blocking_with_backpressure(
                    self._managed_files.mark_reset, scope
                )

            with contextlib.suppress(BoxSessionNotFoundError):
                await self.delete_session(
                    namespace_session_id(context, "assistant"), before_delete=mark_reset
                )
            await run_blocking_with_backpressure(
                self._managed_files.reap, self.file_ttl
            )
        state = await run_blocking_with_backpressure(
            self._managed_files.describe, scope, self.workspace_disk_mb
        )
        if reset and state["exists"]:
            raise BoxSessionConflictError("managed_workspace_pending_cleanup")
        return state

    async def _prepare_agent_workspace_turn(
        self, spec: BoxSpec, context: ActionContext, register_turn: bool
    ) -> None:
        if register_turn and not spec.durable_turn_id:
            raise BoxValidationError("Agent workspaces require a tracked turn")
        if not register_turn and not spec.expected_session_generation:
            raise BoxValidationError("Agent workspaces require a bound session")
        # The owner lock spans this check, any retirement and the next acquisition.
        # A limits change can give the same owner a different session ID.
        key = context.instance_uuid, context.workspace_uuid
        async with self._lock:
            session = next(
                (
                    s
                    for sessions in (self._sessions, self._closing_sessions)
                    for s in sessions.values()
                    if s.info.durable_workspace == spec.durable_workspace
                    and s.workspace_key == key
                ),
                None,
            )
            if session is None:
                return
            sid = session.info.session_id
            if sid == spec.session_id and (
                not register_turn or session.durable_turns == {spec.durable_turn_id}
            ):
                return
            # finish_durable_turn may have released the last turn during a
            # transfer, storage probe or command. Retire that generation before
            # admitting its successor, without waiting for the idle reaper.
            if not register_turn or (
                not session.closing
                and (
                    session.durable_turns != set()
                    or self._durable_session_busy(session)
                )
            ):
                raise BoxSessionConflictError("Agent workspace is busy")
            cleanup = self._drop_session_locked(sid)
        if cleanup is not None:
            await self._wait_for_session_cleanup(sid, cleanup)

    async def _get_or_create_session(
        self,
        spec: BoxSpec,
        *,
        track_active_exec: bool = False,
        register_turn: bool = False,
        action_context: ActionContext | None = None,
    ) -> _RuntimeSession:
        context = None
        if action_context is not None:
            context = ActionContext.model_validate(
                action_context
            ).without_installation()
        elif spec.workspace_max_sessions is not None:
            raise BoxValidationError(
                "Workspace session limits require a trusted Workspace context"
            )
        if spec.durable_workspace:
            existing_session = self._sessions.get(spec.session_id)
            if existing_session is not None and not (
                self.admission_required
                and existing_session.backend.requires_connection_config_match_on_reuse
                and existing_session.backend.connection_config != spec.e2b_config
            ):
                owner_backend = existing_session.backend
            else:
                owner_backend = await self._get_backend(
                    spec.backend,
                    spec.e2b_config,
                    credential_source=spec.credential_source,
                )
                owner_backend = owner_backend.for_workspace(context.workspace_uuid)
            self._storage.require_backend(owner_backend.name)
            owner_key = self._durable_owner_key(
                owner_backend, context, spec.durable_workspace
            )
            async with self._durable_owner_lock(owner_key):
                if re.fullmatch(r"agent-[a-f0-9]{26}", spec.durable_workspace):
                    await self._prepare_agent_workspace_turn(
                        spec, context, register_turn
                    )
                return await self._acquire_session(
                    spec,
                    track_active_exec=track_active_exec,
                    register_turn=register_turn,
                    action_context=action_context,
                )
        return await self._acquire_session(
            spec,
            track_active_exec=track_active_exec,
            register_turn=register_turn,
            action_context=action_context,
        )

    async def _acquire_session(
        self,
        spec: BoxSpec,
        backend: BaseSandboxBackend | None = None,
        *,
        track_active_exec: bool = False,
        register_turn: bool = False,
        action_context: ActionContext | None = None,
    ) -> _RuntimeSession:
        context = (
            ActionContext.model_validate(action_context).without_installation()
            if action_context is not None
            else None
        )
        workspace_key = (
            (context.instance_uuid, context.workspace_uuid)
            if context is not None
            else None
        )
        placement = context.placement_generation if context else None
        recovery = spec.recover_from_generation
        if recovery is not None and (
            not register_turn or spec.expected_session_generation is not None
        ):
            raise BoxValidationError(
                "Timeout recovery requires a conditional session create"
            )
        operation_lock = await self._get_session_operation_lock(spec.session_id)

        async with contextlib.AsyncExitStack() as operation:
            await operation.enter_async_context(operation_lock)
            while True:
                cleanup_task: asyncio.Task[None] | None = None
                existing: _RuntimeSession | None = None
                async with self._lock:
                    if self._shutdown_in_progress:
                        raise BoxRuntimeUnavailableError("Box runtime is shutting down")
                    if spec.session_id in self._failed_start_workspaces:
                        raise BoxError(
                            "Box startup failed with uncertain workspace consumers; "
                            "the workspace remains fenced pending confirmed cleanup"
                        )
                    self._reap_expired_admissions_locked()
                    await self._reap_expired_sessions_locked()
                    if self.admission_required:
                        if action_context is None:
                            raise BoxAdmissionError(
                                "Managed sandbox session requires a trusted Workspace context"
                            )
                        self._require_admission_locked(action_context)

                    bound = self._sessions.get(spec.session_id)
                    expected = spec.expected_session_generation
                    retirement = self._timeout_retirements.match(
                        workspace_key, placement, spec.session_id, recovery or expected
                    )
                    if recovery is not None:
                        if (
                            retirement is None
                            or (bound is not None and bound.closing)
                            or retirement.successor_generation
                            != (bound.info.session_generation if bound else None)
                            or (
                                spec.backend is not None
                                and retirement.backend_name != spec.backend
                            )
                            or retirement.sandbox_config_revision
                            != spec.sandbox_config_revision
                        ):
                            raise BoxSessionNotFoundError(
                                "Box timeout recovery generation is no longer available"
                            )
                    if expected is not None and (
                        bound is None
                        or bound.closing
                        or bound.info.session_generation != expected
                        or spec.session_id in self._closing_session_tasks
                    ):
                        if track_active_exec and retirement is not None:
                            raise BoxSessionRetiredByTimeoutError(
                                "Bound Box generation retired after command timeout",
                                retired_generation=expected,
                            )
                        raise BoxSessionNotFoundError(
                            "Bound Box generation is no longer available; start a new run and explicitly acquire a Box"
                        )
                    cleanup_task = self._closing_session_tasks.get(spec.session_id)
                    if cleanup_task is None:
                        existing = self._sessions.get(spec.session_id)
                        if existing is not None and existing.closing:
                            cleanup_task = self._drop_session_locked(spec.session_id)
                        elif (
                            existing is not None
                            and self.admission_required
                            and existing.backend.name == "opensandbox"
                            and existing.info.network != spec.network
                        ):
                            if spec.expected_session_generation is not None:
                                raise BoxSessionConflictError(
                                    "Bound sandbox network mode changed"
                                )
                            cleanup_task = self._drop_session_locked(spec.session_id)
                        elif (
                            existing is not None
                            and self.admission_required
                            and (
                                existing.backend.requires_connection_config_match_on_reuse
                                or isinstance(existing.backend, MeteredSandboxBackend)
                            )
                            and (
                                getattr(existing.backend, "connection_config", None)
                                != spec.e2b_config
                                or existing.info.credential_source
                                != spec.credential_source
                                or (
                                    existing.meter is not None
                                    and not existing.meter.matches(spec)
                                )
                            )
                        ):
                            if (
                                spec.preserve_existing
                                or expected is not None
                                or recovery is not None
                            ):
                                raise BoxSessionConflictError(
                                    "Bound Box E2B configuration changed; acquire a new Box"
                                )
                            cleanup_task = self._drop_session_locked(spec.session_id)
                        elif existing is not None:
                            if (
                                spec.backend is not None
                                and existing.info.backend_name != spec.backend
                            ):
                                raise BoxSessionConflictError(
                                    "Box backend cannot change after creation"
                                )
                            if (
                                spec.e2b_config is not None
                                and getattr(existing.backend, "connection_config", None)
                                != spec.e2b_config
                            ):
                                raise BoxSessionConflictError(
                                    "E2B configuration cannot change after Box creation"
                                )
                            backend = existing.backend
                            comparison = backend.session_spec(spec).model_copy(
                                update={
                                    "host_path": existing.info.host_path,
                                    "image": backend.resolve_image(spec),
                                }
                            )
                            self._assert_session_compatible(existing.info, comparison)
                            if (
                                not backend.execution_scoped_mounts
                                and existing.extra_mounts_key
                                != _compute_extra_mounts_key(
                                    spec,
                                    content_addressed_mounts=backend.content_addressed_mounts,
                                )
                            ):
                                raise BoxSessionConflictError(
                                    "Box mounts differ from this session's immutable mount set; "
                                    "acquire a Box with a distinct reuse key for different host mounts. "
                                    "The existing session was preserved."
                                )
                            existing.lease_count += 1

                if cleanup_task is not None:
                    await self._wait_for_session_cleanup(spec.session_id, cleanup_task)
                    continue

                if existing is not None:
                    probe_due = (
                        existing.liveness_checked_at is None
                        or time.monotonic() - existing.liveness_checked_at
                        >= _SESSION_LIVENESS_RECHECK_SEC
                    )
                    probe_started = time.perf_counter()
                    try:
                        if existing.pause_state != "active":
                            await operation.aclose()
                            try:
                                await self._resume_managed_session(
                                    existing, action_context
                                )
                                alive = True
                            except BoxSessionNotFoundError:
                                # Only a fresh, admitted acquire can replace a
                                # confirmed lost VM. Never replay bound work.
                                if (
                                    not register_turn
                                    or spec.expected_session_generation is not None
                                    or existing.info.credential_source != "platform"
                                    or existing.info.durable_workspace
                                    or existing.closing
                                ):
                                    raise
                                alive = False
                            await operation.enter_async_context(operation_lock)
                        elif probe_due:
                            try:
                                if existing.meter is not None:
                                    async with existing.meter.lock:
                                        alive = await existing.meter.confirm(
                                            time.time()
                                        )
                                else:
                                    alive = await backend.is_session_alive(
                                        existing.info
                                    )
                            except Exception as exc:
                                if existing.recovery_owner is not None:
                                    raise
                                alive = False
                                self.logger.warning(
                                    "LangBot Box session liveness probe failed: "
                                    f"session_id={spec.session_id} error={exc}"
                                )
                            existing.liveness_checked_at = (
                                time.monotonic() if alive else None
                            )
                        else:
                            alive = True
                    finally:
                        probe_ms = (
                            (time.perf_counter() - probe_started) * 1000
                            if probe_due
                            else 0.0
                        )
                        async with self._lock:
                            if self._sessions.get(spec.session_id) is existing:
                                existing.lease_count -= 1
                    self.logger.info(
                        "box_session_probe_timing "
                        f"session_id={spec.session_id} probe_ms={probe_ms:.3f} "
                        f"alive={alive} cached={not probe_due}"
                    )

                    async with self._lock:
                        current = self._sessions.get(spec.session_id)
                        if current is existing and not existing.closing and alive:
                            existing.info.last_used_at = dt.datetime.now(_UTC)
                            if (
                                register_turn
                                or spec.expected_session_generation is None
                            ):
                                existing.register_turn(
                                    spec.durable_turn_id if register_turn else None
                                )
                                existing.register_managed_turn(
                                    spec.managed_turn_id if register_turn else None
                                )
                            if track_active_exec:
                                existing.active_exec_count += 1
                            self.logger.info(
                                "LangBot Box session reused: "
                                f"session_id={spec.session_id} "
                                f"backend_session_id={existing.info.backend_session_id} "
                                f"backend={existing.info.backend_name}"
                            )
                            return existing
                        if current is existing:
                            self.logger.warning(
                                "LangBot Box session backend disappeared, "
                                f"recreating: session_id={spec.session_id}"
                            )
                            cleanup_task = self._drop_session_locked(spec.session_id)
                        else:
                            cleanup_task = self._closing_session_tasks.get(
                                spec.session_id
                            )
                    if cleanup_task is not None:
                        await self._wait_for_session_cleanup(
                            spec.session_id, cleanup_task
                        )
                    continue

                if backend is None:
                    backend = await self._get_backend(
                        spec.backend,
                        spec.e2b_config,
                        credential_source=spec.credential_source,
                    )
                backend = backend.for_workspace(
                    context.workspace_uuid if context else None
                )
                if self.admission_required:
                    deadline = await self._reserve_managed_start(spec, context)
                else:
                    async with self._lock:
                        if (
                            workspace_key is not None
                            and spec.workspace_max_sessions is not None
                        ):
                            used = len(
                                self._workspace_reserved_sessions.get(workspace_key, ())
                            )
                            if used >= min(
                                spec.workspace_max_sessions, self.max_sessions
                            ):
                                raise BoxCapacityExceededError(
                                    "Workspace Box session capacity reached"
                                )
                        if self._occupied_session_slots() >= self.max_sessions:
                            raise BoxCapacityExceededError(
                                f"Box session capacity reached ({self.max_sessions})"
                            )
                        if workspace_key is not None:
                            self._workspace_reserved_sessions.setdefault(
                                workspace_key, set()
                            ).add(spec.session_id)
                        self._creating_session_tasks[spec.session_id] = (
                            asyncio.current_task()
                        )

                info: BoxSessionInfo | None = None
                owned_workspace = None
                volume = None
                backend_spec = None
                failed_start = None
                runtime_idle_ttl = spec.idle_ttl_sec
                cancelled = False
                try:
                    backend_spec, runtime_idle_ttl = backend.prepare_session(
                        spec,
                        default_idle_sec=self.session_ttl_sec,
                        managed_grace_sec=(
                            self.admission_policy.max_timeout_sec + _REAPER_INTERVAL_SEC
                            if self.admission_required
                            else None
                        ),
                    )
                    if (
                        isinstance(backend, VolumeSandboxBackend)
                        and spec.durable_workspace
                    ):
                        volume = self._durable_volume(context, spec.durable_workspace)
                        backend.require_volume(volume)
                    if backend.uses_runtime_directory:
                        if spec.host_path_mode == BoxHostMountMode.NONE:
                            raise BoxValidationError(
                                "Network workspace mount cannot be disabled"
                            )
                        if spec.durable_workspace:
                            volume = self._durable_volume(
                                context, spec.durable_workspace
                            )
                            self._checkpoint_plans.pop(
                                self._durable_owner(context, spec.durable_workspace),
                                None,
                            )
                            owned_workspace = await self._artifact_work(
                                volume.acquire,
                                spec.workspace_quota_mb,
                                self.max_workspace_entries,
                            )
                        else:
                            owned_workspace = self._allocate_network_workspace(
                                context, spec.session_id
                            )
                        backend_spec = backend_spec.model_copy(
                            update={"host_path": owned_workspace[0]}
                        )
                        if isinstance(volume, MountedWorkspace):
                            backend_spec._workspace_bind_identity = owned_workspace[1:]
                        elif isinstance(volume, LocalWorkspace):
                            backend_spec._local_workspace = volume

                    admission_error = None

                    async def start_session():
                        nonlocal admission_error
                        if spec.credential_source == "platform":
                            if (
                                not isinstance(backend, MeteredSandboxBackend)
                                or not workspace_key
                                or not workspace_key[1]
                            ):
                                raise BoxAdmissionError(
                                    "Platform sandbox metering is unavailable"
                                )
                            if not self._identity.persistent:
                                raise BoxError(
                                    "Platform metering requires persistent Box storage"
                                )
                            await run_blocking_with_backpressure(
                                self._usage_outbox.ensure_writable
                            )
                        recovery_owner = None
                        if volume is not None and isinstance(
                            backend, VolumeSandboxBackend
                        ):
                            info = await backend.start_volume_session(
                                backend_spec, volume, self.max_workspace_entries
                            )
                        elif spec.durable_workspace:
                            info = await backend.start_durable_session(
                                backend_spec,
                                self._durable_owner(context, spec.durable_workspace),
                            )
                        elif (
                            self.admission_required
                            and backend.supports_managed_remote_lifecycle
                        ):
                            if not self._can_cleanup_orphans:
                                raise BoxRuntimeUnavailableError(
                                    "Managed sandbox requires a locked Box data directory"
                                )
                            info, recovery_owner = await self._start_managed_provider(
                                backend,
                                backend_spec,
                                context,
                                deadline,
                                lambda: cancelled,
                            )
                        else:
                            info = await backend.start_session(backend_spec)
                        info.durable_workspace = spec.durable_workspace
                        info.session_generation = uuid.uuid4().hex
                        info.credential_source = spec.credential_source
                        info._admission_required = self.admission_required
                        info._runtime_workspace_owner = owned_workspace
                        runtime_session = _RuntimeSession(
                            info=info,
                            backend=backend,
                            lock=asyncio.Lock(),
                            workspace_key=workspace_key,
                            placement_generation=placement,
                            sandbox_config_revision=spec.sandbox_config_revision,
                            recovery_owner=recovery_owner,
                            managed_turns=(
                                {spec.managed_turn_id}
                                if recovery_owner
                                and self.managed_turn_release
                                and register_turn
                                and spec.managed_turn_id
                                else None
                            ),
                            extra_mounts_key=_compute_extra_mounts_key(
                                spec,
                                content_addressed_mounts=backend.content_addressed_mounts,
                            ),
                            liveness_checked_at=time.monotonic(),
                            idle_ttl_sec=runtime_idle_ttl,
                            owned_workspace=owned_workspace,
                            volume=volume,
                            meter=(
                                SessionMeter(
                                    backend,
                                    spec,
                                    info,
                                    workspace_key[1],
                                    self._usage_outbox,
                                    time.time(),
                                )
                                if spec.credential_source == "platform"
                                else None
                            ),
                            durable_turns=(
                                {spec.durable_turn_id}
                                if register_turn
                                and spec.durable_workspace
                                and spec.durable_turn_id
                                else None
                            ),
                        )
                        async with self._lock:
                            if self.admission_required:
                                try:
                                    grant = self._require_admission_locked(
                                        action_context
                                    )
                                    if (
                                        not grant.custom_scope
                                        and not self._public_assistant_scope(
                                            context, spec.session_id, spec
                                        )
                                        and spec.session_id
                                        != namespace_session_id(
                                            context,
                                            self.admission_policy.logical_session_id,
                                        )
                                    ):
                                        raise BoxAdmissionError(
                                            "Sandbox scope changed; retry acquisition"
                                        )
                                    if (
                                        platform_units(spec)
                                        and self._units_used(workspace_key)
                                        > grant.max_units
                                    ):
                                        raise BoxAdmissionError(
                                            "Sandbox unit capacity changed; retry acquisition"
                                        )
                                except (BoxAdmissionError, BoxReadinessError) as exc:
                                    admission_error = exc
                            runtime_session.closing = (
                                self._shutdown_in_progress
                                or admission_error is not None
                            )
                            if recovery is not None:
                                retirement.successor_generation = (
                                    info.session_generation
                                )
                            else:
                                self._timeout_retirements.discard(spec.session_id)
                            self._sessions[spec.session_id] = runtime_session
                            self.event_counts.add(
                                f"session.started.{runtime_session.info.credential_source}"
                            )
                            if (
                                not runtime_session.info.persistent
                                or runtime_idle_ttl is not None
                            ):
                                self._expirable_session_ids.add(spec.session_id)
                            if workspace_key is not None:
                                self._session_ids_by_workspace.setdefault(
                                    workspace_key,
                                    set(),
                                ).add(spec.session_id)
                            if track_active_exec:
                                runtime_session.active_exec_count += 1
                        return runtime_session

                    def mark_cancelled() -> None:
                        nonlocal cancelled
                        cancelled = True

                    creation = asyncio.create_task(start_session())
                    if (
                        await wait_shielded_completion(
                            creation, on_cancel=mark_cancelled
                        )
                        is not None
                    ):
                        cancelled = True
                    runtime_session = creation.result()
                    info = runtime_session.info
                    if cancelled or runtime_session.closing:

                        async def retire_created_session():
                            async with self._lock:
                                cleanup = self._drop_session_locked(spec.session_id)
                            if cleanup is not None:
                                await self._wait_for_session_cleanup(
                                    spec.session_id, cleanup
                                )

                        retirement = asyncio.create_task(retire_created_session())
                        if await wait_shielded_completion(retirement) is not None:
                            cancelled = True
                        try:
                            retirement.result()
                        except Exception:
                            if not cancelled:
                                raise
                            self.logger.exception(
                                "Cancelled Box startup cleanup failed; session remains fenced"
                            )
                        if cancelled:
                            raise asyncio.CancelledError
                        if admission_error is not None:
                            raise admission_error
                        raise BoxRuntimeUnavailableError("Box runtime is shutting down")
                except BaseException as exc:
                    pending = (
                        backend_spec is not None
                        and backend_spec._workspace_start_pending
                    )
                    retain = not spec.durable_workspace or (
                        isinstance(volume, LocalWorkspace) and pending
                    )
                    if volume is not None and info is None and not retain:
                        try:
                            await self._artifact_work(volume.close, not pending)
                        except Exception:
                            if (
                                not isinstance(volume, LocalWorkspace)
                                or owned_workspace is None
                            ):
                                raise
                            retain = True
                            self.event_counts.add("box.failed_start.cleanup_error")
                            self.logger.warning(
                                "Failed to close local start marker", exc_info=True
                            )
                    if (
                        retain
                        and info is None
                        and owned_workspace is not None
                        and backend_spec is not None
                    ):
                        failed_start = FailedStartAttempt(
                            session_id=spec.session_id,
                            backend=backend,
                            workspace_key=workspace_key,
                            owned_workspace=owned_workspace,
                            volume=volume,
                            backend_session_id=backend_spec._start_backend_session_id,
                            container_name=backend_spec._start_container_name,
                            session_dir=backend_spec._start_session_dir,
                            workspace_start_pending=pending,
                            start_resolved=backend_spec._start_resolved,
                            last_error=type(exc).__name__,
                        )
                    if cancelled:
                        raise asyncio.CancelledError from None
                    raise
                finally:
                    async with self._lock:
                        if failed_start is not None:
                            self._failed_start_workspaces[spec.session_id] = (
                                failed_start
                            )
                            self.start_background_reaper()
                        if (
                            self._creating_session_tasks.get(spec.session_id)
                            is asyncio.current_task()
                        ):
                            self._creating_session_tasks.pop(spec.session_id, None)
                        if (
                            spec.session_id not in self._sessions
                            and spec.session_id not in self._closing_session_tasks
                            and spec.session_id not in self._failed_start_workspaces
                        ):
                            self._release_workspace_slot_locked(
                                workspace_key, spec.session_id
                            )

                if runtime_idle_ttl is not None:
                    self.start_background_reaper()
                self.logger.info(
                    "LangBot Box session created: "
                    f"session_id={spec.session_id} "
                    f"backend_session_id={info.backend_session_id} "
                    f"backend={info.backend_name} image={info.image} "
                    f"network={info.network.value} host_path={info.host_path} "
                    f"host_path_mode={info.host_path_mode.value} "
                    f"mount_path={info.mount_path} "
                    f"workspace_quota_mb={info.workspace_quota_mb}"
                )
                return runtime_session

    def _release_workspace_slot_locked(
        self, workspace_key: tuple[str, str] | None, session_id: str
    ) -> None:
        self._unit_reservations.pop(session_id, None)
        slots = self._workspace_reserved_sessions.get(workspace_key)
        if slots is not None:
            slots.discard(session_id)
            if not slots:
                self._workspace_reserved_sessions.pop(workspace_key, None)

    async def _get_session_operation_lock(self, session_id: str) -> asyncio.Lock:
        async with self._lock:
            lock = self._session_operation_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._session_operation_locks[session_id] = lock
            return lock

    async def _get_backend(
        self,
        name: str | None = None,
        e2b_config: E2BConnectionConfig | None = None,
        *,
        credential_source: str = "workspace",
    ) -> BaseSandboxBackend:
        if name is not None:
            if (
                self.admission_required
                and name != self.admission_policy.required_backend
                and not (
                    name == "e2b"
                    and credential_source != "platform"
                    and self._allows_workspace_e2b(e2b_config)
                )
            ):
                raise BoxAdmissionError(
                    "policy_restricted: Backend is restricted by managed sandbox policy"
                )
            if name == "e2b" and e2b_config is not None:
                from .e2b_backend import E2BSandboxBackend

                backend = E2BSandboxBackend(self.logger, connection_config=e2b_config)
                backend.instance_id = self.instance_id
                backend.event_counts = self.backend_event_counts
                await backend.initialize()
                return backend
            async with self._backend_lock:
                backend = next(
                    (b for b in self.backends if b is not None and b.name == name), None
                )
                if backend is None:
                    raise BoxBackendUnavailableError(
                        f"Backend {name} is not registered"
                    )
                if name not in self._initialized_backends:
                    await backend.initialize()
                    backend.instance_id = self.instance_id
                    if self._can_cleanup_orphans:
                        try:
                            await backend.cleanup_orphaned_containers(self.instance_id)
                        except Exception as exc:
                            self.logger.warning(
                                "Box orphan cleanup failed for %s: %s", name, exc
                            )
                    self._initialized_backends.add(name)
            return backend
        if self._backend is None:
            async with self._backend_lock:
                if self._backend is None:
                    self._backend = await self._select_backend()
        if self._backend is None:
            raise BoxBackendUnavailableError(
                "LangBot Box backend unavailable. Install and start Docker or "
                "nsjail, configure E2B or OpenSandbox, or explicitly select the unsafe host backend."
            )
        return self._backend

    # Backends grouped under each top-level box.backend choice.
    # 'local' picks the first available local container backend (docker → nsjail).
    _LOCAL_BACKEND_NAMES = ("docker", "nsjail")

    async def _select_backend(self) -> BaseSandboxBackend | None:
        # Backend selection comes from box.backend only.
        # Accepted values: 'local', 'docker', 'nsjail', 'e2b', 'opensandbox', 'host'. 'local'
        # fans out to local sandbox backends. The unsafe host backend is never
        # auto-selected and must be requested explicitly.
        forced = (self._box_config.get("backend") or "").strip()
        source_label = "box.backend"
        if not forced and self.admission_required:
            forced = self._admission_policy.required_backend
            source_label = "box.admission.required_backend"

        candidates: list[BaseSandboxBackend]
        if forced == "local":
            candidates = [
                b
                for b in self.backends
                if b is not None and b.name in self._LOCAL_BACKEND_NAMES
            ]
            if not candidates:
                self.logger.error(
                    f"LangBot Box: no local backend registered "
                    f"({source_label}={forced})"
                )
                return None
        elif forced:
            candidates = [
                b for b in self.backends if b is not None and b.name == forced
            ]
            if not candidates:
                available_names = [b.name for b in self.backends if b is not None]
                self.logger.error(
                    f'LangBot Box backend "{forced}" not found '
                    f"({source_label}={forced}, available: {available_names})"
                )
                return None
        else:
            candidates = [
                b
                for b in self.backends
                if b is not None
                and not b.explicit_only
                and not getattr(b, "unsafe_direct_execution", False)
            ]

        for backend in candidates:
            try:
                await backend.initialize()
                # Strict availability is checked once, with the backend's workspace context.
                is_ready = self.admission_required or await backend.is_available()
                if is_ready:
                    label = (
                        f"{backend.name} (forced via {source_label}={forced})"
                        if forced
                        else backend.name
                    )
                    self.logger.info(f"LangBot Box using backend: {label}")
                    return backend
            except Exception as exc:
                self.logger.warning(
                    f"LangBot Box backend {backend.name} probe failed: {exc}"
                )

        if forced:
            self.logger.error(
                f'LangBot Box backend "{forced}" probed but not available '
                f"({source_label}={forced})"
            )

        self.logger.warning(
            "LangBot Box backend unavailable: no supported sandbox backend "
            "(Docker, nsjail, E2B, OpenSandbox) is ready; the unsafe host backend is "
            "available only through explicit box.backend=host configuration"
        )
        return None

    async def _reap_expired_sessions_locked(self) -> list[asyncio.Task[None]]:
        self._reap_completed_processes()
        now = dt.datetime.now(_UTC)
        expired_session_ids: list[str] = []
        for session_id in tuple(self._expirable_session_ids):
            session = self._sessions.get(session_id)
            if session is None:
                self._expirable_session_ids.discard(session_id)
                continue
            if session.closing and session.recovery_owner is not None:
                expired_session_ids.append(session_id)
                continue
            if session.paused_at is not None:
                if (
                    self._pause_remaining(session) <= 0
                    and not session.managed_turns
                    and not self._durable_session_busy(session)
                ):
                    self.event_counts.add("session.idle_expired.platform")
                    expired_session_ids.append(session_id)
                continue
            ttl = (
                session.idle_ttl_sec
                if session.idle_ttl_sec is not None
                else self.session_ttl_sec
            )
            if (
                ttl > 0
                and session.info.last_used_at < now - dt.timedelta(seconds=ttl)
                and session.active_exec_count <= 0
                and session.lease_count <= 0
                and not any(mp.is_running for mp in session.managed_processes.values())
            ):
                self.event_counts.add(
                    f"session.idle_expired.{session.info.credential_source}"
                )
                if session.info.credential_source == "platform":
                    self.logger.info(
                        "box_e2b_idle_expiry sandbox_ref=%s idle_sec=%.1f "
                        "runtime_ttl_sec=%s provider_timeout_sec=%s",
                        hashlib.sha256(
                            session.info.backend_session_id.encode()
                        ).hexdigest()[:16],
                        (now - session.info.last_used_at).total_seconds(),
                        ttl,
                        session.info._e2b_timeout_sec,
                    )
                expired_session_ids.append(session_id)

        cleanup_tasks: list[asyncio.Task[None]] = []
        for session_id in expired_session_ids:
            cleanup_task = self._drop_session_locked(session_id)
            if cleanup_task is not None:
                cleanup_tasks.append(cleanup_task)
        return cleanup_tasks

    async def emit_active_usage_checkpoints(self, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        sessions = [
            s
            for s in self._sessions.values()
            if s.meter is not None and not s.closing and s.meter.due(ts)
        ]

        async def checkpoint(session: _RuntimeSession):
            try:
                meter = session.meter
                async with meter.lock:
                    if session.closing or session.pause_state in ("pausing", "paused"):
                        return
                    try:
                        running = await meter.confirm(ts)
                    except BoxValidationError as exc:
                        self.event_counts.add("checkpoint.invalid_allocation")
                        self.logger.warning(
                            "Retiring unverified sandbox %s: %s",
                            session.info.session_id,
                            exc,
                        )
                        running = False
                    if running:
                        await meter.emit()
                        return
                    # A missing or paused sandbox is no longer billable.
                    async with self._lock:
                        if self._sessions.get(session.info.session_id) is session:
                            self._drop_session_locked(session.info.session_id)
            except Exception as exc:
                self.event_counts.add("checkpoint.failed")
                self.logger.warning(
                    "Sandbox usage checkpoint failed for %s: %s",
                    session.info.session_id,
                    exc,
                )

        for start in range(0, len(sessions), 16):
            await asyncio.gather(
                *(checkpoint(session) for session in sessions[start : start + 16])
            )

    def peek_usage_records(self, limit: int = 200, offset: int = 0) -> list[dict]:
        return self._usage_outbox.peek(limit, offset)

    def ack_usage_records(self, event_ids: list[str]) -> int:
        return self._usage_outbox.ack(event_ids)

    def _reap_completed_processes(self) -> None:
        """Bound retained diagnostics without one sleeping task per process."""
        now = dt.datetime.now(_UTC)
        deadline = now - dt.timedelta(seconds=self.completed_process_retention_sec)
        completed: list[
            tuple[dt.datetime, str, _RuntimeSession, str, _ManagedProcess]
        ] = []
        for session_id in tuple(self._managed_process_session_ids):
            session = self._sessions.get(session_id)
            if session is None:
                self._managed_process_session_ids.discard(session_id)
                continue
            for process_id, managed_process in list(session.managed_processes.items()):
                if managed_process.is_running or managed_process.exited_at is None:
                    continue
                if (
                    self.completed_process_retention_sec <= 0
                    or managed_process.exited_at <= deadline
                ):
                    if session.managed_processes.get(process_id) is managed_process:
                        session.managed_processes.pop(process_id, None)
                    continue
                completed.append(
                    (
                        managed_process.exited_at,
                        session_id,
                        session,
                        process_id,
                        managed_process,
                    )
                )
            self._sync_managed_process_session_index(session_id, session)

        overflow = len(completed) - max(self.max_completed_processes, 0)
        if overflow <= 0:
            return
        for _, session_id, session, process_id, managed_process in sorted(
            completed, key=lambda item: item[0]
        )[:overflow]:
            if session.managed_processes.get(process_id) is managed_process:
                session.managed_processes.pop(process_id, None)
                self._sync_managed_process_session_index(
                    session_id,
                    session,
                )

    def _sync_managed_process_session_index(
        self,
        session_id: str,
        runtime_session: _RuntimeSession,
    ) -> None:
        if runtime_session.managed_processes:
            self._managed_process_session_ids.add(session_id)
        else:
            self._managed_process_session_ids.discard(session_id)

    def _drop_session_locked(self, session_id: str) -> asyncio.Task[None] | None:
        closing_task = self._closing_session_tasks.get(session_id)
        if closing_task is not None:
            return closing_task

        self._timeout_retirements.discard(session_id)
        runtime_session = self._sessions.pop(session_id, None)
        if runtime_session is not None:
            self.event_counts.add(
                f"session.close_started.{runtime_session.info.credential_source}"
            )
        self._expirable_session_ids.discard(session_id)
        self._managed_process_session_ids.discard(session_id)
        if runtime_session is not None:
            runtime_session.closing = True
            runtime_session.cancel_pause()
            if runtime_session.workspace_key is not None:
                workspace_session_ids = self._session_ids_by_workspace.get(
                    runtime_session.workspace_key
                )
                if workspace_session_ids is not None:
                    workspace_session_ids.discard(session_id)
                    if not workspace_session_ids:
                        self._session_ids_by_workspace.pop(
                            runtime_session.workspace_key,
                            None,
                        )
        backend = runtime_session.backend if runtime_session is not None else None
        if runtime_session is None or backend is None:
            return None

        cleanup_task = asyncio.create_task(
            self._cleanup_session_resources(session_id, runtime_session, backend)
        )
        # Reaper-triggered tasks can have no waiter; cleanup logs their failures.
        cleanup_task.add_done_callback(
            lambda task: task.exception() if not task.cancelled() else None
        )
        self._closing_session_tasks[session_id] = cleanup_task
        self._closing_sessions[session_id] = runtime_session
        return cleanup_task

    async def _cleanup_session_resources(
        self,
        session_id: str,
        runtime_session: _RuntimeSession,
        backend: BaseSandboxBackend,
    ) -> None:
        cleaned_up = False
        try:
            async with runtime_session.lock, runtime_session.volume_lock:
                process_error: Exception | None = None
                for mp in list(runtime_session.managed_processes.values()):
                    try:
                        await self._terminate_managed_process(mp)
                    except Exception as exc:
                        process_error = exc
                        self.logger.warning(
                            f"Failed to terminate managed process in {session_id}: {exc}",
                            exc_info=True,
                        )

                self.logger.info(
                    "LangBot Box session cleanup: "
                    f"session_id={session_id} "
                    f"backend_session_id={runtime_session.info.backend_session_id} "
                    f"backend={runtime_session.info.backend_name}"
                )
                meter = runtime_session.meter
                if meter is not None:
                    async with meter.lock:
                        try:
                            if not runtime_session.needs_resume:
                                await meter.confirm(time.time())
                        except BoxError as exc:
                            self.event_counts.add("cleanup.unconfirmed_usage")
                            self.logger.warning(
                                "Unconfirmed sandbox stop for %s: %s", session_id, exc
                            )
                        await backend.stop_session(runtime_session.info)
                        await meter.emit(final=True)
                else:
                    await backend.stop_session(runtime_session.info)
                if process_error is not None:
                    raise BoxError(
                        f"Failed to terminate managed processes in session {session_id}"
                    ) from process_error
                runtime_session.managed_processes.clear()
                self._managed_process_session_ids.discard(session_id)
                if self._artifact_cache is not None:
                    await self._artifact_work(self._artifact_cache.release, session_id)
                if runtime_session.owned_workspace is not None and (
                    runtime_session.info.durable_workspace is None
                    or runtime_session.info._durable_purge
                ):
                    await self._mount_usage(runtime_session)
                    await backend.remove_owned_workspace(
                        runtime_session.info, runtime_session.owned_workspace
                    )
                    # Purge succeeded. An unmount retry must not re-read a deleted tree.
                    runtime_session.owned_workspace = None
                if runtime_session.volume is not None:
                    await self._artifact_work(runtime_session.volume.close)
                if runtime_session.recovery_owner is not None:
                    await self._managed_recovery.confirm_stopped(
                        runtime_session.recovery_owner, runtime_session.workspace_key
                    )
                cleaned_up = True
        except Exception as exc:
            self.logger.warning(
                f"Failed to finalize box session cleanup {session_id}: {exc}",
                exc_info=not isinstance(exc, BoxError),
            )
            raise
        finally:
            current_task = asyncio.current_task()
            async with self._lock:
                if self._closing_session_tasks.get(session_id) is current_task:
                    if (
                        cleaned_up
                        and runtime_session.timed_out
                        and runtime_session.workspace_key is not None
                        and runtime_session.placement_generation is not None
                    ):
                        self._timeout_retirements.record(
                            runtime_session.workspace_key,
                            runtime_session.placement_generation,
                            session_id,
                            runtime_session.info.session_generation,
                            backend_name=runtime_session.info.backend_name,
                            sandbox_config_revision=runtime_session.sandbox_config_revision,
                        )
                    if not cleaned_up:
                        runtime_session.timed_out = False
                        # Retain the fence and resources for the next acquire/delete.
                        self._sessions[session_id] = runtime_session
                        if (
                            runtime_session.recovery_owner is not None
                            or runtime_session.idle_ttl_sec is not None
                            or not runtime_session.info.persistent
                        ):
                            self._expirable_session_ids.add(session_id)
                        if runtime_session.workspace_key is not None:
                            self._session_ids_by_workspace.setdefault(
                                runtime_session.workspace_key, set()
                            ).add(session_id)
                        self._sync_managed_process_session_index(
                            session_id, runtime_session
                        )
                    self._closing_session_tasks.pop(session_id, None)
                    self._closing_sessions.pop(session_id, None)
                    if cleaned_up:
                        self._paused_session_ids.discard(session_id)
                        self._release_workspace_slot_locked(
                            runtime_session.workspace_key, session_id
                        )

    async def _wait_for_session_cleanups(
        self, cleanup_tasks: list[asyncio.Task[None]]
    ) -> None:
        for cleanup_task in cleanup_tasks:
            await self._wait_for_session_cleanup(None, cleanup_task)

    async def _wait_for_session_cleanup(
        self, session_id: str | None, cleanup_task: asyncio.Task[None]
    ) -> None:
        try:
            await await_shielded_background_detach(cleanup_task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            label = f" {session_id}" if session_id is not None else ""
            self.logger.warning(
                f"LangBot Box session cleanup task failed{label}: {exc}",
                exc_info=not isinstance(exc, BoxError),
            )
            raise BoxError(f"Failed to clean up box session{label}: {exc}") from exc

    def _assert_session_compatible(self, session: BoxSessionInfo, spec: BoxSpec):
        _COMPAT_FIELDS = (
            "network",
            "image",
            "host_path",
            "host_path_mode",
            "mount_path",
            "persistent",
            "durable_workspace",
            "cpus",
            "memory_mb",
            "pids_limit",
            "read_only_rootfs",
            "workspace_quota_mb",
            "credential_source",
        )
        for field in _COMPAT_FIELDS:
            session_val = getattr(session, field)
            spec_val = getattr(spec, field)
            if session_val != spec_val:
                display = (
                    session_val.value if hasattr(session_val, "value") else session_val
                )
                raise BoxSessionConflictError(
                    f"Box session {spec.session_id} already exists with {field}={display}"
                )

    async def _drain_managed_process_stderr(
        self, session_id: str, process_id: str, managed_process: _ManagedProcess
    ) -> None:
        stream = managed_process.process.stderr
        if stream is None:
            return

        log_window_started = time.monotonic()
        logged_chunks = 0
        suppressed_chunks = 0

        def flush_suppressed() -> None:
            nonlocal suppressed_chunks
            if suppressed_chunks:
                self.logger.warning(
                    "LangBot Box suppressed managed-process stderr chunks: "
                    f"session_id={session_id} process_id={process_id} "
                    f"suppressed={suppressed_chunks}"
                )
                suppressed_chunks = 0

        try:
            while True:
                chunk = await stream.read(_MANAGED_PROCESS_STDERR_READ_BYTES)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                managed_process.stderr_chunks.append(text)
                managed_process.stderr_total_len += (
                    len(text) + 1
                )  # +1 for '\n' separator
                while (
                    managed_process.stderr_total_len
                    > _MANAGED_PROCESS_STDERR_PREVIEW_LIMIT
                    and managed_process.stderr_chunks
                ):
                    removed = managed_process.stderr_chunks.popleft()
                    managed_process.stderr_total_len -= len(removed) + 1

                now = time.monotonic()
                if now - log_window_started >= _MANAGED_PROCESS_STDERR_LOG_WINDOW_SEC:
                    flush_suppressed()
                    log_window_started = now
                    logged_chunks = 0
                if logged_chunks < _MANAGED_PROCESS_STDERR_LOG_CHUNKS_PER_WINDOW:
                    excerpt = text[:_MANAGED_PROCESS_STDERR_LOG_EXCERPT_CHARS]
                    self.logger.info(
                        "LangBot Box managed process stderr: "
                        f"session_id={session_id} process_id={process_id} {excerpt}"
                    )
                    logged_chunks += 1
                else:
                    suppressed_chunks += 1
        except Exception as exc:
            self.logger.warning(
                f"Failed to drain managed process stderr for {session_id}/{process_id}: {exc}"
            )
        finally:
            flush_suppressed()

    async def _watch_managed_process(
        self, session_id: str, process_id: str, managed_process: _ManagedProcess
    ) -> None:
        return_code = await managed_process.process.wait()
        managed_process.exit_code = return_code
        managed_process.exited_at = dt.datetime.now(_UTC)
        runtime_session = self._sessions.get(session_id)
        if runtime_session is not None:
            runtime_session.info.last_used_at = managed_process.exited_at
        self.logger.info(
            f"LangBot Box managed process exited: session_id={session_id} process_id={process_id} return_code={return_code}"
        )
        # Retention is reaped synchronously from the in-memory registry. This
        # avoids accumulating one five-minute sleeping task for every short-
        # lived process while still preserving bounded exit diagnostics.
        self._reap_completed_processes()

    def _track_background_task(self, task: asyncio.Task) -> None:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _terminate_managed_process(
        self, managed_process: _ManagedProcess
    ) -> None:
        if not managed_process.is_running:
            return

        process = managed_process.process
        try:
            if process.stdin is not None:
                process.stdin.close()
        except Exception as exc:
            self.logger.debug(
                "Failed to close managed process stdin: %s", exc, exc_info=True
            )

        try:
            if process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError as exc:
                    self.logger.debug(
                        "Managed process exited before terminate: %s", exc
                    )
            await await_shielded_bounded_cleanup(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError as exc:
                    self.logger.debug("Managed process exited before kill: %s", exc)
            await process.wait()
        finally:
            managed_process.exit_code = process.returncode
            managed_process.exited_at = dt.datetime.now(_UTC)

    def _managed_process_to_dict(
        self, session_id: str, process_id: str, managed_process: _ManagedProcess
    ) -> dict:
        stderr_preview = "\n".join(managed_process.stderr_chunks)
        status = (
            BoxManagedProcessStatus.RUNNING
            if managed_process.is_running
            else BoxManagedProcessStatus.EXITED
        )
        return BoxManagedProcessInfo(
            session_id=session_id,
            process_id=process_id,
            status=status,
            command=managed_process.spec.command,
            args=managed_process.spec.args,
            cwd=managed_process.spec.cwd,
            env_keys=sorted(managed_process.spec.env.keys()),
            attached=managed_process.attach_lock.locked(),
            started_at=managed_process.started_at,
            exited_at=managed_process.exited_at,
            exit_code=managed_process.exit_code,
            stderr_preview=stderr_preview,
        ).model_dump(mode="json")

    def _session_to_dict(self, info: BoxSessionInfo) -> dict:
        result = info.model_dump(mode="json")
        result["host_path"] = None
        session = self._sessions.get(info.session_id)
        result["timeout_recovery_supported"] = True
        if session and session.sandbox_config_revision is not None:
            result["sandbox_config_revision"] = session.sandbox_config_revision
        if session and session.managed_turns is not None and self.managed_turn_release:
            result["managed_turn_supported"] = True
        result["status"] = (
            "closing"
            if session and session.closing
            else "paused"
            if info.session_id in self._paused_session_ids
            else "running"
            if session and session.active_exec_count
            else "idle"
        )
        return result
