"""Optional OpenSandbox backend for explicitly configured Box runtimes."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import datetime as dt
import functools
import hashlib
import inspect
import ipaddress
import json
import logging
import os
from pathlib import Path
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
import uuid

from .. import artifact
from ..runtime.bounded_executor import run_blocking_with_backpressure
from . import file_io, opensandbox_managed as managed
from .managed_files import WORKSPACE_UID as _UID
from .opensandbox_workspace import OpenSandboxWorkspace
from .opensandbox_snapshot import SnapshotStore, snapshot_profile
from .backend import (
    BaseSandboxBackend,
    MeteredSandboxBackend,
    VolumeSandboxBackend,
    _MAX_RAW_OUTPUT_BYTES,
)
from .errors import (
    BoxAdmissionError,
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
    from opensandbox.config import ConnectionConfig

_ROOT = DEFAULT_BOX_MOUNT_PATH
_NONPUBLIC_DESTINATIONS = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "::/96",
    "::1/128",
    "::ffff:0:0/96",
    "64:ff9b::/96",
    "64:ff9b:1::/48",
    "2002::/16",
    "fc00::/7",
    "fe80::/10",
    "ff00::/8",
)
_SETUP = (
    "import os, stat\n"
    f"root = {_ROOT!r}\n"
    "os.makedirs(root, exist_ok=True)\n"
    "if not stat.S_ISDIR(os.lstat(root).st_mode): raise ValueError('Invalid workspace')\n"
    f"os.chown(root, {_UID}, {_UID})\n"
    "os.chmod(root, 0o700)\n"
)
_DROP_USER = f"os.setgroups([])\nos.setgid({_UID})\nos.setuid({_UID})\n"


@functools.lru_cache(maxsize=2)
def _file_helper_source(write: bool) -> str:
    """Send the same descriptor-based checks without booting the archive stack."""
    operations = [
        file_io._require_descriptor_io,
        file_io._parent_directory,
        file_io.read_workspace_file,
    ]
    imports = "import contextlib, os, stat\n"
    if write:
        imports += "import hashlib, uuid\n"
        operations.append(file_io.write_workspace_file)
    return imports + "\n".join(inspect.getsource(op) for op in operations) + "\n"


@dataclasses.dataclass
class _Remote:
    sandbox: Sandbox
    expires_at: float
    idle: int
    published: set[str] = dataclasses.field(default_factory=set)
    store: SnapshotStore | None = None
    interrupted: bool = False
    sample: asyncio.Task | None = None
    owner: str = ""
    public_network: bool = False
    paused: bool = False

    async def ensure_lease(self, timeout: int, *, idle: int | None = None) -> None:
        # No lifecycle round trip on warm commands with sufficient time left.
        now = time.monotonic()
        minimum = (self.idle if idle is None else idle) + timeout + 30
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


class _Activity:
    """Group concurrent calls of one kind on one service within this Runtime."""

    def __init__(self):
        self.count = 0
        self.idle = asyncio.Event()
        self.idle.set()

    @contextlib.asynccontextmanager
    async def enter(self, other: _Activity, budget: float):
        # Docker bridge teardown can stall an unrelated in-flight execd stream.
        # Don't serialize peers or wait indefinitely on a long-running command.
        if other.count and budget:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(other.idle.wait(), budget)
        self.count += 1
        self.idle.clear()
        try:
            yield
        finally:
            self.count -= 1
            if not self.count:
                self.idle.set()


def _data_call(method):
    @functools.wraps(method)
    async def wrapped(self, *args, **kwargs):
        async with self._streams.enter(self._removals, 1.0):
            return await method(self, *args, **kwargs)

    return wrapped


class OpenSandboxBackend(
    VolumeSandboxBackend[OpenSandboxWorkspace], MeteredSandboxBackend
):
    billing_version = 2
    requires_platform_account = True
    strict_readiness_checks = ("platform_account", "network_off")
    name = "opensandbox"
    explicit_only = True
    uses_remote_workspace = True
    handles_workspace_quota_natively = True
    supports_managed_remote_lifecycle = True
    supports_platform_allocation = True
    check_quota_after_timeout = False
    volume_type = OpenSandboxWorkspace
    resource_limits = {
        "cpus": True,
        "memory_mb": True,
        "pids_limit": False,
        "workspace_quota_mb": True,
    }

    @classmethod
    def configured(cls) -> bool:
        return bool(os.environ.get("LANGBOT_OPENSANDBOX_URL", "").strip())

    content_addressed_mounts = True

    def __init__(self, logger: logging.Logger, session_ttl_sec: int = 300):
        super().__init__(logger)
        # Never accept endpoints, keys, or arbitrary images from a Box RPC.
        self.url = os.environ.get("LANGBOT_OPENSANDBOX_URL", "").strip()
        self.image = os.environ.get("LANGBOT_OPENSANDBOX_IMAGE", "").strip()
        self._key_file = os.environ.get("LANGBOT_OPENSANDBOX_API_KEY_FILE", "").strip()
        self._ttl = session_ttl_sec
        self._platform = os.environ.get("LANGBOT_OPENSANDBOX_CLOUD") == "1"
        self.egress_enforced = (
            os.environ.get("LANGBOT_OPENSANDBOX_EGRESS_MODE") == "dns+nft"
        )
        self.warm_seconds = int(
            os.environ.get("LANGBOT_OPENSANDBOX_PAUSE_SECONDS", "0")
        )
        if not 0 <= self.warm_seconds <= 3600:
            raise ValueError(
                "OpenSandbox pause window must be between 0 and 3600 seconds"
            )
        self._clients: dict[str, _Remote] = {}
        self._connections: dict[bool, ConnectionConfig] = {}
        self._reason = "environment_unavailable"
        self._metrics = os.environ.get("LANGBOT_OPENSANDBOX_METRICS") == "1"
        self._streams, self._removals = _Activity(), _Activity()
        self._profiles: dict[str, OpenSandboxBackend] = {}
        path = os.environ.get("LANGBOT_OPENSANDBOX_WORKSPACES_FILE")
        if path:
            self._load_profiles(Path(path))

    def _load_profiles(self, path: Path) -> None:
        """Resolve operator-owned references once. RPC can never supply a URL or key path."""
        try:
            profiles = json.loads(path.read_text(encoding="utf8"))
            if not isinstance(profiles, dict):
                raise ValueError
            groups = {self.url.rstrip("/"): (self._streams, self._removals)}
            for workspace, entry in profiles.items():
                if (
                    not workspace
                    or not isinstance(entry, dict)
                    or set(entry) - {"url", "api_key_file", "image", "egress_mode"}
                    or not {"url", "api_key_file", "image"} <= set(entry)
                    or entry.get("egress_mode") not in (None, "dns+nft")
                    or not all(isinstance(v, str) and v.strip() for v in entry.values())
                    or not Path(entry["api_key_file"]).is_absolute()
                ):
                    raise ValueError
                child = copy.copy(self)
                child._clients = {}
                child._connections = {}
                child._profiles = {}
                child.egress_enforced = entry.get("egress_mode") == "dns+nft"
                child.url, child._key_file, child.image = (
                    entry["url"],
                    entry["api_key_file"],
                    entry["image"],
                )
                endpoint = child.url.rstrip("/")
                if endpoint not in groups:
                    groups[endpoint] = _Activity(), _Activity()
                child._streams, child._removals = groups[endpoint]
                self._profiles[workspace] = child
        except (OSError, ValueError):
            raise BoxValidationError(
                "Invalid OpenSandbox workspace configuration file"
            ) from None

    @property
    def scoped(self) -> bool:
        return bool(self._profiles)

    def for_workspace(self, workspace: str | None) -> OpenSandboxBackend:
        child = self._profiles.get(workspace, self) if workspace else self
        child.instance_id = self.instance_id
        return child

    def _connection(self, *, streaming: bool = False):
        if not (self.url and self.image and self._key_file):
            self._connections.clear()
            raise BoxBackendUnavailableError(
                "OpenSandbox requires a URL, image and API key file"
            )
        try:
            from opensandbox.config import ConnectionConfig
            from opensandbox.transport import RetryPolicy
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
            # Reuse only the SDK configuration (including its TLS context).
            # Each manager/sandbox owns a fresh transport. Always re-read the
            # operator's file so key rotation does not require a restart.
            cached = self._connections.get(streaming)
            if cached is not None:
                if (
                    cached.domain == url.netloc
                    and cached.protocol == url.scheme
                    and cached.api_key == key
                ):
                    return cached
                self._connections.clear()
            config = ConnectionConfig(
                domain=url.netloc,
                protocol=url.scheme,
                api_key=key,
                disable_metrics=True,
                follow_redirects=False,
                # The first /ping can race execd startup. Keep the SDK's
                # idempotency rules and readiness deadline intact.
                retry_policy=RetryPolicy(initial_backoff=dt.timedelta(milliseconds=50))
                if streaming
                else RetryPolicy(),
                # Silent commands may run up to the network_extended profile ceiling.
                request_timeout=dt.timedelta(seconds=310 if streaming else 8),
            )
            self._connections[streaming] = config
            return config
        except (OSError, ValueError):
            self._connections.clear()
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

    async def get_readiness(self, *, workspace_path=None, strict=False) -> dict:
        if not strict:
            return await super().get_readiness(workspace_path=workspace_path)
        account = self._platform and not self.scoped
        return {
            "available": account and self.egress_enforced and await self.is_available(),
            "platform_account": account,
            "network_off": self.egress_enforced,
        }

    def validate_platform_connection(self, spec: BoxSpec) -> None:
        if (
            not self._platform
            or self.scoped
            or not self.egress_enforced
            or spec.read_only_rootfs
            or spec.credential_source != "platform"
            or not spec.cpus.is_integer()
            or not spec.platform_connection_id
            or managed.connection_id(self._connection(), self.image)
            != spec.platform_connection_id
        ):
            raise BoxAdmissionError(
                "OpenSandbox platform account or isolation policy mismatch"
            )
        self._network_policy(spec.network)

    def _network_policy(self, network: BoxNetworkMode):
        from opensandbox.models.sandboxes import NetworkPolicy, NetworkRule

        if network == BoxNetworkMode.OFF:
            return NetworkPolicy(default_action="deny", egress=[])
        if not self._platform:
            return None
        raw = os.environ.get("LANGBOT_OPENSANDBOX_NODE_IPS", "")
        try:
            addresses = [
                ipaddress.ip_address(value.strip()) for value in raw.split(",")
            ]
        except ValueError:
            raise BoxAdmissionError(
                "Public egress requires configured node addresses"
            ) from None
        if not self.egress_enforced or not any(ip.is_global for ip in addresses):
            raise BoxAdmissionError(
                "Public egress requires dns+nft and public node addresses"
            )
        targets = (
            *_NONPUBLIC_DESTINATIONS,
            *(str(ipaddress.ip_network(ip)) for ip in addresses),
        )
        return NetworkPolicy(
            default_action="allow",
            egress=[NetworkRule(action="deny", target=target) for target in targets],
        )

    @staticmethod
    async def _verify_network_policy(sandbox, expected):
        actual = await sandbox.get_egress_policy()
        if actual.default_action != expected.default_action or (
            actual.egress or []
        ) != (expected.egress or []):
            raise BoxValidationError(
                "OpenSandbox did not apply the required network policy"
            )

    async def verify_public_egress(self):
        expected = self._network_policy(BoxNetworkMode.ON)
        for remote in tuple(self._clients.values()):
            if remote.public_network and not remote.paused:
                await self._verify_network_policy(remote.sandbox, expected)

    def recovery_connection(self) -> dict[str, str]:
        config = self._connection()
        return {
            "domain": config.domain,
            "protocol": config.protocol,
            "api_key": config.api_key,
        }

    async def start_managed_session(self, spec: BoxSpec, owner: str) -> BoxSessionInfo:
        self.validate_platform_connection(spec)
        return await self._start(spec, owner=owner)

    async def confirm_platform_allocation(self, session: BoxSessionInfo) -> bool:
        remote = self._clients.get(session.backend_session_id)
        if not remote or not remote.owner:
            return False
        return await managed.confirm(
            remote.sandbox, remote.owner, session.image, session.cpus, session.memory_mb
        )

    async def pause_managed_session(
        self, session: BoxSessionInfo, *, retain_sec: int = 0
    ):
        remote = self._clients[session.backend_session_id]
        try:
            # The provider lease must outlive the Runtime's paused retention,
            # otherwise the server deletes the files before the Runtime does.
            await remote.ensure_lease(retain_sec, idle=0)
            await remote.sandbox.pause()
            # The lifecycle API accepts a pause asynchronously. The Runtime
            # bounds the entire transition and holds the running slot until
            # this exact allocation is observed in the Paused state.
            while True:
                info = await remote.sandbox.get_info()
                if (
                    info.id != session.backend_session_id
                    or (info.metadata or {}).get(managed.OWNER) != remote.owner
                ):
                    raise BoxError("OpenSandbox pause ownership mismatch")
                if info.status.state == "Paused":
                    remote.paused = True
                    return
                if info.status.state not in ("Running", "Pausing"):
                    raise BoxError("OpenSandbox did not pause")
                await asyncio.sleep(0.25)
        except BoxError:
            raise
        except Exception:
            raise BoxError("OpenSandbox pause failed") from None

    async def resume_managed_session(self, session: BoxSessionInfo):
        from opensandbox import Sandbox

        remote = self._clients[session.backend_session_id]
        old = remote.sandbox
        try:
            info = await old.get_info()
            if (
                info.id != old.id
                or (info.metadata or {}).get(managed.OWNER) != remote.owner
            ):
                raise BoxError("OpenSandbox resume ownership mismatch")
            if info.status.state == "Paused":
                remote.sandbox = await Sandbox.resume(
                    old.id, connection_config=old.connection_config
                )
                await old.close()
            elif info.status.state != "Running":
                raise BoxError("OpenSandbox cannot resume")
            await self._verify_network_policy(
                remote.sandbox, self._network_policy(session.network)
            )
            remote.paused = False
            remote.expires_at = 0
            await remote.ensure_lease(30)
        except Exception:
            raise BoxError("OpenSandbox resume failed") from None

    def resolve_image(self, spec: BoxSpec) -> str:
        if spec.image not in (DEFAULT_BOX_IMAGE, self.image):
            raise BoxValidationError("OpenSandbox uses the Runtime-configured image")
        return self.image

    def capabilities(self) -> dict:
        return {
            "network_off": self.egress_enforced,
            "read_only_rootfs": False,
            "managed_processes": False,
            "execution_probe": not self._platform,
            "workspace_persistence": "snapshot"
            if os.environ.get("LANGBOT_OPENSANDBOX_STORAGE") == "snapshot"
            else "docker"
            if os.environ.get("LANGBOT_OPENSANDBOX_DOCKER_VOLUMES") == "1"
            else None,
        }

    def _validate(self, spec: BoxSpec) -> None:
        if spec.read_only_rootfs:
            raise BoxValidationError(
                "OpenSandbox cannot guarantee a read-only root filesystem"
            )
        if spec.network == BoxNetworkMode.OFF and not self.egress_enforced:
            raise BoxValidationError(
                "OpenSandbox network-off requires a verified dns+nft server"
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
        if self._platform or spec.credential_source == "platform":
            raise BoxAdmissionError("Platform OpenSandbox requires managed admission")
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
        owner: str = "",
    ) -> BoxSessionInfo:
        if self._platform and not owner:
            raise BoxAdmissionError(
                "OpenSandbox platform account requires a managed session"
            )
        self._validate(spec)
        image = self.resolve_image(spec)
        connection = self._connection(streaming=True)
        from opensandbox import Sandbox

        from opensandbox import SandboxManager

        started = time.monotonic()
        network_policy = self._network_policy(spec.network)
        store = volume.snapshots if volume is not None else None
        volumes = None
        if spec._managed_mount is not None:
            from opensandbox.models.sandboxes import PVC, Volume

            claim, directory, device, inode = spec._managed_mount
            volumes = [
                Volume(
                    name="workspace",
                    mount_path=_ROOT,
                    sub_path=directory,
                    pvc=PVC(
                        claim_name=claim,
                        create_if_not_exists=False,
                        delete_on_sandbox_termination=False,
                    ),
                )
            ]
        if volume is not None and store is None:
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
        snapshot = resume = None
        metadata = {"langbot-instance": self.instance_id}
        if owner:
            if managed.connection_id(connection, image) != spec.platform_connection_id:
                raise BoxAdmissionError(
                    "OpenSandbox platform account rotated during startup"
                )
            metadata[managed.OWNER] = owner
        try:
            if store:
                async with await SandboxManager.create(
                    connection_config=self._connection()
                ) as manager:
                    resume, snapshot = await store.prepare(
                        manager,
                        snapshot_profile(self.url, image),
                        spec.network.value,
                        lease,
                        attached=self._clients,
                        resources=[spec.cpus, spec.memory_mb],
                    )
                metadata["langbot-claim"] = store.record["claim"]
                if not resume:
                    metadata["langbot-attempt"] = store.record["creating"]
            if resume:
                sandbox = await Sandbox.resume(resume, connection_config=connection)
            else:
                sandbox = await Sandbox.create(
                    None if snapshot else image,
                    snapshot_id=snapshot,
                    # execd otherwise sleeps 200 ms after the terminal event.
                    # Box applies a static policy before running any command.
                    # Keep draining SSE through EOF, including trailing output.
                    env={"EXECD_API_GRACE_SHUTDOWN": "0s"},
                    connection_config=connection,
                    health_check_polling_interval=dt.timedelta(milliseconds=100),
                    volumes=volumes,
                    network_policy=network_policy,
                    resource={"cpu": str(spec.cpus), "memory": f"{spec.memory_mb}Mi"},
                    timeout=dt.timedelta(seconds=lease),
                    metadata=metadata,
                )
        except Exception as exc:
            self._timing("start", "", started, type(exc).__name__)
            if isinstance(exc, BoxError):
                raise
            if volume is not None and getattr(exc, "status_code", None) in (401, 403):
                if store and store.record.get("creating"):
                    await store.update(creating=None)
                elif not store:
                    await run_blocking_with_backpressure(volume.confirm_rejection)
            raise BoxError("Failed to create OpenSandbox session") from None
        try:
            if owner and not await managed.confirm(
                sandbox, owner, image, spec.cpus, spec.memory_mb
            ):
                raise BoxValidationError("OpenSandbox allocation is not running")
            if store:
                await store.confirm(sandbox)
            elif volume is not None:
                await run_blocking_with_backpressure(volume.confirm_start, sandbox.id)
            if network_policy:
                await self._verify_network_policy(sandbox, network_policy)
            async with self._streams.enter(self._removals, 1.0):
                setup = _SETUP
                if spec._managed_mount is not None:
                    setup = (
                        f"import os\ns = os.stat({_ROOT!r})\n"
                        f"if (s.st_dev, s.st_ino) != {(device, inode)!r}: raise RuntimeError('Wrong workspace mount')\n"
                        + setup
                    )
                await self._python(sandbox, setup)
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
        except BaseException as exc:
            self._timing("bootstrap", sandbox.id, started, type(exc).__name__)
            try:
                await sandbox.destroy()
                if store:
                    await store.update(
                        live=None, creating=None, saved=True, warm_until=0
                    )
            except Exception:
                self.logger.warning(
                    "OpenSandbox startup cleanup failed; provider lease remains bounded"
                )
            if isinstance(exc, (asyncio.CancelledError, BoxError)) or not isinstance(
                exc, Exception
            ):
                raise
            raise BoxError("OpenSandbox startup verification failed") from None
        remote = _Remote(
            sandbox,
            expires_at,
            idle,
            store=store,
            owner=owner,
            public_network=bool(owner and spec.network == BoxNetworkMode.ON),
        )
        self._clients[sandbox.id] = remote
        if self._metrics:
            remote.sample = asyncio.create_task(self._sample_resources(sandbox))
        self._timing(
            "resume" if resume else "restore" if snapshot else "create",
            sandbox.id,
            started,
            "ok",
        )
        return info

    def _timing(
        self,
        action: str,
        sandbox_id: str,
        started: float,
        result: str,
        *,
        sdk_code: str = "",
    ) -> None:
        ref = (
            hashlib.sha256(sandbox_id.encode()).hexdigest()[:16] if sandbox_id else "-"
        )
        self.logger.info(
            "box_provider backend=opensandbox action=%s sandbox_ref=%s result=%s duration_ms=%.2f%s",
            action,
            ref,
            result,
            (time.monotonic() - started) * 1000,
            f" sdk_code={sdk_code}" if sdk_code else "",
        )

    async def delete_volume(self, volume: OpenSandboxWorkspace, run_blocking) -> None:
        if volume.snapshots:
            await self.delete_remote_workspace(volume.snapshots)
        else:
            await run_blocking(volume.delete)

    async def delete_remote_workspace(self, store: SnapshotStore) -> None:
        from opensandbox import SandboxManager

        try:
            async with await SandboxManager.create(
                connection_config=self._connection()
            ) as manager:
                await store.delete(manager, snapshot_profile(self.url, self.image))
        except BoxError:
            raise
        except Exception:
            raise BoxError(
                "OpenSandbox snapshot reset could not be confirmed"
            ) from None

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

    async def _sample_resources(self, sandbox: Sandbox) -> None:
        # Sampling should never extend shutdown or delay the first command.
        started = time.monotonic()
        try:
            metrics = await asyncio.wait_for(sandbox.get_metrics(), 5)
            self.logger.info(
                "box_resources backend=opensandbox sandbox_ref=%s cpu_percent=%.2f memory_mib=%.2f memory_limit_mib=%.2f",
                hashlib.sha256(sandbox.id.encode()).hexdigest()[:16],
                metrics.cpu_used_percentage,
                metrics.memory_used_in_mib,
                metrics.memory_total_in_mib,
            )
        except Exception as exc:
            self._timing("metrics", sandbox.id, started, type(exc).__name__)

    async def stop_session(self, session: BoxSessionInfo):
        remote = self._clients.get(session.backend_session_id)
        if remote is None:
            return
        sandbox = remote.sandbox
        started = time.monotonic()
        if remote.sample is not None:
            remote.sample.cancel()
            await asyncio.gather(remote.sample, return_exceptions=True)
            remote.sample = None
        # Interrupted commands must be retired immediately. For snapshots only
        # guard actual removal, never the checkpoint or warm pause.
        removal = self._removals.enter(self._streams, 0 if remote.interrupted else 0.5)
        if remote.store and not session._durable_purge:
            from opensandbox import SandboxManager

            try:
                async with await SandboxManager.create(
                    connection_config=self._connection()
                ) as manager:
                    await remote.store.finish(
                        manager,
                        sandbox.id,
                        0 if remote.interrupted else self.warm_seconds,
                        removal=removal,
                    )
            except Exception as exc:
                self._timing("checkpoint", sandbox.id, started, type(exc).__name__)
                if isinstance(exc, BoxError):
                    raise
                raise BoxError(
                    "OpenSandbox checkpoint failed; retained recovery state"
                ) from None
            self._timing("checkpoint", sandbox.id, started, "ok")
            await sandbox.close()
            self._clients.pop(sandbox.id, None)
            return
        try:
            async with removal:
                await asyncio.wait_for(sandbox.kill(), timeout=15)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                # Runtime fences the session and retries with the same client.
                self._timing("stop", sandbox.id, started, type(exc).__name__)
                raise BoxError("Failed to stop OpenSandbox session") from None
        self._timing("stop", sandbox.id, started, "ok")
        await sandbox.close()
        self._clients.pop(sandbox.id, None)

    @_data_call
    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        self._validate(spec)
        from opensandbox.exceptions.sandbox import (
            SandboxError,
            SandboxInternalException,
        )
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
        except asyncio.CancelledError:
            remote.interrupted = True
            self._timing("exec", sandbox.id, started, "cancelled")
            raise
        except asyncio.TimeoutError:
            remote.interrupted = True
            status, code = BoxExecutionStatus.TIMED_OUT, None
        except Exception as exc:
            remote.interrupted = True
            # Provider messages, request IDs and arbitrary codes may contain
            # user data. Keep only known SDK classifications in diagnostics.
            sdk_code = ""
            if isinstance(exc, SandboxInternalException):
                for known in (
                    SandboxError.COMMAND_STREAM_INCOMPLETE,
                    SandboxError.INTERNAL_UNKNOWN_ERROR,
                ):
                    if getattr(exc.error, "code", None) == known:
                        sdk_code = known
                        break
            self._timing(
                "exec", sandbox.id, started, type(exc).__name__, sdk_code=sdk_code
            )
            raise BoxExecutionInterruptedError(
                "OpenSandbox command stream failed"
            ) from None
        else:
            if result.exit_code is None:
                remote.interrupted = True
                self._timing("exec", sandbox.id, started, "unknown_exit")
                raise BoxExecutionInterruptedError(
                    "OpenSandbox command did not return an exit code"
                )
            status, code = BoxExecutionStatus.COMPLETED, result.exit_code
        self._timing("exec", sandbox.id, started, "nonzero" if code else status.value)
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
                sandbox.commands.run(["python3", "-I", "-S", "-c", script]),
                timeout=30,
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

    @_data_call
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

    @_data_call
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
        script = (
            inspect.getsource(file_io) + "\n"
            if archive
            else _file_helper_source(content is not None)
        )
        try:
            if content is not None:
                await sandbox.files.write_file(staging, content, mode=600)
                script += (
                    f"content = read_workspace_file('/root', {os.path.basename(staging)!r}, {max_bytes})\n"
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
