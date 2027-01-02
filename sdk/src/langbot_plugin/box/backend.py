from __future__ import annotations

import abc
import asyncio
import csv
import dataclasses
import datetime as dt
import logging
import hashlib
import inspect
import io
import json
import os
import re
import shlex
import shutil
import sys
import uuid
import tempfile
from typing import TYPE_CHECKING, Generic, TypeVar

from ..artifact import materialize_tree
from ..runtime import bounded_executor

from .async_utils import (
    await_shielded_deferred_cancel,
    await_shielded_background_detach,
)
from .errors import BoxError, BoxValidationError
from .execution import EnvironmentSpec, ExecutionRequest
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
from .start_recovery import FailedStartAttempt, StartProbeResult
from .workspace_storage import DurableWorkspace

if TYPE_CHECKING:
    from .file_operations import FileRequest
    from .usage import SessionMeter

# Hard cap on raw subprocess output to prevent unbounded memory usage.
# Container timeout already bounds duration, but fast commands can still
# produce large output within the time limit.  After this many bytes the
# remaining output is discarded before decoding.
_MAX_RAW_OUTPUT_BYTES = 1_048_576  # 1 MB per stream
_CLI_CLEANUP_TIMEOUT_SEC = 2.0
_DOCKER_START_TIMEOUT_SEC = 30
_FALSE_VALUES = {"0", "false"}


@dataclasses.dataclass(slots=True)
class _CommandResult:
    return_code: int
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class ManagedLifecycle:
    """Provider semantics only. The Runtime owns transitions and reservations."""

    retains_units: bool = False
    uses_file_pool: bool = False
    retire_on_uncertain: bool = False
    replace_on_network_change: bool = False
    require_running_before_pause: bool = False
    supports_public_assistant: bool = False

    def reserved_units(self, spec: BoxSpec) -> int:
        from .admission_queue import platform_units

        return platform_units(spec) if self.retains_units else 0

    async def pause(self, backend, session: BoxSessionInfo, *, retain_sec: int) -> None:
        # BYO providers own their lease and do not accept a retention override.
        if self.retains_units:
            await backend.pause_managed_session(session, retain_sec=retain_sec)
        else:
            await backend.pause_managed_session(session)


def managed_lifecycle_for(name: str | None) -> ManagedLifecycle:
    """Admission may run before the selected backend is available."""
    from .provider_registry import profile_for

    return profile_for(name).lifecycle


class BaseSandboxBackend(abc.ABC):
    name: str
    instance_id: str = ""
    execution_scoped_mounts: bool = False
    content_addressed_mounts: bool = False
    uses_runtime_directory = True
    explicit_only = False
    scoped = False
    check_quota_after_timeout = True
    supports_artifact_cache_mount: bool = False
    artifact_cache_parent: str | None = None
    handles_workspace_quota_natively: bool = False
    uses_host_windows_cleanup: bool = False
    reports_host_shell: bool = False
    supports_durable_local_workspace: bool = False
    supports_workspace_checkpoints: bool = False
    supports_template_inspection: bool = False
    supports_managed_remote_lifecycle: bool = False
    requires_connection_config_match_on_reuse: bool = False
    supports_platform_allocation: bool = False
    uses_remote_workspace: bool = False
    connection_config: E2BConnectionConfig | None = None

    # A backend must declare the checks it can attest before accepting grants.
    strict_readiness_checks: tuple[str, ...] = ()
    requires_workspace_mount = False

    def __init__(self, logger: logging.Logger):
        self.logger = logger

    def validate_config(self, config: dict) -> None:
        """Reject invalid settings before any provider applies an INIT update."""

    def configure(self, config: dict) -> None:
        """Apply backend-specific settings, if any."""

    def durable_owner_namespace(self) -> str:
        return self.name

    @property
    def managed_lifecycle(self) -> ManagedLifecycle:
        return managed_lifecycle_for(self.name)

    def durable_owner_account(self) -> tuple[str | None, str | None]:
        """Service and account disambiguate remote volumes sharing a namespace."""
        return None, None

    @property
    def supports_managed_processes(self) -> bool:
        return (
            type(self).start_managed_process
            is not BaseSandboxBackend.start_managed_process
        )

    @property
    def supports_durable_workspace_deletion(self) -> bool:
        return (
            type(self).delete_durable_workspace
            is not BaseSandboxBackend.delete_durable_workspace
        )

    async def delete_durable_workspace(self, owner: str) -> None:
        """Delete provider-owned storage when supported."""

    async def check_workspace_quota(
        self, session: BoxSessionInfo, limit_bytes: int, max_entries: int, phase: str
    ) -> None:
        raise NotImplementedError

    async def inspect_template(self, *, validate: bool = False) -> dict | bool:
        raise NotImplementedError

    def for_workspace(self, workspace_uuid: str | None) -> BaseSandboxBackend:
        """Select operator-owned settings for a trusted workspace."""
        return self

    @property
    def supports_hard_resource_limits(self) -> bool:
        return False

    @property
    def resource_limits(self) -> dict[str, bool]:
        """Report only controls this backend can enforce on the execution host."""
        return {}

    def capabilities(self) -> dict:
        """Optional provider details. Existing backends keep their wire format."""
        return {}

    def resolve_image(self, spec: BoxSpec) -> str:
        """Effective image for validating reuse of a previously started session."""
        return spec.image

    def session_spec(self, spec: BoxSpec) -> BoxSpec:
        """Normalize the requested mounts consistently for startup and reuse."""
        return spec

    def reuse_environment(
        self, spec: BoxSpec, session: BoxSessionInfo
    ) -> EnvironmentSpec:
        """Use the provider's resolved image and the Runtime-owned directory."""
        return EnvironmentSpec.from_spec(
            self.session_spec(spec), session=session, image=self.resolve_image(spec)
        )

    def connection_matches(self, spec: BoxSpec) -> bool:
        return self.connection_config == spec.e2b_config

    def connection_fingerprint(self) -> str | None:
        if self.connection_config is None:
            return None
        return hashlib.sha256(
            json.dumps(
                self.connection_config.model_dump(mode="json"), sort_keys=True
            ).encode()
        ).hexdigest()

    def allocation_changed(
        self, spec: BoxSpec, session: BoxSessionInfo, meter: SessionMeter | None
    ) -> bool:
        """A managed connection or priced allocation cannot change in place."""
        if not self.requires_connection_config_match_on_reuse and not isinstance(
            self, MeteredSandboxBackend
        ):
            return False
        return (
            not self.connection_matches(spec)
            or session.credential_source != spec.credential_source
            or (meter is not None and not meter.matches(spec))
        )

    def prepare_session(
        self, spec: BoxSpec, *, default_idle_sec: int, managed_grace_sec: int | None
    ) -> tuple[BoxSpec, int | None]:
        """Keep the provider lease separate from the Runtime idle deadline."""
        return self.session_spec(spec), spec.idle_ttl_sec

    async def probe_failed_start(self, attempt: FailedStartAttempt) -> StartProbeResult:
        return StartProbeResult.UNKNOWN

    async def initialize(self):
        return None

    @abc.abstractmethod
    async def is_available(self) -> bool:
        pass

    def unavailable_reason(self) -> str:
        return "environment_unavailable"

    async def probe_available(self) -> bool:
        return await self.is_available()

    @abc.abstractmethod
    async def start_session(self, spec: BoxSpec) -> BoxSessionInfo:
        pass

    async def execute(
        self, session: BoxSessionInfo, request: ExecutionRequest, spec: BoxSpec
    ) -> BoxExecutionResult:
        """Adapt one command to the backend's legacy launch format at the boundary."""
        return await self.exec(session, request.for_backend(spec, session))

    async def execute_file_operation(
        self, session: BoxSessionInfo, request: FileRequest, spec: BoxSpec
    ) -> BoxExecutionResult:
        """Dispatch typed operations inside the guest unless the provider overrides this."""
        from .file_operations import build_command

        return await self.execute(
            session,
            ExecutionRequest.from_spec(spec, command=build_command(request)),
            spec,
        )

    @abc.abstractmethod
    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        pass

    @abc.abstractmethod
    async def stop_session(self, session: BoxSessionInfo):
        pass

    async def start_durable_session(self, spec: BoxSpec, owner: str) -> BoxSessionInfo:
        """Start a session whose files outlive it.

        Local backends mount the directory the Runtime keeps; a remote one resumes
        what it kept for ``owner``.
        """
        return await self.start_session(spec)

    def _file_workspace_root(self, session: BoxSessionInfo) -> str:
        if not session.host_path or session.host_path_mode == BoxHostMountMode.NONE:
            raise BoxError(f"{self.name} file transfer requires a mapped workspace")
        return session.host_path

    async def upload_file(
        self, session: BoxSessionInfo, path: str, content: bytes, max_bytes: int
    ) -> None:
        from .file_io import workspace_relative_path, write_workspace_file

        if session.host_path_mode == BoxHostMountMode.READ_ONLY:
            raise BoxError("Cannot upload into a read-only workspace")
        relative = workspace_relative_path(session.mount_path, path)
        await bounded_executor.run_blocking_atomic(
            write_workspace_file,
            self._file_workspace_root(session),
            relative,
            content,
            max_bytes,
        )

    async def download_file(
        self, session: BoxSessionInfo, path: str, max_bytes: int
    ) -> bytes:
        from .file_io import read_workspace_file, workspace_relative_path

        relative = workspace_relative_path(session.mount_path, path)
        return await bounded_executor.run_blocking_atomic(
            read_workspace_file, self._file_workspace_root(session), relative, max_bytes
        )

    async def download_directory(
        self, session: BoxSessionInfo, path: str, max_bytes: int
    ) -> bytes:
        from .file_io import archive_workspace_directory, workspace_relative_path

        relative = (
            ""
            if path == session.mount_path
            else workspace_relative_path(session.mount_path, path)
        )
        return await bounded_executor.run_blocking_atomic(
            archive_workspace_directory,
            self._file_workspace_root(session),
            relative,
            max_bytes,
        )

    async def remove_owned_workspace(
        self, session: BoxSessionInfo, owner: tuple[str, int, int]
    ) -> None:
        from .file_io import remove_owned_workspace

        await bounded_executor.run_blocking_cleanup(remove_owned_workspace, owner)

    async def is_session_alive(self, session: BoxSessionInfo) -> bool:
        return True

    async def get_readiness(
        self,
        *,
        workspace_path: str | None = None,
        strict: bool = False,
    ) -> dict:
        """Return backend isolation readiness.

        Generic backends can report availability, but cannot claim the
        cgroup/namespace/mount guarantees required by the managed nsjail mode.
        """

        return {"available": await self.is_available()}

    async def start_managed_process(self, session: BoxSessionInfo, spec):
        raise BoxError(f"{self.name} backend does not support managed processes")

    async def cleanup_orphaned_containers(self, current_instance_id: str = ""):
        """Remove lingering containers from previous runs. No-op by default."""
        pass

    @staticmethod
    def _clip_captured_bytes(
        data: bytes, total_size: int, limit: int = _MAX_RAW_OUTPUT_BYTES
    ) -> str:
        text = data.decode("utf-8", errors="replace").strip()
        if total_size > limit:
            text += f"\n... [raw output clipped at {limit} bytes, {total_size - limit} bytes discarded]"
        return text

    @staticmethod
    async def _read_stream(
        stream: asyncio.StreamReader | None,
        limit: int = _MAX_RAW_OUTPUT_BYTES,
    ) -> tuple[bytes, int]:
        if stream is None:
            return b"", 0

        chunks = bytearray()
        total_size = 0
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            total_size += len(chunk)
            remaining = limit - len(chunks)
            if remaining > 0:
                chunks.extend(chunk[:remaining])

        return bytes(chunks), total_size

    @staticmethod
    async def _terminate_process(
        process: asyncio.subprocess.Process,
        *,
        timeout_sec: float = 2.0,
    ) -> None:
        """Terminate and reap a cancelled backend CLI without orphaning it."""

        if process.returncode is not None:
            return
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


class MeteredSandboxBackend(BaseSandboxBackend):
    """Explicit opt-in for providers that can attest a platform allocation."""

    billing_version = 1
    requires_platform_account = False

    @abc.abstractmethod
    def validate_platform_connection(self, spec: BoxSpec) -> None:
        """Reject unsupported or incomplete platform settings before allocating."""

    @abc.abstractmethod
    async def confirm_platform_allocation(self, session: BoxSessionInfo) -> bool:
        """Confirm running state and resource size. Never infer usage from liveness."""

    def billing_template(self, spec: BoxSpec, session: BoxSessionInfo) -> str:
        return session.image


_Volume = TypeVar("_Volume", bound=DurableWorkspace)


class VolumeSandboxBackend(BaseSandboxBackend, Generic[_Volume]):
    """Backend that attaches a provider-owned volume without a host bind mount."""

    uses_runtime_directory = False
    volume_type: type[_Volume]

    def require_volume(self, volume: DurableWorkspace) -> None:
        if not isinstance(volume, self.volume_type):
            raise BoxValidationError(
                f"{self.name} requires its own workspace storage provider"
            )

    @abc.abstractmethod
    async def start_volume_session(
        self, spec: BoxSpec, volume: _Volume, max_entries: int
    ) -> BoxSessionInfo:
        """Start a writer under the Runtime's existing owner lock."""

    @abc.abstractmethod
    async def delete_volume(self, volume: _Volume, run_blocking) -> None:
        """Remove a verified volume after the Runtime has stopped every writer."""


class CLISandboxBackend(BaseSandboxBackend):
    supports_artifact_cache_mount = True
    content_addressed_mounts = True
    command: str

    def __init__(self, logger: logging.Logger, command: str, backend_name: str):
        super().__init__(logger)
        self.command = command
        self.name = backend_name
        self.cpu_limit_enabled = True
        self._artifact_roots: dict[str, str] = {}
        self._remaps_users: bool | None = None
        self._availability_task: asyncio.Task[bool] | None = None
        self._availability_waiters: dict[asyncio.Task[bool], int] = {}

    def unavailable_reason(self) -> str:
        return (
            "docker_missing"
            if shutil.which(self.command) is None
            else "docker_unreachable"
        )

    async def is_available(self) -> bool:
        if shutil.which(self.command) is None:
            return False

        task = self._availability_task
        if task is None or task.done():
            task = asyncio.create_task(self._probe_availability())
            self._availability_task = task
        self._availability_waiters[task] = self._availability_waiters.get(task, 0) + 1
        try:
            # Share only in-flight work; cancelling one query must not cancel others.
            return await await_shielded_background_detach(task)
        finally:
            self._availability_waiters[task] -= 1
            if not self._availability_waiters[task]:
                del self._availability_waiters[task]
                if self._availability_task is task:
                    self._availability_task = None
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _probe_availability(self) -> bool:
        result = await self._run_command(
            [self.command, "info"], timeout_sec=5, check=False
        )
        return result.return_code == 0 and not result.timed_out

    async def probe_failed_start(self, attempt: FailedStartAttempt) -> StartProbeResult:
        name = attempt.container_name
        if not name:
            return StartProbeResult.UNKNOWN
        if not attempt.workspace_start_pending:
            return (
                StartProbeResult.STOPPED
                if attempt.start_resolved
                else StartProbeResult.NEVER_STARTED
            )
        try:
            result = await self._run_command(
                [self.command, "inspect", "-f", "{{.State.Status}}", name],
                timeout_sec=5,
                check=False,
            )
            if result.timed_out:
                return StartProbeResult.UNKNOWN
            if result.return_code == 0:
                status = result.stdout.strip()
                if status in {"running", "paused", "restarting"}:
                    return StartProbeResult.LIVE
                if status in {"exited", "dead"}:
                    return StartProbeResult.STOPPED
            # A snapshot cannot exclude a delayed create after a lost run reply.
            elif attempt.start_resolved and await self._container_absent(name):
                return StartProbeResult.STOPPED
        except Exception:
            return StartProbeResult.UNKNOWN
        return StartProbeResult.UNKNOWN

    async def _docker_remaps_users(self) -> bool:
        # Only cache a successful probe for this daemon configuration.
        if self._remaps_users is None:
            security = await self._run_command(
                [self.command, "info", "--format", "{{json .SecurityOptions}}"],
                timeout_sec=5,
                check=True,
            )
            if security.timed_out:
                raise BoxError("Docker workspace identity probe timed out")
            try:
                options = json.loads(security.stdout)
            except ValueError as exc:
                raise BoxError("Invalid Docker security options") from exc
            if not isinstance(options, list) or not all(
                isinstance(x, str) for x in options
            ):
                raise BoxError("Invalid Docker security options")
            self._remaps_users = any(
                option.startswith(("name=rootless", "name=userns"))
                for option in options
            )
        return self._remaps_users

    async def start_session(self, spec: BoxSpec) -> BoxSessionInfo:
        container_name = self._build_container_name(spec.session_id)
        spec._start_container_name = container_name
        spec._start_backend_session_id = container_name
        spec._workspace_start_pending = False
        spec._start_resolved = False
        validate_sandbox_security(spec)

        now = dt.datetime.now(dt.timezone.utc)

        args = [
            self.command,
            "run",
            "-d",
        ]

        if not spec.persistent:
            args.append("--rm")

        args.extend(
            [
                "--name",
                container_name,
                "--label",
                "langbot.box=true",
                "--label",
                f"langbot.session_id={spec.session_id}",
                "--label",
                f"langbot.box.instance_id={self.instance_id}",
            ]
        )

        if spec.network == BoxNetworkMode.OFF:
            args.extend(["--network", "none"])

        args.extend(self._build_resource_limit_args(spec))

        local = spec._local_workspace
        target_user = None
        if (
            self.name == "docker"
            and sys.platform.startswith("linux")
            and spec.durable_workspace == "assistant"
            and local is not None
            and local.checkpoints
            and os.geteuid() != 0
            and not await self._docker_remaps_users()
        ):
            target_user = os.geteuid(), os.getegid()
            args.extend(["--user", f"{target_user[0]}:{target_user[1]}"])

        if spec.read_only_rootfs:
            args.append("--read-only")
            args.extend(["--tmpfs", "/tmp:size=64m"])

        if spec.host_path is not None and spec.host_path_mode != BoxHostMountMode.NONE:
            if spec._workspace_bind_identity is not None:
                bind = f"type=bind,src={spec.host_path},dst={spec.mount_path},bind-recursive=disabled"
                if spec.host_path_mode == BoxHostMountMode.READ_ONLY:
                    bind += ",readonly"
                args.extend(["--mount", bind])
            else:
                os.makedirs(spec.host_path, exist_ok=True)
                mount_spec = (
                    f"{spec.host_path}:{spec.mount_path}:{spec.host_path_mode.value}"
                )
                args.extend(["-v", mount_spec])

        # Bind sources are resolved by the daemon, not this process. Anchor the
        # cache under the Runtime's data directory so Docker-socket deployments
        # can mount it from the host daemon.
        if self.artifact_cache_parent is not None:
            os.makedirs(self.artifact_cache_parent, exist_ok=True)
        artifact_root = tempfile.mkdtemp(
            prefix="langbot-box-artifacts-", dir=self.artifact_cache_parent
        )
        os.chmod(artifact_root, 0o755)
        self._artifact_roots[container_name] = artifact_root
        args.extend(["-v", f"{artifact_root}:{ARTIFACT_MOUNT_ROOT}:ro"])
        for mount in spec.extra_mounts:
            if mount.mode != BoxHostMountMode.NONE and not mount.is_content_addressed:
                args.extend(
                    [
                        "-v",
                        f"{mount.host_path}:{mount.mount_path}:{mount.mode.value}",
                    ]
                )

        args.extend([spec.image, "sh", "-lc", "while true; do sleep 3600; done"])

        self.logger.info(
            f"LangBot Box backend start_session: backend={self.name} "
            f"session_id={spec.session_id} container_name={container_name} "
            f"image={spec.image} network={spec.network.value} "
            f"host_path={spec.host_path} host_path_mode={spec.host_path_mode.value} mount_path={spec.mount_path} "
            f"cpus={spec.cpus} cpu_limit_enabled={self.cpu_limit_enabled} "
            f"memory_mb={spec.memory_mb} pids_limit={spec.pids_limit} "
            f"read_only_rootfs={spec.read_only_rootfs} workspace_quota_mb={spec.workspace_quota_mb}"
        )

        session = BoxSessionInfo(
            session_id=spec.session_id,
            backend_name=self.name,
            backend_session_id=container_name,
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

        start_task = None
        rejected = False
        try:
            await self._prepare_artifacts(container_name, spec)
            if local is not None:
                await bounded_executor.run_blocking_atomic(
                    local.begin_docker_start, container_name
                )
                if (
                    spec.durable_workspace == "assistant"
                    and await bounded_executor.run_blocking_atomic(
                        local.needs_docker_migration, target_user
                    )
                ):
                    # Reuse the fenced startup name. Do not launch a guest until the
                    # isolated helper has been confirmed stopped.
                    assert local.bind_identity is not None and target_user is not None
                    try:
                        await await_shielded_deferred_cancel(
                            self._workspace_helper(
                                session,
                                (str(local.path), *local.bind_identity),
                                spec.image,
                                target_user,
                            )
                        )
                    finally:
                        spec._workspace_start_pending = (
                            session._workspace_cleanup_container is not None
                        )
            spec._workspace_start_pending = True
            start_task = asyncio.create_task(
                self._run_command(
                    args, timeout_sec=_DOCKER_START_TIMEOUT_SEC, check=False
                )
            )
            started = await await_shielded_background_detach(start_task)
            spec._start_resolved = not started.timed_out and started.return_code >= 0
            if started.timed_out or started.return_code != 0:
                rejected = not started.timed_out and started.return_code > 0
                raise BoxError(self._format_start_error(started))
            if local is not None:
                await bounded_executor.run_blocking_cleanup(local.confirm_docker_start)
            if spec._workspace_bind_identity is not None:
                # A Docker socket may resolve the same path on a different host.
                device, inode = spec._workspace_bind_identity
                mounted = await self._run_command(
                    [
                        self.command,
                        "exec",
                        container_name,
                        "stat",
                        "-c",
                        "%d:%i",
                        spec.mount_path,
                    ],
                    timeout_sec=10,
                    check=True,
                )
                if mounted.stdout.strip() != f"{device}:{inode}":
                    raise BoxError(
                        "Docker did not mount the expected durable workspace"
                    )
        except BaseException:
            if start_task is not None:
                try:
                    await start_task
                except (FileNotFoundError, PermissionError):
                    # The CLI could not be spawned. No daemon request was issued.
                    spec._workspace_start_pending = False
                except BaseException:
                    pass
            if spec._workspace_start_pending:
                try:
                    removed = await self._run_command(
                        [self.command, "rm", "-f", container_name],
                        timeout_sec=20,
                        check=False,
                    )
                    # A rejected run (e.g. missing image) may never have created
                    # a container. A lost reply cannot be resolved by a snapshot.
                    if not removed.timed_out and (
                        removed.return_code == 0
                        or (rejected and await self._container_absent(container_name))
                    ):
                        spec._workspace_start_pending = False
                        spec._start_resolved = True
                except Exception:
                    self.logger.warning(
                        "Could not confirm removal after failed start of %s",
                        container_name,
                        exc_info=True,
                    )
            self._artifact_roots.pop(container_name, None)
            shutil.rmtree(artifact_root)
            raise

        return session

    async def _prepare_artifacts(self, session_id: str, spec: BoxSpec) -> None:
        for mount in spec.extra_mounts:
            if mount.is_content_addressed:
                root = self._artifact_roots.get(session_id)
                if root is None:
                    raise BoxError(
                        "Immutable artifact cache is unavailable; acquire a new Box"
                    )
                try:
                    await bounded_executor.run_blocking_atomic(
                        materialize_tree,
                        mount.host_path,
                        mount.manifest_path,
                        mount.content_digest,
                        root,
                    )
                except (OSError, ValueError) as exc:
                    raise BoxError(
                        f"Immutable artifact preparation failed: {exc}"
                    ) from exc

    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        await self._prepare_artifacts(session.backend_session_id, spec)
        start = dt.datetime.now(dt.timezone.utc)
        args = [self.command, "exec"]

        for key, value in spec.env.items():
            args.extend(["-e", f"{key}={value}"])

        command = self._build_exec_command(spec.workdir, spec.cmd)
        # Attachment manifests can exceed Windows CreateProcess limits (and
        # POSIX per-argument limits). Keep large scripts out of argv.
        input_data = None
        if len(command.encode("utf-8")) > 8192:
            args.append("-i")
            input_data = command.encode("utf-8")
            command = 'exec sh -lc "$(cat)"'
        args.extend([session.backend_session_id, "sh", "-lc", command])

        cmd_preview = spec.cmd.strip()
        if len(cmd_preview) > 400:
            cmd_preview = f"{cmd_preview[:397]}..."
        self.logger.info(
            f"LangBot Box backend exec: backend={self.name} "
            f"session_id={session.session_id} container_name={session.backend_session_id} "
            f"workdir={spec.workdir} timeout_sec={spec.timeout_sec} "
            f"env_keys={sorted(spec.env.keys())} cmd={cmd_preview}"
        )

        run_options = {"input_data": input_data} if input_data is not None else {}
        result = await self._run_command(
            args,
            timeout_sec=spec.timeout_sec,
            check=False,
            timeout_session=session,
            **run_options,
        )
        duration_ms = int(
            (dt.datetime.now(dt.timezone.utc) - start).total_seconds() * 1000
        )

        if result.timed_out:
            return BoxExecutionResult(
                session_id=session.session_id,
                backend_name=self.name,
                status=BoxExecutionStatus.TIMED_OUT,
                exit_code=None,
                stdout=result.stdout,
                stderr=result.stderr
                or f"Command timed out after {spec.timeout_sec} seconds.",
                duration_ms=duration_ms,
            )

        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=self.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=result.return_code,
            stdout=result.stdout,
            stderr=result.stderr,
            duration_ms=duration_ms,
        )

    async def _container_absent(self, container_name: str) -> bool:
        remaining = await self._run_command(
            [
                self.command,
                "ps",
                "-a",
                "--filter",
                f"name={container_name}",
                "--format",
                "{{.Names}}",
            ],
            timeout_sec=5,
            check=True,
        )
        return (
            not remaining.timed_out
            and remaining.return_code == 0
            and container_name not in remaining.stdout.splitlines()
        )

    async def stop_session(self, session: BoxSessionInfo):
        self.logger.info(
            f"LangBot Box backend stop_session: backend={self.name} "
            f"session_id={session.session_id} container_name={session.backend_session_id}"
        )
        if (
            session._runtime_workspace_owner is not None
            and session._runtime_image_id is None
        ):
            try:
                image = await self._run_command(
                    [
                        self.command,
                        "inspect",
                        "-f",
                        "{{.Image}}",
                        session.backend_session_id,
                    ],
                    timeout_sec=5,
                    check=False,
                )
                if (
                    image.return_code == 0
                    and not image.timed_out
                    and re.fullmatch(r"sha256:[0-9a-f]{64}", image.stdout.strip())
                ):
                    session._runtime_image_id = image.stdout.strip()
            except Exception:
                self.logger.warning(
                    "Cannot record workspace cleanup image; stopping the original container",
                    exc_info=True,
                )
        result = await self._run_command(
            [self.command, "rm", "-f", session.backend_session_id],
            timeout_sec=20,
            check=False,
        )
        if result.return_code != 0 or result.timed_out:
            # A missing container is already stopped; daemon failures are not.
            if not await self._container_absent(session.backend_session_id):
                raise BoxError(
                    self._format_cli_error(
                        result.stderr
                        or f"Failed to remove container {session.backend_session_id}"
                    )
                )
        root = self._artifact_roots.get(session.backend_session_id)
        if root is not None:
            await bounded_executor.run_blocking_cleanup(shutil.rmtree, root)
            self._artifact_roots.pop(session.backend_session_id, None)

    async def upload_file(
        self, session: BoxSessionInfo, path: str, content: bytes, max_bytes: int
    ) -> None:
        try:
            await super().upload_file(session, path, content, max_bytes)
        except PermissionError:
            await self._transfer_workspace_via_cli(session, path, max_bytes, content)

    async def download_file(
        self, session: BoxSessionInfo, path: str, max_bytes: int
    ) -> bytes:
        try:
            return await super().download_file(session, path, max_bytes)
        except PermissionError:
            return await self._transfer_workspace_via_cli(
                session, path, max_bytes, None
            )

    async def download_directory(
        self, session: BoxSessionInfo, path: str, max_bytes: int
    ) -> bytes:
        try:
            return await super().download_directory(session, path, max_bytes)
        except PermissionError:
            return await self._transfer_workspace_via_cli(
                session, path, max_bytes, None, directory_archive=True
            )

    async def _transfer_workspace_via_cli(
        self,
        session: BoxSessionInfo,
        path: str,
        max_bytes: int,
        content: bytes | None,
        *,
        directory_archive: bool = False,
    ) -> bytes:
        from . import file_io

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
        script = inspect.getsource(file_io) + "\nimport signal, sys, hashlib\n"
        script += (
            "def transfer_timeout(signum, frame):\n"
            "    raise TimeoutError('Workspace file transfer timed out')\n"
            "signal.signal(signal.SIGALRM, transfer_timeout)\n"
            "signal.alarm(20)\n"
        )
        if content is None:
            reader = (
                "archive_workspace_directory"
                if directory_archive
                else "read_workspace_file"
            )
            script += (
                f"data = {reader}({session.mount_path!r}, {relative!r}, {max_bytes!r})\n"
                "sys.stdout.buffer.write(data)\n"
                "sys.stdout.buffer.flush()\n"
            )
        else:
            digest = hashlib.sha256(content).hexdigest()
            script += (
                f"data = sys.stdin.buffer.read({len(content) + 1!r})\n"
                f"if len(data) != {len(content)!r} or hashlib.sha256(data).hexdigest() != {digest!r}:\n"
                "    raise ValueError('Workspace upload size or digest mismatch')\n"
                f"write_workspace_file({session.mount_path!r}, {relative!r}, data, {max_bytes!r})\n"
            )
        operation = asyncio.create_task(
            self._run_file_transfer(session, script, max_bytes, content)
        )
        try:
            return await await_shielded_deferred_cancel(operation)
        except asyncio.CancelledError:
            if not operation.cancelled() and operation.exception() is not None:
                self.logger.warning(
                    "Cancelled container file transfer failed during completion: %s",
                    operation.exception(),
                )
            raise

    async def remove_owned_workspace(
        self, session: BoxSessionInfo, owner: tuple[str, int, int]
    ) -> None:
        await await_shielded_deferred_cancel(
            self._remove_owned_workspace_once(session, owner)
        )

    async def _retire_workspace_cleanup(self, session: BoxSessionInfo) -> None:
        name = session._workspace_cleanup_container
        if name is None:
            return
        await self._run_command(
            [self.command, "rm", "-f", "-v", name], timeout_sec=20, check=False
        )
        remaining = await self._run_command(
            [
                self.command,
                "ps",
                "-a",
                "--filter",
                f"name={name}",
                "--format",
                "{{.Names}}",
            ],
            timeout_sec=5,
            check=True,
        )
        if (
            remaining.timed_out
            or remaining.return_code != 0
            or name in remaining.stdout.splitlines()
        ):
            raise BoxError("Workspace cleanup container has not stopped")
        session._workspace_cleanup_container = None

    async def _remove_owned_workspace_once(
        self, session: BoxSessionInfo, owner: tuple[str, int, int]
    ) -> None:
        from . import file_io

        if session._runtime_workspace_owner != owner or session.host_path != owner[0]:
            raise BoxError("Workspace cleanup requires Runtime ownership")
        # A previous helper may still be alive even when it already emptied the root.
        await self._retire_workspace_cleanup(session)
        try:
            await super().remove_owned_workspace(session, owner)
            return
        except PermissionError:
            pass
        image_id = session._runtime_image_id
        if self.name != "docker" or image_id is None:
            raise BoxError("Cannot safely clean this backend's foreign-owned workspace")
        await self._workspace_helper(session, owner, image_id)
        await bounded_executor.run_blocking_cleanup(
            file_io.remove_owned_workspace, owner, empty_only=True
        )

    async def _workspace_helper(
        self,
        session: BoxSessionInfo,
        owner: tuple[str, int, int],
        image_ref: str,
        target_user: tuple[int, int] | None = None,
    ) -> None:
        from . import file_io

        image_result = await self._run_command(
            [self.command, "image", "inspect", image_ref], timeout_sec=5, check=True
        )
        if image_result.timed_out:
            raise BoxError("Workspace image inspection timed out")
        image = json.loads(image_result.stdout)[0]
        image_id = image.get("Id")
        if (
            not isinstance(image_id, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
            or (target_user is None and image_id != image_ref)
            or image.get("Config", {}).get("Volumes")
        ):
            raise BoxError(
                "Workspace cleanup requires an immutable image without declared volumes"
            )
        environment = {}
        for entry in image.get("Config", {}).get("Env") or []:
            key = entry.split("=", 1)[0]
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise BoxError("Unsafe cleanup image environment")
            environment[key] = ""
        environment.update(PATH="/usr/local/bin:/usr/bin:/bin", HOME="/tmp")
        script = inspect.getsource(file_io) + "\nimport signal\n"
        script += (
            "def cleanup_timeout(signum, frame):\n"
            "    raise TimeoutError('Workspace cleanup timed out')\n"
            "signal.signal(signal.SIGALRM, cleanup_timeout)\n"
            "signal.alarm(20)\n"
        )
        if target_user is not None:
            script += f"legacy_workspace_files('/workspace', {owner[1]!r}, {owner[2]!r}, {target_user!r})\n"
        else:
            script += (
                f"clear_workspace_directory('/workspace', {owner[1]!r}, {owner[2]!r})\n"
            )
        mount = io.StringIO()
        csv.writer(mount).writerow(
            [
                "type=bind",
                f"src={owner[0]}",
                "dst=/workspace",
                "bind-recursive=disabled",
            ]
        )
        name = (
            session.backend_session_id
            if target_user
            else "langbot-workspace-cleanup-" + uuid.uuid4().hex
        )
        args = [
            self.command,
            "create",
            "--name",
            name,
            "--pull",
            "never",
            "--restart",
            "no",
            "--user",
            "0:0",
            "--no-healthcheck",
            "--read-only",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "DAC_OVERRIDE",
            "--cap-add",
            "CHOWN" if target_user else "FOWNER",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "128m",
            "--pids-limit",
            "32",
            "--workdir",
            "/",
            "--entrypoint",
            "python3",
            "--label",
            "langbot.box=true",
            "--label",
            f"langbot.box.instance_id={self.instance_id}",
            "--label",
            f"langbot.session_id={session.session_id}",
            "--label",
            "langbot.workspace_cleanup=true",
            "--mount",
            mount.getvalue().rstrip("\r\n"),
        ]
        if self.cpu_limit_enabled:
            args.extend(["--cpus", "0.5"])
        for key, value in environment.items():
            args.extend(["--env", f"{key}={value}"])
        args.extend([image_id, "-I", "-S", "-c", script])
        session._workspace_cleanup_container = name
        try:
            created = await self._run_command(args, timeout_sec=10, check=True)
            if created.timed_out:
                raise BoxError("Workspace helper creation timed out")
            prepared = await self._run_command(
                [self.command, "inspect", name], timeout_sec=5, check=True
            )
            if prepared.timed_out:
                raise BoxError("Workspace mount inspection timed out")
            container = json.loads(prepared.stdout)[0]
            mounts = container.get("Mounts", [])
            if (
                container.get("Image") != image_id
                or len(mounts) != 1
                or mounts[0].get("Type") != "bind"
                or mounts[0].get("Source") != owner[0]
                or mounts[0].get("Destination") != "/workspace"
                or mounts[0].get("RW") is not True
            ):
                raise BoxError("Workspace cleanup mount differs from its Runtime owner")
            result = await self._run_command(
                [self.command, "start", "-a", name], timeout_sec=30, check=True
            )
            if result.timed_out or result.return_code != 0:
                raise BoxError("Workspace cleanup helper failed or timed out")
        finally:
            await self._retire_workspace_cleanup(session)

    async def _run_file_transfer(
        self,
        session: BoxSessionInfo,
        script: str,
        max_bytes: int,
        content: bytes | None,
    ) -> bytes:
        process = await asyncio.create_subprocess_exec(
            self.command,
            "exec",
            "-i",
            session.backend_session_id,
            "python3",
            "-c",
            script,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output_limit = max_bytes + 1 if content is None else 1
        stdout_task = asyncio.create_task(
            self._read_stream(process.stdout, limit=output_limit)
        )
        stderr_task = asyncio.create_task(
            self._read_stream(process.stderr, limit=16384)
        )

        async def complete():
            try:
                if content is not None:
                    process.stdin.write(content)
                    await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()
            await process.wait()
            return await asyncio.gather(stdout_task, stderr_task)

        try:
            (stdout, total), (stderr, stderr_total) = await asyncio.wait_for(
                complete(), timeout=30
            )
        except BaseException:
            await self._terminate_process(process)
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            raise
        if process.returncode != 0:
            diagnostic = self._clip_captured_bytes(stderr, stderr_total, limit=16384)
            raise BoxError(
                self._format_cli_error(diagnostic or "Container file transfer failed")
            )
        if total > max_bytes or (content is not None and total):
            raise BoxError("Container file transfer returned an invalid payload size")
        return stdout

    async def is_session_alive(self, session: BoxSessionInfo) -> bool:
        result = await self._run_command(
            [
                self.command,
                "inspect",
                "-f",
                "{{.State.Running}}",
                session.backend_session_id,
            ],
            timeout_sec=5,
            check=False,
        )
        return result.return_code == 0 and result.stdout.strip().lower() == "true"

    async def cleanup_orphaned_containers(self, current_instance_id: str = ""):
        """Remove only containers left by this instance's previous run."""
        if not current_instance_id:
            return
        self.logger.info(
            "Box cleanup scoped to instance %s; other owners and unlabeled containers are retained",
            current_instance_id,
        )
        result = await self._run_command(
            [
                self.command,
                "ps",
                "-a",
                "--filter",
                "label=langbot.box=true",
                "--filter",
                f"label=langbot.box.instance_id={current_instance_id}",
                "--format",
                '{{.ID}}\t{{.Label "langbot.box.instance_id"}}',
            ],
            timeout_sec=10,
            check=False,
        )
        if result.return_code != 0 or not result.stdout.strip():
            return
        orphan_ids = []
        for line in result.stdout.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t", 1)
            cid = parts[0].strip()
            label_instance = parts[1].strip() if len(parts) > 1 else ""
            if label_instance == current_instance_id:
                orphan_ids.append(cid)
            else:
                self.logger.debug(
                    "Skipping Box container %s: different or missing instance ID", cid
                )
        if not orphan_ids:
            return
        for cid in orphan_ids:
            self.logger.info(f"Cleaning up orphaned Box container: {cid}")
        await self._run_command(
            [self.command, "rm", "-f", *orphan_ids],
            timeout_sec=30,
            check=False,
        )

    async def start_managed_process(
        self, session: BoxSessionInfo, spec
    ) -> asyncio.subprocess.Process:
        args = [self.command, "exec", "-i"]

        for key, value in spec.env.items():
            args.extend(["-e", f"{key}={value}"])

        args.extend(
            [
                session.backend_session_id,
                "sh",
                "-lc",
                self._build_spawn_command(spec.cwd, spec.command, spec.args),
            ]
        )

        self.logger.info(
            f"LangBot Box backend start_managed_process: backend={self.name} "
            f"session_id={session.session_id} container_name={session.backend_session_id} "
            f"cwd={spec.cwd} env_keys={sorted(spec.env.keys())} command={spec.command} args={spec.args}"
        )

        return await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    def _build_container_name(self, session_id: str) -> str:
        normalized = (
            re.sub(r"[^a-zA-Z0-9_.-]+", "-", session_id).strip("-").lower() or "session"
        )
        suffix = uuid.uuid4().hex[:8]
        return f"langbot-box-{normalized[:32]}-{suffix}"

    def _build_resource_limit_args(self, spec: BoxSpec) -> list[str]:
        args: list[str] = []
        if self.cpu_limit_enabled:
            args.extend(["--cpus", str(spec.cpus)])
        args.extend(["--memory", f"{spec.memory_mb}m"])
        args.extend(["--pids-limit", str(spec.pids_limit)])
        return args

    def _build_exec_command(self, workdir: str, cmd: str) -> str:
        quoted_workdir = shlex.quote(workdir)
        return f"mkdir -p {quoted_workdir} && cd {quoted_workdir} && {cmd}"

    def _build_spawn_command(self, cwd: str, command: str, args: list[str]) -> str:
        quoted_cwd = shlex.quote(cwd)
        command_parts = [shlex.quote(command), *[shlex.quote(arg) for arg in args]]
        return f"mkdir -p {quoted_cwd} && cd {quoted_cwd} && exec {' '.join(command_parts)}"

    async def _run_command(
        self,
        args: list[str],
        timeout_sec: int,
        check: bool,
        input_data: bytes | None = None,
        timeout_session: BoxSessionInfo | None = None,
    ) -> _CommandResult:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if input_data is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_task = asyncio.create_task(self._read_stream(process.stdout))
        stderr_task = asyncio.create_task(self._read_stream(process.stderr))

        async def feed_and_wait() -> int:
            if input_data is not None:
                assert process.stdin is not None  # Created with PIPE for input_data.
                try:
                    process.stdin.write(input_data)
                    await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    process.stdin.close()
            return await process.wait()

        cleanup_errors: list[str] = []

        def close_pipes():
            # A sudo/CLI descendant can retain pipes after the child was reaped.
            for stream in (process.stdout, process.stderr):
                transport = getattr(stream, "_transport", None)
                if transport is not None:
                    transport.close()

        async def abort(*, cancelled: bool):
            try:
                process.terminate() if cancelled else process.kill()
            except ProcessLookupError:
                pass
            if timeout_session is not None:
                try:
                    await await_shielded_deferred_cancel(
                        self.stop_session(timeout_session)
                    )
                except Exception as exc:
                    cleanup_errors.append(f"Sandbox cleanup failed: {exc}")
                    self.logger.warning(
                        "Sandbox cleanup failed after aborted exec: %s", exc
                    )
            try:
                await asyncio.wait_for(process.wait(), timeout=_CLI_CLEANUP_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                close_pipes()
                try:
                    await asyncio.wait_for(
                        process.wait(), timeout=_CLI_CLEANUP_TIMEOUT_SEC
                    )
                except asyncio.TimeoutError:
                    cleanup_errors.append("Sandbox CLI did not exit after termination")

        timed_out = False
        try:
            try:
                return_code = await asyncio.wait_for(
                    feed_and_wait(), timeout=timeout_sec
                )
            except asyncio.TimeoutError:
                timed_out = True
                await abort(cancelled=False)
            except asyncio.CancelledError:
                await abort(cancelled=True)
                raise

            try:
                (
                    (stdout_bytes, stdout_total),
                    (stderr_bytes, stderr_total),
                ) = await asyncio.wait_for(
                    asyncio.gather(stdout_task, stderr_task),
                    timeout=_CLI_CLEANUP_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError:
                if not timed_out:
                    raise BoxError(
                        "Sandbox CLI output did not close after command completion"
                    ) from None
                stdout_bytes, stdout_total, stderr_bytes, stderr_total = b"", 0, b"", 0
                cleanup_errors.append(
                    "Sandbox CLI output did not close after termination"
                )
        finally:
            for task in (stdout_task, stderr_task):
                if not task.done():
                    task.cancel()
            close_pipes()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

        if timed_out:
            stderr = self._clip_captured_bytes(stderr_bytes, stderr_total)
            if cleanup_errors:
                stderr = (
                    (stderr + "\n" if stderr else "")
                    + "Command timed out. "
                    + "; ".join(cleanup_errors)
                )
            return _CommandResult(
                return_code=-1,
                stdout=self._clip_captured_bytes(stdout_bytes, stdout_total),
                stderr=stderr,
                timed_out=True,
            )

        stdout = self._clip_captured_bytes(stdout_bytes, stdout_total)
        stderr = self._clip_captured_bytes(stderr_bytes, stderr_total)

        if check and return_code != 0:
            raise BoxError(
                self._format_cli_error(stderr or stdout or "unknown backend error")
            )

        return _CommandResult(
            return_code=return_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
        )

    def _format_start_error(self, result: _CommandResult) -> str:
        # Docker reports a cache miss before its implicit pull. It does not
        # prove the pull failed: the deadline can also expire after the pull.
        stderr = result.stderr
        cold_start = re.search(
            r"^Unable to find image '[^'\r\n]+' locally\r?$", stderr, re.M
        )
        if result.timed_out:
            reason = f"Docker workspace startup timed out after {_DOCKER_START_TIMEOUT_SEC} seconds."
            if cold_start:
                return (
                    f"{reason} Docker reported that the image was not available locally and attempted a pull. "
                    "Verify the configured image on the Box Runtime host before retrying."
                )
            return reason

        diagnostic = stderr.lower()
        if "pull access denied" in diagnostic:
            return "Docker could not pull the sandbox image. Check the configured image name and registry access on the Box Runtime host."
        if "manifest unknown" in diagnostic:
            return "Docker could not find the sandbox image manifest. Check the configured image tag or digest."
        if "no such image:" in diagnostic:
            return "The configured Docker sandbox image was not available locally on the Box Runtime host."
        if cold_start and (
            "failed to resolve reference" in diagnostic
            or "tls handshake timeout" in diagnostic
        ):
            return "Docker could not retrieve the sandbox image. Check registry connectivity and the configured image on the Box Runtime host."
        # A cold pull may have succeeded before an unrelated container error.
        # Preserve existing diagnostics for failures we cannot classify.
        return self._format_cli_error(
            stderr or result.stdout or "unknown backend error"
        )

    def _format_cli_error(self, message: str) -> str:
        message = " ".join(message.split())
        if len(message) > 300:
            message = f"{message[:297]}..."
        return f"{self.name} backend error: {message}"


class DockerBackend(CLISandboxBackend):
    supports_durable_local_workspace = True
    supports_workspace_checkpoints = True
    supports_hard_resource_limits = True

    def durable_owner_namespace(self) -> str:
        return "local-files"

    @property
    def resource_limits(self) -> dict[str, bool]:
        return {
            "cpus": self.cpu_limit_enabled,
            "memory_mb": True,
            "pids_limit": True,
            "workspace_quota_mb": True,
        }

    def __init__(self, logger: logging.Logger):
        super().__init__(logger=logger, command="docker", backend_name="docker")

    async def execute_file_operation(
        self, session: BoxSessionInfo, request: FileRequest, spec: BoxSpec
    ) -> BoxExecutionResult:
        from .file_operations import guest_source, worker_input

        await self._prepare_artifacts(session.backend_session_id, spec)
        start = dt.datetime.now(dt.timezone.utc)
        # Use a fixed worker. Sending the request over stdin avoids a second
        # argv limit inside the container and keeps file contents out of argv.
        result = await self._run_command(
            [
                self.command,
                "exec",
                "-i",
                session.backend_session_id,
                "python3",
                "-I",
                "-S",
                "-c",
                guest_source(),
            ],
            timeout_sec=spec.timeout_sec,
            check=False,
            input_data=worker_input(request),
            timeout_session=session,
        )
        stderr = result.stderr
        if result.timed_out:
            stderr = (
                stderr or f"File operation timed out after {spec.timeout_sec} seconds."
            )
        elif (
            result.return_code
            and "python3" in (stderr or result.stdout)
            and (
                "not found" in (stderr or result.stdout)
                or "no such file" in (stderr or result.stdout).lower()
            )
        ):
            reason = "Python 3 interpreter not found in Box (python3 required for native file tools)"
            stderr = f"{reason}\n{stderr}" if stderr else reason
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=self.name,
            status=BoxExecutionStatus.TIMED_OUT
            if result.timed_out
            else BoxExecutionStatus.COMPLETED,
            exit_code=None if result.timed_out else result.return_code,
            stdout=result.stdout,
            stderr=stderr,
            duration_ms=int(
                (dt.datetime.now(dt.timezone.utc) - start).total_seconds() * 1000
            ),
        )

    async def _probe_availability(self) -> bool:
        # Docker info starts installed CLI plugins to collect their metadata.
        # A status check only needs a response from the configured daemon.
        result = await self._run_command(
            [self.command, "version", "--format", "{{.Server.Version}}"],
            timeout_sec=5,
            check=False,
        )
        return (
            result.return_code == 0
            and not result.timed_out
            and result.stdout.strip() not in ("", "<no value>")
        )

    def configure(self, config: dict) -> None:
        self._remaps_users = None
        raw_value = config.get("cpu_limit_enabled", True)
        if isinstance(raw_value, bool):
            enabled = raw_value
        else:
            enabled = str(raw_value).strip().lower() not in _FALSE_VALUES
        self.cpu_limit_enabled = enabled
        if not enabled:
            self.logger.warning(
                "Docker sandbox CPU limit is disabled by config "
                "(box.docker.cpu_limit_enabled=false); containers will be started without --cpus."
            )
