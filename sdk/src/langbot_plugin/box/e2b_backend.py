from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import inspect
import json
import logging
import os
import posixpath
import re
import shlex
import time
import uuid
from dataclasses import dataclass
from urllib.parse import quote

import httpx


from ..artifact import build_tree_manifest, load_tree_manifest
from ..runtime.bounded_executor import run_blocking_with_backpressure
from .backend import MeteredSandboxBackend, _MAX_RAW_OUTPUT_BYTES
from .errors import (
    BoxAdmissionError,
    BoxError,
    BoxSessionNotFoundError,
    BoxValidationError,
)
from .facts import BoundedCounter
from .e2b_recovery import (
    E2BCreateBusy,
    E2BCreateRejected,
    E2BCreateUnconfirmed,
    MANAGED_OWNER,
    managed_sandbox_states,
)
from .models import (
    ARTIFACT_MOUNT_ROOT,
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxHostMountMode,
    BoxNetworkMode,
    BoxSessionInfo,
    BoxSpec,
    E2BConnectionConfig,
)
from .security import validate_sandbox_security

_MAX_E2B_SYNC_FILES = 2048
_MAX_E2B_SYNC_ENTRIES = 2048
_MAX_E2B_SYNC_FILE_BYTES = 10 * 1024 * 1024
_MAX_E2B_SYNC_TOTAL_BYTES = 256 * 1024 * 1024
_E2B_UPLOAD_BATCH_FILES = 32
_E2B_UPLOAD_BATCH_BYTES = 8 * 1024 * 1024
_E2B_DOWNLOAD_CONCURRENCY = 8
_ARTIFACT_ROOT = "/opt/langbot-artifact-cache"


def _read_e2b_host_file_limited(path: str) -> bytes:
    if os.path.getsize(path) > _MAX_E2B_SYNC_FILE_BYTES:
        raise ValueError("E2B host sync file exceeds the size limit")
    with open(path, "rb") as file:
        body = file.read(_MAX_E2B_SYNC_FILE_BYTES + 1)
    if len(body) > _MAX_E2B_SYNC_FILE_BYTES:
        raise ValueError("E2B host sync file exceeds the size limit")
    return body


def _write_e2b_host_file(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as file:
        file.write(data)


def _build_e2b_host_manifest(host_root: str) -> tuple[str, dict]:
    """Build the same canonical tree digest used by published Skill revisions."""

    return build_tree_manifest(
        host_root,
        max_files=_MAX_E2B_SYNC_FILES,
        max_total_bytes=_MAX_E2B_SYNC_TOTAL_BYTES,
        skip_directories={".git", ".venv", "__pycache__", "node_modules"},
        subject="E2B immutable mount",
    )


# E2B sandbox uses /home/user as the default writable directory
# We map /workspace to /home/user/workspace for compatibility
E2B_DEFAULT_WORKDIR = "/home/user"
E2B_WORKSPACE_DIR = "/home/user/workspace"
_E2B_SANDBOX_USER = "user"

# Lazy imports for e2b - only imported when actually needed
_e2b_available: bool | None = None
_AsyncSandbox = None
_CommandResult = None


@dataclass
class _ActiveOperations:
    active_count: int = 0
    suppress_restore: bool = False
    restore_timeout: int | None = None


# Durable sessions and backend instances can share one remote sandbox.
_active_operations: dict[tuple[str | None, str | None, str], _ActiveOperations] = {}


def _check_e2b_available(force: bool = False) -> bool:
    """Check if e2b package is available (cached result).

    Args:
        force: If True, re-check even if cached result exists.
    """
    global _e2b_available, _AsyncSandbox, _CommandResult
    if _e2b_available is not None and not force:
        return _e2b_available

    try:
        from e2b import AsyncSandbox, CommandResult

        _AsyncSandbox = AsyncSandbox
        _CommandResult = CommandResult
        _e2b_available = True
    except ImportError:
        _e2b_available = False

    return _e2b_available


#: Marks the sandbox that keeps a durable workspace with whose it is.
_DURABLE_METADATA = "langbot-durable-workspace"
_DURABLE_NETWORK_METADATA = "langbot-durable-network"
#: Without a Runtime to pause it, a durable sandbox pauses by itself after this long.
_DURABLE_TIMEOUT_SEC = 900


def _resolve_sandbox_timeout(spec: BoxSpec, *, durable: bool) -> int | None:
    if spec.idle_ttl_sec is not None:
        return spec.idle_ttl_sec
    return _DURABLE_TIMEOUT_SEC if durable else None


def _reset_e2b_cache() -> None:
    """Reset the e2b availability cache, forcing re-check on next call."""
    global _e2b_available, _AsyncSandbox, _CommandResult
    _e2b_available = None
    _AsyncSandbox = None
    _CommandResult = None
    _active_operations.clear()


def _adapt_path_for_e2b(path: str) -> str:
    """Adapt paths for E2B sandbox environment.

    E2B sandbox doesn't have /workspace by default, so we map it to
    /home/user/workspace which is writable.
    """
    if path == "/workspace" or path.startswith("/workspace/"):
        return path.replace("/workspace", E2B_WORKSPACE_DIR, 1)
    return path


def _rewrite_command_paths_for_e2b(command: str) -> str:
    """Rewrite LangBot's logical /workspace paths for E2B's real writable path."""
    return re.sub(r"(?<![\w.-])/workspace(?=$|/|[^\w.-])", E2B_WORKSPACE_DIR, command)


def _drop_shield_exception_log(operation: "asyncio.Future") -> None:
    """Detach asyncio 3.14's shielded-future exception logger from ``operation``.

    ``asyncio.shield`` attaches ``_log_on_exception`` through a done-callback, so
    it is only present after the loop has run the cancelled outer future's
    callback. Removing an absent callback is a no-op, which keeps this safe on
    earlier interpreters that never install it.
    """
    logger = getattr(asyncio.tasks, "_log_on_exception", None)
    if logger is not None:
        operation.remove_done_callback(logger)


class E2BSandboxBackend(MeteredSandboxBackend):
    """E2B/CubeSandbox sandbox backend.

    Supports both E2B cloud service and self-hosted CubeSandbox.
    Configuration sources (priority from high to low):
    1. Environment variables: E2B_API_KEY, E2B_API_URL, E2B_SANDBOX_URL
    2. Configuration passed via configure() method (from LangBot config.yaml)
    """

    content_addressed_mounts = True
    name = "e2b"
    uses_runtime_directory = False
    resource_limits = {"workspace_quota_mb": True}
    strict_readiness_checks = ("sdk_available",)

    def __init__(
        self,
        logger: logging.Logger,
        connection_config: E2BConnectionConfig | None = None,
    ):
        super().__init__(logger)
        self.connection_config = connection_config
        self._api_key: str | None = None
        self._api_url: str | None = None
        self._sandbox_url: str | None = None
        self._template: str | None = None
        self._config_from_langbot: dict = {}
        self.event_counts = BoundedCounter()

    def session_spec(self, spec: BoxSpec) -> BoxSpec:
        return spec.model_copy(
            update={"host_path": None, "host_path_mode": BoxHostMountMode.NONE}
        )

    def prepare_session(
        self, spec: BoxSpec, *, default_idle_sec: int, managed_grace_sec: int | None
    ) -> tuple[BoxSpec, int | None]:
        prepared = self.session_spec(spec)
        idle = spec.idle_ttl_sec
        if (
            spec.credential_source == "platform"
            and not spec.durable_workspace
            and idle is None
            and default_idle_sec > 0
        ):
            # The provider clock starts before the command. Runtime idle time
            # starts after it, so keep one command and one reaper cycle in reserve.
            prepared.idle_ttl_sec = default_idle_sec
            if managed_grace_sec is not None:
                idle = default_idle_sec
                prepared.idle_ttl_sec = min(86400, idle + managed_grace_sec)
        return prepared, idle

    def configure(self, config: dict) -> None:
        """Apply configuration from LangBot config.yaml.

        Environment variables take precedence over config.yaml values.
        """
        self._config_from_langbot = config
        # Reset cache to force re-check if e2b package was installed later
        _reset_e2b_cache()

    def _safe_error(self, error: Exception) -> str:
        if self.connection_config is not None:
            # Custom services can echo request credentials in error bodies.
            status = getattr(error, "status_code", None)
            return type(error).__name__ + (
                f" (HTTP {status})" if isinstance(status, int) else ""
            )
        text = str(error)
        return text.replace(self._api_key, "***") if self._api_key else text

    def _connection_kwargs(self, sandbox_id: str | None = None) -> dict:
        if self.connection_config is not None:
            options = self.connection_config.model_dump(exclude={"template"})
        else:
            options = {}
            if self._api_key:
                options["api_key"] = self._api_key
            if self._api_url:
                endpoint = self._api_url.strip().rstrip("/")
                if endpoint.lower().startswith(("http://", "https://")):
                    options["api_url"] = endpoint
                elif endpoint:
                    options["domain"] = endpoint
            if self._sandbox_url:
                sandbox_endpoint = self._sandbox_url.strip().rstrip("/")
                if sandbox_endpoint:
                    options["sandbox_url"] = sandbox_endpoint
        if sandbox_id is not None:
            from e2b.connection_config import ConnectionConfig

            # E2B 2.21.1 omits proxy routing headers on async reconnect.
            options["headers"] = {
                "E2b-Sandbox-Id": sandbox_id,
                "E2b-Sandbox-Port": str(ConnectionConfig.envd_port),
            }
        return options

    def unavailable_reason(self) -> str:
        if not _check_e2b_available():
            return "sdk_missing"
        if not self._api_key:
            return "missing_credentials"
        return "connection_failed"

    async def initialize(self):
        """Load configuration from environment variables (priority) or config.yaml."""
        if self.connection_config is not None:
            self._api_key = self.connection_config.api_key
            self._api_url = self.connection_config.api_url
            self._sandbox_url = self.connection_config.sandbox_url
            self._template = self.connection_config.template
            return
        # Environment variables take precedence
        self._api_key = os.getenv("E2B_API_KEY") or self._config_from_langbot.get(
            "api_key"
        )
        self._api_url = os.getenv("E2B_API_URL") or self._config_from_langbot.get(
            "api_url"
        )
        self._sandbox_url = os.getenv(
            "E2B_SANDBOX_URL"
        ) or self._config_from_langbot.get("sandbox_url")
        self._template = self._config_from_langbot.get("template")

    async def is_available(self) -> bool:
        """Check if E2B backend is available.

        Returns True if:
        1. e2b package is installed
        2. E2B_API_KEY environment variable is set
        """
        if not _check_e2b_available():
            self.logger.info("e2b package not installed")
            return False

        if not self._api_key:
            self.logger.info("E2B_API_KEY not set")
            return False

        return True

    async def get_readiness(
        self,
        *,
        workspace_path: str | None = None,
        strict: bool = False,
    ) -> dict:
        """Return E2B gateway readiness.

        In strict managed-admission mode (BYO or platform E2B), the shared Box
        Runtime only needs the E2B SDK installed to accept per-workspace E2B
        credentials; deployment-level credentials are optional.
        """
        sdk_available = _check_e2b_available()
        credentials_configured = bool(self._api_key)
        return {
            "available": sdk_available
            if strict
            else (sdk_available and credentials_configured),
            "sdk_available": sdk_available,
            "credentials_configured": credentials_configured,
            "error": None if sdk_available else "e2b package not installed",
        }

    async def probe_available(self) -> bool:
        if not await self.is_available():
            return False
        await _AsyncSandbox.list(limit=1, **self._connection_kwargs()).next_items()
        return True

    @staticmethod
    def _provider_status(exc: Exception) -> int | None:
        status = getattr(exc, "status_code", None)
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
        if status is None:
            match = re.match(r"^(401|403|404|429)(?::|\s)", str(exc))
            if match:
                status = int(match.group(1))
        if type(exc).__name__ == "AuthenticationException":
            return 401
        if type(exc).__name__ == "RateLimitException":
            return 429
        return status

    @staticmethod
    def _failure_reason(exc: Exception, stage: str) -> str:
        status = E2BSandboxBackend._provider_status(exc)
        if status == 401:
            return "authentication_failed"
        if status == 403:
            return "permission_denied"
        if status == 404:
            return (
                "template_not_found"
                if stage in ("template_query_failed", "template_creation_failed")
                else "resource_not_found"
            )
        if status == 429:
            return (
                "capacity_limited"
                if stage == "template_creation_failed"
                else "rate_limited"
            )
        if isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException)) or type(
            exc
        ).__name__ in ("TimeoutException", "DeadlineExceeded"):
            return "probe_timeout"
        if isinstance(exc, (httpx.NetworkError, ConnectionError)):
            return "network_error"
        return stage

    async def _inspect_template_readonly(self, options: dict) -> dict:
        """Use the official alias and template-with-builds read APIs only."""
        from e2b.connection_config import ConnectionConfig

        selected = self._template or "base"
        base = ConnectionConfig(**options).api_url.rstrip("/")
        headers = {"X-API-Key": self._api_key}
        async with httpx.AsyncClient(timeout=8) as client:
            alias = await client.get(
                base + "/templates/aliases/" + quote(selected, safe=""), headers=headers
            )
            template_id = selected
            if alias.status_code == 200:
                template_id = alias.json()["templateID"]
            elif alias.status_code == 403:
                return {
                    "available": True,
                    "reason": None,
                    "template_validation": "unsupported",
                }
            elif alias.status_code in (400, 404, 405, 501):
                pass
            else:
                alias.raise_for_status()
            response = await client.get(
                base + "/templates/" + quote(template_id, safe=""),
                params={"limit": 1},
                headers=headers,
            )
            if response.status_code == 403:
                return {
                    "available": True,
                    "reason": None,
                    "template_validation": "unsupported",
                }
            if response.status_code in (404, 405, 501):
                text = response.text[:2048].lower().replace("_", " ").replace("-", " ")
                missing = (
                    response.status_code == 404
                    and "not found" in text
                    and "template" in text
                    and "disabled" not in text
                )
                if missing:
                    return {
                        "available": False,
                        "reason": "template_not_found",
                        "template_validation": "not_found",
                    }
                return {
                    "available": True,
                    "reason": None,
                    "template_validation": "unsupported",
                }
            response.raise_for_status()
            detail = response.json()
            if "builds" in detail:
                ready = any(item.get("status") == "ready" for item in detail["builds"])
            else:
                # CubeSandbox reports readiness directly on the template.
                ready = detail["status"].strip().lower() == "ready"
            return {
                "available": ready,
                "reason": None if ready else "template_not_ready",
                "template_validation": "ready" if ready else "not_ready",
            }

    async def inspect_template(self, *, validate: bool = True) -> dict:
        result = {
            "name": "e2b",
            "available": False,
            "reason": None,
            "managed_processes": False,
            "template_validated": False,
            "template_validation": "failed",
        }
        if not await self.is_available():
            result["reason"] = self.unavailable_reason()
            return result
        options = self._connection_kwargs()
        stage = "template_creation_failed" if validate else "template_query_failed"
        sandbox = None
        try:
            if not validate:
                # Establish service connectivity/auth even when template management APIs are disabled.
                stage = "connection_failed"
                await _AsyncSandbox.list(limit=1, **options).next_items()
                stage = "template_query_failed"
                result.update(await self._inspect_template_readonly(options))
                return result
            sandbox = await _AsyncSandbox.create(
                template=self._template or "base",
                timeout=60,
                request_timeout=15,
                allow_internet_access=False,
                **options,
            )
            stage = "template_execution_failed"
            marker = "langbot-template-" + uuid.uuid4().hex
            output = await sandbox.commands.run(
                "printf " + marker,
                timeout=5,
                request_timeout=8,
                user=_E2B_SANDBOX_USER,
            )
            if output.exit_code != 0 or output.stdout != marker:
                result["reason"] = stage
                return result
            result.update(
                available=True, template_validated=True, template_validation="ready"
            )
        except Exception as exc:
            result["reason"] = self._failure_reason(exc, stage)
        finally:
            if sandbox is not None:
                try:
                    await asyncio.shield(
                        _AsyncSandbox.kill(
                            sandbox.sandbox_id, request_timeout=10, **options
                        )
                    )
                except Exception as exc:
                    result.update(
                        available=False,
                        template_validated=False,
                        reason="template_cleanup_failed",
                        cleanup_reason=self._failure_reason(
                            exc, "template_cleanup_failed"
                        ),
                    )
        return result

    async def start_durable_session(self, spec: BoxSpec, owner: str) -> BoxSessionInfo:
        """Resume the sandbox kept for this owner, or create one that pauses when idle.

        The sandbox itself says whose it is, so nothing is lost with the Runtime.
        """
        validate_sandbox_security(spec)
        if not _check_e2b_available():
            raise BoxError("e2b package not installed")
        from e2b import SandboxQuery, SandboxState

        metadata = {_DURABLE_METADATA: owner}
        timeout = _resolve_sandbox_timeout(spec, durable=True)
        try:
            found = await _AsyncSandbox.list(
                query=SandboxQuery(
                    metadata=metadata,
                    state=[SandboxState.RUNNING, SandboxState.PAUSED],
                ),
                limit=2,
                **self._connection_kwargs(),
            ).next_items()
            matches = [
                item for item in found if item.metadata.get(_DURABLE_METADATA) == owner
            ]
            if len(matches) > 1:
                raise BoxValidationError(
                    "Ambiguous duplicate durable sandboxes for this owner. "
                    "Reset the durable workspace to clean them up."
                )
            kept = matches[0] if matches else None
            if kept is not None:
                network = kept.metadata.get(_DURABLE_NETWORK_METADATA)
                if network is None:
                    # Older LangBot versions left network policy to the provider.
                    try:
                        info = await _AsyncSandbox.get_info(
                            sandbox_id=kept.sandbox_id, **self._connection_kwargs()
                        )
                    except Exception as exc:
                        raise BoxError(
                            "Could not inspect the existing durable sandbox before resuming: "
                            f"{self._safe_error(exc)}. Reset deletes the remote sandbox."
                        ) from None
                    internet = getattr(info, "allow_internet_access", None)
                    if not isinstance(internet, bool):
                        raise BoxValidationError(
                            "Cannot verify the existing durable sandbox's network policy. "
                            "Recover its files through your E2B provider before using Reset, "
                            "which deletes the remote sandbox."
                        )
                    network = (
                        BoxNetworkMode.ON.value
                        if internet
                        else BoxNetworkMode.OFF.value
                    )
                if network != spec.network.value:
                    raise BoxValidationError(
                        "The existing durable sandbox uses a different or unknown network "
                        "policy. Back up its files before using Reset to change network access."
                    )
                # Connecting resumes a paused sandbox.
                await _AsyncSandbox.connect(
                    sandbox_id=kept.sandbox_id,
                    timeout=timeout,
                    **self._connection_kwargs(kept.sandbox_id),
                )
                session = self._session_info(spec, kept.sandbox_id)
            else:
                session = await self._create_session(
                    spec,
                    metadata={
                        **metadata,
                        _DURABLE_NETWORK_METADATA: spec.network.value,
                    },
                    timeout=timeout,
                    lifecycle={"on_timeout": "pause"},
                )
        except BoxError:
            raise
        except Exception as exc:
            raise BoxError(
                f"Failed to resume E2B sandbox: {self._safe_error(exc)}"
            ) from None
        session._e2b_timeout_sec = timeout
        session._durable_owner = owner
        return session

    def recovery_connection(self) -> dict[str, str]:
        """Freeze only the control endpoint and key, never a sandbox proxy."""
        from e2b.connection_config import ConnectionConfig

        options = self._connection_kwargs()
        if not options.get("api_key"):
            raise BoxError("Managed E2B cleanup requires explicit provider credentials")
        config = ConnectionConfig(**options)
        if config.debug:
            raise BoxError("Managed E2B cleanup requires a live control endpoint")
        return {"api_key": options["api_key"], "api_url": config.api_url}

    async def start_managed_session(self, spec: BoxSpec, owner: str) -> BoxSessionInfo:
        session = await self._create_session(
            spec,
            timeout=_resolve_sandbox_timeout(spec, durable=False),
            metadata={MANAGED_OWNER: owner},
        )
        session._e2b_managed_owner = owner
        return session

    async def _managed_state(
        self, session: BoxSessionInfo, *, include_pausing: bool = False
    ) -> str | None:
        owner = session._e2b_managed_owner
        if not owner:
            raise BoxError("Missing managed E2B owner")
        try:
            states = await asyncio.wait_for(
                managed_sandbox_states(
                    self.recovery_connection(),
                    owner,
                    include_pausing=include_pausing,
                    expected_id=session.backend_session_id,
                ),
                timeout=15,
            )
        except Exception as exc:
            raise BoxError(
                f"Cannot verify managed E2B state ({type(exc).__name__})"
            ) from None
        if not states:
            return None
        state = states.get(session.backend_session_id)
        if state not in ("running", "paused"):
            raise BoxError("Cannot confirm the managed E2B sandbox identity and state")
        return state

    async def pause_managed_session(self, session: BoxSessionInfo) -> None:
        """A lost reply can still leave the sandbox paused. Never replace it."""
        if not _check_e2b_available() or not session._e2b_managed_owner:
            raise BoxError("Managed E2B pause is unavailable")
        try:
            paused = await _AsyncSandbox.pause(
                sandbox_id=session.backend_session_id,
                request_timeout=15,
                **self.recovery_connection(),
            )
        except Exception:
            paused = None
        # E2B 2.21 returns the ID for both success and conflict. Later SDKs
        # return True for success, False for conflict. Check ambiguous outcomes.
        if (
            paused is not True
            and await self._managed_state(session, include_pausing=True) != "paused"
        ):
            raise BoxError("The managed E2B sandbox is not confirmed paused")

    async def resume_managed_session(self, session: BoxSessionInfo) -> None:
        """Reconnect the original VM without creating a replacement on error."""
        if not _check_e2b_available() or not session._e2b_managed_owner:
            raise BoxError("Managed E2B resume is unavailable")
        from e2b.exceptions import SandboxNotFoundException

        sandbox_id = session.backend_session_id
        options = self._connection_kwargs(sandbox_id)
        if session._e2b_timeout_sec is not None:
            options["timeout"] = session._e2b_timeout_sec
        idle = dt.datetime.now(dt.timezone.utc) - session.last_used_at
        started = time.monotonic()
        outcome = "cancelled"
        try:
            await self._connect_session(session, request_timeout=30, **options)
            outcome = "connected"
        except Exception as exc:
            outcome = type(exc).__name__
            if (
                isinstance(exc, SandboxNotFoundException)
                and session.credential_source == "platform"
                and not session.durable_workspace
            ):
                # A connect 404 alone can be transient. Require both an owner
                # listing miss and a typed not-found from the detail request.
                outcome = "unverified"
                if not await self.is_session_alive(session):
                    outcome = "confirmed_missing"
                    raise BoxSessionNotFoundError(
                        "Platform sandbox expired before resume"
                    ) from None
                outcome = "still_present"
            raise BoxError(
                f"Cannot resume managed E2B sandbox ({type(exc).__name__})"
            ) from None
        finally:
            self.event_counts.add(f"resume.{outcome}")
            self.logger.info(
                "box_e2b_resume sandbox_ref=%s session_ref=%s outcome=%s "
                "provider_timeout_sec=%s idle_sec=%.1f resume_ms=%.1f",
                hashlib.sha256(sandbox_id.encode()).hexdigest()[:16],
                hashlib.sha256(session.session_generation.encode()).hexdigest()[:16]
                if session.session_generation
                else None,
                outcome,
                session._e2b_timeout_sec,
                max(0.0, idle.total_seconds()),
                (time.monotonic() - started) * 1000,
            )

    @staticmethod
    async def _connect_session(session: BoxSessionInfo, **options):
        # Commands, transfers and quota checks each get their own SDK handle.
        # Verify the target before passing credentials or files to the guest.
        managed = session._e2b_managed_owner is not None
        if managed:
            options["debug"] = False
        sandbox = await _AsyncSandbox.connect(
            sandbox_id=session.backend_session_id, **options
        )
        if (
            managed
            and getattr(sandbox, "sandbox_id", None) != session.backend_session_id
        ):
            raise BoxError("E2B resumed a different sandbox")
        return sandbox

    async def start_session(self, spec: BoxSpec) -> BoxSessionInfo:
        return await self._create_session(
            spec, timeout=_resolve_sandbox_timeout(spec, durable=False)
        )

    async def _create_session(
        self,
        spec: BoxSpec,
        *,
        metadata: dict | None = None,
        timeout: int | None = None,
        **options,
    ) -> BoxSessionInfo:
        """Create a new E2B sandbox session.

        Maps BoxSpec fields to AsyncSandbox.create() parameters:
        - template: spec.image (E2B template ID)
        - envs: spec.env
        - timeout: sandbox lifetime timeout (not command timeout)
        - metadata: CubeSandbox host-mount configuration
        """
        validate_sandbox_security(spec)

        if not _check_e2b_available():
            raise BoxError("e2b package not installed")

        # Adapt paths for E2B environment
        mount_path = _adapt_path_for_e2b(spec.mount_path)

        # Build create parameters
        create_kwargs = dict(options)
        create_kwargs["allow_internet_access"] = spec.network == BoxNetworkMode.ON
        if timeout is not None:
            create_kwargs["timeout"] = timeout

        # Template - use spec.image if provided, otherwise configured template, otherwise E2B default
        if spec.image and spec.image != "rockchin/langbot-sandbox:latest":
            create_kwargs["template"] = spec.image
        elif self._template:
            create_kwargs["template"] = self._template

        # Environment variables
        if spec.env:
            create_kwargs["envs"] = spec.env

        # Older SDKs and fixed-size templates only expose the allocation via get_info.
        if spec.credential_source == "platform" and float(spec.cpus).is_integer():
            params = inspect.signature(_AsyncSandbox.create).parameters
            if "cpu_count" in params and "memory_mb" in params:
                create_kwargs.update(cpu_count=int(spec.cpus), memory_mb=spec.memory_mb)

        # API key and endpoints (for E2B / CubeSandbox self-deployment)
        create_kwargs.update(self._connection_kwargs())

        # Build metadata for CubeSandbox host-mount
        metadata = dict(metadata or {})
        if spec.host_path and spec.host_path_mode != BoxHostMountMode.NONE:
            metadata["host-mount"] = json.dumps(
                [
                    {
                        "hostPath": spec.host_path,
                        "mountPath": mount_path,
                        "readOnly": spec.host_path_mode == BoxHostMountMode.READ_ONLY,
                    }
                ]
            )
        if metadata:
            create_kwargs["metadata"] = metadata

        self.logger.info(
            f"LangBot Box backend start_session: backend=e2b "
            f"session_id={spec.session_id} "
            f"template={create_kwargs.get('template', 'default')} "
            f"network={spec.network.value} "
            f"host_path={spec.host_path} host_path_mode={spec.host_path_mode.value} mount_path={mount_path} "
            f"env_keys={sorted(spec.env.keys())}"
        )

        try:
            sandbox = await _AsyncSandbox.create(**create_kwargs)
        except Exception as exc:
            message = f"Failed to create E2B sandbox: {self._safe_error(exc)}"
            # A rejected credential cannot list sandboxes either. Enqueuing
            # it would permanently occupy this workspace's only slot.
            rejected = (400, 401, 403, 404, 405, 422, 429)
            if MANAGED_OWNER in metadata:
                status = self._provider_status(exc)
                if status == 429 or isinstance(
                    exc, (httpx.ConnectError, httpx.ConnectTimeout)
                ):
                    raise E2BCreateBusy(message) from None
                if (status is not None and 500 <= status <= 599) or isinstance(
                    exc, (httpx.TransportError, ConnectionError, TimeoutError)
                ):
                    raise E2BCreateUnconfirmed(message) from None
            if MANAGED_OWNER in metadata and self._provider_status(exc) in rejected:
                raise E2BCreateRejected(message) from None
            raise BoxError(message) from None

        session = self._session_info(spec, sandbox.sandbox_id)
        if spec.credential_source == "platform":
            try:
                if not await self.confirm_platform_allocation(session):
                    raise BoxValidationError("Platform sandbox is not running")
            except BaseException:
                # The failed start will never enter Runtime session cleanup.
                try:
                    await _AsyncSandbox.kill(
                        sandbox_id=sandbox.sandbox_id, **self._connection_kwargs()
                    )
                except Exception as exc:
                    raise BoxError(
                        f"Cannot clean up unverified platform sandbox: {self._safe_error(exc)}"
                    ) from None
                raise
        session._e2b_timeout_sec = timeout
        return session

    def _session_info(self, spec: BoxSpec, sandbox_id: str) -> BoxSessionInfo:
        now = dt.datetime.now(dt.timezone.utc)
        return BoxSessionInfo(
            session_id=spec.session_id,
            backend_name=self.name,
            backend_session_id=sandbox_id,
            image=spec.image,
            network=spec.network,
            host_path=spec.host_path,
            host_path_mode=spec.host_path_mode,
            # Keep the logical mount path in session metadata. The runtime
            # compares future BoxSpec objects against this value when reusing
            # sessions; storing the E2B-internal path here makes every later
            # /workspace request look incompatible.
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

    async def _file_transfer(
        self,
        session: BoxSessionInfo,
        path: str,
        max_bytes: int,
        content: bytes | None,
        *,
        directory_archive: bool = False,
    ) -> bytes | None:
        operation = asyncio.create_task(
            self._file_transfer_once(
                session, path, max_bytes, content, directory_archive=directory_archive
            )
        )
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            # Python 3.14 parks `_log_on_exception` on the inner task via a
            # done-callback once the shield's outer future is cancelled, and that
            # logger writes the raw `repr()` of the failure -- bypassing
            # `_safe_error`, which can echo request credentials. It is attached on
            # the next loop pass, so detach it from a callback rather than by
            # awaiting here (an extra yield lets a fast transfer finish and would
            # change what callers observe on the first cancel).
            asyncio.get_running_loop().call_soon(_drop_shield_exception_log, operation)
            # Keep the session lock until remote publication and cleanup finish.
            while not operation.done():
                try:
                    await asyncio.shield(operation)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not operation.cancelled() and operation.exception() is not None:
                self.logger.warning(
                    "Cancelled E2B file transfer failed during completion: %s",
                    self._safe_error(operation.exception()),
                )
            raise
        except Exception as exc:
            message = self._safe_error(exc)
            if isinstance(exc, BoxError):
                raise type(exc)(message) from None
            if isinstance(exc, ValueError):
                raise ValueError(message) from None
            raise BoxError(f"E2B file transfer failed: {message}") from None

    def _begin_active_operation(
        self, session: BoxSessionInfo, idle_timeout: int | None, active_timeout: int
    ) -> tuple[str | None, str | None, str]:
        key = (self._api_url, self._api_key, session.backend_session_id)
        state = _active_operations.setdefault(key, _ActiveOperations())
        state.active_count += 1
        if idle_timeout is None:
            state.suppress_restore = True
        elif not state.suppress_restore and active_timeout > idle_timeout:
            state.restore_timeout = max(state.restore_timeout or 0, idle_timeout)
        return key

    async def _end_active_operation(
        self, key: tuple[str | None, str | None, str], sandbox
    ) -> None:
        state = _active_operations[key]
        state.active_count -= 1
        if state.active_count:
            return
        del _active_operations[key]
        if (
            sandbox is not None
            and not state.suppress_restore
            and state.restore_timeout is not None
        ):
            try:
                await sandbox.set_timeout(state.restore_timeout)
            except Exception as exc:
                self.logger.debug(
                    "Failed to restore E2B idle timeout: %s", self._safe_error(exc)
                )

    async def _file_transfer_once(
        self,
        session: BoxSessionInfo,
        path: str,
        max_bytes: int,
        content: bytes | None,
        *,
        directory_archive: bool = False,
    ) -> bytes | None:
        from . import file_io

        if not _check_e2b_available():
            raise BoxError("e2b package not installed")
        relative = (
            ""
            if directory_archive and path == session.mount_path
            else file_io.workspace_relative_path(session.mount_path, path)
        )
        if content is not None:
            if session.host_path_mode == BoxHostMountMode.READ_ONLY:
                raise BoxError("Cannot upload into a read-only workspace")
            if len(content) > max_bytes:
                raise ValueError("Workspace file exceeds the transfer size limit")
        connect_kwargs = self._connection_kwargs(session.backend_session_id)
        if session._e2b_timeout_sec is not None:
            connect_kwargs["timeout"] = max(session._e2b_timeout_sec, 30)
        staging = "/tmp/langbot-file-transfer-" + uuid.uuid4().hex
        payload = staging + "/payload"
        workspace = _adapt_path_for_e2b(session.mount_path)
        # The script contains only code and metadata; bytes use the native file API.
        script = inspect.getsource(file_io) + "\nimport hashlib\n"
        sandbox = None
        key = self._begin_active_operation(session, session._e2b_timeout_sec, 30)
        try:
            sandbox = await self._connect_session(
                session, request_timeout=30, **connect_kwargs
            )
            await self._run_e2b_checked(
                sandbox,
                "mkdir -m 0700 " + shlex.quote(staging),
                subject="create file transfer staging",
                user="root",
            )
            if content is not None:
                await sandbox.files.write(
                    payload, content, user="root", request_timeout=30
                )
                digest = hashlib.sha256(content).hexdigest()
                script += (
                    f"content = read_workspace_file({staging!r}, 'payload', {max_bytes!r})\n"
                    f"if hashlib.sha256(content).hexdigest() != {digest!r}:\n"
                    "    raise ValueError('Upload digest mismatch')\n"
                    # Read private staging before dropping privileges for publication.
                    "import pwd\n"
                    f"account = pwd.getpwnam({_E2B_SANDBOX_USER!r})\n"
                    "os.initgroups(account.pw_name, account.pw_gid)\n"
                    "os.setgid(account.pw_gid)\n"
                    "os.setuid(account.pw_uid)\n"
                    f"write_workspace_file({workspace!r}, {relative!r}, content, {max_bytes!r})\n"
                )
                await self._run_e2b_checked(
                    sandbox,
                    "python3 -c " + shlex.quote(script),
                    subject="publish workspace upload",
                    user="root",
                )
                return None
            reader = (
                "archive_workspace_directory"
                if directory_archive
                else "read_workspace_file"
            )
            script += (
                f"content = {reader}({workspace!r}, {relative!r}, {max_bytes!r})\n"
                f"write_workspace_file({staging!r}, 'payload', content, {max_bytes!r})\n"
            )
            await self._run_e2b_checked(
                sandbox,
                "python3 -c " + shlex.quote(script),
                subject="snapshot workspace download",
                user="root",
            )
            stream = await sandbox.files.read(
                payload, format="stream", user="root", request_timeout=30
            )
            body = bytearray()
            try:
                async for chunk in stream:
                    if len(body) + len(chunk) > max_bytes:
                        raise ValueError(
                            "Workspace file exceeds the transfer size limit"
                        )
                    body.extend(chunk)
            finally:
                await stream.aclose()
            return bytes(body)
        finally:
            try:
                if sandbox is not None:
                    cleanup = asyncio.create_task(
                        self._run_e2b_checked(
                            sandbox,
                            "rm -rf -- " + shlex.quote(staging),
                            subject="clean file transfer staging",
                            user="root",
                        )
                    )
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        await asyncio.gather(cleanup, return_exceptions=True)
                        raise
            finally:
                await self._end_active_operation(key, sandbox)

    async def upload_file(
        self, session: BoxSessionInfo, path: str, content: bytes, max_bytes: int
    ) -> None:
        await self._file_transfer(session, path, max_bytes, content)

    async def download_file(
        self, session: BoxSessionInfo, path: str, max_bytes: int
    ) -> bytes:
        content = await self._file_transfer(session, path, max_bytes, None)
        assert content is not None
        return content

    async def download_directory(
        self, session: BoxSessionInfo, path: str, max_bytes: int
    ) -> bytes:
        content = await self._file_transfer(
            session, path, max_bytes, None, directory_archive=True
        )
        assert content is not None
        return content

    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        """Execute a command in the E2B sandbox.

        Reconnects to existing sandbox via AsyncSandbox.connect() and runs command.
        """
        if not _check_e2b_available():
            raise BoxError("e2b package not installed")

        start = dt.datetime.now(dt.timezone.utc)

        # Connect kwargs
        connect_kwargs = self._connection_kwargs(session.backend_session_id)
        idle_timeout = (
            spec.idle_ttl_sec
            if spec.idle_ttl_sec is not None
            else session._e2b_timeout_sec
        )
        if idle_timeout is not None:
            connect_kwargs["timeout"] = max(idle_timeout, spec.timeout_sec)

        # Adapt workdir and logical /workspace command paths for E2B.
        workdir = _adapt_path_for_e2b(spec.workdir)
        command = _rewrite_command_paths_for_e2b(spec.cmd)

        from e2b import CommandExitException, TimeoutException

        sandbox = None
        key = self._begin_active_operation(session, idle_timeout, spec.timeout_sec)
        try:
            try:
                sandbox = await self._connect_session(session, **connect_kwargs)
            except Exception as exc:
                raise BoxError(
                    f"Failed to connect to E2B sandbox: {self._safe_error(exc)}"
                ) from None

            await self._sync_mounts_to_e2b(sandbox, spec)

            # Run the command
            # Note: E2B requires cwd to exist before running command. We create it
            # as part of the command and then run from that directory.
            run_kwargs = {
                "cmd": f"mkdir -p {shlex.quote(workdir)} && cd {shlex.quote(workdir)} && {command}",
                "timeout": spec.timeout_sec,
                "user": _E2B_SANDBOX_USER,
            }
            if spec.env:
                run_kwargs["envs"] = spec.env

            command_started = time.monotonic()
            outcome = "cancelled"
            exit_code = None
            try:
                try:
                    result = await sandbox.commands.run(**run_kwargs)
                except CommandExitException as exc:
                    # Non-zero exits are completed processes, as on local backends.
                    result = exc
                exit_code = result.exit_code
                outcome = "success" if exit_code == 0 else "nonzero_exit"
            except Exception as exc:
                # E2B also subclasses TimeoutException for unreachable and stopped
                # sandboxes. Only a deadline should trigger the runtime's timeout reset.
                if type(exc) is TimeoutException or isinstance(exc, TimeoutError):
                    outcome = "timeout"
                    return BoxExecutionResult(
                        session_id=session.session_id,
                        backend_name=self.name,
                        status=BoxExecutionStatus.TIMED_OUT,
                        exit_code=None,
                        stdout="",
                        stderr=f"Command timed out (limit: {spec.timeout_sec} seconds).",
                        duration_ms=int(
                            (dt.datetime.now(dt.timezone.utc) - start).total_seconds()
                            * 1000
                        ),
                    )
                outcome = type(exc).__name__
                raise BoxError(
                    f"E2B command execution failed: {self._safe_error(exc)}"
                ) from None
            finally:
                sandbox_ref = hashlib.sha256(
                    session.backend_session_id.encode()
                ).hexdigest()[:16]
                session_ref = (
                    hashlib.sha256(session.session_generation.encode()).hexdigest()[:16]
                    if session.session_generation
                    else None
                )
                self.event_counts.add(f"command.{outcome}")
                self.logger.info(
                    f"box_e2b_command sandbox_ref={sandbox_ref} session_ref={session_ref} "
                    f"timeout_sec={spec.timeout_sec} outcome={outcome} exit_code={exit_code} "
                    f"command_ms={(time.monotonic() - command_started) * 1000:.1f}"
                )

            await self._sync_mounts_from_e2b(sandbox, spec)

            duration_ms = int(
                (dt.datetime.now(dt.timezone.utc) - start).total_seconds() * 1000
            )

            # Process output - apply truncation if needed
            stdout = self._truncate_output(result.stdout or "")
            stderr = self._truncate_output(result.stderr or "")

            return BoxExecutionResult(
                session_id=session.session_id,
                backend_name=self.name,
                status=BoxExecutionStatus.COMPLETED,
                exit_code=result.exit_code,
                stdout=stdout,
                stderr=stderr,
                duration_ms=duration_ms,
            )
        finally:
            await self._end_active_operation(key, sandbox)

    async def check_workspace_quota(
        self, session: BoxSessionInfo, limit: int, max_entries: int, phase: str
    ) -> None:
        from . import file_io

        root = _adapt_path_for_e2b(session.mount_path)
        script = (
            inspect.getsource(file_io)
            + f"\nos.makedirs({root!r}, exist_ok=True)\n"
            + f"used, _, exceeded = workspace_usage({root!r}, {limit}, {max_entries})\n"
            + f"print('entries' if exceeded else 'bytes' if used > {limit} else 'ok')\n"
        )
        connect_kwargs = self._connection_kwargs(session.backend_session_id)
        if session._e2b_timeout_sec is not None:
            connect_kwargs["timeout"] = max(session._e2b_timeout_sec, 30)
        sandbox = None
        key = self._begin_active_operation(session, session._e2b_timeout_sec, 30)
        try:
            sandbox = await self._connect_session(
                session, request_timeout=30, **connect_kwargs
            )
            result = await sandbox.commands.run(
                "python3 -I -c " + shlex.quote(script),
                timeout=30,
                request_timeout=30,
                user=_E2B_SANDBOX_USER,
            )
            status = result.stdout.strip()
            if result.exit_code != 0 or status not in {"ok", "bytes", "entries"}:
                raise BoxError("Invalid quota scan response")
        except Exception as exc:
            raise BoxValidationError(
                f"Cannot enforce E2B workspace quota {phase}: {self._safe_error(exc)}"
            ) from None
        finally:
            await self._end_active_operation(key, sandbox)
        if status == "entries":
            raise BoxValidationError(f"E2B workspace entry limit exceeded {phase}")
        if status == "bytes":
            raise BoxValidationError(f"E2B workspace quota exceeded {phase}")

    async def _sync_mounts_to_e2b(self, sandbox, spec: BoxSpec) -> None:
        """Upload Workspace data and atomically materialize immutable mounts."""
        shadowed_paths = self._main_mount_shadow_paths(spec)
        if spec.host_path is not None and spec.host_path_mode != BoxHostMountMode.NONE:
            if spec.host_path_mode == BoxHostMountMode.READ_ONLY:
                await self._materialize_immutable_mount(
                    sandbox,
                    host_root=spec.host_path,
                    remote_root=_adapt_path_for_e2b(spec.mount_path),
                )
            else:
                await self._sync_host_tree_to_e2b(
                    sandbox,
                    host_root=spec.host_path,
                    remote_root=_adapt_path_for_e2b(spec.mount_path),
                    excluded_relative_paths=shadowed_paths,
                )

        for mount in spec.extra_mounts:
            if mount.mode == BoxHostMountMode.NONE:
                continue
            if mount.mode == BoxHostMountMode.READ_ONLY:
                await self._materialize_immutable_mount(
                    sandbox,
                    host_root=mount.host_path,
                    remote_root=_adapt_path_for_e2b(mount.mount_path),
                    expected_digest=mount.content_digest,
                    manifest_path=mount.manifest_path,
                )
            else:
                await self._sync_host_tree_to_e2b(
                    sandbox,
                    host_root=mount.host_path,
                    remote_root=_adapt_path_for_e2b(mount.mount_path),
                )

    async def _materialize_immutable_mount(
        self,
        sandbox,
        *,
        host_root: str,
        remote_root: str,
        expected_digest: str | None = None,
        manifest_path: str | None = None,
    ) -> None:
        """Prepare a verified revision directory, then switch its projection.

        No live mount path is incrementally overwritten. Any interrupted upload
        remains isolated in a staging directory and execution is blocked.
        """

        if manifest_path is not None:
            digest, manifest = await run_blocking_with_backpressure(
                load_tree_manifest,
                manifest_path,
                max_files=_MAX_E2B_SYNC_FILES,
                max_total_bytes=_MAX_E2B_SYNC_TOTAL_BYTES,
                subject="E2B immutable mount",
            )
        else:
            digest, manifest = await run_blocking_with_backpressure(
                _build_e2b_host_manifest,
                host_root,
            )
        if expected_digest is not None and digest != expected_digest:
            raise BoxError(
                "Immutable mount source does not match its declared content_digest "
                f"(expected {expected_digest}, actual {digest})"
            )
        digest_hex = digest[len("sha256:") :]
        ready_root = posixpath.join(_ARTIFACT_ROOT, digest_hex)
        marker_path = posixpath.join(ready_root, "ready")
        if await self._remote_revision_ready(sandbox, marker_path, digest):
            await self._project_remote_revision(
                sandbox,
                ready_root=ready_root,
                remote_root=remote_root,
            )
            return

        staging_root = posixpath.join(
            _ARTIFACT_ROOT,
            f".{digest_hex}.staging-{uuid.uuid4().hex}",
        )
        sealed_root = staging_root + ".sealed"
        staging_package = posixpath.join(staging_root, "package")
        try:
            await self._run_e2b_checked(
                sandbox,
                f"mkdir -p {shlex.quote(_ARTIFACT_ROOT)} && "
                f"chown root:root {shlex.quote(_ARTIFACT_ROOT)} && "
                f"chmod 0755 {shlex.quote(_ARTIFACT_ROOT)} && "
                f"mkdir -p {shlex.quote(staging_package)} && "
                f"chown -R user:user {shlex.quote(staging_root)}",
                subject="create immutable mount staging directory",
                user="root",
            )
            created_directories = {staging_package}
            for entry in manifest["files"]:
                relative = str(entry["path"])
                remote_file = posixpath.join(staging_package, relative)
                remote_directory = posixpath.dirname(remote_file)
                if remote_directory not in created_directories:
                    await self._run_e2b_checked(
                        sandbox,
                        f"mkdir -p {shlex.quote(remote_directory)}",
                        subject="create immutable mount directory",
                    )
                    created_directories.add(remote_directory)
                host_file = os.path.join(host_root, *relative.split("/"))
                data = await run_blocking_with_backpressure(
                    _read_e2b_host_file_limited, host_file
                )
                if (
                    len(data) != entry["size"]
                    or hashlib.sha256(data).hexdigest() != entry["sha256"]
                ):
                    raise BoxError(
                        f"Immutable mount source changed during upload: {relative}"
                    )
                await sandbox.files.write(remote_file, data)
                if entry["executable"]:
                    await self._run_e2b_checked(
                        sandbox,
                        f"chmod 0555 {shlex.quote(remote_file)}",
                        subject="preserve immutable executable mode",
                    )

            manifest_path = posixpath.join(staging_root, "manifest.json")
            manifest_body = json.dumps(
                manifest,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            await sandbox.files.write(manifest_path, manifest_body)
            # Copy into root-only storage so open upload-file handles cannot alter the verified tree.
            await self._run_e2b_checked(
                sandbox,
                f"mkdir -m 0700 {shlex.quote(sealed_root)} && "
                f"cp -R -P {shlex.quote(staging_package)} {shlex.quote(manifest_path)} {shlex.quote(sealed_root)}/ && "
                f"chown -R root:root {shlex.quote(sealed_root)} && "
                f"chmod -R a-w {shlex.quote(sealed_root)}",
                subject="seal immutable mount staging",
                user="root",
            )
            await self._verify_remote_manifest(
                sandbox,
                package_root=posixpath.join(sealed_root, "package"),
                manifest_path=posixpath.join(sealed_root, "manifest.json"),
                expected_digest=digest,
                user="root",
            )
            await self._run_e2b_checked(
                sandbox,
                f"chmod u+w {shlex.quote(sealed_root)} && "
                f"printf %s {shlex.quote(digest)} > {shlex.quote(posixpath.join(sealed_root, 'ready'))} && "
                f"chmod 0555 {shlex.quote(sealed_root)} && "
                f"chmod -R a+rX {shlex.quote(sealed_root)} && "
                f"test ! -e {shlex.quote(ready_root)} && "
                f"mv {shlex.quote(sealed_root)} {shlex.quote(ready_root)}",
                subject="publish immutable mount revision",
                user="root",
            )
        except BaseException as exc:
            if not isinstance(exc, Exception) or isinstance(exc, BoxError):
                raise
            raise BoxError(
                f"Failed to materialize immutable E2B mount: {self._safe_error(exc)}"
            ) from None
        finally:
            try:
                await sandbox.commands.run(
                    f"chmod -R u+w {shlex.quote(staging_root)} {shlex.quote(sealed_root)} 2>/dev/null || true; "
                    f"rm -rf {shlex.quote(staging_root)} {shlex.quote(sealed_root)}",
                    timeout=10,
                    user="root",
                )
            except Exception:
                pass

        await self._project_remote_revision(
            sandbox,
            ready_root=ready_root,
            remote_root=remote_root,
        )

    async def _remote_revision_ready(
        self,
        sandbox,
        marker_path: str,
        expected_digest: str,
    ) -> bool:
        try:
            result = await sandbox.commands.run(
                f"cat {shlex.quote(marker_path)}",
                timeout=10,
            )
        except Exception:
            return False
        marker_matches = (
            getattr(result, "exit_code", 1) == 0
            and str(getattr(result, "stdout", "") or "").strip() == expected_digest
        )
        if not marker_matches:
            return False
        ready_root = posixpath.dirname(marker_path)
        try:
            await self._verify_remote_manifest(
                sandbox,
                package_root=posixpath.join(ready_root, "package"),
                manifest_path=posixpath.join(ready_root, "manifest.json"),
                expected_digest=expected_digest,
            )
        except BoxError:
            return False
        return True

    async def _project_remote_revision(
        self,
        sandbox,
        *,
        ready_root: str,
        remote_root: str,
    ) -> None:
        if remote_root.startswith(ARTIFACT_MOUNT_ROOT + "/"):
            target = posixpath.join(ready_root, "package")
            await self._run_e2b_checked(
                sandbox,
                f"mkdir -p {shlex.quote(ARTIFACT_MOUNT_ROOT)} && "
                f"chown root:root {shlex.quote(ARTIFACT_MOUNT_ROOT)} && "
                f"chmod 0755 {shlex.quote(ARTIFACT_MOUNT_ROOT)} && "
                f"(ln -sT {shlex.quote(target)} {shlex.quote(remote_root)} 2>/dev/null || "
                f'test "$(readlink {shlex.quote(remote_root)})" = {shlex.quote(target)})',
                subject="publish immutable artifact projection",
                user="root",
            )
            return
        await self._run_e2b_checked(
            sandbox,
            f"mkdir -p {shlex.quote(posixpath.dirname(remote_root))} && "
            f"rm -rf {shlex.quote(remote_root)} && "
            f"ln -s {shlex.quote(posixpath.join(ready_root, 'package'))} {shlex.quote(remote_root)}",
            subject="project immutable mount revision",
            user=_E2B_SANDBOX_USER,
        )

    async def _verify_remote_manifest(
        self,
        sandbox,
        *,
        package_root: str,
        manifest_path: str,
        expected_digest: str,
        user: str | None = None,
    ) -> None:
        verifier = """
import hashlib,json,os,stat,sys
root,manifest_path,expected=sys.argv[1:]
if not stat.S_ISDIR(os.lstat(root).st_mode) or not stat.S_ISREG(os.lstat(manifest_path).st_mode):
    raise SystemExit(42)
with open(manifest_path,encoding='utf-8') as f:
    manifest=json.load(f)
actual=[]
for current,dirs,names in os.walk(root,followlinks=False):
    dirs.sort(); names.sort()
    if any(os.path.islink(os.path.join(current,name)) for name in dirs):
        raise SystemExit(42)
    for name in names:
        path=os.path.join(current,name)
        info=os.stat(path,follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode): raise SystemExit(42)
        digest=hashlib.sha256()
        with open(path,'rb') as f:
            while True:
                chunk=f.read(262144)
                if not chunk: break
                digest.update(chunk)
        actual.append({'path':os.path.relpath(path,root).replace(os.sep,'/'),'size':info.st_size,'sha256':digest.hexdigest(),'executable':bool(stat.S_IMODE(info.st_mode)&0o111)})
candidate={'algorithm':'sha256-tree-v1','files':actual,'total_bytes':sum(item['size'] for item in actual)}
body=json.dumps(candidate,ensure_ascii=False,separators=(',',':'),sort_keys=True).encode('utf-8')
if candidate != manifest or 'sha256:'+hashlib.sha256(body).hexdigest() != expected:
    raise SystemExit(42)
""".strip()
        await self._run_e2b_checked(
            sandbox,
            "python3 -c "
            f"{shlex.quote(verifier)} {shlex.quote(package_root)} "
            f"{shlex.quote(manifest_path)} {shlex.quote(expected_digest)}",
            subject="verify immutable mount manifest",
            user=user,
        )

    async def _run_e2b_checked(
        self,
        sandbox,
        command: str,
        *,
        subject: str,
        user: str | None = None,
    ) -> None:
        try:
            kwargs = {"timeout": 30, "request_timeout": 30}
            if user is not None:
                kwargs["user"] = user
            result = await sandbox.commands.run(command, **kwargs)
        except Exception as exc:
            raise BoxError(f"Failed to {subject}: {self._safe_error(exc)}") from None
        if getattr(result, "exit_code", 1) != 0:
            stderr = str(getattr(result, "stderr", "") or "").strip()
            raise BoxError(f"Failed to {subject}: {stderr or 'remote command failed'}")

    async def _sync_mounts_from_e2b(self, sandbox, spec: BoxSpec) -> None:
        """Best-effort download of writable E2B mounts into host paths."""
        if (
            spec.host_path is not None
            and spec.host_path_mode == BoxHostMountMode.READ_WRITE
        ):
            await self._sync_e2b_tree_to_host(
                sandbox,
                remote_root=_adapt_path_for_e2b(spec.mount_path),
                host_root=spec.host_path,
                excluded_relative_paths=self._main_mount_shadow_paths(spec),
            )

        for mount in spec.extra_mounts:
            if mount.mode != BoxHostMountMode.READ_WRITE:
                continue
            await self._sync_e2b_tree_to_host(
                sandbox,
                remote_root=_adapt_path_for_e2b(mount.mount_path),
                host_root=mount.host_path,
            )

    async def _sync_host_tree_to_e2b(
        self,
        sandbox,
        *,
        host_root: str,
        remote_root: str,
        excluded_relative_paths: set[str] | None = None,
    ) -> None:
        """Best-effort sync for public E2B, which has no local bind mounts."""
        if not os.path.isdir(host_root):
            return

        synced_files = 0
        synced_bytes = 0
        pending = []
        pending_bytes = 0

        async def flush():
            nonlocal synced_files, synced_bytes, pending_bytes
            if not pending:
                return
            try:
                if len(pending) == 1:
                    await sandbox.files.write(
                        pending[0]["path"], pending[0]["data"], user=_E2B_SANDBOX_USER
                    )
                else:
                    await sandbox.files.write_files(
                        list(pending), user=_E2B_SANDBOX_USER
                    )
                synced_files += len(pending)
                synced_bytes += pending_bytes
            except Exception as exc:
                self.logger.debug(f"Failed to upload E2B sync batch: {exc}")
                if len(pending) > 1:
                    # A failed batch must not prevent independent files from syncing.
                    for entry in pending:
                        try:
                            await sandbox.files.write(
                                entry["path"], entry["data"], user=_E2B_SANDBOX_USER
                            )
                            synced_files += 1
                            synced_bytes += len(entry["data"])
                        except Exception as file_exc:
                            self.logger.debug(
                                f"Failed to sync host file to E2B {entry['path']}: {file_exc}"
                            )
            pending.clear()
            pending_bytes = 0

        excluded = excluded_relative_paths or set()
        for root, dirs, files in os.walk(host_root):
            rel_dir = os.path.relpath(root, host_root)
            portable_rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            dirs[:] = [
                directory
                for directory in dirs
                if directory not in {".git", "__pycache__", ".venv", "node_modules"}
                and not self._path_is_shadowed(
                    posixpath.join(portable_rel_dir, directory).lstrip("/"),
                    excluded,
                )
            ]
            remote_dir = (
                remote_root
                if rel_dir == "."
                else posixpath.join(remote_root, rel_dir.replace(os.sep, "/"))
            )
            try:
                await sandbox.commands.run(
                    f"mkdir -p {shlex.quote(remote_dir)}",
                    timeout=10,
                    user=_E2B_SANDBOX_USER,
                )
            except Exception as exc:
                self.logger.debug(
                    f"Failed to create E2B sync dir {remote_dir}: {self._safe_error(exc)}"
                )
                continue

            for filename in files:
                relative_file = posixpath.join(portable_rel_dir, filename).lstrip("/")
                if self._path_is_shadowed(relative_file, excluded):
                    continue
                if synced_files + len(pending) >= _MAX_E2B_SYNC_FILES:
                    await flush()
                    return
                host_file = os.path.join(root, filename)
                try:
                    data = await run_blocking_with_backpressure(
                        _read_e2b_host_file_limited,
                        host_file,
                    )
                    if (
                        synced_bytes + pending_bytes + len(data)
                        > _MAX_E2B_SYNC_TOTAL_BYTES
                    ):
                        await flush()
                        return
                    remote_file = posixpath.join(remote_dir, filename)
                    if pending and pending_bytes + len(data) > _E2B_UPLOAD_BATCH_BYTES:
                        await flush()
                    pending.append({"path": remote_file, "data": data})
                    pending_bytes += len(data)
                    if len(pending) >= _E2B_UPLOAD_BATCH_FILES:
                        await flush()
                except Exception as exc:
                    self.logger.debug(
                        f"Failed to sync host file to E2B {host_file}: {self._safe_error(exc)}"
                    )
        await flush()

    async def _sync_e2b_tree_to_host(
        self,
        sandbox,
        *,
        remote_root: str,
        host_root: str,
        excluded_relative_paths: set[str] | None = None,
    ) -> None:
        """Best-effort download of an E2B mount into the matching host path."""
        await run_blocking_with_backpressure(os.makedirs, host_root, exist_ok=True)
        try:
            entries = await sandbox.files.list(remote_root, depth=16)
        except Exception as exc:
            self.logger.debug(
                f"Failed to list E2B mount for sync {remote_root}: {self._safe_error(exc)}"
            )
            return

        synced_files = 0
        synced_bytes = 0
        pending = []

        async def download(remote_path):
            try:
                stream = await sandbox.files.read(
                    remote_path, format="stream", request_timeout=30
                )
                data = bytearray()
                async for chunk in stream:
                    if len(data) + len(chunk) > _MAX_E2B_SYNC_FILE_BYTES:
                        raise ValueError("E2B remote sync file exceeds the size limit")
                    if (
                        synced_bytes + len(data) + len(chunk)
                        > _MAX_E2B_SYNC_TOTAL_BYTES
                    ):
                        raise ValueError("E2B remote sync exceeds the total size limit")
                    data.extend(chunk)
                return bytes(data)
            except Exception as exc:
                self.logger.debug(
                    f"Failed to sync E2B file to host {remote_path}: {exc}"
                )

        async def flush_downloads():
            nonlocal synced_files, synced_bytes
            if len(pending) == 1:
                bodies = [await download(pending[0][0])]
            else:
                bodies = await asyncio.gather(*(download(path) for path, _ in pending))
            # Commit in listing order; failed reads/writes must not consume quota.
            for (remote_path, host_path), data in zip(pending, bodies):
                if data is None:
                    continue
                try:
                    if synced_bytes + len(data) > _MAX_E2B_SYNC_TOTAL_BYTES:
                        raise ValueError("E2B remote sync exceeds the total size limit")
                    await run_blocking_with_backpressure(
                        _write_e2b_host_file, host_path, data
                    )
                    synced_files += 1
                    synced_bytes += len(data)
                except Exception as exc:
                    self.logger.debug(
                        f"Failed to sync E2B file to host {remote_path}: {exc}"
                    )
            pending.clear()

        excluded = excluded_relative_paths or set()
        for entry in entries[:_MAX_E2B_SYNC_ENTRIES]:
            remote_path = str(getattr(entry, "path", "") or "")
            if (
                not remote_path
                or remote_path == remote_root
                or not remote_path.startswith(remote_root + "/")
            ):
                continue
            rel_path = remote_path[len(remote_root) :].lstrip("/")
            if self._path_is_shadowed(rel_path, excluded):
                continue
            real_host_root = os.path.realpath(host_root)
            host_path = os.path.realpath(
                os.path.join(real_host_root, *rel_path.split("/"))
            )
            if not (
                host_path == real_host_root
                or host_path.startswith(real_host_root + os.sep)
            ):
                continue

            entry_type = getattr(getattr(entry, "type", None), "value", "")
            try:
                if entry_type == "dir":
                    await run_blocking_with_backpressure(
                        os.makedirs, host_path, exist_ok=True
                    )
                elif entry_type == "file":
                    if synced_files >= _MAX_E2B_SYNC_FILES:
                        break
                    declared_size = int(getattr(entry, "size", 0) or 0)
                    if declared_size > _MAX_E2B_SYNC_FILE_BYTES:
                        continue
                    pending.append((remote_path, host_path))
                    if len(pending) >= min(
                        _E2B_DOWNLOAD_CONCURRENCY, _MAX_E2B_SYNC_FILES - synced_files
                    ):
                        await flush_downloads()
            except Exception as exc:
                self.logger.debug(
                    f"Failed to sync E2B file to host {remote_path}: {self._safe_error(exc)}"
                )
        if pending:
            await flush_downloads()

    @staticmethod
    def _main_mount_shadow_paths(spec: BoxSpec) -> set[str]:
        main_root = _adapt_path_for_e2b(spec.mount_path).rstrip("/")
        shadowed: set[str] = set()
        for mount in spec.extra_mounts:
            if mount.mode == BoxHostMountMode.NONE:
                continue
            target = _adapt_path_for_e2b(mount.mount_path)
            if target.startswith(main_root + "/"):
                shadowed.add(target[len(main_root) :].lstrip("/"))
        return shadowed

    @staticmethod
    def _path_is_shadowed(relative_path: str, shadowed_paths: set[str]) -> bool:
        normalized = posixpath.normpath(relative_path).lstrip("/")
        return any(
            normalized == shadowed or normalized.startswith(shadowed + "/")
            for shadowed in shadowed_paths
        )

    async def _pause_durable_sandbox(self, sandbox_id: str) -> None:
        from e2b import SandboxState

        options = self._connection_kwargs()
        try:
            paused = await _AsyncSandbox.pause(sandbox_id=sandbox_id, **options)
        except Exception as exc:
            # The request may have reached the provider even if its reply was lost.
            detail = self._safe_error(exc)
        else:
            if paused is True:
                return
            # The SDK maps a conflict to False ("already paused").
            detail = "provider did not confirm the pause"

        try:
            info = await _AsyncSandbox.get_info(sandbox_id=sandbox_id, **options)
        except Exception as exc:
            raise BoxError(
                f"Failed to pause E2B sandbox: {detail}; "
                f"could not verify its state: {self._safe_error(exc)}"
            ) from None
        if (
            getattr(info, "sandbox_id", None) != sandbox_id
            or getattr(info, "state", None) != SandboxState.PAUSED
        ):
            raise BoxError(
                f"Failed to pause E2B sandbox: {detail}; the sandbox is not confirmed paused"
            )

    async def stop_session(self, session: BoxSessionInfo):
        """Pause a retained workspace or kill a disposable sandbox."""
        self.logger.info(
            f"LangBot Box backend stop_session: backend=e2b "
            f"session_id={session.session_id} sandbox_id={session.backend_session_id}"
        )

        if not _check_e2b_available():
            if session._admission_required or session._durable_owner is not None:
                raise BoxError("Cannot confirm E2B sandbox cleanup without the SDK")
            return

        if session._durable_owner is not None and not session._durable_purge:
            await self._pause_durable_sandbox(session.backend_session_id)
            return

        try:
            await _AsyncSandbox.kill(
                sandbox_id=session.backend_session_id,
                **self._connection_kwargs(),
            )
        except Exception as exc:
            if session._admission_required:
                if getattr(exc, "status_code", None) == 404:
                    return
                raise BoxError(
                    f"Failed to stop E2B sandbox: {self._safe_error(exc)}"
                ) from None
            if session._durable_purge:
                raise BoxError(
                    f"Failed to delete E2B sandbox: {self._safe_error(exc)}"
                ) from None
            self.logger.warning(f"Failed to stop E2B sandbox: {self._safe_error(exc)}")

    async def delete_durable_workspace(self, owner: str) -> None:
        if not _check_e2b_available():
            raise BoxError("e2b package not installed")
        from e2b import SandboxQuery, SandboxState

        try:
            pages = _AsyncSandbox.list(
                query=SandboxQuery(
                    metadata={_DURABLE_METADATA: owner},
                    state=[SandboxState.RUNNING, SandboxState.PAUSED],
                ),
                **self._connection_kwargs(),
            )
            while pages.has_next:
                for item in await pages.next_items():
                    if item.metadata.get(_DURABLE_METADATA) == owner:
                        await _AsyncSandbox.kill(
                            sandbox_id=item.sandbox_id, **self._connection_kwargs()
                        )
        except Exception as exc:
            raise BoxError(
                f"Failed to delete E2B durable workspace: {self._safe_error(exc)}"
            ) from None

    def validate_platform_connection(self, spec: BoxSpec) -> None:
        if spec.e2b_config is None:
            raise BoxAdmissionError("Platform usage requires an E2B connection")

    def billing_template(self, spec: BoxSpec, session: BoxSessionInfo) -> str:
        if spec.e2b_config and spec.e2b_config.template:
            return spec.e2b_config.template
        return session.image

    async def confirm_platform_allocation(self, session: BoxSessionInfo) -> bool:
        """Only attest running time for the requested, provider-confirmed size."""
        from e2b.exceptions import SandboxNotFoundException

        try:
            info = await _AsyncSandbox.get_info(
                sandbox_id=session.backend_session_id,
                request_timeout=8,
                **self._connection_kwargs(),
            )
        except Exception as exc:
            if (
                isinstance(exc, SandboxNotFoundException)
                or getattr(exc, "status_code", None) == 404
            ):
                return False
            raise BoxError(
                f"Cannot verify platform sandbox: {self._safe_error(exc)}"
            ) from None
        if getattr(info, "state", None) != "running":
            return False
        if (
            getattr(info, "cpu_count", None) != session.cpus
            or getattr(info, "memory_mb", None) != session.memory_mb
        ):
            raise BoxValidationError(
                "Platform sandbox allocation does not match the configured CPU and memory"
            )
        return True

    async def is_session_alive(self, session: BoxSessionInfo) -> bool:
        """Probe the remote sandbox rather than trusting stale local metadata."""
        owner = session._e2b_managed_owner
        if not _check_e2b_available():
            if owner:
                raise BoxError("Cannot verify managed E2B liveness without the SDK")
            return False
        from e2b import SandboxState

        if owner:
            from e2b import SandboxNotFoundException

            # Some deployments disable GET /sandboxes/{id}. A matching listing
            # is sufficient. A list miss alone must never trigger replacement.
            if await self._managed_state(session) is not None:
                return True
            try:
                info = await _AsyncSandbox.get_info(
                    sandbox_id=session.backend_session_id,
                    request_timeout=10,
                    **self.recovery_connection(),
                )
            except SandboxNotFoundException:
                return False
            except Exception as exc:
                raise BoxError(
                    f"Cannot verify managed E2B liveness ({type(exc).__name__})"
                ) from None
            if (
                info.sandbox_id != session.backend_session_id
                or (info.metadata or {}).get(MANAGED_OWNER) != owner
                or info.state not in (SandboxState.RUNNING, SandboxState.PAUSED)
            ):
                raise BoxError("Cannot verify managed E2B liveness")
            return True

        try:
            info = await _AsyncSandbox.get_info(
                sandbox_id=session.backend_session_id, **self._connection_kwargs()
            )
            state = getattr(info, "state", None)
            if state == SandboxState.PAUSED:
                return session._durable_owner is not None
            return state in (None, SandboxState.RUNNING)
        except Exception as exc:
            self.logger.info(
                "E2B sandbox liveness probe failed for %s: %s",
                session.backend_session_id,
                self._safe_error(exc),
            )
            return False

    def _truncate_output(self, output: str, limit: int = _MAX_RAW_OUTPUT_BYTES) -> str:
        """Truncate output if exceeds the limit."""
        if len(output.encode("utf-8", errors="replace")) > limit:
            # Truncate to approximately the limit
            truncated = output[:limit]
            truncated += f"\n... [output clipped at {limit} bytes]"
            return truncated
        return output
