from __future__ import annotations

from langbot_plugin.runtime.plugin.worker_watchdog import (
    WorkerWatchdog,
    cancel_and_join,
    supervise_liveness,
)
from langbot_plugin.entities.io.actions.enums import CommonAction

import glob
import hashlib
import os
import queue
import secrets
import shutil
import threading
import typing
from typing import AsyncGenerator
import asyncio
import contextlib
from dataclasses import dataclass, field
import enum
import pathlib
import tempfile
import time
import yaml
import logging
import random
import uuid
import sys
from langbot_plugin.utils.platform import get_platform
from langbot_plugin.utils import perf
from langbot_plugin.runtime.io.connection import Connection
from langbot_plugin.runtime.io.controllers.stdio import (
    client as stdio_client_controller,
)
from langbot_plugin.runtime.io.controller import Controller
from langbot_plugin.runtime.plugin.runner_service import RunnerRuntimeService
from langbot_plugin.runtime.plugin import container as runtime_plugin_container
from langbot_plugin.runtime.io.handlers import plugin as runtime_plugin_handler_cls
from langbot_plugin.runtime import context as context_module
from langbot_plugin.runtime import bounded_executor
from langbot_plugin.runtime import ops_metrics as ops_metrics_module
from langbot_plugin.api.entities.context import EventContext
from langbot_plugin.api.definition.components.manifest import ComponentManifest
from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.definition.components.tool.tool import Tool
from langbot_plugin.api.definition.components.command.command import Command
from langbot_plugin.api.entities.builtin.runner.session_controls import SessionControls
from langbot_plugin.api.definition.components.knowledge_engine.engine import (
    KnowledgeEngine,
)
from langbot_plugin.api.definition.components.parser.parser import Parser
from langbot_plugin.api.definition.components.webhook import Webhook
from langbot_plugin.entities.io.actions.enums import (
    RuntimeToLangBotAction,
)
from langbot_plugin.api.entities.builtin.command.context import (
    ExecuteContext,
    CommandReturn,
)
from langbot_plugin.runtime.helper import marketplace as marketplace_helper
from langbot_plugin.runtime.helper import pkgmgr as pkgmgr_helper
from langbot_plugin.entities.io.errors import (
    DependencyInstallError,
    DependencyVerificationError,
)
from langbot_plugin.runtime.security import PLUGIN_REGISTRATION_CAPABILITY_ENV
from langbot_plugin.entities.io.context import (
    ActionContext,
    InstallationBinding,
    PluginExecutionMode,
    PluginInstallationDesiredState,
    PluginWorkerPolicy,
)
from langbot_plugin.runtime.plugin.artifact import (
    PluginArtifact,
    PluginArtifactStore,
    PluginInstallationPaths,
)
from langbot_plugin.runtime.plugin.dependency_environment import (
    DependencyEnvironmentPreparationError,
    PluginDependencyEnvironment,
    PluginDependencyEnvironmentStore,
)
from langbot_plugin.runtime.plugin.worker_launcher import (
    PluginWorkerLaunchSpec,
    PluginWorkerLauncher,
)
from langbot_plugin.runtime.plugin.restart_coordinator import (
    PluginRestartCoordinator,
    RestartCircuitCapacityError,
    RestartPermit,
)

logger = logging.getLogger(__name__)

_PLUGIN_RESTART_INITIAL_DELAY_SEC = 1.0
_PLUGIN_RESTART_MAX_DELAY_SEC = 60.0
# Workers that keep dying before they stabilise (e.g. a plugin whose
# initialize() always raises) would otherwise respawn every ~60s forever.
# After this many consecutive unstable exits the backoff cap is raised so a
# permanently broken plugin costs a few launches per hour instead of ~1440/day.
_PLUGIN_PERSISTENT_FAILURE_THRESHOLD = 10
_PLUGIN_PERSISTENT_FAILURE_MAX_DELAY_SEC = 900.0
_PLUGIN_STABLE_WINDOW_SEC = 60.0
_PLUGIN_READY_TIMEOUT_SEC = 30.0
_SHARED_TRANSPORT_READY_TIMEOUT_SEC = 120.0
_SHARED_SLOT_ATTACH_TIMEOUT_SEC = 120.0
_PLUGIN_WORKER_STOP_TIMEOUT_SEC = 5.0
_RECONCILE_APPLY_WINDOW = 16


async def _await_worker_cleanup(operation: typing.Awaitable[typing.Any]) -> None:
    """Treat a cancelled cleanup RPC like other best-effort transport failures."""
    # Owner cancellation still propagates from gather. A cancelled child
    # must not abort the remaining teardown or leave a draining slot behind.
    (result,) = await asyncio.gather(operation, return_exceptions=True)
    if isinstance(result, asyncio.CancelledError):
        raise RuntimeError("Worker cleanup operation cancelled") from result
    if isinstance(result, BaseException):
        raise result


def _next_restart_delay(delay: float, consecutive_failures: int) -> float:
    """Return the next supervisor backoff after one more unstable exit."""

    cap = (
        _PLUGIN_PERSISTENT_FAILURE_MAX_DELAY_SEC
        if consecutive_failures >= _PLUGIN_PERSISTENT_FAILURE_THRESHOLD
        else _PLUGIN_RESTART_MAX_DELAY_SEC
    )
    return min(delay * 2, cap)


class PluginInstallSource(enum.Enum):
    """The source of plugin installation."""

    LOCAL = "local"
    GITHUB = "github"
    MARKETPLACE = "marketplace"

    DEBUG = "debug"


@dataclass(frozen=True, slots=True)
class _PendingPluginRegistration:
    """One launch-scoped capability bound to an installed plugin identity."""

    plugin_author: str
    plugin_name: str
    plugin_path: str
    binding: InstallationBinding | None
    shared_pool_digest: str | None
    expires_at: float


@dataclass(slots=True)
class _InstallationOperationEntry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


@dataclass(slots=True)
class PluginInstallationRuntime:
    """Rebuildable runtime state keyed only by its complete binding."""

    binding: InstallationBinding
    artifact: PluginArtifact
    paths: PluginInstallationPaths
    enabled: bool
    dependency_environment: PluginDependencyEnvironment | None = None
    state: str = "disabled"
    error_code: str | None = None
    error_message: str | None = None
    plugin_container: runtime_plugin_container.PluginContainer | None = None
    plugin_handler: runtime_plugin_handler_cls.PluginConnectionHandler | None = None
    launch_task: asyncio.Task[None] | None = None
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    execution_mode: PluginExecutionMode = PluginExecutionMode.DEDICATED
    shared_worker: SharedPluginWorkerRuntime | None = None
    log_buffer: typing.Any = None
    watchdog: typing.Any = None
    watchdog_restarts: int = 0
    last_watchdog_restart_at: float | None = None


@dataclass(slots=True)
class SharedPluginWorkerRuntime:
    """One digest-scoped process with installation-isolated logical slots."""

    artifact: PluginArtifact
    dependency_environment: PluginDependencyEnvironment
    paths: PluginInstallationPaths
    slots: dict[InstallationBinding, PluginInstallationRuntime] = field(
        default_factory=dict
    )
    plugin_handler: runtime_plugin_handler_cls.PluginConnectionHandler | None = None
    pending_plugin_handler: (
        runtime_plugin_handler_cls.PluginConnectionHandler | None
    ) = None
    controller: Controller | None = None
    launch_task: asyncio.Task[None] | None = None
    transport_registered_event: asyncio.Event = field(default_factory=asyncio.Event)
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    lifecycle_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    registration_generation: int = 0
    watchdog: typing.Any = None
    watchdog_restarts: int = 0
    last_watchdog_restart_at: float | None = None
    draining: bool = False
    attach_tasks: dict[InstallationBinding, asyncio.Task[None]] = field(
        default_factory=dict
    )


_REGISTRATION_CAPABILITY_TTL_SECONDS = 300.0

# A plugin process only needs a small subset of the parent environment on
# Windows. In particular, Runtime and Box control-plane credentials must never
# cross this boundary.
_WINDOWS_PLUGIN_ENV_ALLOWLIST = frozenset(
    {
        "ALL_PROXY",
        "APPDATA",
        "COMSPEC",
        "HOMEDRIVE",
        "HOMEPATH",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "LANG",
        "LC_ALL",
        "LOCALAPPDATA",
        "NO_PROXY",
        "PATH",
        "PATHEXT",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_FILE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "TMPDIR",
        "TZ",
        "USERPROFILE",
        "WINDIR",
    }
)


class PluginManager:
    """The manager for plugins."""

    context: context_module.RuntimeContext

    plugin_handlers: list[runtime_plugin_handler_cls.PluginConnectionHandler] = []

    plugins: list[runtime_plugin_container.PluginContainer] = []

    plugin_run_tasks: list[asyncio.Task] = []

    wait_for_control_connection: asyncio.Future[None] | None = None

    runner_runtime: RunnerRuntimeService

    def __init__(self, context: context_module.RuntimeContext):
        self.context = context
        self.plugin_handlers = []
        self.plugins = []
        self.plugin_run_tasks = []
        self.wait_for_control_connection = None
        self.runner_runtime = RunnerRuntimeService(
            plugins=self.plugins_for_current_scope,
            find_plugin=self.find_plugin,
        )
        self._control_connection_ready = asyncio.Event()
        self._plugin_supervisors: dict[str, asyncio.Task[None]] = {}
        self._desired_plugin_paths: set[str] = set()
        self._shutting_down = False
        self._dependency_errors: dict[str, str] = {}
        self._plugin_operation_locks: dict[str, asyncio.Lock] = {}
        self._pending_registrations: dict[str, _PendingPluginRegistration] = {}
        self._installations: dict[InstallationBinding, PluginInstallationRuntime] = {}
        self._shared_workers: dict[str, SharedPluginWorkerRuntime] = {}
        self._active_worker_controllers: set[Controller] = set()
        self._active_binding_by_uuid: dict[str, InstallationBinding] = {}
        self._binding_by_container_id: dict[int, InstallationBinding] = {}
        # Desired-state lock order:
        # 1. _reconcile_operation_lock, only for one authoritative replay.
        # 2. installation-scoped operation locks for apply/remove/path/GC state.
        # 3. _installation_lifecycle_limiter for dependency/worker mutations.
        # Artifact publication is independent and uses digest-scoped locks only.
        self._installation_operation_locks: dict[str, _InstallationOperationEntry] = {}
        self._artifact_publication_locks: dict[str, _InstallationOperationEntry] = {}
        self._reconcile_operation_lock = asyncio.Lock()
        self._installation_lifecycle_limiter: asyncio.Semaphore | None = None
        self.artifact_store = PluginArtifactStore()
        self.ops_metrics = ops_metrics_module.RuntimeOpsMetrics()
        self.dependency_environment_store = PluginDependencyEnvironmentStore(
            self.artifact_store.base_path,
            metrics=self.ops_metrics,
        )
        self.worker_launcher = PluginWorkerLauncher()
        self.restart_coordinator = PluginRestartCoordinator()
        initial_policy = getattr(context, "worker_policy", None)
        if isinstance(initial_policy, PluginWorkerPolicy):
            self.restart_coordinator.configure(initial_policy)
            self._installation_lifecycle_limiter = asyncio.Semaphore(
                initial_policy.max_concurrent_restarts
            )

    async def _complete_installation_transition(
        self,
        operation: typing.Coroutine[typing.Any, typing.Any, None],
    ) -> None:
        """Join one lifecycle mutation through repeated caller cancellation."""

        task = asyncio.create_task(operation)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError

    @property
    def installation_runtimes(
        self,
    ) -> dict[InstallationBinding, PluginInstallationRuntime]:
        return dict(self._installations)

    @property
    def shared_workers(self) -> dict[str, SharedPluginWorkerRuntime]:
        return dict(self._shared_workers)

    def configure_worker_runtime(
        self,
        policy: PluginWorkerPolicy,
        runtime_profile: typing.Literal["oss_dev", "shared"],
    ) -> None:
        self.worker_launcher.configure(policy, runtime_profile)
        self.restart_coordinator.configure(policy)
        if self._installation_lifecycle_limiter is None:
            self._installation_lifecycle_limiter = asyncio.Semaphore(
                policy.max_concurrent_restarts
            )

    @staticmethod
    def _retain_keyed_operation_lock(
        locks: dict[str, _InstallationOperationEntry],
        key: str,
    ) -> asyncio.Lock:
        entry = locks.get(key)
        if entry is None:
            entry = _InstallationOperationEntry()
            locks[key] = entry
        entry.users += 1
        return entry.lock

    @staticmethod
    def _forget_keyed_operation_lock(
        locks: dict[str, _InstallationOperationEntry],
        key: str,
        lock: asyncio.Lock,
    ) -> None:
        entry = locks.get(key)
        if entry is None or entry.lock is not lock:
            return
        entry.users -= 1
        if entry.users == 0:
            locks.pop(key, None)

    def _retain_installation_operation_lock(
        self,
        installation_uuid: str,
    ) -> asyncio.Lock:
        return self._retain_keyed_operation_lock(
            self._installation_operation_locks,
            installation_uuid,
        )

    def _forget_installation_operation_lock(
        self,
        installation_uuid: str,
        lock: asyncio.Lock,
    ) -> None:
        self._forget_keyed_operation_lock(
            self._installation_operation_locks,
            installation_uuid,
            lock,
        )

    def _retain_artifact_publication_lock(
        self,
        artifact_digest: str,
    ) -> asyncio.Lock:
        return self._retain_keyed_operation_lock(
            self._artifact_publication_locks,
            artifact_digest,
        )

    def _forget_artifact_publication_lock(
        self,
        artifact_digest: str,
        lock: asyncio.Lock,
    ) -> None:
        self._forget_keyed_operation_lock(
            self._artifact_publication_locks,
            artifact_digest,
            lock,
        )

    def _installation_lifecycle_semaphore(self) -> asyncio.Semaphore:
        if self._installation_lifecycle_limiter is None:
            policy = getattr(self.context, "worker_policy", None)
            limit = (
                policy.max_concurrent_restarts
                if isinstance(policy, PluginWorkerPolicy)
                else 1
            )
            self._installation_lifecycle_limiter = asyncio.Semaphore(limit)
        return self._installation_lifecycle_limiter

    async def _resolve_installation_artifact_locked(
        self,
        binding: InstallationBinding,
        artifact_package: bytes | None,
    ) -> PluginArtifact | None:
        """Resolve or publish code while holding only the digest publication lock."""

        if artifact_package is None:
            return await self._run_artifact_store_operation(
                self.artifact_store.get_verified,
                binding.artifact_digest,
            )
        actual_digest = hashlib.sha256(artifact_package).hexdigest()
        if actual_digest != binding.artifact_digest:
            raise ValueError(
                "Plugin artifact digest mismatch: "
                f"expected {binding.artifact_digest}, got {actual_digest}"
            )

        lock = self._retain_artifact_publication_lock(binding.artifact_digest)
        try:
            async with lock:
                existing = await self._run_artifact_store_operation(
                    self.artifact_store.get_verified,
                    binding.artifact_digest,
                )
                if existing is not None:
                    return existing
                return await self._run_artifact_store_operation(
                    self.artifact_store.install_package,
                    artifact_package,
                    binding.artifact_digest,
                )
        finally:
            self._forget_artifact_publication_lock(binding.artifact_digest, lock)

    @staticmethod
    async def _run_artifact_store_operation(
        operation: typing.Callable[..., typing.Any],
        /,
        *args: typing.Any,
    ) -> typing.Any:
        result_queue: queue.Queue[tuple[bool, typing.Any]] = queue.Queue(maxsize=1)

        def runner() -> None:
            try:
                result_queue.put((True, operation(*args)))
            except BaseException as exc:
                result_queue.put((False, exc))

        thread = threading.Thread(
            target=runner,
            name="langbot-artifact-store",
            daemon=True,
        )
        thread.start()
        caller_cancelled = False
        while True:
            try:
                ok, result = result_queue.get_nowait()
                break
            except queue.Empty:
                try:
                    await asyncio.sleep(0.001)
                except asyncio.CancelledError:
                    caller_cancelled = True
        thread.join()
        if not ok:
            raise result
        if caller_cancelled:
            raise asyncio.CancelledError
        return result

    @staticmethod
    def _installed_plugin_identity(plugin_path: str) -> tuple[str, str]:
        """Read and validate the identity the Runtime is about to launch."""

        manifest_path = os.path.join(plugin_path, "manifest.yaml")
        try:
            with open(manifest_path, "r", encoding="utf-8") as manifest_file:
                manifest = yaml.safe_load(manifest_file)
        except (OSError, yaml.YAMLError) as exc:
            raise ValueError(
                f"Installed plugin manifest is unavailable: {manifest_path}"
            ) from exc

        if not isinstance(manifest, dict) or manifest.get("kind") != "Plugin":
            raise ValueError("Installed plugin manifest must have kind=Plugin")
        metadata = manifest.get("metadata")
        if not isinstance(metadata, dict):
            raise ValueError("Installed plugin manifest metadata is missing")
        plugin_author = str(metadata.get("author") or "").strip()
        plugin_name = str(metadata.get("name") or "").strip()
        if not plugin_author or not plugin_name:
            raise ValueError("Installed plugin manifest identity is incomplete")

        expected_directory = f"{plugin_author}__{plugin_name}"
        if os.path.basename(os.path.normpath(plugin_path)) != expected_directory:
            raise ValueError(
                "Installed plugin directory does not match its manifest identity"
            )
        return plugin_author, plugin_name

    def _issue_registration_capability(
        self,
        *,
        plugin_author: str,
        plugin_name: str,
        plugin_path: str,
        binding: InstallationBinding | None = None,
        shared_pool_digest: str | None = None,
    ) -> str:
        """Issue a short-lived, one-use capability for one expected plugin."""

        author = str(plugin_author or "").strip()
        name = str(plugin_name or "").strip()
        if not author or not name:
            raise ValueError("Plugin registration identity is incomplete")
        if (
            getattr(self.context, "runtime_profile", "oss_dev") == "shared"
            and binding is None
        ):
            raise ValueError(
                "Shared plugin registration capability requires InstallationBinding"
            )
        if binding is not None and not self.context.is_current_installation_binding(
            binding
        ):
            raise ValueError("Plugin registration binding is no longer current")

        self._prune_expired_registration_capabilities()
        policy = getattr(self.context, "worker_policy", None)
        pending_limit = (
            policy.max_pending_registrations
            if isinstance(policy, PluginWorkerPolicy)
            else 1024
        )
        if len(self._pending_registrations) >= pending_limit:
            raise RuntimeError("Plugin registration capability capacity reached")

        capability = secrets.token_urlsafe(48)
        self._pending_registrations[capability] = _PendingPluginRegistration(
            plugin_author=author,
            plugin_name=name,
            plugin_path=os.path.abspath(plugin_path),
            binding=binding,
            shared_pool_digest=shared_pool_digest,
            expires_at=time.monotonic() + _REGISTRATION_CAPABILITY_TTL_SECONDS,
        )
        return capability

    def _prune_expired_registration_capabilities(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, registration in self._pending_registrations.items()
            if registration.expires_at <= now
        ]
        for key in expired:
            self._pending_registrations.pop(key, None)

    def _find_pending_registration_key(self, capability: str) -> str | None:
        supplied = str(capability or "").strip()
        if not supplied:
            return None
        self._prune_expired_registration_capabilities()
        for key in self._pending_registrations:
            if secrets.compare_digest(key, supplied):
                return key
        return None

    def is_registration_capability_pending(self, capability: str) -> bool:
        """Check transport admission without consuming the registration."""

        return self._find_pending_registration_key(capability) is not None

    def _consume_registration_capability(
        self,
        capability: str,
        *,
        plugin_author: str,
        plugin_name: str,
        expected_shared_handler: runtime_plugin_handler_cls.PluginConnectionHandler
        | None = None,
    ) -> _PendingPluginRegistration:
        key = self._find_pending_registration_key(capability)
        if key is None:
            raise ValueError(
                "Plugin registration capability is invalid or already used"
            )
        registration = self._pending_registrations[key]
        if registration.shared_pool_digest is not None:
            worker = self._shared_workers.get(registration.shared_pool_digest)
            if (
                expected_shared_handler is None
                or worker is None
                or worker.pending_plugin_handler is not expected_shared_handler
            ):
                raise ValueError("Shared plugin worker registration transport changed")
        registration = self._pending_registrations.pop(key)
        if (
            registration.plugin_author != plugin_author
            or registration.plugin_name != plugin_name
        ):
            raise ValueError(
                "Plugin manifest identity does not match its registration capability"
            )
        return registration

    def _revoke_registration_capability(self, capability: str) -> None:
        key = self._find_pending_registration_key(capability)
        if key is not None:
            self._pending_registrations.pop(key, None)

    def _revoke_registration_capabilities_for_binding(
        self,
        binding: InstallationBinding,
    ) -> bool:
        pending = False
        for key, registration in list(self._pending_registrations.items()):
            if registration.binding == binding:
                self._pending_registrations.pop(key, None)
                pending = True
        return pending

    @staticmethod
    def _windows_plugin_environment() -> dict[str, str]:
        return {
            key: value
            for key, value in os.environ.items()
            if key.upper() in _WINDOWS_PLUGIN_ENV_ALLOWLIST
        }

    def _legacy_plugin_environment(
        self,
        plugin_path: str,
        registration_capability: str,
    ) -> dict[str, str]:
        """Build a minimal environment with trusted SDK and plugin dependencies."""
        child_env = (
            self._windows_plugin_environment() if get_platform() == "win32" else {}
        )
        python_paths = [str(self.worker_launcher.runtime_import_root)]
        plugin_site_packages = pkgmgr_helper.get_plugin_site_packages(plugin_path)
        if plugin_site_packages is not None:
            python_paths.append(plugin_site_packages)
        child_env.update(
            {
                PLUGIN_REGISTRATION_CAPABILITY_ENV: registration_capability,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": os.pathsep.join(python_paths),
                "PYTHONUNBUFFERED": "1",
            }
        )
        child_env.update(perf.worker_environment())
        return child_env

    def get_plugin_path(self, plugin_author: str, plugin_name: str) -> str:
        return f"data/plugins/{plugin_author}__{plugin_name}"

    def _current_control_binding(self) -> InstallationBinding | None:
        control_handler = getattr(self.context, "control_handler", None)
        action_context = getattr(control_handler, "current_action_context", None)
        return (
            action_context if isinstance(action_context, InstallationBinding) else None
        )

    def plugins_for_binding(
        self,
        binding: InstallationBinding,
    ) -> list[runtime_plugin_container.PluginContainer]:
        runtime = self._installations.get(binding)
        if runtime is None or runtime.plugin_container is None:
            return []
        return [runtime.plugin_container]

    def _plugins_for_current_scope(
        self,
    ) -> list[runtime_plugin_container.PluginContainer]:
        binding = self._current_control_binding()
        if binding is not None:
            if (
                binding in self._installations
                or getattr(self.context, "runtime_profile", "oss_dev") == "shared"
            ):
                return self.plugins_for_binding(binding)
            # The OSS bridge is a fallback, not a second copy of an installed
            # plugin. A managed revision owns its identity even while disabled
            # or starting; falling back would run stale code or bypass disable.
            managed_identities = {
                (runtime.artifact.plugin_author, runtime.artifact.plugin_name)
                for managed, runtime in self._installations.items()
                if managed.instance_uuid == binding.instance_uuid
                and managed.workspace_uuid == binding.workspace_uuid
                and managed.placement_generation == binding.placement_generation
            }
            return [
                plugin
                for plugin in self.plugins
                if (plugin.manifest.metadata.author, plugin.manifest.metadata.name)
                not in managed_identities
            ]
        return self.plugins

    def plugins_for_current_scope(
        self,
    ) -> list[runtime_plugin_container.PluginContainer]:
        return list(self._plugins_for_current_scope())

    def find_plugin(
        self,
        plugin_author: str,
        plugin_name: str,
        *,
        binding: InstallationBinding | None = None,
    ) -> runtime_plugin_container.PluginContainer | None:
        """Find a plugin by author and name.

        Args:
            plugin_author: The plugin author.
            plugin_name: The plugin name.

        Returns:
            The plugin container if found, otherwise None.
        """
        scoped_plugins = (
            self.plugins_for_binding(binding)
            if binding is not None
            else self._plugins_for_current_scope()
        )
        for plugin in scoped_plugins:
            if (
                plugin.manifest.metadata.author == plugin_author
                and plugin.manifest.metadata.name == plugin_name
            ):
                return plugin
        return None

    async def notify_plugin_diagnostic(self, diagnostic: dict[str, typing.Any]) -> None:
        """Best-effort route a host-side diagnostic to a plugin process."""
        plugin_ref = diagnostic.get("plugin")
        if not isinstance(plugin_ref, dict):
            logger.warning(
                "Plugin diagnostic has no target plugin: "
                f"{_format_plugin_diagnostic(diagnostic)}"
            )
            return

        plugin_author = plugin_ref.get("author") or plugin_ref.get("plugin_author")
        plugin_name = plugin_ref.get("name") or plugin_ref.get("plugin_name")
        if not plugin_author or not plugin_name:
            logger.warning(
                "Plugin diagnostic target is incomplete: "
                f"{_format_plugin_diagnostic(diagnostic)}"
            )
            return

        plugin = self.find_plugin(str(plugin_author), str(plugin_name))
        plugin_id = f"{plugin_author}/{plugin_name}"
        if plugin is None:
            logger.warning(
                f"Plugin diagnostic target not found ({plugin_id}): "
                f"{_format_plugin_diagnostic(diagnostic)}"
            )
            return

        plugin_handler = plugin._runtime_plugin_handler
        if plugin_handler is None:
            logger.warning(
                f"Plugin diagnostic target is not connected ({plugin_id}): "
                f"{_format_plugin_diagnostic(diagnostic)}"
            )
            return

        log_buffer = getattr(plugin_handler, "log_buffer", None)
        plugin_diagnostic = _to_plugin_diagnostic(diagnostic)
        has_log_reader = bool(getattr(log_buffer, "has_active_reader", False))
        if (
            log_buffer is not None
            and not has_log_reader
            and hasattr(log_buffer, "add_entry")
        ):
            try:
                log_buffer.add_entry(
                    str(diagnostic.get("level", "ERROR")),
                    _format_plugin_diagnostic(diagnostic),
                )
            except Exception as e:  # noqa: BLE001 - diagnostics must stay best-effort
                logger.debug(f"Failed to append plugin diagnostic log buffer: {e}")

        try:
            await plugin_handler.notify_plugin_diagnostic(plugin_diagnostic)
        except Exception as e:  # noqa: BLE001 - diagnostics must stay best-effort
            logger.warning(f"Failed to notify plugin diagnostic for {plugin_id}: {e}")

    async def ensure_all_plugins_dependencies_installed(self):
        semaphore = asyncio.Semaphore(2)

        async def reconcile(plugin_path: str) -> None:
            async with semaphore:
                try:
                    (
                        returncode,
                        output,
                    ) = await pkgmgr_helper.install_requirements_isolated(plugin_path)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    output = f"{type(exc).__name__}: {exc}"
                    returncode = 1
                if returncode == 0:
                    self._dependency_errors.pop(plugin_path, None)
                    logger.info(
                        "Installed isolated dependencies for plugin at %s",
                        plugin_path,
                    )
                    return
                tail = output.strip()[-2000:]
                self._dependency_errors[plugin_path] = tail
                logger.error(
                    "Failed to install dependencies for plugin at %s: %s",
                    plugin_path,
                    tail,
                )

        plugin_paths = [
            path for path in glob.glob("data/plugins/*") if os.path.isdir(path)
        ]
        current_paths = set(plugin_paths)
        for stale_path in self._dependency_errors.keys() - current_paths:
            self._dependency_errors.pop(stale_path, None)
        await asyncio.gather(*(reconcile(path) for path in plugin_paths))

    async def launch_all_plugins(self):
        # A control socket alone is not enough: LangBot must first fence this
        # Runtime to one Workspace/generation through SET_RUNTIME_CONFIG.
        await self.context.wait_for_workspace_binding()
        for plugin_path in glob.glob("data/plugins/*"):
            if not os.path.isdir(plugin_path):
                continue

            try:
                self.start_plugin_supervisor(plugin_path)
            except RuntimeError as exc:
                logger.error("Skipped plugin worker at %s: %s", plugin_path, exc)

        logger.info(f"launch all plugins: {len(self.plugin_run_tasks)}")
        if self.plugin_run_tasks:
            # Stopping/replacing one worker is not cancellation of the Runtime.
            # Task owners report failures; only cancellation of this parent
            # workload should propagate cancellation to all children.
            await asyncio.gather(*list(self.plugin_run_tasks), return_exceptions=True)

    def start_plugin_supervisor(self, plugin_path: str) -> asyncio.Task[None]:
        """Ensure one crash-restarting supervisor owns a production plugin."""
        existing = self._plugin_supervisors.get(plugin_path)
        if existing is not None and not existing.done():
            return existing

        # Legacy OSS `data/plugins` supervisors still use the historical
        # aggregate cap. Shared desired-state workers use launch admission and
        # per-worker hard isolation instead.
        policy = getattr(self.context, "worker_policy", None)
        active_supervisors = sum(
            1 for task in self._plugin_supervisors.values() if not task.done()
        )
        if (
            policy is not None
            and active_supervisors >= policy.effective_worker_capacity
        ):
            raise RuntimeError(
                f"Plugin worker capacity reached ({policy.effective_worker_capacity})"
            )

        self._desired_plugin_paths.add(plugin_path)
        task = asyncio.create_task(self._supervise_plugin(plugin_path))
        self._plugin_supervisors[plugin_path] = task
        self.plugin_run_tasks.append(task)
        task.add_done_callback(
            lambda completed, path=plugin_path: self._supervisor_done(path, completed)
        )
        return task

    def _supervisor_done(self, plugin_path: str, task: asyncio.Task[None]) -> None:
        if self._plugin_supervisors.get(plugin_path) is task:
            self._plugin_supervisors.pop(plugin_path, None)
            self._desired_plugin_paths.discard(plugin_path)
        with contextlib.suppress(ValueError):
            self.plugin_run_tasks.remove(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Plugin supervisor failed for %s",
                plugin_path,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    async def _supervise_plugin(self, plugin_path: str) -> None:
        delay = _PLUGIN_RESTART_INITIAL_DELAY_SEC
        consecutive_failures = 0
        while (
            not self._is_closing()
            and plugin_path in self._desired_plugin_paths
            and os.path.isdir(plugin_path)
        ):
            started_at = asyncio.get_running_loop().time()
            try:
                await self.launch_plugin(plugin_path)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Plugin process failed: %s", plugin_path)

            if (
                self._is_closing()
                or plugin_path not in self._desired_plugin_paths
                or not os.path.isdir(plugin_path)
            ):
                return

            uptime = asyncio.get_running_loop().time() - started_at
            if uptime >= _PLUGIN_STABLE_WINDOW_SEC:
                delay = _PLUGIN_RESTART_INITIAL_DELAY_SEC
                consecutive_failures = 0
            consecutive_failures += 1
            restart_delay = delay * random.uniform(0.8, 1.2)
            logger.warning(
                "Plugin process exited unexpectedly; restarting %s in %.1fs",
                plugin_path,
                restart_delay,
            )
            await asyncio.sleep(restart_delay)
            delay = _next_restart_delay(delay, consecutive_failures)

    async def stop_plugin_supervisor(self, plugin_path: str) -> None:
        self._desired_plugin_paths.discard(plugin_path)
        task = self._plugin_supervisors.get(plugin_path)
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def mark_control_connection_ready(self) -> None:
        self._control_connection_ready.set()

    @staticmethod
    def _mark_connection_expecting_eof(connection: object) -> None:
        from langbot_plugin.runtime.io.connections.stdio import StdioConnection

        if isinstance(connection, StdioConnection):
            connection.expecting_eof = True

    def mark_stdio_connections_expecting_eof(self) -> None:
        """Fence every active stdio transport before orderly shutdown."""

        connections: list[object] = []

        def add_handler(handler: object | None) -> None:
            connection = getattr(handler, "conn", None)
            if connection is not None:
                connections.append(connection)

        for handler in self.plugin_handlers:
            add_handler(handler)
        for runtime in self._installations.values():
            add_handler(runtime.plugin_handler)
            worker = runtime.shared_worker
            if worker is not None:
                add_handler(worker.plugin_handler)
                add_handler(worker.pending_plugin_handler)
        for worker in self._shared_workers.values():
            add_handler(worker.plugin_handler)
            add_handler(worker.pending_plugin_handler)
        for controller in self._active_worker_controllers:
            connection = getattr(controller, "connection", None)
            if connection is not None:
                connections.append(connection)

        seen: set[int] = set()
        for connection in connections:
            if id(connection) in seen:
                continue
            seen.add(id(connection))
            self._mark_connection_expecting_eof(connection)

    def _is_closing(self) -> bool:
        return self._shutting_down or bool(getattr(self.context, "closing", False))

    async def launch_plugin(self, plugin_path: str):
        plugin_author, plugin_name = self._installed_plugin_identity(plugin_path)
        registration_capability = self._issue_registration_capability(
            plugin_author=plugin_author,
            plugin_name=plugin_name,
            plugin_path=plugin_path,
        )

        try:
            if get_platform() == "win32":
                # Due to Windows's lack of supports for both stdio and subprocess:
                # See also: https://docs.python.org/zh-cn/3.13/library/asyncio-platforms.html
                # We have to launch plugin via cmd but communicate via ws.
                python_path = sys.executable
                child_env = self._legacy_plugin_environment(
                    plugin_path,
                    registration_capability,
                )

                cmd_args = [
                    python_path,
                    "-m",
                    "langbot_plugin.cli.__init__",
                    "run",
                    "--prod",
                ]

                child_env["RUNTIME_WS_URL"] = (
                    f"ws://localhost:{self.context.ws_debug_port}/plugin/ws"
                )
                child_env["PYTHONUTF8"] = "1"
                child_env["PYTHONIOENCODING"] = "utf-8"

                process: asyncio.subprocess.Process = (
                    await asyncio.create_subprocess_exec(
                        *cmd_args,
                        env=child_env,
                        cwd=plugin_path,
                        stdout=sys.stderr,
                    )
                )

                try:
                    # The plugin connects to the Runtime via WebSocket.
                    await process.wait()
                finally:
                    if getattr(process, "returncode", 0) is None:
                        stopped = await stdio_client_controller.stop_process(process)
                        if not stopped:
                            logger.error(
                                "Windows plugin worker did not exit after SIGKILL: %s/%s",
                                plugin_author,
                                plugin_name,
                            )
            else:
                python_path = sys.executable
                child_env = self._legacy_plugin_environment(
                    plugin_path,
                    registration_capability,
                )

                args = [
                    "-m",
                    "langbot_plugin.cli.__init__",
                    "run",
                    "-s",
                    "--prod",
                ]

                ctrl = stdio_client_controller.StdioClientController(
                    command=python_path,
                    args=args,
                    env=child_env,
                    working_dir=plugin_path,
                    # Pipe stderr (the plugin's Python `logging` output) so the
                    # handler's log buffer can serve the plugin logs page.
                    capture_stderr=True,
                )
                self._active_worker_controllers.add(ctrl)

                async def new_plugin_connection_callback(connection: Connection):
                    if self._is_closing():
                        await connection.close()
                        return
                    handler = runtime_plugin_handler_cls.PluginConnectionHandler(
                        connection,
                        self.context,
                        stdio_process=ctrl.process,
                        log_plugin=f"{plugin_author}/{plugin_name}",
                    )
                    await self.add_plugin_handler(handler)

                try:
                    await ctrl.run(new_plugin_connection_callback)
                except asyncio.CancelledError:
                    logger.info(f"plugin process cancelled: {plugin_path}")
                    return
                finally:
                    self._active_worker_controllers.discard(ctrl)
        finally:
            # A successfully registered capability has already been consumed;
            # this only removes launch failures or processes that never register.
            self._revoke_registration_capability(registration_capability)

    async def apply_plugin_installation(
        self,
        binding: InstallationBinding,
        *,
        artifact_package: bytes | None = None,
        enabled: bool = True,
        execution_mode: PluginExecutionMode = PluginExecutionMode.DEDICATED,
    ) -> dict[str, typing.Any]:
        """Apply one desired installation and fence an older worker first."""

        binding = InstallationBinding.model_validate(binding)
        execution_mode = PluginExecutionMode(execution_mode)
        lock = self._retain_installation_operation_lock(binding.installation_uuid)
        try:
            async with lock:
                return await self._apply_plugin_installation_locked(
                    binding,
                    artifact_package=artifact_package,
                    enabled=enabled,
                    execution_mode=execution_mode,
                )
        finally:
            self._forget_installation_operation_lock(binding.installation_uuid, lock)

    async def _apply_plugin_installation_locked(
        self,
        binding: InstallationBinding,
        *,
        artifact_package: bytes | None = None,
        enabled: bool = True,
        execution_mode: PluginExecutionMode = PluginExecutionMode.DEDICATED,
    ) -> dict[str, typing.Any]:
        """Apply while the installation-specific operation lock is held."""

        execution_mode = PluginExecutionMode(execution_mode)
        binding = self.context.validate_installation_candidate(binding)
        artifact = await self._resolve_installation_artifact_locked(
            binding,
            artifact_package,
        )
        paths = (
            await self._run_artifact_store_operation(
                self.artifact_store.ensure_installation_paths,
                binding,
            )
            if artifact is not None
            else None
        )

        previous = self.context.activate_installation_binding(binding)
        if previous is not None and previous != binding:
            # Activation already fenced the old revision. Finish revocation
            # and update the manager index before releasing the operation lock.
            async def replace(old: InstallationBinding) -> None:
                async with self._installation_lifecycle_semaphore():
                    await self._revoke_installation_runtime(old)
                self._active_binding_by_uuid[binding.installation_uuid] = binding

            await self._complete_installation_transition(replace(previous))
        else:
            self._active_binding_by_uuid[binding.installation_uuid] = binding

        if artifact is None:
            self._installations.pop(binding, None)
            return {
                "installation_uuid": binding.installation_uuid,
                "state": "artifact_missing",
            }

        current = self._installations.get(binding)
        if current is None:
            current = PluginInstallationRuntime(
                binding=binding,
                artifact=artifact,
                paths=paths,
                enabled=enabled,
                execution_mode=execution_mode,
            )
            self._installations[binding] = current
        else:
            if enabled and current.execution_mode != execution_mode:
                await self._stop_for_apply(current)
                current.execution_mode = execution_mode
            current.enabled = enabled

        if enabled:
            if (
                self.dependency_environment_store.base_path
                != self.artifact_store.base_path
            ):
                # Tests and embedders may replace the artifact store after
                # construction; dependency state must follow that same
                # Runtime-owned volume.
                self.dependency_environment_store = PluginDependencyEnvironmentStore(
                    self.artifact_store.base_path,
                    metrics=self.ops_metrics,
                )
            try:
                # The store returns an already-published environment without
                # entering the gate, so only real installs are serialized by
                # the lifecycle limiter (restart/reconnect replays stay fast).
                dependency_environment = (
                    await self.worker_launcher.prepare_dependency_environment(
                        self.dependency_environment_store,
                        artifact,
                        execution_mode=execution_mode.value,
                        install_gate=self._installation_lifecycle_semaphore(),
                    )
                )
            except DependencyEnvironmentPreparationError as exc:
                await self._stop_for_apply(current, dependency_error=str(exc))
                logger.error(
                    "Plugin dependency preparation failed for installation %s: %s",
                    binding.installation_uuid,
                    exc,
                )
                return self._installation_state_result(current)
            except Exception:
                await self._stop_for_apply(
                    current,
                    dependency_error="Plugin dependency environment preparation failed",
                )
                logger.exception(
                    "Unexpected plugin dependency preparation failure for %s",
                    binding.installation_uuid,
                )
                return self._installation_state_result(current)

            # A concurrent newer apply/remove can fence this binding while
            # its dependency environment is being prepared. Never launch it.
            is_current_runtime = self._installations.get(binding) is current
            is_current_binding = self.context.is_current_installation_binding(binding)
            if not is_current_runtime or not is_current_binding:
                return {
                    "installation_uuid": binding.installation_uuid,
                    "state": "superseded",
                }
            # A concurrent retry may still need the published environment
            # while a replay is preparing its replacement.
            current.dependency_environment = dependency_environment
            # Only the live supervisor can advance from backoff to a real
            # launch. A replay must not reset its state or last failure.
            supervisor = current.launch_task
            if current.shared_worker is not None:
                # Slot initialization failures can be retried on a registered
                # handler. A whole-worker failure must wait for its supervisor.
                supervisor = (
                    current.shared_worker.launch_task
                    if current.error_code == "worker_launch_failed"
                    else None
                )
            if supervisor is not None and not supervisor.done():
                return self._installation_state_result(current)
            current.state = "starting"
            current.error_code = None
            current.error_message = None
            if execution_mode is PluginExecutionMode.SHARED_CERTIFIED:
                self._attach_shared_worker(current)
            else:
                self._schedule_installation_worker(current)
        else:
            await self._stop_for_apply(current)
            current.execution_mode = execution_mode
        return self._installation_state_result(current)

    async def _stop_for_apply(
        self, runtime: PluginInstallationRuntime, *, dependency_error: str | None = None
    ) -> None:
        """Finish a committed stop without shielding preparation or relaunch."""

        async def stop() -> None:
            runtime.enabled = False
            async with self._installation_lifecycle_semaphore():
                await self._stop_installation_worker(runtime)
            if dependency_error is None:
                runtime.state = "disabled"
                runtime.error_code = None
                runtime.error_message = None
            else:
                runtime.enabled = True
                runtime.dependency_environment = None
                runtime.state = "failed"
                runtime.error_code = "dependency_prepare_failed"
                runtime.error_message = dependency_error

        await self._complete_installation_transition(stop())

    @staticmethod
    def _installation_state_result(
        runtime: PluginInstallationRuntime,
    ) -> dict[str, typing.Any]:
        result: dict[str, typing.Any] = {
            "installation_uuid": runtime.binding.installation_uuid,
            "state": runtime.state,
            "artifact_path": str(runtime.artifact.code_path),
        }
        if runtime.dependency_environment is not None:
            result["dependency_environment_digest"] = (
                runtime.dependency_environment.digest
            )
        if runtime.error_code is not None:
            result["error_code"] = runtime.error_code
        if runtime.error_message is not None:
            result["message"] = runtime.error_message
        return result

    async def remove_plugin_installation(
        self,
        binding: InstallationBinding,
        *,
        tombstone: bool = False,
    ) -> dict[str, typing.Any]:
        """Remove exactly the active desired binding and revoke its worker."""

        binding = InstallationBinding.model_validate(binding)
        lock = self._retain_installation_operation_lock(binding.installation_uuid)
        try:
            async with lock:
                return await self._remove_plugin_installation_locked(
                    binding, tombstone=tombstone
                )
        finally:
            self._forget_installation_operation_lock(binding.installation_uuid, lock)

    async def _remove_plugin_installation_locked(
        self,
        binding: InstallationBinding,
        *,
        tombstone: bool,
    ) -> dict[str, typing.Any]:
        async def remove() -> None:
            removed_binding = self.context.deactivate_installation_binding(binding)
            async with self._installation_lifecycle_semaphore():
                if tombstone:
                    await self._remove_installation_runtime(removed_binding)
                else:
                    await self._revoke_installation_runtime(removed_binding)
            if (
                self._active_binding_by_uuid.get(removed_binding.installation_uuid)
                == removed_binding
            ):
                self._active_binding_by_uuid.pop(
                    removed_binding.installation_uuid,
                    None,
                )

        await self._complete_installation_transition(remove())
        return {
            "installation_uuid": binding.installation_uuid,
            "state": "removed",
        }

    async def reconcile_plugin_installations(
        self,
        desired_states: tuple[PluginInstallationDesiredState, ...],
    ) -> dict[str, typing.Any]:
        """Replay the authoritative instance desired state after reconnect."""

        async with self._reconcile_operation_lock:
            return await self._reconcile_plugin_installations_locked(desired_states)

    async def _reconcile_plugin_installations_locked(
        self,
        desired_states: tuple[PluginInstallationDesiredState, ...],
    ) -> dict[str, typing.Any]:
        """Reconcile one authoritative desired-state replay."""

        policy = self.context.worker_policy
        if policy is None:
            raise ValueError("Plugin worker policy is unavailable")
        if len(desired_states) > policy.max_installations:
            raise ValueError("Plugin desired state exceeds the installation capacity")
        installation_uuids = [
            desired.binding.installation_uuid for desired in desired_states
        ]
        if len(set(installation_uuids)) != len(installation_uuids):
            raise ValueError("Plugin desired state contains duplicate installations")
        desired_by_uuid = {
            desired.binding.installation_uuid: desired for desired in desired_states
        }
        stale: dict[str, str] = {}
        for desired in desired_states:
            try:
                self.context.validate_installation_candidate(desired.binding)
            except context_module.StaleInstallationError as error:
                stale[desired.binding.installation_uuid] = str(error)

        removed: list[str] = []
        for installation_uuid, current_binding in list(
            self._active_binding_by_uuid.items()
        ):
            desired = desired_by_uuid.get(installation_uuid)
            if installation_uuid in stale:
                continue
            if desired is None or desired.binding != current_binding:
                lock = self._retain_installation_operation_lock(installation_uuid)
                try:
                    async with lock:
                        if desired is not None:
                            try:
                                self.context.validate_installation_candidate(
                                    desired.binding
                                )
                            except context_module.StaleInstallationError as error:
                                stale[installation_uuid] = str(error)
                                continue

                        async def remove_current() -> None:
                            if self.context.is_current_installation_binding(
                                current_binding
                            ):
                                self.context.deactivate_installation_binding(
                                    current_binding
                                )
                            async with self._installation_lifecycle_semaphore():
                                await self._revoke_installation_runtime(current_binding)
                            if (
                                self._active_binding_by_uuid.get(installation_uuid)
                                == current_binding
                            ):
                                self._active_binding_by_uuid.pop(
                                    installation_uuid,
                                    None,
                                )

                        await self._complete_installation_transition(remove_current())
                        removed.append(installation_uuid)
                finally:
                    self._forget_installation_operation_lock(
                        installation_uuid,
                        lock,
                    )

        applied: list[str] = []
        missing_artifacts: list[str] = []
        failed_installations: list[dict[str, str]] = []

        async def apply_desired(
            desired: PluginInstallationDesiredState,
        ) -> dict[str, typing.Any]:
            lock = self._retain_installation_operation_lock(
                desired.binding.installation_uuid
            )
            try:
                async with lock:
                    return await self._apply_plugin_installation_locked(
                        desired.binding,
                        enabled=desired.enabled,
                        execution_mode=desired.execution_mode,
                    )
            finally:
                self._forget_installation_operation_lock(
                    desired.binding.installation_uuid,
                    lock,
                )

        # Sliding window instead of fixed batches: one slow install (for
        # example a dependency build that eventually fails) must not stall
        # every other installation in its batch. Real installs, worker stops
        # and launches stay bounded by the lifecycle limiter inside the apply
        # path; the window only bounds how many cheap applies are in flight.
        started_at = time.monotonic()
        cache_hits_before = self.ops_metrics.dependency_cache_hits_total
        cache_misses_before = self.ops_metrics.dependency_cache_misses_total
        apply_window = asyncio.Semaphore(
            max(policy.max_concurrent_restarts, _RECONCILE_APPLY_WINDOW)
        )

        async def apply_windowed(
            desired: PluginInstallationDesiredState,
        ) -> dict[str, typing.Any]:
            async with apply_window:
                installation_uuid = desired.binding.installation_uuid
                if installation_uuid not in stale:
                    try:
                        return await apply_desired(desired)
                    except context_module.StaleInstallationError as error:
                        stale[installation_uuid] = str(error)
                return {
                    "state": "failed",
                    "error_code": "stale_desired_state",
                    "message": stale[installation_uuid],
                }

        tasks = [asyncio.create_task(apply_windowed(item)) for item in desired_states]
        try:
            results: list[dict[str, typing.Any]] = list(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for desired, result in zip(desired_states, results, strict=True):
            if desired.binding.installation_uuid not in stale:
                applied.append(desired.binding.installation_uuid)
            if result["state"] == "artifact_missing":
                missing_artifacts.append(desired.binding.installation_uuid)
            elif result["state"] == "failed":
                failed_installations.append(
                    {
                        "installation_uuid": desired.binding.installation_uuid,
                        "error_code": str(result["error_code"]),
                        "message": str(result["message"]),
                    }
                )

        await self._reconcile_installation_watermarks_locked(
            tuple(desired.binding for desired in desired_states)
        )
        logger.info(
            "Plugin installation reconcile applied %d installation(s) in %.1fs "
            "(removed=%d, failed=%d, missing_artifacts=%d, "
            "dependency_cache_hits=%d, dependency_installs=%d)",
            len(applied),
            time.monotonic() - started_at,
            len(removed),
            len(failed_installations),
            len(missing_artifacts),
            self.ops_metrics.dependency_cache_hits_total - cache_hits_before,
            self.ops_metrics.dependency_cache_misses_total - cache_misses_before,
        )

        return {
            "applied": applied,
            "removed": removed,
            "missing_artifacts": missing_artifacts,
            "failed_installations": failed_installations,
        }

    async def _reconcile_installation_watermarks_locked(
        self,
        authoritative_bindings: tuple[InstallationBinding, ...],
    ) -> None:
        """GC inactive watermarks behind per-installation locks.

        The conditional context deletion protects against a stale reconcile
        snapshot deleting a newer direct apply/remove state for the same
        installation UUID.
        """

        snapshots = self.context.inactive_installation_watermark_snapshots(
            authoritative_bindings
        )
        for watermark in snapshots:
            lock = self._retain_installation_operation_lock(watermark.installation_uuid)
            try:
                async with lock:
                    self.context.drop_installation_watermark_if_current(watermark)
            finally:
                self._forget_installation_operation_lock(
                    watermark.installation_uuid,
                    lock,
                )

    def _attach_shared_worker(
        self,
        runtime: PluginInstallationRuntime,
    ) -> None:
        dependency_environment = runtime.dependency_environment
        if dependency_environment is None:
            raise ValueError("Shared worker dependency environment is unavailable")
        digest = runtime.artifact.digest
        worker = self._shared_workers.get(digest)
        if worker is None:
            policy = self.context.worker_policy
            if policy is None:
                raise ValueError("Plugin worker policy is unavailable")
            if len(self._shared_workers) >= policy.max_workers:
                self.ops_metrics.shared_capacity_rejections_total += 1
                raise RuntimeError("Shared plugin worker capacity reached")
            worker = SharedPluginWorkerRuntime(
                artifact=runtime.artifact,
                dependency_environment=dependency_environment,
                paths=self.artifact_store.ensure_shared_worker_paths(digest),
            )
            self._shared_workers[digest] = worker
            first_attach = True
        else:
            if worker.dependency_environment.digest != dependency_environment.digest:
                raise ValueError("Shared worker dependency environment changed")
            first_attach = False
        worker.slots[runtime.binding] = runtime
        runtime.shared_worker = worker

        async def sync_attached_handler() -> None:
            async with worker.lifecycle_lock:
                if worker.plugin_handler is not None:
                    worker.plugin_handler.set_shared_pool_bindings(
                        worker.artifact.digest,
                        worker.slots,
                    )
                if not first_attach and worker.plugin_handler is not None:
                    self._schedule_shared_slot_attach(runtime)

        if first_attach:
            self._schedule_shared_worker(worker)
        elif worker.plugin_handler is not None or worker.ready_event.is_set():
            task = asyncio.create_task(sync_attached_handler())
            self.plugin_run_tasks.append(task)
            task.add_done_callback(
                lambda completed: self.plugin_run_tasks.remove(completed)
                if completed in self.plugin_run_tasks
                else None
            )

    def _schedule_shared_worker(self, worker: SharedPluginWorkerRuntime) -> None:
        if worker.launch_task is not None and not worker.launch_task.done():
            return
        worker.launch_task = asyncio.create_task(self._supervise_shared_worker(worker))
        self.plugin_run_tasks.append(worker.launch_task)
        worker.launch_task.add_done_callback(
            lambda completed: self.plugin_run_tasks.remove(completed)
            if completed in self.plugin_run_tasks
            else None
        )

    async def _record_worker_failure(
        self, permit: RestartPermit, *, shared: bool
    ) -> None:
        """Keep supervision alive without launching past an unrecorded failure."""
        delay = _PLUGIN_RESTART_INITIAL_DELAY_SEC
        warned = False
        while True:
            try:
                await permit.record_failure()
                return
            except RestartCircuitCapacityError:
                # The launch slot has already been released. Wait outside the
                # coordinator lock so active probes can free their records.
                if not warned:
                    logger.warning(
                        "Plugin restart circuit capacity reached; delaying retry"
                    )
                    warned = True
            if self._is_closing():
                return
            wait = delay * random.uniform(0.8, 1.2)
            with self.ops_metrics.restart_backoff(wait, shared=shared):
                await asyncio.sleep(wait)
            if self._is_closing():
                return
            delay = min(delay * 2, _PLUGIN_RESTART_MAX_DELAY_SEC)

    async def _supervise_shared_worker(self, worker: SharedPluginWorkerRuntime) -> None:
        """Restart one digest worker while any attached slot remains desired."""

        digest = worker.artifact.digest
        delay = _PLUGIN_RESTART_INITIAL_DELAY_SEC
        consecutive_failures = 0
        while (
            not self._is_closing()
            and self._shared_workers.get(digest) is worker
            and worker.slots
        ):
            permit: RestartPermit | None = None
            permit = await self.restart_coordinator.acquire(
                f"shared:{digest}", is_restart=consecutive_failures > 0
            )
            if self._is_closing():
                await permit.abandon()
                return
            started_at = asyncio.get_running_loop().time()
            try:
                for runtime in worker.slots.values():
                    runtime.state = "starting"
                    runtime.error_code = None
                    runtime.error_message = None
                    runtime.ready_event.clear()
                worker.transport_registered_event.clear()
                worker.ready_event.clear()
                await self._run_shared_worker_attempt(worker, permit)
            except asyncio.CancelledError:
                if permit is not None:
                    await permit.abandon()
                raise
            except Exception as exc:
                self.ops_metrics.shared_launch_failures_total += 1
                self._record_shared_worker_failure(worker, exc)
                logger.exception("Shared plugin worker failed: %s", digest)
            if (
                self._is_closing()
                or self._shared_workers.get(digest) is not worker
                or not worker.slots
            ):
                if permit is not None:
                    await permit.abandon()
                return
            uptime = asyncio.get_running_loop().time() - started_at
            await self._record_worker_failure(permit, shared=True)
            if self._is_closing():
                return
            if uptime >= _PLUGIN_STABLE_WINDOW_SEC:
                delay = _PLUGIN_RESTART_INITIAL_DELAY_SEC
                consecutive_failures = 0
            consecutive_failures += 1
            worker.ready_event.clear()
            restart_delay = delay * random.uniform(0.8, 1.2)
            with self.ops_metrics.restart_backoff(restart_delay, shared=True):
                await asyncio.sleep(restart_delay)
            delay = _next_restart_delay(delay, consecutive_failures)

    async def _watch_worker(self, runtime):
        monitor = WorkerWatchdog()
        runtime.watchdog = monitor

        async def probe():
            handler = runtime.plugin_handler
            if handler is None:
                raise ConnectionError("worker transport unavailable")
            if isinstance(runtime, SharedPluginWorkerRuntime):
                binding = next(iter(runtime.slots), None)
                if binding is None:
                    return
            else:
                binding = runtime.binding
            await handler.call_action(
                CommonAction.PING, {}, timeout=10, action_context=binding
            )

        try:
            await monitor.watch(probe)
        except TimeoutError:
            runtime.watchdog_restarts += 1
            runtime.last_watchdog_restart_at = time.time()
            raise

    async def _run_shared_worker_attempt(
        self,
        worker: SharedPluginWorkerRuntime,
        permit: RestartPermit,
    ) -> None:
        """Run one digest worker with bounded transport registration."""

        worker.transport_registered_event.clear()
        worker.ready_event.clear()
        worker_task = asyncio.create_task(self._launch_shared_worker(worker))
        ready_task = asyncio.create_task(worker.transport_registered_event.wait())
        try:
            done, _ = await asyncio.wait(
                {worker_task, ready_task},
                timeout=_SHARED_TRANSPORT_READY_TIMEOUT_SEC,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if ready_task not in done:
                if worker_task in done:
                    if worker_task.cancelled():
                        raise RuntimeError(
                            "Shared worker cancelled before registration"
                        )
                    await worker_task
                    raise RuntimeError(
                        "Shared plugin worker exited before registration"
                    )
                self.ops_metrics.shared_transport_timeouts_total += 1
                raise TimeoutError(
                    "Shared plugin worker did not register within "
                    f"{_SHARED_TRANSPORT_READY_TIMEOUT_SEC:.0f} seconds"
                )

            permit.mark_ready()
            # Enter the cleanup scope before yielding control. Cancelling a
            # newly scheduled supervisor before its first step leaks the worker.
            await supervise_liveness(
                worker_task,
                self._watch_worker(worker),
                stability=(_PLUGIN_STABLE_WINDOW_SEC, permit.mark_stable)
                if permit.is_half_open_probe
                else None,
            )
            if worker.slots:
                raise RuntimeError("Shared plugin worker exited")
        finally:
            await cancel_and_join(ready_task, worker_task)

    @staticmethod
    def _record_shared_worker_failure(
        worker: SharedPluginWorkerRuntime,
        exc: BaseException,
    ) -> None:
        for runtime in worker.slots.values():
            runtime.ready_event.clear()
            runtime.state = "failed"
            runtime.error_code = "worker_launch_failed"
            runtime.error_message = str(exc) or type(exc).__name__

    @staticmethod
    def _refresh_shared_worker_ready(worker: SharedPluginWorkerRuntime) -> None:
        if worker.plugin_handler is not None and any(
            runtime.state == "running"
            and runtime.plugin_container is not None
            and runtime.ready_event.is_set()
            for runtime in worker.slots.values()
        ):
            worker.ready_event.set()
        else:
            worker.ready_event.clear()

    def _schedule_shared_slot_attach(
        self,
        runtime: PluginInstallationRuntime,
    ) -> asyncio.Task[None] | None:
        worker = runtime.shared_worker
        handler = worker.plugin_handler if worker else None
        if handler is None or worker is None:
            return None
        existing = worker.attach_tasks.get(runtime.binding)
        if existing is not None and not existing.done():
            return existing
        if runtime.plugin_container is not None:
            self._binding_by_container_id.pop(id(runtime.plugin_container), None)
        runtime.plugin_container = None
        runtime.state = "starting"
        runtime.error_code = None
        runtime.error_message = None
        runtime.ready_event.clear()
        self._refresh_shared_worker_ready(worker)
        task = asyncio.create_task(self._initialize_shared_slot(runtime, handler))
        worker.attach_tasks[runtime.binding] = task
        self.plugin_run_tasks.append(task)
        self.ops_metrics.shared_slot_attach_total += 1

        def attach_done(completed: asyncio.Task[None]) -> None:
            owns_attach = worker.attach_tasks.get(runtime.binding) is completed
            if owns_attach:
                worker.attach_tasks.pop(runtime.binding, None)
            with contextlib.suppress(ValueError):
                self.plugin_run_tasks.remove(completed)
            current = (
                owns_attach
                and runtime.shared_worker is worker
                and worker.plugin_handler is handler
                and worker.slots.get(runtime.binding) is runtime
                and self.context.is_current_installation_binding(runtime.binding)
            )
            exc: BaseException | None
            if completed.cancelled():
                # A cancelled settings or slot RPC can end an otherwise live
                # attach. No further registration will advance it from starting.
                if not current or not runtime.enabled or self._is_closing():
                    return
                exc = RuntimeError("Shared plugin slot initialization cancelled")
            else:
                exc = completed.exception()
            if exc is not None:
                if current:
                    if runtime.plugin_container is not None:
                        self._binding_by_container_id.pop(
                            id(runtime.plugin_container),
                            None,
                        )
                    runtime.plugin_container = None
                    runtime.ready_event.clear()
                    runtime.state = "failed"
                    runtime.error_code = "slot_attach_failed"
                    runtime.error_message = str(exc) or type(exc).__name__
                self.ops_metrics.shared_slot_attach_failures_total += 1
                logger.error(
                    "Shared plugin slot attach failed: %s",
                    runtime.binding.installation_uuid,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
            self._refresh_shared_worker_ready(worker)

        task.add_done_callback(attach_done)
        return task

    async def _initialize_shared_slot(
        self,
        runtime: PluginInstallationRuntime,
        handler: runtime_plugin_handler_cls.PluginConnectionHandler,
    ) -> None:
        worker = runtime.shared_worker
        if worker is None:
            return
        try:
            async with worker.lifecycle_lock:
                await asyncio.wait_for(
                    self._initialize_shared_slot_locked(
                        runtime,
                        handler,
                        worker,
                    ),
                    timeout=_SHARED_SLOT_ATTACH_TIMEOUT_SEC,
                )
        except TimeoutError as exc:
            self.ops_metrics.shared_slot_attach_timeouts_total += 1
            raise TimeoutError(
                "Shared plugin slot did not initialize within "
                f"{_SHARED_SLOT_ATTACH_TIMEOUT_SEC:.0f} seconds"
            ) from exc

    async def _initialize_shared_slot_locked(
        self,
        runtime: PluginInstallationRuntime,
        handler: runtime_plugin_handler_cls.PluginConnectionHandler,
        worker: SharedPluginWorkerRuntime,
    ) -> None:
        def current() -> bool:
            return (
                worker is not None
                and runtime.shared_worker is worker
                and worker.plugin_handler is handler
                and worker.slots.get(runtime.binding) is runtime
                and self.context.is_current_installation_binding(runtime.binding)
            )

        if not current():
            return
        plugin_settings = await self.context.control_handler.call_action(
            RuntimeToLangBotAction.GET_PLUGIN_SETTINGS,
            {
                "plugin_author": runtime.artifact.plugin_author,
                "plugin_name": runtime.artifact.plugin_name,
            },
            action_context=runtime.binding,
        )
        if not current():
            return
        installation_uuid = plugin_settings.get("installation_uuid")
        if (
            installation_uuid is not None
            and installation_uuid != runtime.binding.installation_uuid
        ):
            raise ValueError("LangBot plugin settings do not match shared slot binding")
        await handler.initialize_plugin_slot(
            runtime.binding,
            plugin_settings,
            timeout=None,
        )
        # The worker now owns a slot. A failed or cancelled lookup must roll
        # it back before this lock allows another attach for the same binding.
        published = False
        try:
            if not current():
                return
            container_data = await handler.get_plugin_slot_container(runtime.binding)
            if not current():
                return
            self._publish_shared_slot(runtime, handler, container_data)
            published = True
        finally:
            if not published:
                try:
                    # A cancelled cleanup RPC must not mask the original
                    # lookup error. Caller cancellation still propagates.
                    (result,) = await asyncio.gather(
                        asyncio.wait_for(
                            handler.detach_plugin_slot(runtime.binding),
                            timeout=_PLUGIN_WORKER_STOP_TIMEOUT_SEC,
                        ),
                        return_exceptions=True,
                    )
                    if isinstance(result, BaseException):
                        logger.warning("Shared slot rollback failed: %r", result)
                except Exception:
                    logger.warning(
                        "Failed to roll back shared plugin slot", exc_info=True
                    )

    def _publish_shared_slot(
        self,
        runtime: PluginInstallationRuntime,
        handler: runtime_plugin_handler_cls.PluginConnectionHandler,
        container_data: dict[str, typing.Any],
    ) -> None:
        plugin_container = runtime_plugin_container.PluginContainer.from_dict(
            container_data.get("plugin_container", container_data)
        )
        plugin_container.enabled = bool(container_data.get("enabled", True))
        plugin_container.priority = int(container_data.get("priority", 0))
        plugin_container.plugin_config = dict(container_data.get("plugin_config", {}))
        self._prepare_components(plugin_container)
        if (
            plugin_container.status
            is not runtime_plugin_container.RuntimeContainerStatus.INITIALIZED
        ):
            raise ValueError("Shared plugin slot did not initialize")
        if (
            plugin_container.manifest.metadata.author != runtime.artifact.plugin_author
            or plugin_container.manifest.metadata.name != runtime.artifact.plugin_name
        ):
            raise ValueError("Shared plugin slot changed its manifest identity")
        plugin_container._runtime_plugin_handler = handler
        # Slots added after registration use the same handler as initial slots.
        runtime.plugin_handler = handler
        runtime.plugin_container = plugin_container
        if runtime.log_buffer is None:
            runtime.log_buffer = runtime_plugin_handler_cls.PluginLogBuffer()
        self._binding_by_container_id[id(plugin_container)] = runtime.binding
        runtime.state = "running"
        runtime.error_code = None
        runtime.error_message = None
        runtime.ready_event.set()
        self.ops_metrics.shared_slot_attach_success_total += 1

    async def _detach_shared_worker_slot(
        self,
        runtime: PluginInstallationRuntime,
    ) -> None:
        worker = runtime.shared_worker
        if worker is None:
            return
        async with worker.lifecycle_lock:
            if len(worker.slots) == 1 and runtime.binding in worker.slots:
                worker.draining = True
                worker.registration_generation += 1
            handler = worker.plugin_handler
            if handler is not None:
                handler.cancel_inflight_messages_for_context(runtime.binding)
                with contextlib.suppress(Exception):
                    await _await_worker_cleanup(
                        handler.detach_plugin_slot(runtime.binding)
                    )
            worker.slots.pop(runtime.binding, None)
            self.ops_metrics.shared_slot_detach_total += 1
            if handler is not None:
                handler.set_shared_pool_bindings(worker.artifact.digest, worker.slots)
            runtime.shared_worker = None
            self._clear_installation_transport(runtime)
            # A new binding can join the digest while the last slot's detach
            # RPC is in flight. The original handler remains in service.
            if worker.slots:
                worker.draining = False
            self._refresh_shared_worker_ready(worker)
            empty = not worker.slots
            if empty:
                await self._stop_shared_worker(worker)
                if worker.slots:
                    worker.draining = False
                    self._schedule_shared_worker(worker)
                else:
                    current = self._shared_workers.get(worker.artifact.digest)
                    if current is worker:
                        self._shared_workers.pop(worker.artifact.digest, None)

    async def _stop_shared_worker(self, worker: SharedPluginWorkerRuntime) -> None:
        self.ops_metrics.shared_stops_total += 1
        handler = worker.plugin_handler
        if handler is not None:
            handler.cancel_inflight_messages()
            self._mark_connection_expecting_eof(handler.conn)
            with contextlib.suppress(Exception):
                await _await_worker_cleanup(handler.shutdown_plugin())
            with contextlib.suppress(Exception):
                await _await_worker_cleanup(handler.close())
            if handler in self.plugin_handlers:
                self.plugin_handlers.remove(handler)
            worker.plugin_handler = None
        worker.transport_registered_event.clear()
        worker.ready_event.clear()
        task = worker.launch_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        worker.launch_task = None
        controller = worker.controller
        if controller is not None:
            close = getattr(controller, "close", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    await _await_worker_cleanup(close())
            if worker.controller is controller:
                worker.controller = None
        if not worker.slots:
            await self.restart_coordinator.retire(f"shared:{worker.artifact.digest}")
            transfer_root = (
                self.artifact_store.base_path
                / "shared-transfers"
                / worker.artifact.digest
            )
            try:
                await bounded_executor.run_blocking_cleanup(
                    shutil.rmtree,
                    transfer_root,
                    True,
                )
            except OSError as exc:
                logger.warning(
                    "Failed to clean shared worker transfers %s: %s",
                    worker.artifact.digest,
                    exc,
                )

    def _schedule_installation_worker(
        self,
        runtime: PluginInstallationRuntime,
    ) -> None:
        if runtime.launch_task is not None and not runtime.launch_task.done():
            return
        runtime.launch_task = asyncio.create_task(
            self._supervise_plugin_installation(runtime)
        )
        self.plugin_run_tasks.append(runtime.launch_task)
        runtime.launch_task.add_done_callback(
            lambda completed, owned_runtime=runtime: (
                self._installation_supervisor_done(owned_runtime, completed)
            )
        )

    def _installation_supervisor_done(
        self,
        runtime: PluginInstallationRuntime,
        task: asyncio.Task[None],
    ) -> None:
        if runtime.launch_task is task:
            runtime.launch_task = None
        with contextlib.suppress(ValueError):
            self.plugin_run_tasks.remove(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Plugin installation supervisor failed for %s",
                runtime.binding.installation_uuid,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    async def _supervise_plugin_installation(
        self,
        runtime: PluginInstallationRuntime,
    ) -> None:
        """Restart one tenant worker behind the Runtime-wide storm gate."""

        binding = runtime.binding
        delay = _PLUGIN_RESTART_INITIAL_DELAY_SEC
        consecutive_failures = 0
        while (
            not self._is_closing()
            and runtime.enabled
            and self._installations.get(binding) is runtime
            and self.context.is_current_installation_binding(binding)
        ):
            permit: RestartPermit | None = None
            permit = await self.restart_coordinator.acquire(
                binding.installation_uuid, is_restart=consecutive_failures > 0
            )
            if self._is_closing():
                await permit.abandon()
                return
            started_at = asyncio.get_running_loop().time()
            try:
                runtime.state = "starting"
                runtime.error_code = None
                runtime.error_message = None
                await self._run_installation_worker_attempt(runtime, permit)
            except asyncio.CancelledError:
                if permit is not None:
                    await permit.abandon()
                raise
            except Exception:
                logger.exception(
                    "Plugin installation worker failed: %s",
                    binding.installation_uuid,
                )
            finally:
                if runtime.launch_task is asyncio.current_task():
                    runtime.ready_event.clear()

            if (
                self._is_closing()
                or not runtime.enabled
                or self._installations.get(binding) is not runtime
                or not self.context.is_current_installation_binding(binding)
            ):
                if permit is not None:
                    await permit.abandon()
                return

            uptime = asyncio.get_running_loop().time() - started_at
            await self._record_worker_failure(permit, shared=False)
            if self._is_closing():
                return
            if uptime >= _PLUGIN_STABLE_WINDOW_SEC:
                delay = _PLUGIN_RESTART_INITIAL_DELAY_SEC
                consecutive_failures = 0
            consecutive_failures += 1
            restart_delay = delay * random.uniform(0.8, 1.2)
            logger.warning(
                "Plugin installation worker exited unexpectedly; restarting %s "
                "in %.1fs",
                binding.installation_uuid,
                restart_delay,
            )
            with self.ops_metrics.restart_backoff(restart_delay, shared=False):
                await asyncio.sleep(restart_delay)
            delay = _next_restart_delay(delay, consecutive_failures)

    async def _run_installation_worker_attempt(
        self,
        runtime: PluginInstallationRuntime,
        permit: RestartPermit | None,
    ) -> None:
        """Run one worker, enforcing readiness and half-open stability."""

        runtime.ready_event.clear()
        worker_task = asyncio.create_task(
            self.launch_plugin_installation(runtime.binding)
        )
        ready_task = asyncio.create_task(runtime.ready_event.wait())
        try:
            done, _ = await asyncio.wait(
                {worker_task, ready_task},
                timeout=_PLUGIN_READY_TIMEOUT_SEC,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if ready_task in done:
                if permit is not None:
                    permit.mark_ready()
                runtime.state = "running"
                runtime.error_code = None
                runtime.error_message = None
                try:
                    await supervise_liveness(
                        worker_task,
                        self._watch_worker(runtime),
                        stability=(_PLUGIN_STABLE_WINDOW_SEC, permit.mark_stable)
                        if permit is not None and permit.is_half_open_probe
                        else None,
                    )
                except Exception as exc:
                    self._record_installation_launch_failure(runtime, exc)
                    raise
                if runtime.enabled:
                    self._record_installation_launch_failure(
                        runtime,
                        RuntimeError("Plugin installation worker exited"),
                    )
                return

            if worker_task in done:
                try:
                    if worker_task.cancelled():
                        raise RuntimeError("Plugin worker cancelled before ready")
                    await worker_task
                except Exception as exc:
                    self._record_installation_launch_failure(runtime, exc)
                    raise
                self._record_installation_launch_failure(
                    runtime,
                    RuntimeError("Plugin installation worker exited before ready"),
                )
                return

            timeout_error = TimeoutError(
                "Plugin installation worker did not become ready within "
                f"{_PLUGIN_READY_TIMEOUT_SEC:.0f} seconds"
            )
            self._record_installation_launch_failure(runtime, timeout_error)
            raise timeout_error
        finally:
            await cancel_and_join(ready_task, worker_task)

    @staticmethod
    def _record_installation_launch_failure(
        runtime: PluginInstallationRuntime,
        exc: BaseException,
    ) -> None:
        runtime.state = "failed"
        runtime.error_code = "worker_launch_failed"
        runtime.error_message = str(exc) or type(exc).__name__

    async def _launch_shared_worker(
        self,
        worker: SharedPluginWorkerRuntime,
    ) -> None:
        if not worker.slots:
            return
        active_bindings = tuple(worker.slots)
        for candidate in active_bindings:
            if not self.context.is_current_installation_binding(candidate):
                raise ValueError("Shared plugin slot binding is no longer current")

        representative = next(iter(worker.slots.values()))
        worker.registration_generation += 1
        launch_generation = worker.registration_generation
        worker.draining = False
        capability = self._issue_registration_capability(
            plugin_author=worker.artifact.plugin_author,
            plugin_name=worker.artifact.plugin_name,
            plugin_path=str(worker.artifact.code_path),
            binding=representative.binding,
            shared_pool_digest=worker.artifact.digest,
        )
        try:
            controller = self.worker_launcher.create_shared_pool_controller(
                PluginWorkerLaunchSpec(
                    binding=representative.binding,
                    artifact=worker.artifact,
                    paths=worker.paths,
                    registration_capability=capability,
                    dependency_environment=worker.dependency_environment,
                )
            )
            self._active_worker_controllers.add(controller)
            self.ops_metrics.shared_processes_started_total += 1
            worker.controller = controller

            async def new_plugin_connection_callback(connection: Connection):
                if (
                    self._is_closing()
                    or worker.draining
                    or worker.registration_generation != launch_generation
                    or not worker.slots
                    or self._shared_workers.get(worker.artifact.digest) is not worker
                    or worker.pending_plugin_handler is not None
                    or worker.plugin_handler is not None
                ):
                    await connection.close()
                    return
                shared_transfer_root = (
                    self.artifact_store.base_path
                    / "shared-transfers"
                    / worker.artifact.digest
                )
                for binding in worker.slots:
                    (shared_transfer_root / binding.installation_uuid).mkdir(
                        parents=True,
                        exist_ok=True,
                        mode=0o700,
                    )
                plugin_handler = runtime_plugin_handler_cls.PluginConnectionHandler(
                    connection,
                    self.context,
                    stdio_process=getattr(controller, "process", None),
                    file_storage_dir=str(
                        self.artifact_store.base_path
                        / "shared-transfers"
                        / worker.artifact.digest
                    ),
                    max_file_bytes=(
                        self.context.worker_policy.max_file_size_mb * 1024 * 1024
                    ),
                    certified_shared_stdio=True,
                    log_plugin=f"{worker.artifact.plugin_author}/{worker.artifact.plugin_name}",
                )
                plugin_handler.shared_registration_generation = launch_generation
                worker.pending_plugin_handler = plugin_handler
                self.plugin_handlers.append(plugin_handler)
                try:
                    await plugin_handler.run()
                finally:
                    await self.remove_plugin_handler(plugin_handler)

            try:
                await controller.run(new_plugin_connection_callback)
            finally:
                self._active_worker_controllers.discard(controller)
                close = getattr(controller, "close", None)
                if (
                    not self._is_closing()
                    and worker.slots
                    and not worker.draining
                    and not isinstance(sys.exc_info()[1], asyncio.CancelledError)
                ):
                    self.ops_metrics.record_worker_exit(
                        getattr(controller, "oom_killed", False)
                    )
                if close is not None:
                    with contextlib.suppress(Exception):
                        await close()
                if worker.controller is controller:
                    worker.controller = None
        finally:
            self._revoke_registration_capability(capability)

    async def launch_plugin_installation(
        self,
        binding: InstallationBinding,
    ) -> None:
        runtime = self._installations.get(binding)
        if runtime is None or not runtime.enabled:
            return
        if runtime.execution_mode is PluginExecutionMode.SHARED_CERTIFIED:
            worker = runtime.shared_worker
            if worker is not None:
                await self._launch_shared_worker(worker)
            return
        if not self.context.is_current_installation_binding(binding):
            raise ValueError("Plugin installation binding is no longer current")
        if runtime.dependency_environment is None:
            raise ValueError(
                "Plugin installation dependency environment is unavailable"
            )

        capability = self._issue_registration_capability(
            plugin_author=runtime.artifact.plugin_author,
            plugin_name=runtime.artifact.plugin_name,
            plugin_path=str(runtime.artifact.code_path),
            binding=binding,
        )
        try:
            controller = self.worker_launcher.create_controller(
                PluginWorkerLaunchSpec(
                    binding=binding,
                    artifact=runtime.artifact,
                    paths=runtime.paths,
                    registration_capability=capability,
                    dependency_environment=runtime.dependency_environment,
                    runtime_ws_url=(
                        f"ws://localhost:{self.context.ws_debug_port}/plugin/ws"
                    ),
                )
            )
            self._active_worker_controllers.add(controller)

            async def new_plugin_connection_callback(connection: Connection):
                if (
                    self._is_closing()
                    or not self.context.is_current_installation_binding(binding)
                ):
                    await connection.close()
                    return
                plugin_handler = runtime_plugin_handler_cls.PluginConnectionHandler(
                    connection,
                    self.context,
                    stdio_process=getattr(controller, "process", None),
                    file_storage_dir=str(runtime.paths.root_path / "rpc-transfer"),
                    log_plugin=f"{runtime.artifact.plugin_author}/{runtime.artifact.plugin_name}",
                    max_file_bytes=(
                        self.context.worker_policy.max_file_size_mb * 1024 * 1024
                    ),
                )
                runtime.plugin_handler = plugin_handler
                await self.add_plugin_handler(plugin_handler)

            try:
                await controller.run(new_plugin_connection_callback)
            finally:
                self._active_worker_controllers.discard(controller)
                if (
                    not self._is_closing()
                    and runtime.enabled
                    and self.context.is_current_installation_binding(binding)
                    and not isinstance(sys.exc_info()[1], asyncio.CancelledError)
                ):
                    self.ops_metrics.record_worker_exit(
                        getattr(controller, "oom_killed", False)
                    )
        except asyncio.CancelledError:
            logger.info(
                "plugin installation worker cancelled: %s",
                binding.installation_uuid,
            )
            raise
        finally:
            self._revoke_registration_capability(capability)

    async def _remove_installation_runtime(self, binding: InstallationBinding) -> None:
        runtime = self._installations.get(binding)
        await self._revoke_installation_runtime(binding)
        if runtime is None:
            return
        environment = runtime.dependency_environment
        paths = set()
        if environment is not None and not any(
            current.dependency_environment is not None
            and current.dependency_environment.root_path == environment.root_path
            for current in self._installations.values()
        ):
            paths.add(environment.root_path)
        artifact = runtime.artifact
        if self.worker_launcher.runtime_profile == "oss_dev" and not any(
            current.artifact.plugin_author == artifact.plugin_author
            and current.artifact.plugin_name == artifact.plugin_name
            for current in self._installations.values()
        ):
            paths.update(self.dependency_environment_store.release_paths(artifact))

        # Detach before yielding so a concurrent apply never sees a retiring tree.
        retired = []
        for path in paths:
            if path.is_dir():
                retired.append(
                    path.rename(path.with_name(f".retired-{uuid.uuid4().hex}"))
                )

        def clean():
            for path in (runtime.paths.jail_root_path, runtime.paths.tmp_path):
                if path.exists():
                    shutil.rmtree(path)
            for path in retired:
                for directory, _, _ in os.walk(path):
                    os.chmod(directory, 0o700)
                shutil.rmtree(path)

        await self._run_artifact_store_operation(clean)

    async def _revoke_installation_runtime(
        self,
        binding: InstallationBinding,
    ) -> None:
        pending = self._revoke_registration_capabilities_for_binding(binding)
        runtime = self._installations.get(binding)
        if runtime is None:
            return
        await self._stop_installation_worker(runtime, registration_revoked=pending)
        if self._installations.get(binding) is runtime:
            self._installations.pop(binding, None)

    async def _stop_installation_worker(
        self,
        runtime: PluginInstallationRuntime,
        *,
        registration_revoked: bool = False,
    ) -> None:
        if runtime.shared_worker is not None:
            await self._detach_shared_worker_slot(runtime)
            runtime.launch_task = None
            return
        handler = runtime.plugin_handler
        if handler is not None:
            handler.cancel_inflight_messages()
            self._mark_connection_expecting_eof(handler.conn)
            process = handler.stdio_process
            try:
                if registration_revoked and process is not None:
                    # An unregistered child sends REGISTER_PLUGIN before it can
                    # acknowledge SHUTDOWN. Stop it before yielding to that RPC.
                    if process.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            process.terminate()
                else:
                    await _await_worker_cleanup(handler.shutdown_plugin())
            except Exception as exc:
                logger.warning("Failed to notify revoked plugin worker: %s", exc)
            close = getattr(handler, "close", None)
            try:
                if close is not None:
                    await _await_worker_cleanup(close())
                else:
                    await _await_worker_cleanup(handler.conn.close())
            except Exception as exc:
                logger.warning("Failed to close revoked plugin worker: %s", exc)
            finally:
                if handler in self.plugin_handlers:
                    self.plugin_handlers.remove(handler)
                runtime.plugin_handler = None
            if process is not None and process.returncode is None:
                try:
                    stopped = await stdio_client_controller.stop_process(process)
                except Exception as exc:
                    logger.error("Failed to stop revoked plugin worker: %s", exc)
                else:
                    if not stopped:
                        logger.error(
                            "Plugin worker process did not exit after SIGKILL: %s",
                            runtime.binding.installation_uuid,
                        )
        runtime.plugin_handler = None
        if runtime.plugin_container is not None:
            self._binding_by_container_id.pop(id(runtime.plugin_container), None)
            runtime.plugin_container = None

        task = runtime.launch_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            done, _ = await asyncio.wait(
                {task},
                timeout=_PLUGIN_WORKER_STOP_TIMEOUT_SEC,
            )
            if task in done:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            else:
                logger.error(
                    "Plugin installation supervisor did not stop within %.1f seconds: %s",
                    _PLUGIN_WORKER_STOP_TIMEOUT_SEC,
                    runtime.binding.installation_uuid,
                )
        if runtime.launch_task is task:
            runtime.ready_event.clear()
            runtime.launch_task = None
        # The completion callback may already have cleared the task reference.
        if runtime.launch_task is None and (task is None or task.done()):
            await self.restart_coordinator.retire(runtime.binding.installation_uuid)

    async def add_plugin_handler(
        self,
        handler: runtime_plugin_handler_cls.PluginConnectionHandler,
    ):
        self.plugin_handlers.append(handler)
        try:
            await handler.run()
        finally:
            await self.remove_plugin_handler(handler)

    def _clear_installation_transport(self, runtime: PluginInstallationRuntime) -> None:
        if runtime.plugin_container is not None:
            self._binding_by_container_id.pop(id(runtime.plugin_container), None)
        runtime.plugin_container = None
        runtime.plugin_handler = None
        runtime.ready_event.clear()

    def _installation_disconnected(self, runtime: PluginInstallationRuntime) -> None:
        self._clear_installation_transport(runtime)
        # The controller can take time to exit after the transport closes.
        if (
            runtime.enabled
            and runtime.state == "running"
            and not self._is_closing()
            and self.context.is_current_installation_binding(runtime.binding)
        ):
            self._record_installation_launch_failure(
                runtime, RuntimeError("Plugin worker disconnected")
            )

    async def remove_plugin_handler(
        self,
        handler: runtime_plugin_handler_cls.PluginConnectionHandler,
    ):
        if handler in self.plugin_handlers:
            self.plugin_handlers.remove(handler)
        for worker in self._shared_workers.values():
            if worker.pending_plugin_handler is handler:
                worker.pending_plugin_handler = None
                return
            if worker.plugin_handler is handler:
                async with worker.lifecycle_lock:
                    if worker.plugin_handler is not handler:
                        continue
                    worker.plugin_handler = None
                    worker.transport_registered_event.clear()
                    worker.ready_event.clear()
                    for runtime in worker.slots.values():
                        self._installation_disconnected(runtime)
                return
        for runtime in self._installations.values():
            if runtime.plugin_handler is handler:
                self._installation_disconnected(runtime)
                return
        for plugin_container in list(self.plugins):
            if plugin_container._runtime_plugin_handler is handler:
                self.plugins.remove(plugin_container)
                return

    async def install_plugin_from_file(
        self, plugin_file: bytes
    ) -> tuple[str, str, str, str]:
        """Validate and extract a package into an isolated staging directory."""
        staging_root = pathlib.Path("data") / ".plugin-staging"

        def extract_verified() -> tuple[pathlib.Path, str, str, str]:
            staging_root.mkdir(parents=True, exist_ok=True)
            pending_path = pathlib.Path(
                tempfile.mkdtemp(prefix=".pending-", dir=staging_root)
            )
            try:
                PluginArtifactStore._extract_verified_zip(plugin_file, pending_path)
                plugin_author, plugin_name, plugin_version = (
                    PluginArtifactStore._read_manifest(pending_path)
                )
                return (
                    pending_path,
                    plugin_author,
                    plugin_name,
                    plugin_version,
                )
            except Exception:
                shutil.rmtree(pending_path, ignore_errors=True)
                raise

        pending_path, plugin_author, plugin_name, plugin_version = extract_verified()
        staging_path: pathlib.Path | None = None
        try:
            self._validate_install_target(plugin_author, plugin_name, plugin_version)
            staging_path = staging_root / (
                f"{plugin_author}__{plugin_name}-{uuid.uuid4().hex}"
            )
            os.replace(pending_path, staging_path)
        except BaseException:
            shutil.rmtree(pending_path, ignore_errors=True)
            if staging_path is not None:
                shutil.rmtree(staging_path, ignore_errors=True)
            raise
        return staging_path.as_posix(), plugin_author, plugin_name, plugin_version

    def _validate_install_target(
        self, plugin_author: str, plugin_name: str, plugin_version: str
    ) -> None:
        """Reject a conflicting installed generation for the same plugin."""
        for plugin in self.plugins:
            if (
                plugin.manifest.metadata.author == plugin_author
                and plugin.manifest.metadata.name == plugin_name
            ):
                if plugin.manifest.metadata.version == plugin_version:
                    raise ValueError(
                        f"Plugin {plugin_author}/{plugin_name}:{plugin_version} already exists"
                    )
                elif plugin.debug:
                    raise ValueError(
                        f"Plugin {plugin_author}/{plugin_name}:{plugin_version} already exists, and it is a debugging plugin"
                    )

    def _get_plugin_operation_lock(
        self, plugin_author: str, plugin_name: str
    ) -> asyncio.Lock:
        key = f"{plugin_author}/{plugin_name}"
        lock = self._plugin_operation_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._plugin_operation_locks[key] = lock
        return lock

    def _forget_plugin_operation_lock(
        self,
        plugin_author: str,
        plugin_name: str,
        lock: asyncio.Lock,
    ) -> None:
        key = f"{plugin_author}/{plugin_name}"
        waiters = getattr(lock, "_waiters", None) or ()
        if (
            not lock.locked()
            and not any(not waiter.done() for waiter in waiters)
            and self._plugin_operation_locks.get(key) is lock
        ):
            self._plugin_operation_locks.pop(key, None)

    async def install_plugin_from_marketplace(
        self, plugin_author: str, plugin_name: str, plugin_version: str
    ) -> tuple[str, str, str, str]:
        # download plugin zip file from marketplace
        plugin_zip_file = await marketplace_helper.download_plugin(
            plugin_author, plugin_name, plugin_version
        )
        return await self.install_plugin_from_file(plugin_zip_file)

    async def _activate_staged_plugin(
        self, staging_path: str, plugin_author: str, plugin_name: str
    ) -> str | None:
        """Atomically replace plugin files after stopping the old generation."""
        target_path = self.get_plugin_path(plugin_author, plugin_name)
        self._desired_plugin_paths.discard(target_path)
        await self.stop_plugin_supervisor(target_path)
        old_plugin = self.find_plugin(plugin_author, plugin_name)
        if old_plugin is not None:
            await self.shutdown_plugin(old_plugin)

        def activate_files() -> str | None:
            backup_path: str | None = None
            try:
                if os.path.isdir(target_path):
                    backup_path = os.path.join(
                        "data",
                        ".plugin-backups",
                        f"{plugin_author}__{plugin_name}-{uuid.uuid4().hex}",
                    )
                    os.makedirs(os.path.dirname(backup_path), exist_ok=True)
                    os.replace(target_path, backup_path)
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                os.replace(staging_path, target_path)
            except Exception:
                if backup_path is not None and os.path.isdir(backup_path):
                    os.replace(backup_path, target_path)
                raise
            return backup_path

        try:
            return activate_files()
        except Exception:
            target_exists = os.path.isdir(target_path)
            if target_exists and not self._shutting_down:
                self.start_plugin_supervisor(target_path)
            raise

    async def _wait_for_plugin_ready(
        self, plugin_author: str, plugin_name: str, timeout: float
    ) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            plugin = self.find_plugin(plugin_author, plugin_name)
            if (
                plugin is not None
                and plugin.status
                == runtime_plugin_container.RuntimeContainerStatus.INITIALIZED
            ):
                return
            await asyncio.sleep(0.1)
        raise RuntimeError(
            f"Plugin {plugin_author}/{plugin_name} did not become ready within {timeout:.0f}s"
        )

    async def _rollback_plugin_activation(
        self,
        plugin_author: str,
        plugin_name: str,
        backup_path: str | None,
    ) -> None:
        target_path = self.get_plugin_path(plugin_author, plugin_name)
        self._desired_plugin_paths.discard(target_path)
        current = self.find_plugin(plugin_author, plugin_name)
        if current is not None:
            await self.shutdown_plugin(current)
        await self.stop_plugin_supervisor(target_path)
        await bounded_executor.run_blocking_cleanup(
            shutil.rmtree,
            target_path,
            True,
        )
        restore_backup = backup_path is not None and os.path.isdir(backup_path)
        if restore_backup:
            await bounded_executor.run_blocking_atomic(
                os.replace,
                backup_path,
                target_path,
            )
            self.start_plugin_supervisor(target_path)

    async def install_plugin(
        self, source: PluginInstallSource, install_info: dict[str, typing.Any]
    ) -> AsyncGenerator[dict[str, typing.Any], None]:
        yield {"current_action": "downloading plugin package"}

        if source == PluginInstallSource.LOCAL:
            # decode file
            plugin_file = install_info["plugin_file"]
            (
                plugin_path,
                plugin_author,
                plugin_name,
                plugin_version,
            ) = await self.install_plugin_from_file(plugin_file)
            del install_info["plugin_file"]
        elif source == PluginInstallSource.MARKETPLACE:
            # Stream download with progress
            plugin_file_data = None
            async for progress in marketplace_helper.download_plugin_streaming(
                install_info["plugin_author"],
                install_info["plugin_name"],
                install_info["plugin_version"],
            ):
                if progress["done"]:
                    plugin_file_data = progress["data"]
                else:
                    yield {
                        "current_action": "downloading plugin package",
                        "metadata": {
                            "download_current": progress["downloaded"],
                            "download_total": progress["total"],
                            "download_speed": progress["speed"],
                        },
                    }

            (
                plugin_path,
                plugin_author,
                plugin_name,
                plugin_version,
            ) = await self.install_plugin_from_file(plugin_file_data)
        elif source == PluginInstallSource.GITHUB:
            plugin_file = install_info["plugin_file"]
            (
                plugin_path,
                plugin_author,
                plugin_name,
                plugin_version,
            ) = await self.install_plugin_from_file(plugin_file)
            del install_info["plugin_file"]
        else:
            raise ValueError(f"Invalid source: {source}")

        operation_lock = self._get_plugin_operation_lock(plugin_author, plugin_name)
        lock_acquired = False
        backup_path: str | None = None
        activated = False
        try:
            await operation_lock.acquire()
            lock_acquired = True
            self._validate_install_target(plugin_author, plugin_name, plugin_version)
            logger.info("installing isolated plugin dependencies")
            yield {"current_action": "installing dependencies"}
            requirements_file = os.path.join(plugin_path, "requirements.txt")
            if os.path.exists(requirements_file):
                deps = pkgmgr_helper.parse_requirements(requirements_file)
                python_path = await pkgmgr_helper.ensure_plugin_environment(plugin_path)
                total_downloaded = 0
                started_at = time.time()
                failures: dict[str, str] = {}
                for index, dep in enumerate(deps):
                    elapsed = time.time() - started_at
                    yield {
                        "current_action": "installing dependencies",
                        "metadata": {
                            "deps_total": len(deps),
                            "deps_installed": index,
                            "deps_remaining": len(deps) - index,
                            "current_dep": dep,
                            "deps_downloaded_size": total_downloaded,
                            "deps_speed": total_downloaded / elapsed
                            if elapsed > 0
                            else 0,
                            "already_installed": 0,
                            "to_install": len(deps),
                        },
                    }
                    (
                        returncode,
                        downloaded,
                        error,
                    ) = await pkgmgr_helper.install_with_retry(
                        dep,
                        max_retries=3,
                        python_executable=python_path,
                    )
                    total_downloaded += downloaded
                    if returncode != 0:
                        failures[dep] = error

                elapsed = time.time() - started_at
                yield {
                    "current_action": "installing dependencies",
                    "metadata": {
                        "deps_total": len(deps),
                        "deps_installed": len(deps) - len(failures),
                        "deps_remaining": 0,
                        "deps_failed": len(failures),
                        "failed_deps": list(failures),
                        "current_dep": "",
                        "deps_downloaded_size": total_downloaded,
                        "deps_speed": total_downloaded / elapsed if elapsed > 0 else 0,
                    },
                }
                if failures:
                    raise DependencyInstallError(
                        failed=list(failures),
                        plugin=f"{plugin_author}/{plugin_name}",
                        details=failures,
                    )

                (
                    missing,
                    version_mismatch,
                ) = await pkgmgr_helper.classify_requirements_in_environment(
                    python_path, deps
                )
                if missing or version_mismatch:
                    raise DependencyVerificationError(
                        missing=missing,
                        version_mismatch=version_mismatch,
                        plugin=f"{plugin_author}/{plugin_name}",
                    )

            yield {"current_action": "initializing plugin settings"}
            await self.context.control_handler.call_action(
                RuntimeToLangBotAction.INITIALIZE_PLUGIN_SETTINGS,
                {
                    "plugin_author": plugin_author,
                    "plugin_name": plugin_name,
                    "install_source": source.value,
                    "install_info": install_info
                    if source != PluginInstallSource.LOCAL
                    else {},
                },
            )

            yield {"current_action": "launching plugin"}
            backup_path = await self._activate_staged_plugin(
                plugin_path, plugin_author, plugin_name
            )
            activated = True
            target_path = self.get_plugin_path(plugin_author, plugin_name)
            self.start_plugin_supervisor(target_path)
            await self._wait_for_plugin_ready(
                plugin_author, plugin_name, _PLUGIN_READY_TIMEOUT_SEC
            )
            if backup_path is not None:
                await bounded_executor.run_blocking_cleanup(
                    shutil.rmtree,
                    backup_path,
                    True,
                )
        except BaseException:
            if activated:
                await self._rollback_plugin_activation(
                    plugin_author, plugin_name, backup_path
                )
            else:
                await bounded_executor.run_blocking_cleanup(
                    shutil.rmtree,
                    plugin_path,
                    True,
                )
            raise
        finally:
            if lock_acquired:
                operation_lock.release()
            self._forget_plugin_operation_lock(
                plugin_author,
                plugin_name,
                operation_lock,
            )

    async def register_plugin(
        self,
        handler: runtime_plugin_handler_cls.PluginConnectionHandler,
        container_data: dict[str, typing.Any],
        debug_plugin: bool = False,
        registration_capability: str | None = None,
    ):
        plugin_container = runtime_plugin_container.PluginContainer.from_dict(
            container_data
        )
        plugin_author = str(plugin_container.manifest.metadata.author or "").strip()
        plugin_name = str(plugin_container.manifest.metadata.name or "").strip()
        if not plugin_author or not plugin_name:
            raise ValueError("Plugin manifest identity is incomplete")

        installation_binding: InstallationBinding | None = None
        installation_runtime: PluginInstallationRuntime | None = None
        runtime_binding: ActionContext | None = None
        if debug_plugin:
            if registration_capability:
                raise ValueError(
                    "Debug plugin registration cannot use an installed-plugin capability"
                )
            self._prepare_components(plugin_container)
        else:
            registration = self._consume_registration_capability(
                registration_capability or "",
                plugin_author=plugin_author,
                plugin_name=plugin_name,
                expected_shared_handler=handler,
            )
            # From this point forward, use only the identity captured before the
            # child process was launched, never values supplied by plugin code.
            plugin_author = registration.plugin_author
            plugin_name = registration.plugin_name
            installation_binding = registration.binding
            self._prepare_components(plugin_container)
            if registration.shared_pool_digest is not None:
                worker = self._shared_workers.get(registration.shared_pool_digest)
                if (
                    worker is None
                    or worker.artifact.digest != registration.shared_pool_digest
                ):
                    raise ValueError(
                        "Shared plugin worker desired state is unavailable"
                    )
                if (
                    self._shared_workers.get(registration.shared_pool_digest)
                    is not worker
                ):
                    raise ValueError("Shared plugin worker desired state changed")
                if (
                    worker.draining
                    or not worker.slots
                    or getattr(
                        handler,
                        "shared_registration_generation",
                        worker.registration_generation,
                    )
                    != worker.registration_generation
                ):
                    raise ValueError(
                        "Shared plugin worker registration generation changed"
                    )
                handler.set_shared_pool_bindings(
                    registration.shared_pool_digest,
                    worker.slots,
                )
                if worker.pending_plugin_handler is not handler:
                    raise ValueError(
                        "Shared plugin worker registration transport changed"
                    )
                # Registration is the fence that releases the launch attempt.
                # It must not wait behind slow slot lifecycle work: attach tasks
                # take the lifecycle lock separately and revalidate identity.
                worker.pending_plugin_handler = None
                worker.plugin_handler = handler
                self.ops_metrics.shared_registrations_total += 1
                attach_runtimes = []
                for slot_runtime in tuple(worker.slots.values()):
                    if (
                        slot_runtime.shared_worker is worker
                        and self.context.is_current_installation_binding(
                            slot_runtime.binding
                        )
                    ):
                        slot_runtime.plugin_handler = handler
                        attach_runtimes.append(slot_runtime)
                worker.transport_registered_event.set()
                for slot_runtime in attach_runtimes:
                    self._schedule_shared_slot_attach(slot_runtime)
                self._refresh_shared_worker_ready(worker)
                return
            if installation_binding is not None:
                if not self.context.is_current_installation_binding(
                    installation_binding
                ):
                    raise ValueError(
                        "Plugin registration capability binding is no longer current"
                    )
                installation_runtime = self._installations.get(installation_binding)
                if installation_runtime is None:
                    raise ValueError("Plugin installation desired state is unavailable")
                handler.bind_action_context(installation_binding)
            if (
                self.find_plugin(
                    plugin_author,
                    plugin_name,
                    binding=installation_binding,
                )
                is not None
            ):
                raise ValueError("Installed plugin is already registered")

        try:
            if getattr(self.context, "control_handler", None) is None:
                raise ValueError("Control handler not found")

            # if it's a debug plugin, we need to initialize the plugin settings first
            if debug_plugin:
                runtime_binding = handler.bound_action_context
                if not isinstance(runtime_binding, ActionContext):
                    raise ValueError("Debug plugin is not bound to a Workspace")
                await self.context.control_handler.call_action(
                    RuntimeToLangBotAction.INITIALIZE_PLUGIN_SETTINGS,
                    {
                        "plugin_author": plugin_author,
                        "plugin_name": plugin_name,
                        "install_source": PluginInstallSource.DEBUG.value,
                        "install_info": {},
                        "manifest": plugin_container.manifest.manifest,
                    },
                    action_context=runtime_binding,
                )
            elif installation_binding is None:
                # Temporary OSS compatibility for legacy data/plugins launches.
                runtime_binding = await self.context.wait_for_workspace_binding()

            # get plugin settings from LangBot
            settings_kwargs: dict[str, typing.Any] = {}
            if installation_binding is not None or debug_plugin:
                settings_kwargs["action_context"] = (
                    installation_binding or runtime_binding
                )
            plugin_settings = await self.context.control_handler.call_action(
                RuntimeToLangBotAction.GET_PLUGIN_SETTINGS,
                {
                    "plugin_author": plugin_author,
                    "plugin_name": plugin_name,
                },
                **settings_kwargs,
            )
        except Exception as e:
            raise ValueError(
                "Failed to get plugin settings, is LangBot connected?"
            ) from e

        # The installation capability comes from the trusted LangBot settings
        # response, never from REGISTER_PLUGIN data supplied by plugin code.
        installation_uuid = plugin_settings.get("installation_uuid")
        if installation_binding is not None:
            if installation_uuid is not None and (
                not isinstance(installation_uuid, str)
                or installation_uuid.strip() != installation_binding.installation_uuid
            ):
                raise ValueError(
                    "LangBot plugin settings do not match installation binding"
                )
        else:
            if not isinstance(installation_uuid, str) or not installation_uuid.strip():
                raise ValueError(
                    "LangBot did not provide a trusted plugin installation capability"
                )
            if runtime_binding is None:
                raise ValueError("Plugin Runtime is not bound to a Workspace")
            handler.bind_action_context(
                runtime_binding.for_installation(installation_uuid.strip())
            )

        # Register the plugin container BEFORE calling initialize_plugin so
        # that storage API calls during initialize() can resolve the owner.
        plugin_container._runtime_plugin_handler = handler
        plugin_container.debug = bool(handler.debug_plugin)
        plugin_container.install_source = plugin_settings.get("install_source", "")
        plugin_container.install_info = plugin_settings.get("install_info", {})
        if installation_binding is not None:
            assert installation_runtime is not None
            installation_runtime.plugin_container = plugin_container
            installation_runtime.plugin_handler = handler
            self._binding_by_container_id[id(plugin_container)] = installation_binding
        else:
            self.plugins.append(plugin_container)

        try:
            # initialize plugin
            await handler.initialize_plugin(plugin_settings)

            # refresh plugin container from plugin (components may have changed)
            plugin_container_data = await handler.get_plugin_container()
            refreshed = runtime_plugin_container.PluginContainer.from_dict(
                plugin_container_data
            )
            self._prepare_components(refreshed)
            refreshed_author = str(refreshed.manifest.metadata.author or "").strip()
            refreshed_name = str(refreshed.manifest.metadata.name or "").strip()
            if (refreshed_author, refreshed_name) != (plugin_author, plugin_name):
                raise ValueError(
                    "Plugin changed its manifest identity after registration"
                )
            plugin_container.components = refreshed.components
            plugin_container.registered_events = refreshed.registered_events
            plugin_container.handler_keys = refreshed.handler_keys
            plugin_container.manifest = refreshed.manifest
            plugin_container.status = refreshed.status
            if installation_runtime is not None:
                installation_runtime.ready_event.set()
        except Exception:
            await self.remove_plugin_container(plugin_container)
            raise

    @staticmethod
    def _prepare_components(
        plugin_container: runtime_plugin_container.PluginContainer,
    ) -> None:
        plugin_id = (
            f"{plugin_container.manifest.metadata.author}/"
            f"{plugin_container.manifest.metadata.name}"
        )
        # Validate the full set before publishing any handler. A Command taking
        # /sessions would leave /resume without a page in the Runner's state.
        commands: set[tuple[str | None, str]] = set()
        runners = []
        for component in plugin_container.components:
            manifest = component.manifest
            manifest.owner = plugin_id
            if manifest.kind == Command.__kind__:
                spec = manifest.spec if isinstance(manifest.spec, dict) else {}
                if "runner" not in spec or isinstance(spec["runner"], str):
                    commands.add((spec.get("runner"), manifest.metadata.name))
            elif manifest.kind == "Runner" and "session_controls" in manifest.spec:
                runners.append(manifest)

        for manifest in runners:
            runner = manifest.metadata.name
            controls = SessionControls.model_validate(manifest.spec["session_controls"])
            for name in controls.commands:
                # Unscoped Commands apply to every Runner in the plugin.
                if (runner, name) in commands or (None, name) in commands:
                    raise ValueError(
                        f"Plugin {plugin_id} Runner {runner} declares /{name} both "
                        "as a Command and in session_controls. Remove one declaration."
                    )

    async def remove_plugin_container(
        self,
        plugin_container: runtime_plugin_container.PluginContainer,
    ):
        if plugin_container._runtime_plugin_handler is not None:
            await self.remove_plugin_handler(plugin_container._runtime_plugin_handler)

        binding = self._binding_by_container_id.pop(id(plugin_container), None)
        if binding is not None:
            runtime = self._installations.get(binding)
            if runtime is not None:
                runtime.plugin_container = None
                runtime.plugin_handler = None
        elif plugin_container in self.plugins:
            self.plugins.remove(plugin_container)

    async def restart_plugin(
        self,
        plugin_author: str,
        plugin_name: str,
    ):
        operation_lock = self._get_plugin_operation_lock(plugin_author, plugin_name)
        try:
            async with operation_lock:
                async for progress in self._restart_plugin_unlocked(
                    plugin_author, plugin_name
                ):
                    yield progress
        finally:
            self._forget_plugin_operation_lock(
                plugin_author,
                plugin_name,
                operation_lock,
            )

    async def _restart_plugin_unlocked(
        self,
        plugin_author: str,
        plugin_name: str,
    ):
        for plugin in self.plugins:
            if (
                plugin.manifest.metadata.author == plugin_author
                and plugin.manifest.metadata.name == plugin_name
            ):
                is_debugging = plugin.debug
                plugin_path = self.get_plugin_path(plugin_author, plugin_name)

                yield {"current_action": "shutting down plugin"}
                if not is_debugging:
                    self._desired_plugin_paths.discard(plugin_path)
                await self.shutdown_plugin(plugin)
                if not is_debugging:
                    await self.stop_plugin_supervisor(plugin_path)
                yield {"current_action": "removing plugin container"}
                await self.remove_plugin_container(plugin)
                if not is_debugging:
                    yield {"current_action": "launching plugin"}
                    self.start_plugin_supervisor(plugin_path)

                    # Poll until the plugin appears in self.plugins (with timeout)
                    plugin_key = f"{plugin_author}/{plugin_name}"
                    for _ in range(30):
                        if self.find_plugin(plugin_author, plugin_name) is not None:
                            logger.info(f"Plugin {plugin_key} restarted and registered")
                            break
                        await asyncio.sleep(1)
                    else:
                        raise RuntimeError(
                            f"Plugin {plugin_key} restart timed out waiting for registration"
                        )

                yield {"current_action": "plugin restarted"}
                break
        else:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} not found")

    async def delete_plugin(
        self,
        plugin_author: str,
        plugin_name: str,
    ):
        operation_lock = self._get_plugin_operation_lock(plugin_author, plugin_name)
        try:
            async with operation_lock:
                async for progress in self._delete_plugin_unlocked(
                    plugin_author, plugin_name
                ):
                    yield progress
        finally:
            self._forget_plugin_operation_lock(
                plugin_author,
                plugin_name,
                operation_lock,
            )

    async def _delete_plugin_unlocked(
        self,
        plugin_author: str,
        plugin_name: str,
    ):
        for plugin in self.plugins:
            if (
                plugin.manifest.metadata.author == plugin_author
                and plugin.manifest.metadata.name == plugin_name
            ):
                if plugin.debug:
                    raise ValueError(
                        f"Plugin {plugin_author}/{plugin_name} is a debugging plugin"
                    )
                else:
                    plugin_path = self.get_plugin_path(plugin_author, plugin_name)
                    self._desired_plugin_paths.discard(plugin_path)
                    yield {"current_action": "shutting down plugin"}
                    await self.shutdown_plugin(plugin)
                    await self.stop_plugin_supervisor(plugin_path)
                    yield {"current_action": "removing plugin container"}
                    await self.remove_plugin_container(plugin)
                    yield {"current_action": "deleting plugin files"}
                    await bounded_executor.run_blocking_cleanup(
                        shutil.rmtree,
                        self.get_plugin_path(plugin_author, plugin_name),
                    )
                    self._dependency_errors.pop(plugin_path, None)
                    yield {"current_action": "plugin deleted"}
                    break
        else:
            plugin_path = self.get_plugin_path(plugin_author, plugin_name)
            if not os.path.isdir(plugin_path):
                raise ValueError(f"Plugin {plugin_author}/{plugin_name} not found")

            installed_identity = self._installed_plugin_identity(plugin_path)
            if installed_identity != (plugin_author, plugin_name):
                raise ValueError(
                    f"Plugin {plugin_author}/{plugin_name} installation identity mismatch"
                )

            self._desired_plugin_paths.discard(plugin_path)
            yield {"current_action": "stopping plugin supervisor"}
            await self.stop_plugin_supervisor(plugin_path)
            yield {"current_action": "deleting plugin files"}
            await bounded_executor.run_blocking_cleanup(
                shutil.rmtree,
                plugin_path,
            )
            self._dependency_errors.pop(plugin_path, None)
            yield {"current_action": "plugin deleted"}

    async def upgrade_plugin(
        self,
        plugin_author: str,
        plugin_name: str,
    ):
        for plugin in self.plugins:
            if (
                plugin.manifest.metadata.author == plugin_author
                and plugin.manifest.metadata.name == plugin_name
            ):
                if plugin.debug:
                    raise ValueError(
                        f"Plugin {plugin_author}/{plugin_name} is a debugging plugin"
                    )
                elif plugin.install_source != PluginInstallSource.MARKETPLACE.value:
                    raise ValueError(
                        f"Plugin {plugin_author}/{plugin_name} is not installed from marketplace"
                    )
                else:
                    yield {"current_action": "checking for latest version"}
                    latest_version = (
                        await marketplace_helper.get_plugin_info(
                            plugin_author, plugin_name
                        )
                    ).latest_version
                    if latest_version != plugin.manifest.metadata.version:
                        async for resp in self.install_plugin(
                            PluginInstallSource.MARKETPLACE,
                            {
                                "plugin_author": plugin_author,
                                "plugin_name": plugin_name,
                                "plugin_version": latest_version,
                            },
                        ):
                            yield resp
                        yield {"current_action": "plugin upgraded"}
                        break
                    else:
                        yield {"current_action": "plugin is up to date"}
                        break
        else:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} not found")

    async def shutdown_all_plugins(self):
        self.context.closing = True
        self.mark_stdio_connections_expecting_eof()
        if self._shutting_down:
            return
        self._shutting_down = True
        self._desired_plugin_paths.clear()

        for runtime in list(self._installations.values()):
            await self._stop_installation_worker(runtime)
        for worker in list(self._shared_workers.values()):
            await self._stop_shared_worker(worker)
        self._shared_workers.clear()
        for plugin in list(self.plugins):
            await self.shutdown_plugin(plugin)

        tasks = list(self._plugin_supervisors.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._plugin_supervisors.clear()
        self.plugin_run_tasks.clear()

    async def shutdown_plugin(
        self,
        plugin_container: runtime_plugin_container.PluginContainer,
    ):
        # Send shutdown notification to plugin before closing connection
        # For debug plugins, this will trigger reconnection; for production plugins, it's just a notification
        handler = plugin_container._runtime_plugin_handler
        if handler is None:
            await self.remove_plugin_container(plugin_container)
            return
        self._mark_connection_expecting_eof(handler.conn)
        try:
            await handler.shutdown_plugin()
        except Exception as e:
            logger.warning(f"Failed to send shutdown notification: {e}")

        close = getattr(handler, "close", None)
        if close is not None:
            await close()
        else:
            await handler.conn.close()
        await self.remove_plugin_container(plugin_container)
        if handler.stdio_process is not None:
            process = handler.stdio_process
            if process.returncode is None:
                stopped = await stdio_client_controller.stop_process(process)
                if not stopped:
                    logger.error("Plugin process did not exit after SIGKILL")
            logger.info(
                f"plugin process terminated: {plugin_container.manifest.metadata.author}/{plugin_container.manifest.metadata.name}:{plugin_container.manifest.metadata.version}"
            )
        else:
            logger.debug(
                f"plugin process is none: {plugin_container.manifest.metadata.author}/{plugin_container.manifest.metadata.name}:{plugin_container.manifest.metadata.version}"
            )

    def _ordered_event_plugins(self, include_plugins):
        plugins = self._plugins_for_current_scope()
        if include_plugins is None:
            return plugins
        by_id = {
            f"{plugin.manifest.metadata.author}/{plugin.manifest.metadata.name}": plugin
            for plugin in plugins
        }
        return [by_id[name] for name in dict.fromkeys(include_plugins) if name in by_id]

    def plugin_registrations(self, include_plugins):
        return {
            f"{plugin.manifest.metadata.author}/{plugin.manifest.metadata.name}": {
                "events": plugin.registered_events,
                "commands": [
                    component.manifest.metadata.name
                    for component in plugin.components
                    if component.manifest.kind == Command.__kind__
                ],
            }
            for plugin in self._ordered_event_plugins(include_plugins)
            if plugin.enabled
            and plugin.status
            == runtime_plugin_container.RuntimeContainerStatus.INITIALIZED
        }

    async def emit_event(
        self, event_context: EventContext, include_plugins: list[str] | None = None
    ) -> tuple[
        list[runtime_plugin_container.PluginContainer],
        EventContext,
        list[dict[str, typing.Any]],
    ]:
        emitted_plugins: list[runtime_plugin_container.PluginContainer] = []
        response_sources: list[dict[str, typing.Any]] = []

        for plugin in self._ordered_event_plugins(include_plugins):
            if (
                plugin.status
                != runtime_plugin_container.RuntimeContainerStatus.INITIALIZED
            ):
                continue

            if not plugin.enabled:
                continue

            if plugin._runtime_plugin_handler is None:
                continue

            registered = getattr(plugin, "registered_events", None)
            if registered is not None and event_context.event_name not in registered:
                continue

            if not any(
                component.manifest.kind == EventListener.__kind__
                for component in plugin.components
            ):
                continue

            reply_message_chain_before = _dump_reply_message_chain(event_context)
            prevented_default_before = event_context.is_prevented_default()
            trusted_query_id = event_context.query_id
            trusted_query_uuid = event_context.query_uuid
            resp = await plugin._runtime_plugin_handler.emit_event(
                event_context.model_dump()
            )

            if resp["emitted"]:
                emitted_plugins.append(plugin)

            event_context = EventContext.model_validate(resp["event_context"])
            if event_context.query_id != trusted_query_id:
                raise ValueError("Plugin changed EventContext query_id")
            if trusted_query_uuid is not None:
                if event_context.query_uuid not in (None, trusted_query_uuid):
                    raise ValueError("Plugin changed EventContext query_uuid")
                event_context.query_uuid = trusted_query_uuid
                event_context.event.query_uuid = trusted_query_uuid
            binding = plugin._runtime_plugin_handler.bound_action_context
            if binding is not None:
                event_context.inherit_execution_scope(binding)
                event_context.event.inherit_execution_scope(binding)
            reply_message_chain_after = _dump_reply_message_chain(event_context)
            if reply_message_chain_after != reply_message_chain_before:
                response_sources.append(
                    {
                        "kind": "reply_message_chain",
                        "plugin": _plugin_ref(plugin),
                    }
                )
            if event_context.is_prevented_default() and not prevented_default_before:
                # Lets LangBot attribute a message that a plugin took over.
                response_sources.append(
                    {
                        "kind": "prevent_default",
                        "plugin": _plugin_ref(plugin),
                    }
                )

            if event_context.is_prevented_postorder():
                break

        return emitted_plugins, event_context, response_sources

    async def get_plugin_icon(
        self, plugin_author: str, plugin_name: str
    ) -> tuple[bytes, str]:
        plugin = self.find_plugin(plugin_author, plugin_name)
        if plugin is not None:
            resp = await plugin._runtime_plugin_handler.get_plugin_icon()

            icon_file_key = resp["plugin_icon_file_key"]
            binding = self._binding_by_container_id.get(id(plugin))
            file_kwargs = {"action_context": binding} if binding is not None else {}
            icon_bytes = await plugin._runtime_plugin_handler.read_local_file(
                icon_file_key, **file_kwargs
            )
            await plugin._runtime_plugin_handler.delete_local_file(
                icon_file_key, **file_kwargs
            )
            return icon_bytes, resp["mime_type"]
        return b"", ""

    async def get_plugin_readme(
        self, plugin_author: str, plugin_name: str, language: str = "en"
    ) -> bytes:
        plugin = self.find_plugin(plugin_author, plugin_name)
        if plugin is not None:
            resp = await plugin._runtime_plugin_handler.get_plugin_readme(
                language=language
            )

            readme_file_key = resp["plugin_readme_file_key"]
            binding = self._binding_by_container_id.get(id(plugin))
            file_kwargs = {"action_context": binding} if binding is not None else {}
            readme_bytes = await plugin._runtime_plugin_handler.read_local_file(
                readme_file_key, **file_kwargs
            )
            await plugin._runtime_plugin_handler.delete_local_file(
                readme_file_key, **file_kwargs
            )
            return readme_bytes

        return b""

    async def get_plugin_logs(
        self,
        plugin_author: str,
        plugin_name: str,
        limit: int = 200,
        level: str | None = None,
    ) -> list[dict[str, typing.Any]]:
        """Return recent log entries captured from the plugin's stderr.

        Each entry: {"ts": float, "level": str, "text": str}.
        Returns an empty list if the plugin is not running.
        """
        log_buffer = self._plugin_log_buffer(plugin_author, plugin_name)
        if log_buffer is not None:
            return log_buffer.get_logs(limit=limit, level=level)
        return []

    async def get_plugin_logs_supported(
        self, plugin_author: str, plugin_name: str
    ) -> bool | None:
        """Whether this plugin's output is captured for the logs view.

        Plugins attached over WebSocket (``lbp run`` debug sessions) and shared
        worker slots have no per-plugin stderr reader, so the UI hides the logs
        tab for them instead of showing a permanently empty pane. Returns None
        when the plugin is not connected, so callers can keep their default.
        """
        log_buffer = self._plugin_log_buffer(plugin_author, plugin_name)
        if log_buffer is None:
            return None
        return bool(getattr(log_buffer, "captures_output", False))

    def _plugin_log_buffer(
        self, plugin_author: str, plugin_name: str
    ) -> typing.Any | None:
        binding = self._current_control_binding()
        if binding is not None:
            runtime = self._installations.get(binding)
            if runtime is not None and runtime.log_buffer is not None:
                return runtime.log_buffer
        plugin = self.find_plugin(plugin_author, plugin_name)
        if plugin is not None and plugin._runtime_plugin_handler is not None:
            return getattr(plugin._runtime_plugin_handler, "log_buffer", None)
        return None

    async def get_plugin_assets_file(
        self, plugin_author: str, plugin_name: str, file_key: str
    ) -> tuple[bytes, str]:
        plugin = self.find_plugin(plugin_author, plugin_name)
        if plugin is not None:
            resp = await plugin._runtime_plugin_handler.get_plugin_assets_file(
                file_key=file_key
            )
            file_file_key = resp["file_file_key"]
            if not file_file_key:
                return b"", ""
            binding = self._binding_by_container_id.get(id(plugin))
            file_kwargs = {"action_context": binding} if binding is not None else {}
            file_bytes = await plugin._runtime_plugin_handler.read_local_file(
                file_file_key, **file_kwargs
            )
            await plugin._runtime_plugin_handler.delete_local_file(
                file_file_key, **file_kwargs
            )
            return file_bytes, resp["mime_type"]
        return b"", ""

    async def build_plugin_package(
        self,
        plugin_author: str,
        plugin_name: str,
        manifest_overrides: dict[str, typing.Any] | None = None,
    ) -> tuple[bytes, dict[str, typing.Any]]:
        """Build a ``.lbpkg`` from a connected plugin's live source tree.

        Only a *debug* plugin can be packaged this way: an installed plugin's
        working directory is an extracted artifact, not the developer's source.
        """

        plugin = self.find_plugin(plugin_author, plugin_name)
        if plugin is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} not found")
        if not getattr(plugin, "debug", False):
            raise ValueError(
                "Only a plugin connected for debugging can be uploaded to LangBot Space"
            )
        if plugin._runtime_plugin_handler is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} is not connected")

        resp = await plugin._runtime_plugin_handler.build_plugin_package(
            manifest_overrides=manifest_overrides or {}
        )
        package_file_key = resp["package_file_key"]
        binding = self._binding_by_container_id.get(id(plugin))
        file_kwargs = {"action_context": binding} if binding is not None else {}
        package_bytes = await plugin._runtime_plugin_handler.read_local_file(
            package_file_key, **file_kwargs
        )
        await plugin._runtime_plugin_handler.delete_local_file(
            package_file_key, **file_kwargs
        )
        return package_bytes, {
            "filename": resp.get("filename", ""),
            "metadata": resp.get("metadata", {}),
            "manifest": resp.get("manifest", {}),
            "size": resp.get("size", len(package_bytes)),
        }

    async def git_sync_plugin(
        self,
        plugin_author: str,
        plugin_name: str,
        *,
        repo_url: str = "",
        token: str = "",
        branch: str = "",
        commit_message: str = "",
        manifest_overrides: dict[str, typing.Any] | None = None,
    ) -> dict[str, typing.Any]:
        """Commit and push a debug plugin's working directory to GitHub."""

        plugin = self.find_plugin(plugin_author, plugin_name)
        if plugin is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} not found")
        if not getattr(plugin, "debug", False):
            raise ValueError(
                "Only a plugin connected for debugging can be synchronised to GitHub"
            )
        if plugin._runtime_plugin_handler is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} is not connected")

        return await plugin._runtime_plugin_handler.git_sync_plugin(
            repo_url=repo_url,
            token=token,
            branch=branch,
            commit_message=commit_message,
            manifest_overrides=manifest_overrides or {},
        )

    async def handle_page_api(
        self,
        plugin_author: str,
        plugin_name: str,
        page_id: str,
        endpoint: str,
        method: str,
        body: typing.Any = None,
    ) -> dict[str, typing.Any]:
        plugin = self.find_plugin(plugin_author, plugin_name)
        if plugin is None:
            return {"data": None, "error": "Plugin not found"}
        if plugin._runtime_plugin_handler is None:
            return {"data": None, "error": "Plugin is not connected"}
        return await plugin._runtime_plugin_handler.call_page_api(
            page_id=page_id,
            endpoint=endpoint,
            method=method,
            body=body,
        )

    async def trigger_scheduled_task(
        self,
        data: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        """Deliver one Core-owned scheduled task callback to the bound installation."""
        handler_key = str(data.get("handler_key") or "").strip()
        scoped = self._plugins_for_current_scope()
        target = None
        if len(scoped) == 1:
            target = scoped[0]
        elif handler_key:
            for plugin in scoped:
                if handler_key in (plugin.handler_keys or []):
                    target = plugin
                    break
        if target is None:
            raise ValueError("scheduled handler not found")
        if target._runtime_plugin_handler is None:
            raise RuntimeError("Plugin is not connected")
        return await target._runtime_plugin_handler.trigger_scheduled_task(data)

    async def handle_webhook_request(
        self,
        plugin_author: str,
        plugin_name: str,
        webhook_name: str,
        request: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        """Deliver one public webhook request to the bound installation.

        The plugin is resolved inside the current control binding, so a shared
        Runtime only ever routes to the installation Core resolved from the
        opaque webhook URL.
        """
        for plugin in self._plugins_for_current_scope():
            if (
                plugin.manifest.metadata.author != plugin_author
                or plugin.manifest.metadata.name != plugin_name
            ):
                continue
            if not any(
                component.manifest.kind == Webhook.__kind__
                and component.manifest.metadata.name == webhook_name
                for component in plugin.components
            ):
                return {"error": "webhook_not_found"}
            if plugin._runtime_plugin_handler is None:
                return {"error": "plugin_not_connected"}
            return await plugin._runtime_plugin_handler.call_webhook(
                webhook_name=webhook_name,
                request=request,
            )
        return {"error": "plugin_not_found"}

    async def list_tools(
        self,
        include_plugins: list[str] | None = None,
        *,
        binding: InstallationBinding | None = None,
    ) -> list[ComponentManifest]:
        tools: list[ComponentManifest] = []

        plugins = (
            self.plugins_for_binding(binding)
            if binding is not None
            else self._plugins_for_current_scope()
        )
        for plugin in plugins:
            # Filter by include_plugins if specified
            if include_plugins is not None:
                plugin_id = (
                    f"{plugin.manifest.metadata.author}/{plugin.manifest.metadata.name}"
                )
                if plugin_id not in include_plugins:
                    continue

            for component in plugin.components:
                if component.manifest.kind == Tool.__kind__:
                    tools.append(component.manifest)

        return tools

    async def call_tool(
        self,
        tool_name: str,
        tool_parameters: dict[str, typing.Any],
        session: dict[str, typing.Any],
        query_id: int,
        include_plugins: list[str] | None = None,
        query_uuid: str | None = None,
        binding: InstallationBinding | None = None,
        timeout: float | None = None,
    ) -> dict[str, typing.Any]:
        plugins = (
            self.plugins_for_binding(binding)
            if binding is not None
            else self._plugins_for_current_scope()
        )
        for plugin in plugins:
            # Filter by include_plugins if specified
            if include_plugins is not None:
                plugin_id = (
                    f"{plugin.manifest.metadata.author}/{plugin.manifest.metadata.name}"
                )
                if plugin_id not in include_plugins:
                    continue

            for component in plugin.components:
                if component.manifest.kind == Tool.__kind__:
                    if component.manifest.metadata.name != tool_name:
                        continue

                    if plugin._runtime_plugin_handler is None:
                        continue

                    call_kwargs: dict[str, typing.Any] = {}
                    if query_uuid is not None:
                        call_kwargs["query_uuid"] = query_uuid
                    if timeout is not None:
                        call_kwargs["timeout"] = timeout
                    resp = await plugin._runtime_plugin_handler.call_tool(
                        tool_name,
                        tool_parameters,
                        session,
                        query_id,
                        **call_kwargs,
                    )

                    return resp["tool_response"]

        return {}

    async def list_commands(
        self,
        include_plugins: list[str] | None = None,
        *,
        binding: InstallationBinding | None = None,
    ) -> list[ComponentManifest]:
        commands: list[ComponentManifest] = []

        plugins = (
            self.plugins_for_binding(binding)
            if binding is not None
            else self._plugins_for_current_scope()
        )
        for plugin in plugins:
            # Filter by include_plugins if specified
            if include_plugins is not None:
                plugin_id = (
                    f"{plugin.manifest.metadata.author}/{plugin.manifest.metadata.name}"
                )
                if plugin_id not in include_plugins:
                    continue

            for component in plugin.components:
                if component.manifest.kind == Command.__kind__:
                    commands.append(component.manifest)

        return commands

    async def execute_command(
        self, command_context: ExecuteContext, include_plugins: list[str] | None = None
    ) -> typing.AsyncGenerator[CommandReturn, None]:
        for plugin in self._plugins_for_current_scope():
            # Filter by include_plugins if specified
            if include_plugins is not None:
                plugin_id = (
                    f"{plugin.manifest.metadata.author}/{plugin.manifest.metadata.name}"
                )
                if plugin_id not in include_plugins:
                    continue

            for component in plugin.components:
                if component.manifest.kind == Command.__kind__:
                    if component.manifest.metadata.name != command_context.command:
                        continue

                    if plugin._runtime_plugin_handler is None:
                        continue

                    stream = plugin._runtime_plugin_handler.execute_command(
                        command_context.model_dump(mode="json")
                    )
                    async with contextlib.aclosing(stream):
                        async for resp in stream:
                            yield CommandReturn.model_validate(resp["command_response"])

                    break

    async def retrieve_knowledge(
        self,
        plugin_author: str,
        plugin_name: str,
        retriever_name: str,
        retrieval_context: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        """Retrieve knowledge using a KnowledgeEngine instance."""
        target_plugin = self.find_plugin(plugin_author, plugin_name)

        if target_plugin is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} not found")

        if target_plugin._runtime_plugin_handler is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} is not connected")

        resp = await target_plugin._runtime_plugin_handler.retrieve_knowledge(
            retriever_name, retrieval_context
        )
        return resp

    # Runner methods (Protocol v1)
    async def list_runners(
        self, include_plugins: list[str] | None = None
    ) -> list[dict[str, typing.Any]]:
        return await self.runner_runtime.list_runners(include_plugins)

    async def run_runner(
        self,
        plugin_author: str,
        plugin_name: str,
        runner_name: str,
        context: dict[str, typing.Any],
    ) -> typing.AsyncGenerator[dict[str, typing.Any], None]:
        async for result in self.runner_runtime.run_runner(
            plugin_author,
            plugin_name,
            runner_name,
            context,
        ):
            yield result

    # ================= Knowledge Engine Methods =================

    def _find_knowledge_engine_plugin(
        self, plugin_author: str, plugin_name: str
    ) -> tuple[runtime_plugin_container.PluginContainer | None, str | None]:
        """Find plugin with KnowledgeEngine component and return (plugin, component_name)."""
        plugin = self.find_plugin(plugin_author, plugin_name)
        if plugin is None:
            return None, None

        # Find KnowledgeEngine component
        for component in plugin.components:
            if component.manifest.kind == KnowledgeEngine.__kind__:
                return plugin, component.manifest.metadata.name
        # No RAG component found, but plugin exists
        return plugin, None

    def _get_connected_rag_plugin(
        self, plugin_author: str, plugin_name: str
    ) -> tuple[runtime_plugin_container.PluginContainer, str]:
        """Helper to find a RAG plugin and ensure it's connected.

        Args:
            plugin_author: Author of the plugin
            plugin_name: Name of the plugin

        Returns:
            Tuple of (plugin_container, component_name)

        Raises:
            ValueError: If plugin not found, has no RAG component, or is not connected.
        """
        plugin, component_name = self._find_knowledge_engine_plugin(
            plugin_author, plugin_name
        )

        if plugin is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} not found")
        if component_name is None:
            raise ValueError(
                f"Plugin {plugin_author}/{plugin_name} has no KnowledgeEngine component"
            )
        if plugin._runtime_plugin_handler is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} is not connected")

        return plugin, component_name

    async def list_knowledge_engines(self) -> list[dict[str, typing.Any]]:
        """List all available Knowledge Engines from plugins.

        Returns a list of Knowledge Engines with their capabilities and configuration schemas.
        """
        engines: list[dict[str, typing.Any]] = []

        for plugin in self._plugins_for_current_scope():
            if (
                plugin.status
                != runtime_plugin_container.RuntimeContainerStatus.INITIALIZED
            ):
                continue

            for component in plugin.components:
                if component.manifest.kind == KnowledgeEngine.__kind__:
                    # Get capabilities from the plugin
                    try:
                        capabilities_resp = (
                            await plugin._runtime_plugin_handler.get_rag_capabilities()
                        )
                        capabilities = capabilities_resp.get("capabilities", [])
                    except Exception as e:
                        logger.warning(
                            f"Failed to get capabilities from {plugin.manifest.metadata.author}/{plugin.manifest.metadata.name}: {e}"
                        )
                        capabilities = []

                    # Read schemas from manifest YAML
                    creation_schema = {
                        "schema": component.manifest.spec.get("creation_schema", [])
                    }
                    retrieval_schema = {
                        "schema": component.manifest.spec.get("retrieval_schema", [])
                    }

                    meta = component.manifest.metadata
                    engines.append(
                        {
                            "plugin_id": f"{plugin.manifest.metadata.author}/{plugin.manifest.metadata.name}",
                            "name": meta.label
                            or meta.name,  # Pass I18n object or string directly
                            "description": meta.description,  # Pass I18n object directly
                            "capabilities": capabilities,
                            "creation_schema": creation_schema,
                            "retrieval_schema": retrieval_schema,
                        }
                    )
        return engines

    async def rag_ingest_document(
        self, plugin_author: str, plugin_name: str, context_data: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        """Call plugin to ingest a document."""
        plugin, _ = self._get_connected_rag_plugin(plugin_author, plugin_name)
        resp = await plugin._runtime_plugin_handler.rag_ingest_document(context_data)
        return resp

    async def rag_delete_document(
        self, plugin_author: str, plugin_name: str, kb_id: str, document_id: str
    ) -> dict[str, typing.Any]:
        """Call plugin to delete a document."""
        plugin, _ = self._get_connected_rag_plugin(plugin_author, plugin_name)
        resp = await plugin._runtime_plugin_handler.rag_delete_document(
            kb_id, document_id
        )
        return resp

    async def rag_on_kb_create(
        self,
        plugin_author: str,
        plugin_name: str,
        kb_id: str,
        config: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        """Notify plugin about KB creation."""
        plugin, _ = self._get_connected_rag_plugin(plugin_author, plugin_name)
        resp = await plugin._runtime_plugin_handler.rag_on_kb_create(kb_id, config)
        return resp

    async def rag_on_kb_delete(
        self, plugin_author: str, plugin_name: str, kb_id: str
    ) -> dict[str, typing.Any]:
        """Notify plugin about KB deletion."""
        plugin, _ = self._get_connected_rag_plugin(plugin_author, plugin_name)
        resp = await plugin._runtime_plugin_handler.rag_on_kb_delete(kb_id)
        return resp

    async def get_rag_creation_schema(
        self, plugin_author: str, plugin_name: str
    ) -> dict[str, typing.Any]:
        """Get RAG creation settings schema from plugin manifest."""
        plugin, _ = self._find_knowledge_engine_plugin(plugin_author, plugin_name)
        if plugin is None:
            return {"schema": []}
        for component in plugin.components:
            if component.manifest.kind == KnowledgeEngine.__kind__:
                return {"schema": component.manifest.spec.get("creation_schema", [])}
        return {"schema": []}

    async def get_rag_retrieval_schema(
        self, plugin_author: str, plugin_name: str
    ) -> dict[str, typing.Any]:
        """Get RAG retrieval settings schema from plugin manifest."""
        plugin, _ = self._find_knowledge_engine_plugin(plugin_author, plugin_name)
        if plugin is None:
            return {"schema": []}
        for component in plugin.components:
            if component.manifest.kind == KnowledgeEngine.__kind__:
                return {"schema": component.manifest.spec.get("retrieval_schema", [])}
        return {"schema": []}

    # ================= Parser Methods =================

    def _find_parser_plugin(
        self, plugin_author: str, plugin_name: str
    ) -> tuple[runtime_plugin_container.PluginContainer | None, str | None]:
        """Find plugin with Parser component and return (plugin, component_name)."""
        plugin = self.find_plugin(plugin_author, plugin_name)
        if plugin is None:
            return None, None

        for component in plugin.components:
            if component.manifest.kind == Parser.__kind__:
                return plugin, component.manifest.metadata.name
        return plugin, None

    def _get_connected_parser_plugin(
        self, plugin_author: str, plugin_name: str
    ) -> tuple[runtime_plugin_container.PluginContainer, str]:
        """Helper to find a Parser plugin and ensure it's connected.

        Args:
            plugin_author: Author of the plugin.
            plugin_name: Name of the plugin.

        Returns:
            Tuple of (plugin_container, component_name).

        Raises:
            ValueError: If plugin not found, has no Parser component, or is not connected.
        """
        plugin, component_name = self._find_parser_plugin(plugin_author, plugin_name)

        if plugin is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} not found")
        if component_name is None:
            raise ValueError(
                f"Plugin {plugin_author}/{plugin_name} has no Parser component"
            )
        if plugin._runtime_plugin_handler is None:
            raise ValueError(f"Plugin {plugin_author}/{plugin_name} is not connected")

        return plugin, component_name

    async def list_parsers(self) -> list[dict[str, typing.Any]]:
        """List all available parsers from plugins.

        Returns a list of parsers with their supported MIME types.
        """
        parsers: list[dict[str, typing.Any]] = []

        for plugin in self._plugins_for_current_scope():
            if (
                plugin.status
                != runtime_plugin_container.RuntimeContainerStatus.INITIALIZED
            ):
                continue

            for component in plugin.components:
                if component.manifest.kind == Parser.__kind__:
                    meta = component.manifest.metadata
                    supported_mime_types = component.manifest.spec.get(
                        "supported_mime_types", []
                    )

                    parsers.append(
                        {
                            "plugin_id": f"{plugin.manifest.metadata.author}/{plugin.manifest.metadata.name}",
                            "plugin_author": plugin.manifest.metadata.author,
                            "plugin_name": plugin.manifest.metadata.name,
                            "name": meta.label or meta.name,
                            "description": meta.description,
                            "supported_mime_types": supported_mime_types,
                        }
                    )
        return parsers

    async def parse_document(
        self,
        plugin_author: str,
        plugin_name: str,
        context_data: dict[str, typing.Any],
        file_bytes: bytes,
    ) -> dict[str, typing.Any]:
        """Call plugin to parse a document."""
        plugin, _ = self._get_connected_parser_plugin(plugin_author, plugin_name)
        resp = await plugin._runtime_plugin_handler.parse_document(
            context_data, file_bytes
        )
        return resp


def _format_plugin_diagnostic(diagnostic: dict[str, typing.Any]) -> str:
    code = diagnostic.get("code") or "plugin_diagnostic"
    message = diagnostic.get("message") or "Plugin diagnostic"
    query = diagnostic.get("query")
    query_id = None
    event_name = None
    stage = None
    if isinstance(query, dict):
        query_id = query.get("query_id")
        event_name = query.get("event_name")
        stage = query.get("stage")

    delivery = diagnostic.get("delivery")
    error_type = None
    error_message = None
    if isinstance(delivery, dict):
        error_type = delivery.get("error_type")
        error_message = delivery.get("error_message")

    parts = [f"[{code}] {message}"]
    if query_id is not None:
        parts.append(f"query_id={query_id}")
    if event_name:
        parts.append(f"event={event_name}")
    if stage:
        parts.append(f"stage={stage}")
    if error_type or error_message:
        error = f"{error_type}: {error_message}" if error_type else str(error_message)
        parts.append(f"delivery_error={error}")

    return " | ".join(parts)


def _to_plugin_diagnostic(
    diagnostic: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    details: dict[str, typing.Any] = {}
    original_details = diagnostic.get("details")
    if isinstance(original_details, dict):
        details.update(original_details)

    query = diagnostic.get("query")
    if isinstance(query, dict):
        for key in ("query_id", "event_name", "stage"):
            if key in query and key not in details:
                details[key] = query[key]

    delivery = diagnostic.get("delivery")
    if isinstance(delivery, dict) and "delivery_error" not in details:
        error_type = delivery.get("error_type")
        error_message = delivery.get("error_message")
        if error_type and error_message:
            details["delivery_error"] = f"{error_type}: {error_message}"
        elif error_message:
            details["delivery_error"] = error_message

    if "message_chain" in diagnostic and "message_chain" not in details:
        details["message_chain"] = diagnostic["message_chain"]

    return {
        "level": diagnostic.get("level", "ERROR"),
        "code": diagnostic.get("code", "plugin_diagnostic"),
        "message": diagnostic.get("message", "Plugin diagnostic"),
        "details": details,
    }


def _dump_reply_message_chain(
    event_context: EventContext,
) -> list[dict[str, typing.Any]] | None:
    reply_message_chain = getattr(event_context.event, "reply_message_chain", None)
    if reply_message_chain is None:
        return None
    return reply_message_chain.model_dump()


def _plugin_ref(
    plugin: runtime_plugin_container.PluginContainer,
) -> dict[str, str]:
    return {
        "author": str(plugin.manifest.metadata.author),
        "name": str(plugin.manifest.metadata.name),
    }
