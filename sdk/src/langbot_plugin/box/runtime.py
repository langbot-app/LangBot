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
import os
from pathlib import Path
import time
import weakref
from typing import TYPE_CHECKING, Literal, TypeVar


from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.runtime.event_loop_monitor import EventLoopLagMonitor
from langbot_plugin.runtime.bounded_executor import (
    run_blocking_cleanup,
    run_blocking_with_backpressure,
)
from langbot_plugin.utils import perf

from .durable_workspaces import DurableWorkspaceManager
from .runtime_admission import RuntimeAdmissionManager
from .runtime_files import RuntimeFiles
from .backend import (
    BaseSandboxBackend,
    DockerBackend,
)
from .artifact_cache import ArtifactCache
from .host_backend import HostProcessBackend
from .identity import BoxIdentity
from .start_recovery import FailedStartAttempt, StartProbeResult
from .workspace_storage import (
    DurableWorkspace,
    LocalWorkspace,
    workspace_provider,
)
from .managed_recovery import ManagedSandboxRecovery
from .managed_files import ManagedFiles
from .nsjail_backend import NsjailBackend
from .opensandbox_backend import OpenSandboxBackend
from .timeout_retirement import TimeoutRetirementRegistry
from .async_utils import (
    await_shielded_background_detach,
)
from .errors import (
    BoxAdmissionError,
    BoxBackendUnavailableError,
    BoxError,
    BoxExecutionInterruptedError,
    BoxExecutionOutcomeUnknownError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from .models import (
    BoxArtifactDescriptor,
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxManagedProcessSpec,
    BoxSessionInfo,
    BoxSpec,
    E2BConnectionConfig,
    SandboxAdmissionGrant,
    SandboxAdmissionPolicy,
    SandboxAdmissionRevocation,
)
from .usage import SandboxUsageOutbox, SessionMeter
from .admission_queue import AdmissionQueue
from .facts import BoundedCounter

if TYPE_CHECKING:
    from .e2b_backend import E2BSandboxBackend
    from .managed_e2b_lifecycle import ManagedE2BLifecycleCoordinator
    from .runtime_diagnostics import RuntimeDiagnostics
    from .runtime_processes import RuntimeProcesses
    from .session_acquisition import SessionAcquisitionCoordinator
    from .usage_checkpoint import UsageCheckpointCoordinator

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


def _e2b_config_fingerprint(config: E2BConnectionConfig | None) -> str | None:
    if config is None:
        return None
    return hashlib.sha256(
        json.dumps(config.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()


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
    durable_owner_fingerprint: str | None = None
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


_T = TypeVar("_T")


def _collaborator(owner: BoxRuntime, name: str, cls: type[_T]) -> _T:
    """Support unbound calls on partial runtimes and retain state across calls."""
    current = getattr(owner, name, None)
    if not isinstance(current, cls):
        current = cls(owner)
        setattr(owner, name, current)
    return current


def _durable(owner: BoxRuntime) -> DurableWorkspaceManager:
    return _collaborator(owner, "_durable", DurableWorkspaceManager)


def _admission(owner: BoxRuntime) -> RuntimeAdmissionManager:
    return _collaborator(owner, "_admission", RuntimeAdmissionManager)


def _managed_lifecycle(owner: BoxRuntime) -> ManagedE2BLifecycleCoordinator:
    from .managed_e2b_lifecycle import ManagedE2BLifecycleCoordinator

    return _collaborator(owner, "_managed_lifecycle", ManagedE2BLifecycleCoordinator)


def _usage(owner: BoxRuntime) -> UsageCheckpointCoordinator:
    from .usage_checkpoint import UsageCheckpointCoordinator

    return _collaborator(owner, "_usage", UsageCheckpointCoordinator)


def _acquisition(owner: BoxRuntime) -> SessionAcquisitionCoordinator:
    from .session_acquisition import SessionAcquisitionCoordinator

    return _collaborator(owner, "_acquisition", SessionAcquisitionCoordinator)


def _files(owner: BoxRuntime) -> RuntimeFiles:
    return _collaborator(owner, "_files", RuntimeFiles)


def _processes(owner: BoxRuntime) -> RuntimeProcesses:
    from .runtime_processes import RuntimeProcesses

    return _collaborator(owner, "_processes", RuntimeProcesses)


def _diagnostics(owner: BoxRuntime) -> RuntimeDiagnostics:
    from .runtime_diagnostics import RuntimeDiagnostics

    return _collaborator(owner, "_diagnostics", RuntimeDiagnostics)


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
        from .managed_e2b_lifecycle import ManagedE2BLifecycleCoordinator
        from .runtime_diagnostics import RuntimeDiagnostics
        from .runtime_processes import RuntimeProcesses
        from .session_acquisition import SessionAcquisitionCoordinator
        from .usage_checkpoint import UsageCheckpointCoordinator

        self._durable = DurableWorkspaceManager(self)
        self._admission = RuntimeAdmissionManager(self)
        self._managed_lifecycle = ManagedE2BLifecycleCoordinator(self)
        self._usage = UsageCheckpointCoordinator(self)
        self._acquisition = SessionAcquisitionCoordinator(self)
        self._files = RuntimeFiles(self)
        self._processes = RuntimeProcesses(self)
        self._diagnostics = RuntimeDiagnostics(self)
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

    @property
    def _admission_policy(self) -> SandboxAdmissionPolicy:
        return _admission(self)._policy

    @_admission_policy.setter
    def _admission_policy(self, value: SandboxAdmissionPolicy) -> None:
        _admission(self)._policy = value

    @property
    def _admission_config_error(self) -> str | None:
        return _admission(self)._config_error

    @_admission_config_error.setter
    def _admission_config_error(self, value: str | None) -> None:
        _admission(self)._config_error = value

    @property
    def _admission_grants(self) -> dict[tuple[str, str], SandboxAdmissionGrant]:
        return _admission(self)._grants

    @_admission_grants.setter
    def _admission_grants(
        self, value: dict[tuple[str, str], SandboxAdmissionGrant]
    ) -> None:
        _admission(self)._grants = value

    @property
    def _admission_expiry_heap(self) -> list[tuple[float, tuple[str, str], int, int]]:
        return _admission(self)._expiry_heap

    @_admission_expiry_heap.setter
    def _admission_expiry_heap(
        self, value: list[tuple[float, tuple[str, str], int, int]]
    ) -> None:
        _admission(self)._expiry_heap = value

    @property
    def _admission_revisions(self) -> dict[tuple[str, str], int]:
        return _admission(self)._revisions

    @_admission_revisions.setter
    def _admission_revisions(self, value: dict[tuple[str, str], int]) -> None:
        _admission(self)._revisions = value

    @property
    def _admission_generations(self) -> dict[tuple[str, str], int]:
        return _admission(self)._generations

    @_admission_generations.setter
    def _admission_generations(self, value: dict[tuple[str, str], int]) -> None:
        _admission(self)._generations = value

    @property
    def _admission_limit_fingerprints(self) -> dict[tuple[str, str], tuple[int, int]]:
        return _admission(self)._limit_fingerprints

    @_admission_limit_fingerprints.setter
    def _admission_limit_fingerprints(
        self, value: dict[tuple[str, str], tuple[int, int]]
    ) -> None:
        _admission(self)._limit_fingerprints = value

    @property
    def _revoked_admission_revisions(self) -> dict[tuple[str, str], int]:
        return _admission(self)._revoked_revisions

    @_revoked_admission_revisions.setter
    def _revoked_admission_revisions(self, value: dict[tuple[str, str], int]) -> None:
        _admission(self)._revoked_revisions = value

    @property
    def _checkpoint_plans(self) -> dict[str, tuple[str, int, bytes]]:
        return _durable(self)._checkpoint_plans

    @_checkpoint_plans.setter
    def _checkpoint_plans(self, value: dict[str, tuple[str, int, bytes]]) -> None:
        _durable(self)._checkpoint_plans = value

    @property
    def _durable_owner_locks(self) -> weakref.WeakValueDictionary[tuple, asyncio.Lock]:
        return _durable(self)._durable_owner_locks

    @_durable_owner_locks.setter
    def _durable_owner_locks(
        self, value: weakref.WeakValueDictionary[tuple, asyncio.Lock]
    ) -> None:
        _durable(self)._durable_owner_locks = value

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
        return _files(self)._validate_network_spec(spec, context)

    def _allocate_network_workspace(
        self, context: ActionContext, session_id: str
    ) -> tuple[str, int, int]:
        return _files(self)._allocate_network_workspace(context, session_id)

    def _durable_owner(self, context: ActionContext, name: str) -> str:
        # Placements and sessions come and go; the Workspace and the name stay.
        return _durable(self)._durable_owner(context, name)

    @property
    def workspace_storage(self) -> str:
        return self._storage.provider

    @property
    def workspace_storage_feature(self) -> str | None:
        return self._storage.feature

    def _local_candidate(self, context: ActionContext, name: str) -> Path:
        return _durable(self)._local_candidate(context, name)

    def _durable_volume(self, context: ActionContext, name: str) -> DurableWorkspace:
        return _durable(self)._durable_volume(context, name)

    async def _mount_usage(self, session: _RuntimeSession) -> tuple[int, int] | None:
        return await _durable(self)._mount_usage(session)

    def _durable_path(self, context: ActionContext, name: str) -> Path:
        # Local checkpoint staging needs the parent even before first acquisition.
        return _durable(self)._durable_path(context, name)

    @property
    def admission_policy(self) -> SandboxAdmissionPolicy:
        return self._admission_policy

    def _refresh_admission_policy(self) -> None:
        return _admission(self)._refresh_admission_policy()

    @staticmethod
    def _grant_context(grant: SandboxAdmissionGrant) -> ActionContext:
        return RuntimeAdmissionManager._grant_context(grant)

    @staticmethod
    def _path_is_under(path: str, root: str) -> bool:
        return RuntimeFiles._path_is_under(path, root)

    def _managed_workspace_root(self) -> str:
        return _files(self)._managed_workspace_root()

    async def get_storage_analysis(self, action_context: ActionContext) -> dict:
        return await _files(self).get_storage_analysis(action_context)

    async def _sandbox_session_storage(
        self,
        runtime_session: _RuntimeSession,
    ) -> dict[str, dict[str, int | bool]]:
        return await _files(self)._sandbox_session_storage(runtime_session)

    @staticmethod
    def _aggregate_sandbox_storage(
        sessions: list[_RuntimeSession],
        reports: list[dict[str, dict[str, int | bool]] | BaseException],
    ) -> list[dict]:
        return RuntimeFiles._aggregate_sandbox_storage(sessions, reports)

    def _public_assistant_scope(self, context, session_id, spec=None) -> bool:
        return _admission(self)._public_assistant_scope(context, session_id, spec)

    def _normalize_admitted_spec(
        self,
        spec: BoxSpec,
        action_context: ActionContext,
        grant: SandboxAdmissionGrant | None = None,
    ) -> BoxSpec:
        return _admission(self)._normalize_admitted_spec(spec, action_context, grant)

    def _workspace_session_ids_locked(self, context: ActionContext) -> list[str]:
        return _admission(self)._workspace_session_ids_locked(context)

    def _drop_workspace_sessions_locked(
        self, context: ActionContext
    ) -> list[asyncio.Task[None]]:
        return _admission(self)._drop_workspace_sessions_locked(context)

    def _reap_expired_admissions_locked(
        self, now: dt.datetime | None = None
    ) -> list[asyncio.Task[None]]:
        return _admission(self)._reap_expired_admissions_locked(now)

    def _index_admission_expiry_locked(
        self,
        grant: SandboxAdmissionGrant,
    ) -> None:
        return _admission(self)._index_admission_expiry_locked(grant)

    def _require_admission_locked(
        self, action_context: ActionContext
    ) -> SandboxAdmissionGrant:
        return _admission(self)._require_admission_locked(action_context)

    async def require_sandbox_admission(
        self, action_context: ActionContext
    ) -> SandboxAdmissionGrant:
        return await _admission(self).require_sandbox_admission(action_context)

    async def upsert_sandbox_admission_grant(
        self, grant: SandboxAdmissionGrant
    ) -> dict:
        return await _admission(self).upsert_sandbox_admission_grant(grant)

    async def revoke_sandbox_admission_grant(
        self, revocation: SandboxAdmissionRevocation
    ) -> dict:
        return await _admission(self).revoke_sandbox_admission_grant(revocation)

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
        return _files(self)._artifact_cache_root()

    async def _artifact_work(self, function, *args):
        return await _files(self)._artifact_work(function, *args)

    async def _get_artifact_cache(self) -> ArtifactCache:
        return await _files(self)._get_artifact_cache()

    async def reap_artifact_cache(self) -> None:
        return await _files(self).reap_artifact_cache()

    async def prepare_artifact(
        self,
        descriptor: BoxArtifactDescriptor,
        content: bytes | None,
        action_context: ActionContext,
    ) -> dict:
        return await _files(self).prepare_artifact(descriptor, content, action_context)

    @contextlib.asynccontextmanager
    async def _resolved_artifact_spec(
        self, spec: BoxSpec, action_context: ActionContext | None
    ):
        async with _files(self)._resolved_artifact_spec(spec, action_context) as value:
            yield value

    async def _pin_session_artifacts(
        self,
        session_id: str,
        context: ActionContext | None,
        digests: list[str],
        source_owner: str | None,
    ) -> None:
        return await _files(self)._pin_session_artifacts(
            session_id, context, digests, source_owner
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
        retired_wait_cleanup = False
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
                if not session.closing:
                    await self._pin_session_artifacts(
                        spec.session_id,
                        action_context,
                        artifact_digests,
                        artifact_owner,
                    )
                if session.closing:
                    if (
                        spec.expected_session_generation is not None
                        and session.info.session_generation
                        == spec.expected_session_generation
                        and session.timed_out
                    ):
                        retired_wait_cleanup = True
                    else:
                        raise BoxSessionNotFoundError(
                            f"session {spec.session_id} is being deleted"
                        )
                else:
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
                            if result.status == BoxExecutionStatus.TIMED_OUT:
                                session.info._require_confirmed_stop = True
                        except asyncio.CancelledError:
                            perf.record(
                                "box.backend", backend_start, outcome="cancelled"
                            )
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
            if retired_wait_cleanup:
                # Cleanup acquires session.lock and explicit deletion can revoke retirement.
                async with self._lock:
                    timed_out_task = self._closing_session_tasks.get(spec.session_id)
                    if (
                        timed_out_task is None
                        and self._sessions.get(spec.session_id) is session
                    ):
                        timed_out_task = self._drop_session_locked(spec.session_id)
                if timed_out_task is not None:
                    await self._wait_for_session_cleanup(
                        spec.session_id, timed_out_task
                    )
                async with self._lock:
                    retirement = self._timeout_retirements.match(
                        session.workspace_key,
                        session.placement_generation,
                        spec.session_id,
                        spec.expected_session_generation,
                    )
                if retirement is not None:
                    raise BoxSessionRetiredByTimeoutError(
                        "Bound Box generation retired after command timeout",
                        retired_generation=spec.expected_session_generation,
                    )
                raise BoxSessionNotFoundError(
                    f"session {spec.session_id} is being deleted"
                )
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

                    if not retired_wait_cleanup and (
                        session.closing
                        or execution_cancelled
                        or (
                            result is not None
                            and result.status == BoxExecutionStatus.TIMED_OUT
                        )
                    ):
                        cleanup_task = self._drop_session_locked(spec.session_id)
                elif self._closing_sessions.get(spec.session_id) is session:
                    # A failed stop restores this incarnation to the registry.
                    session.active_exec_count -= 1
            await self._touch_managed_files(session)
            if cleanup_task is not None:
                try:
                    await self._wait_for_session_cleanup(spec.session_id, cleanup_task)
                except Exception as cleanup_exc:
                    if not execution_cancelled:
                        if result is not None and not isinstance(
                            cleanup_exc, BoxExecutionOutcomeUnknownError
                        ):
                            detail = (
                                "Box execution timed out and session cleanup failed"
                                if result.status == BoxExecutionStatus.TIMED_OUT
                                else f"Box execution finished ({result.status.value}) but session cleanup failed"
                            )
                            raise BoxExecutionOutcomeUnknownError(
                                f"{detail}: {cleanup_exc}"
                            ) from cleanup_exc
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
        return await _files(self).upload_file(
            session_id,
            path,
            content,
            action_context,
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
        return await _files(self).download_file(
            session_id,
            path,
            action_context,
            directory_archive=directory_archive,
            expected_session_generation=expected_session_generation,
        )

    async def _enforce_network_workspace_quota(
        self, session: _RuntimeSession, spec: BoxSpec, phase: str
    ) -> None:
        return await _files(self)._enforce_network_workspace_quota(session, spec, phase)

    async def _run_inside(
        self, session: _RuntimeSession, command: str, timeout_sec: int
    ) -> BoxExecutionResult | None:
        return await _files(self)._run_inside(session, command, timeout_sec)

    async def _usage_from_inside(
        self, session: _RuntimeSession
    ) -> tuple[int, int] | None:
        return await _files(self)._usage_from_inside(session)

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
                current = self._sessions.get(session_id)
                if current is session:
                    if touch:
                        session.info.last_used_at = dt.datetime.now(_UTC)
                    session.lease_count -= 1
                    if schedule_pause and not session.lease_count:
                        self._schedule_managed_pause(session)
                elif (
                    current is None
                    and self._closing_sessions.get(session_id) is session
                ):
                    # Release the old lease without touching or pausing a closing session.
                    session.lease_count -= 1

    async def cleanup_run_files(
        self,
        session_id: str,
        io_scope: str,
        action_context: ActionContext,
        *,
        expected_session_generation: str | None = None,
    ) -> None:
        return await _files(self).cleanup_run_files(
            session_id,
            io_scope,
            action_context,
            expected_session_generation=expected_session_generation,
        )

    async def _touch_managed_files(self, session):
        return await _files(self)._touch_managed_files(session)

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
        return await _files(self)._transfer_file(
            session_id,
            path,
            action_context,
            content=content,
            directory_archive=directory_archive,
            expected_session_generation=expected_session_generation,
        )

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
        return await _usage(self).finalize_usage()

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
        return _managed_lifecycle(self)._managed_turn_session_locked(
            session_id, generation, turn_id, context
        )

    async def retain_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
    ) -> bool:
        return await _managed_lifecycle(self).retain_managed_turn(
            session_id, generation, turn_id, action_context
        )

    async def finish_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
    ) -> bool:
        return await _managed_lifecycle(self).finish_managed_turn(
            session_id, generation, turn_id, action_context
        )

    def _can_pause_managed(self, session: _RuntimeSession) -> bool:
        return _managed_lifecycle(self)._can_pause_managed(session)

    def _schedule_managed_pause(self, session: _RuntimeSession) -> None:
        return _managed_lifecycle(self)._schedule_managed_pause(session)

    async def _pause_managed_session(self, session: _RuntimeSession) -> None:
        return await _managed_lifecycle(self)._pause_managed_session(session)

    async def _record_managed_pause(
        self, session: _RuntimeSession, *, opensandbox: bool
    ) -> None:
        return await _managed_lifecycle(self)._record_managed_pause(
            session, opensandbox=opensandbox
        )

    async def _retire_unconfirmed_session(self, session: _RuntimeSession) -> None:
        # A lost pause or resume response may leave compute running outside a
        # verified billing interval. Fence it until provider deletion succeeds.
        return await _managed_lifecycle(self)._retire_unconfirmed_session(session)

    def _pause_remaining(self, session: _RuntimeSession) -> float:
        return _managed_lifecycle(self)._pause_remaining(session)

    async def _resume_managed_session(
        self, session: _RuntimeSession, context: ActionContext
    ) -> None:
        return await _managed_lifecycle(self)._resume_managed_session(session, context)

    async def _connect_managed_session(self, session, context):
        return await _managed_lifecycle(self)._connect_managed_session(session, context)

    def _durable_session_busy(self, session: _RuntimeSession) -> bool:
        return _durable(self)._durable_session_busy(session)

    async def finish_durable_turn(
        self, session_id: str, generation: str, turn_id: str
    ) -> bool:
        return await _durable(self).finish_durable_turn(session_id, generation, turn_id)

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
        return _durable(self)._durable_owner_key(backend, context, name)

    def _durable_owner_lock(self, key: tuple) -> asyncio.Lock:
        return _durable(self)._durable_owner_lock(key)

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
        return await _durable(self).workspace_checkpoint(
            spec,
            context,
            known,
            payload,
            identity=identity,
            attempt=attempt,
            first=first,
            last=last,
            abort=abort,
            verify=verify,
        )

    async def delete_durable_workspace(
        self,
        spec: BoxSpec,
        action_context: ActionContext,
        *,
        only_if_asleep=False,
    ) -> bool:
        return await _durable(self).delete_durable_workspace(
            spec, action_context, only_if_asleep=only_if_asleep
        )

    async def _delete_durable_workspace(
        self,
        spec: BoxSpec,
        context: ActionContext,
        backend: BaseSandboxBackend,
        owner_key: tuple,
    ) -> None:
        return await _durable(self)._delete_durable_workspace(
            spec, context, backend, owner_key
        )

    async def get_durable_workspace(
        self, name: str, action_context: ActionContext
    ) -> dict:
        return await _durable(self).get_durable_workspace(name, action_context)

    async def start_managed_process(
        self,
        session_id: str,
        spec: BoxManagedProcessSpec,
        action_context: ActionContext | None = None,
    ) -> dict:
        return await _processes(self).start_managed_process(
            session_id, spec, action_context
        )

    def get_managed_process(self, session_id: str, process_id: str = "default") -> dict:
        return _processes(self).get_managed_process(session_id, process_id)

    async def stop_managed_process(
        self, session_id: str, process_id: str = "default"
    ) -> None:
        return await _processes(self).stop_managed_process(session_id, process_id)

    # ── Observability ─────────────────────────────────────────────────

    async def get_runtime_facts(self) -> dict:
        return await _diagnostics(self).get_runtime_facts()

    async def get_readiness(self, *, force: bool = False) -> dict:
        return await _diagnostics(self).get_readiness(force=force)

    async def _ensure_managed_readiness(self) -> None:
        return await _diagnostics(self)._ensure_managed_readiness()

    def _limit_capabilities(
        self, name: str, backend: BaseSandboxBackend | None = None
    ) -> dict:
        # Keep the legacy response for unconfigured accounts and older
        # injected backends. Actual enforcement is owned by each provider.
        return _diagnostics(self)._limit_capabilities(name, backend)

    def _allows_workspace_e2b(self, config: E2BConnectionConfig | None) -> bool:
        return _admission(self)._allows_workspace_e2b(config)

    async def _probe_backend(
        self,
        name: str,
        e2b_config: E2BConnectionConfig | None = None,
        *,
        validate: bool = False,
        workspace_uuid: str | None = None,
    ) -> dict:
        return await _diagnostics(self)._probe_backend(
            name, e2b_config, validate=validate, workspace_uuid=workspace_uuid
        )

    async def get_backends(
        self,
        *,
        refresh: bool = False,
        e2b_config: E2BConnectionConfig | None = None,
        validate_e2b_template: bool = False,
        workspace_uuid: str | None = None,
    ) -> list[dict]:
        return await _diagnostics(self).get_backends(
            refresh=refresh,
            e2b_config=e2b_config,
            validate_e2b_template=validate_e2b_template,
            workspace_uuid=workspace_uuid,
        )

    async def get_backend_info(self) -> dict:
        return await _diagnostics(self).get_backend_info()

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
        return _acquisition(self)._configure_queue(limits, max_sessions)

    def _units_used(self, key=None):
        return _acquisition(self)._units_used(key)

    def _reclaim_paused_locked(self, shortage: int) -> asyncio.Task | None:
        # Wait for an in-flight cleanup before evicting another Workspace.
        return _managed_lifecycle(self)._reclaim_paused_locked(shortage)

    async def _reserve_managed_start(self, spec, context, *, resume=None):
        return await _acquisition(self)._reserve_managed_start(
            spec, context, resume=resume
        )

    async def _start_managed_provider(
        self, backend, spec, context, deadline, cancelled
    ):
        return await _acquisition(self)._start_managed_provider(
            backend, spec, context, deadline, cancelled
        )

    async def get_capacity(self, action_context: ActionContext) -> dict:
        return await _diagnostics(self).get_capacity(action_context)

    async def get_status(self, action_context: ActionContext | None = None) -> dict:
        return await _diagnostics(self).get_status(action_context=action_context)

    async def managed_assistant_files(self, context, *, reset=False):
        return await _files(self).managed_assistant_files(context, reset=reset)

    async def _prepare_agent_workspace_turn(
        self, spec: BoxSpec, context: ActionContext, register_turn: bool
    ) -> None:
        return await _durable(self)._prepare_agent_workspace_turn(
            spec, context, register_turn
        )

    async def _get_or_create_session(
        self,
        spec: BoxSpec,
        *,
        track_active_exec: bool = False,
        register_turn: bool = False,
        action_context: ActionContext | None = None,
    ) -> _RuntimeSession:
        return await _acquisition(self)._get_or_create_session(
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
        return await _acquisition(self)._acquire_session(
            spec,
            backend,
            track_active_exec=track_active_exec,
            register_turn=register_turn,
            action_context=action_context,
        )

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
        return await _usage(self).emit_active_usage_checkpoints(now)

    def peek_usage_records(self, limit: int = 200, offset: int = 0) -> list[dict]:
        return _usage(self).peek_usage_records(limit, offset)

    def ack_usage_records(self, event_ids: list[str]) -> int:
        return _usage(self).ack_usage_records(event_ids)

    def _reap_completed_processes(self) -> None:
        return _processes(self)._reap_completed_processes()

    def _sync_managed_process_session_index(
        self,
        session_id: str,
        runtime_session: _RuntimeSession,
    ) -> None:
        return _processes(self)._sync_managed_process_session_index(
            session_id, runtime_session
        )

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
                if runtime_session.timed_out:
                    runtime_session.info._require_confirmed_stop = True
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
                            e2b_config_fingerprint=_e2b_config_fingerprint(
                                getattr(
                                    runtime_session.backend, "connection_config", None
                                )
                            ),
                            durable_owner_fingerprint=runtime_session.durable_owner_fingerprint,
                        )
                    if not cleaned_up:
                        # Revoke retirement eligibility but still require proof of stop on retries.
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
        return _acquisition(self)._assert_session_compatible(session, spec)

    async def _drain_managed_process_stderr(
        self, session_id: str, process_id: str, managed_process: _ManagedProcess
    ) -> None:
        return await _processes(self)._drain_managed_process_stderr(
            session_id, process_id, managed_process
        )

    async def _watch_managed_process(
        self, session_id: str, process_id: str, managed_process: _ManagedProcess
    ) -> None:
        return await _processes(self)._watch_managed_process(
            session_id, process_id, managed_process
        )

    def _track_background_task(self, task: asyncio.Task) -> None:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _terminate_managed_process(
        self, managed_process: _ManagedProcess
    ) -> None:
        return await _processes(self)._terminate_managed_process(managed_process)

    def _managed_process_to_dict(
        self, session_id: str, process_id: str, managed_process: _ManagedProcess
    ) -> dict:
        return _processes(self)._managed_process_to_dict(
            session_id, process_id, managed_process
        )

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
