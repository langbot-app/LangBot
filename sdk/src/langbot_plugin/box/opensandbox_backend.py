"""Optional OpenSandbox backend for explicitly configured, self-hosted Box runtimes."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime as dt
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import shlex
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
import uuid

from .. import artifact
from ..runtime.bounded_executor import run_blocking_with_backpressure
from . import file_io
from .opensandbox_workspace import OpenSandboxWorkspace
from .backend import BaseSandboxBackend, _MAX_RAW_OUTPUT_BYTES
from .errors import (
    BoxBackendUnavailableError,
    BoxError,
    BoxExecutionInterruptedError,
    BoxValidationError,
)
from .models import (
    ARTIFACT_MOUNT_ROOT,
    DEFAULT_BOX_IMAGE,
    DEFAULT_BOX_MOUNT_PATH,
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxHostMountMode,
    BoxMountSpec,
    BoxNetworkMode,
    BoxSessionInfo,
    BoxSpec,
)

if TYPE_CHECKING:
    from opensandbox import Sandbox

_UID = 65534
_ROOT = DEFAULT_BOX_MOUNT_PATH
_SETUP = (
    "import os, stat\n"
    f"root = {_ROOT!r}\n"
    "os.makedirs(root, exist_ok=True)\n"
    "if not stat.S_ISDIR(os.lstat(root).st_mode): raise ValueError('Invalid workspace')\n"
    f"os.chown(root, {_UID}, {_UID})\n"
    "os.chmod(root, 0o700)\n"
)
_DROP_USER = f"os.setgroups([])\nos.setgid({_UID})\nos.setuid({_UID})\n"


@dataclasses.dataclass
class _Remote:
    sandbox: Sandbox
    expires_at: float
    idle: int
    published: set[str] = dataclasses.field(default_factory=set)

    async def ensure_lease(self, timeout: int) -> None:
        # No lifecycle round trip on warm commands with sufficient time left.
        now = time.monotonic()
        minimum = self.idle + timeout + 30
        if self.expires_at >= now + minimum:
            return
        lease = max(600, minimum + 60)
        try:
            await asyncio.wait_for(
                self.sandbox.renew(dt.timedelta(seconds=lease)), timeout=15
            )
        except Exception:
            raise BoxError("Could not extend OpenSandbox session") from None
        self.expires_at = now + lease


class _Output:
    """Consume the SDK stream without retaining an unbounded Execution.logs."""

    def __init__(self):
        self.data = bytearray()
        self.total = 0

    async def receive(self, message):
        chunk = message.text.encode("utf-8", errors="replace")
        self.total += len(chunk)
        self.data.extend(chunk[: _MAX_RAW_OUTPUT_BYTES - len(self.data)])

    def text(self) -> str:
        return BaseSandboxBackend._clip_captured_bytes(bytes(self.data), self.total)


class OpenSandboxBackend(BaseSandboxBackend):
    name = "opensandbox"
    content_addressed_mounts = True

    def __init__(self, logger: logging.Logger, session_ttl_sec: int = 300):
        super().__init__(logger)
        # Never accept endpoints, keys, or arbitrary images from a Box RPC.
        self.url = os.environ.get("LANGBOT_OPENSANDBOX_URL", "").strip()
        self.image = os.environ.get("LANGBOT_OPENSANDBOX_IMAGE", "").strip()
        self._key_file = os.environ.get("LANGBOT_OPENSANDBOX_API_KEY_FILE", "").strip()
        self._ttl = session_ttl_sec
        self._clients: dict[str, _Remote] = {}
        self._reason = "environment_unavailable"

    def _connection(self, *, streaming: bool = False):
        if not (self.url and self.image and self._key_file):
            raise BoxBackendUnavailableError(
                "OpenSandbox requires a URL, image and API key file"
            )
        try:
            from opensandbox.config import ConnectionConfig
        except ImportError:
            self._reason = "opensandbox_sdk_missing"
            raise BoxBackendUnavailableError(
                "Install the opensandbox extra on Box Runtime"
            ) from None
        try:
            url = urlsplit(self.url)
            key = Path(self._key_file).read_text(encoding="utf-8").strip()
            if (
                not key
                or url.scheme not in ("http", "https")
                or not url.hostname
                or url.username is not None
                or url.query
                or url.fragment
                or url.path not in ("", "/")
            ):
                raise ValueError
            return ConnectionConfig(
                domain=url.netloc,
                protocol=url.scheme,
                api_key=key,
                disable_metrics=True,
                follow_redirects=False,
                # Silent commands may run up to the network_extended profile ceiling.
                request_timeout=dt.timedelta(seconds=310 if streaming else 8),
            )
        except (OSError, ValueError):
            raise BoxBackendUnavailableError(
                "Invalid OpenSandbox connection settings"
            ) from None

    def unavailable_reason(self) -> str:
        return self._reason

    async def is_available(self) -> bool:
        self._reason = "environment_unavailable"
        try:
            connection = self._connection()
            from opensandbox import SandboxManager
            from opensandbox.models import SandboxFilter

            async with await SandboxManager.create(
                connection_config=connection
            ) as manager:
                await manager.list_sandbox_infos(SandboxFilter(page_size=1))
            return True
        except Exception as exc:
            if getattr(exc, "status_code", None) in (401, 403):
                self._reason = "opensandbox_authentication_failed"
            return False

    def resolve_image(self, spec: BoxSpec) -> str:
        if spec.image not in (DEFAULT_BOX_IMAGE, self.image):
            raise BoxValidationError("OpenSandbox uses the Runtime-configured image")
        return self.image

    @staticmethod
    def _validate(spec: BoxSpec) -> None:
        if spec.network != BoxNetworkMode.ON or spec.read_only_rootfs:
            raise BoxValidationError(
                "OpenSandbox requires the network_extended Box profile"
            )
        if (
            spec.host_path
            or any(not mount.is_content_addressed for mount in spec.extra_mounts)
            or spec.artifact_mounts
        ):
            raise BoxValidationError(
                "OpenSandbox only accepts Runtime-owned volumes and verified artifacts"
            )
        if (
            spec.mount_path != _ROOT
            or spec.host_path_mode == BoxHostMountMode.READ_ONLY
        ):
            raise BoxValidationError("OpenSandbox requires a writable /workspace")

    async def start_session(self, spec: BoxSpec) -> BoxSessionInfo:
        if spec.durable_workspace:
            raise BoxValidationError("OpenSandbox requires a Runtime-owned volume")
        return await self._start(spec)

    async def start_volume_session(
        self, spec: BoxSpec, volume: OpenSandboxWorkspace, max_entries: int
    ) -> BoxSessionInfo:
        if not spec.durable_workspace:
            raise BoxValidationError("OpenSandbox volumes require a durable workspace")
        return await self._start(spec, volume, max_entries)

    async def _start(
        self,
        spec: BoxSpec,
        volume: OpenSandboxWorkspace | None = None,
        max_entries: int = 0,
    ) -> BoxSessionInfo:
        self._validate(spec)
        image = self.resolve_image(spec)
        connection = self._connection(streaming=True)
        from opensandbox import Sandbox

        volumes = None
        if volume is not None:
            from opensandbox.models.sandboxes import PVC, Volume

            volumes = [
                Volume(
                    name="workspace",
                    mount_path=_ROOT,
                    pvc=PVC(
                        claim_name=volume.name,
                        create_if_not_exists=False,
                        delete_on_sandbox_termination=False,
                    ),
                )
            ]
            await run_blocking_with_backpressure(
                volume.acquire, spec.workspace_quota_mb, max_entries
            )

        idle = spec.idle_ttl_sec or self._ttl
        lease = min(86400, max(600, idle + spec.timeout_sec + 90))
        expires_at = time.monotonic() + lease
        try:
            sandbox = await Sandbox.create(
                image,
                connection_config=connection,
                volumes=volumes,
                resource={"cpu": str(spec.cpus), "memory": f"{spec.memory_mb}Mi"},
                timeout=dt.timedelta(seconds=lease),
                metadata={"langbot-instance": self.instance_id},
            )
        except Exception as exc:
            if volume is not None and getattr(exc, "status_code", None) in (401, 403):
                # An explicit rejection differs from an ambiguous transport failure.
                await run_blocking_with_backpressure(volume.confirm_rejection)
            raise BoxError("Failed to create OpenSandbox session") from None
        try:
            if volume is not None:
                await run_blocking_with_backpressure(volume.confirm_start, sandbox.id)
            await self._python(sandbox, _SETUP)
            now = dt.datetime.now(dt.timezone.utc)
            info = BoxSessionInfo(
                session_id=spec.session_id,
                backend_name=self.name,
                backend_session_id=sandbox.id,
                image=image,
                network=spec.network,
                host_path_mode=spec.host_path_mode,
                persistent=spec.persistent,
                durable_workspace=spec.durable_workspace,
                cpus=spec.cpus,
                memory_mb=spec.memory_mb,
                pids_limit=spec.pids_limit,
                read_only_rootfs=False,
                workspace_quota_mb=spec.workspace_quota_mb,
                credential_source=spec.credential_source,
                created_at=now,
                last_used_at=now,
            )
        except BaseException:
            try:
                await sandbox.destroy()
            except Exception:
                self.logger.warning(
                    "OpenSandbox startup cleanup failed; provider lease remains bounded"
                )
            raise
        self._clients[sandbox.id] = _Remote(sandbox, expires_at, idle)
        return info

    async def is_session_alive(self, session: BoxSessionInfo) -> bool:
        remote = self._clients.get(session.backend_session_id)
        if remote is None:
            return False
        try:
            info = await asyncio.wait_for(remote.sandbox.get_info(), timeout=10)
            return info.status.state == "Running"
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return False
            raise BoxError("Failed to check OpenSandbox session") from None

    async def stop_session(self, session: BoxSessionInfo):
        remote = self._clients.get(session.backend_session_id)
        if remote is None:
            return
        sandbox = remote.sandbox
        try:
            await asyncio.wait_for(sandbox.kill(), timeout=15)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                # Runtime fences the session and retries with the same client.
                raise BoxError("Failed to stop OpenSandbox session") from None
        await sandbox.close()
        self._clients.pop(sandbox.id, None)

    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        self._validate(spec)
        from opensandbox.models.execd import ExecutionHandlers, RunCommandOpts

        remote = self._clients[session.backend_session_id]
        await remote.ensure_lease(spec.timeout_sec)
        sandbox = remote.sandbox
        for mount in spec.extra_mounts:
            await self._publish_artifact(sandbox, mount)
        stdout, stderr = _Output(), _Output()
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(
                sandbox.commands.run(
                    spec.cmd,
                    opts=RunCommandOpts(
                        working_directory=spec.workdir,
                        uid=_UID,
                        gid=_UID,
                        envs={"HOME": _ROOT, **spec.env},
                    ),
                    handlers=ExecutionHandlers(
                        on_stdout=stdout.receive,
                        on_stderr=stderr.receive,
                        skip_accumulation=True,
                    ),
                ),
                timeout=spec.timeout_sec,
            )
        except asyncio.TimeoutError:
            status, code = BoxExecutionStatus.TIMED_OUT, None
        except Exception:
            raise BoxExecutionInterruptedError(
                "OpenSandbox command stream failed"
            ) from None
        else:
            if result.exit_code is None:
                raise BoxExecutionInterruptedError(
                    "OpenSandbox command did not return an exit code"
                )
            status, code = BoxExecutionStatus.COMPLETED, result.exit_code
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=self.name,
            status=status,
            exit_code=code,
            stdout=stdout.text(),
            stderr=stderr.text(),
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    @staticmethod
    async def _python(sandbox: Sandbox, script: str) -> str:
        """Run trusted helpers with isolated imports, never interpolate shell arguments."""
        try:
            result = await asyncio.wait_for(
                sandbox.commands.run("python3 -I -c " + shlex.quote(script)), timeout=30
            )
        except Exception:
            raise BoxError("OpenSandbox workspace operation failed") from None
        if result.exit_code != 0:
            raise BoxError("OpenSandbox workspace operation rejected")
        return "".join(line.text for line in result.logs.stdout).strip()

    async def _publish_artifact(self, sandbox: Sandbox, mount: BoxMountSpec) -> None:
        """Publish a verified tree once per sandbox, outside the untrusted UID's workspace."""
        digest = mount.content_digest
        if not digest or not mount.manifest_path or not mount.is_content_addressed:
            raise BoxValidationError("Expected a Runtime-verified artifact")
        if digest in self._clients[sandbox.id].published:
            return
        stage = "/root/.langbot-artifact-" + uuid.uuid4().hex
        try:
            actual, manifest = await run_blocking_with_backpressure(
                artifact.load_tree_manifest,
                mount.manifest_path,
                max_files=2048,
                max_total_bytes=256 * 1024 * 1024,
            )
            if actual != digest:
                raise BoxError("OpenSandbox artifact digest mismatch")
            await sandbox.files.write_file(
                stage + "/manifest.json", json.dumps(manifest), mode=600
            )
            for entry in manifest["files"]:
                body = await run_blocking_with_backpressure(
                    file_io.read_workspace_file,
                    mount.host_path,
                    entry["path"],
                    entry["size"],
                )
                if hashlib.sha256(body).hexdigest() != entry["sha256"]:
                    raise BoxError("OpenSandbox artifact content changed")
                await sandbox.files.write_file(
                    stage + "/src/" + entry["path"], body, mode=600
                )
            # The same helper used by local Box rechecks bytes, seals modes and
            # renames the complete tree into place before user execution.
            await self._python(
                sandbox,
                inspect.getsource(artifact)
                + "\n"
                + (
                    f"os.makedirs({ARTIFACT_MOUNT_ROOT!r}, mode=0o755, exist_ok=True)\n"
                    f"materialize_tree('{stage}/src', '{stage}/manifest.json', "
                    f"'{digest}', {ARTIFACT_MOUNT_ROOT!r})"
                ),
            )
            self._clients[sandbox.id].published.add(digest)
        except BoxError:
            raise
        except Exception:
            raise BoxError("OpenSandbox artifact publication failed") from None
        finally:
            try:
                await sandbox.files.delete_directories([stage])
            except Exception:
                self.logger.warning("OpenSandbox artifact staging cleanup failed")

    async def check_workspace_quota(
        self, session: BoxSessionInfo, limit: int, max_entries: int, phase: str
    ) -> None:
        script = (
            inspect.getsource(file_io)
            + "\n"
            + _DROP_USER
            + (
                f"used, _, exceeded = workspace_usage({_ROOT!r}, {limit}, {max_entries})\n"
                f"print('entries' if exceeded else 'bytes' if used > {limit} else 'ok')"
            )
        )
        try:
            status = await self._python(
                self._clients[session.backend_session_id].sandbox, script
            )
        except BoxError:
            raise BoxValidationError(
                f"Cannot measure OpenSandbox workspace quota {phase}"
            ) from None
        if status == "entries":
            raise BoxValidationError(
                f"OpenSandbox workspace entry limit exceeded {phase}"
            )
        if status != "ok":
            raise BoxValidationError(f"OpenSandbox workspace quota exceeded {phase}")

    async def upload_file(
        self, session: BoxSessionInfo, path: str, content: bytes, max_bytes: int
    ) -> None:
        if len(content) > max_bytes:
            raise ValueError("Workspace file exceeds the transfer size limit")
        await self._transfer(session, path, max_bytes, content=content)

    async def download_file(
        self, session: BoxSessionInfo, path: str, max_bytes: int
    ) -> bytes:
        return await self._transfer(session, path, max_bytes)

    async def download_directory(
        self, session: BoxSessionInfo, path: str, max_bytes: int
    ) -> bytes:
        return await self._transfer(session, path, max_bytes, archive=True)

    async def _transfer(
        self,
        session: BoxSessionInfo,
        path: str,
        max_bytes: int,
        *,
        content: bytes | None = None,
        archive: bool = False,
    ) -> bytes:
        relative = (
            ""
            if archive and path == _ROOT
            else file_io.workspace_relative_path(_ROOT, path)
        )
        remote = self._clients[session.backend_session_id]
        await remote.ensure_lease(30)
        sandbox = remote.sandbox
        # Only the trusted helper and execd can access the temporary file. All
        # operations inside the workspace run as the same UID as user commands.
        staging = "/root/.langbot-transfer-" + uuid.uuid4().hex
        script = inspect.getsource(file_io) + "\n"
        try:
            if content is not None:
                await sandbox.files.write_file(staging, content, mode=600)
                script += (
                    f"import hashlib\ncontent = read_workspace_file('/root', {os.path.basename(staging)!r}, {max_bytes})\n"
                    f"if hashlib.sha256(content).hexdigest() != {hashlib.sha256(content).hexdigest()!r}: raise ValueError()\n"
                    + _DROP_USER
                    + f"write_workspace_file({_ROOT!r}, {relative!r}, content, {max_bytes})"
                )
                await self._python(sandbox, script)
                return b""
            reader = "archive_workspace_directory" if archive else "read_workspace_file"
            script += (
                f"dest = open({staging!r}, 'xb')\n"
                + _DROP_USER
                + f"with dest: dest.write({reader}({_ROOT!r}, {relative!r}, {max_bytes}))"
            )
            await self._python(sandbox, script)
            body = bytearray()
            async with contextlib.aclosing(
                await sandbox.files.read_bytes_stream(staging)
            ) as stream:
                async for chunk in stream:
                    if len(body) + len(chunk) > max_bytes:
                        raise ValueError(
                            "Workspace file exceeds the transfer size limit"
                        )
                    body.extend(chunk)
            return bytes(body)
        except (BoxError, ValueError):
            raise
        except Exception:
            raise BoxError("OpenSandbox file transfer failed") from None
        finally:
            try:
                await sandbox.files.delete_files([staging])
            except Exception:
                self.logger.warning(
                    "OpenSandbox staging cleanup failed; file expires with sandbox"
                )
