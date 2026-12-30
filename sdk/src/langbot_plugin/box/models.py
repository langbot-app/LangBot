from __future__ import annotations

import datetime as dt
import enum
import ntpath
import posixpath
import re
from urllib.parse import urlsplit
from typing import TYPE_CHECKING, Annotated, Literal

import pydantic

if TYPE_CHECKING:
    from .workspace_storage import LocalWorkspace


DEFAULT_BOX_IMAGE = "rockchin/langbot-sandbox:latest"
DEFAULT_BOX_MOUNT_PATH = "/workspace"
_UTC = dt.timezone.utc


class BoxNetworkMode(str, enum.Enum):
    OFF = "off"
    ON = "on"


class BoxExecutionStatus(str, enum.Enum):
    COMPLETED = "completed"
    TIMED_OUT = "timed_out"


class BoxHostMountMode(str, enum.Enum):
    NONE = "none"
    READ_ONLY = "ro"
    READ_WRITE = "rw"


class BoxManagedProcessStatus(str, enum.Enum):
    RUNNING = "running"
    EXITED = "exited"


class SandboxAdmissionGrant(pydantic.BaseModel):
    """Short-lived authority for one Workspace managed sandbox.

    The authenticated LangBot host is the only party allowed to install this
    grant.  The Box Runtime deliberately understands numeric capabilities,
    not product plan names.
    """

    instance_uuid: str
    workspace_uuid: str
    execution_generation: int
    entitlement_revision: int
    expires_at: dt.datetime
    max_sessions: int
    max_managed_processes: int
    max_units: int = pydantic.Field(default=1, ge=0, strict=True)
    custom_scope: bool = pydantic.Field(default=False, strict=True)

    model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

    @pydantic.field_validator("instance_uuid", "workspace_uuid")
    @classmethod
    def validate_required_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value

    @pydantic.field_validator(
        "execution_generation",
        "entitlement_revision",
        "max_sessions",
        "max_managed_processes",
        mode="before",
    )
    @classmethod
    def reject_boolean_integer(cls, value):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("must be an integer")
        return value

    @pydantic.field_validator("execution_generation", "entitlement_revision")
    @classmethod
    def validate_positive_revision(cls, value: int) -> int:
        if value < 1:
            raise ValueError("must be greater than or equal to 1")
        return value

    @pydantic.field_validator("max_sessions", "max_managed_processes")
    @classmethod
    def validate_non_negative_limit(cls, value: int) -> int:
        if value < 0:
            raise ValueError("must be greater than or equal to 0")
        return value

    @pydantic.field_validator("expires_at")
    @classmethod
    def validate_aware_expiry(cls, value: dt.datetime) -> dt.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("expires_at must include a timezone")
        return value.astimezone(_UTC)

    @property
    def workspace_key(self) -> tuple[str, str]:
        return self.instance_uuid, self.workspace_uuid

    def is_expired(self, now: dt.datetime | None = None) -> bool:
        current = now or dt.datetime.now(_UTC)
        return self.expires_at <= current.astimezone(_UTC)


class SandboxAdmissionRevocation(pydantic.BaseModel):
    """Monotonic tombstone that invalidates a Workspace admission grant."""

    instance_uuid: str
    workspace_uuid: str
    entitlement_revision: int
    only_if_installed: bool = False

    model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

    @pydantic.field_validator("instance_uuid", "workspace_uuid")
    @classmethod
    def validate_required_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value

    @pydantic.field_validator("entitlement_revision", mode="before")
    @classmethod
    def reject_boolean_revision(cls, value):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("entitlement_revision must be an integer")
        return value

    @pydantic.field_validator("entitlement_revision")
    @classmethod
    def validate_positive_revision(cls, value: int) -> int:
        if value < 1:
            raise ValueError("entitlement_revision must be greater than or equal to 1")
        return value

    @property
    def workspace_key(self) -> tuple[str, str]:
        return self.instance_uuid, self.workspace_uuid


class SandboxAdmissionPolicy(pydantic.BaseModel):
    """Instance-owned hard policy for grant-enforced sandbox execution.

    This policy is supplied by deployment configuration and caps every grant.
    It contains no subscription or edition vocabulary.
    """

    required: bool = False
    logical_session_id: Literal["global"] = "global"
    required_backend: Literal["nsjail", "opensandbox"] = "nsjail"
    assistant_public_network: bool = False
    workspace_backends: list[Literal["e2b"]] = pydantic.Field(default_factory=list)
    workspace_e2b_allowed_hosts: list[str] = pydantic.Field(
        default_factory=lambda: ["api.e2b.app", "*.e2b.app"]
    )

    def allows_workspace_endpoint(self, endpoint: str) -> bool:
        parts = urlsplit(endpoint)
        if parts.scheme != "https" or parts.port not in (None, 443):
            return False
        try:
            host = (
                (parts.hostname or "").encode("idna").decode().lower().removesuffix(".")
            )
            patterns = [
                pattern.encode("idna").decode().lower().removesuffix(".")
                for pattern in self.workspace_e2b_allowed_hosts
            ]
        except UnicodeError:
            return False
        if not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        ):
            return False
        return any(
            host == pattern or (pattern.startswith("*.") and host.endswith(pattern[1:]))
            for pattern in patterns
        )

    max_sessions: int = 16
    max_managed_processes: int = 0
    max_grant_ttl_sec: int = 300
    max_timeout_sec: int = 120
    cpus: float = 1.0
    memory_mb: int = 512
    pids_limit: int = 128
    read_only_rootfs: bool = True
    workspace_quota_mb: int = 0
    readiness_cache_sec: int = 15

    model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

    @pydantic.field_validator(
        "max_sessions",
        "max_managed_processes",
        "max_grant_ttl_sec",
        "max_timeout_sec",
        "memory_mb",
        "pids_limit",
        "workspace_quota_mb",
        "readiness_cache_sec",
        mode="before",
    )
    @classmethod
    def reject_boolean_integer(cls, value):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("must be an integer")
        return value

    @pydantic.field_validator("cpus", mode="before")
    @classmethod
    def reject_boolean_cpu(cls, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("cpus must be a number")
        return value

    @pydantic.field_validator("max_sessions")
    @classmethod
    def validate_session_cap(cls, value: int) -> int:
        if not 0 <= value <= 1024:
            raise ValueError("max_sessions must be between 0 and 1024")
        return value

    @pydantic.field_validator("max_managed_processes")
    @classmethod
    def validate_managed_process_cap(cls, value: int) -> int:
        if value != 0:
            raise ValueError("max_managed_processes must be 0")
        return value

    @pydantic.field_validator("max_grant_ttl_sec", "max_timeout_sec", "pids_limit")
    @classmethod
    def validate_positive_integer(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("must be greater than 0")
        return value

    @pydantic.field_validator("memory_mb")
    @classmethod
    def validate_memory_limit(cls, value: int) -> int:
        if value < 32:
            raise ValueError("memory_mb must be at least 32")
        return value

    @pydantic.field_validator("workspace_quota_mb", "readiness_cache_sec")
    @classmethod
    def validate_non_negative_integer(cls, value: int) -> int:
        if value < 0:
            raise ValueError("must be greater than or equal to 0")
        return value

    @pydantic.field_validator("cpus")
    @classmethod
    def validate_positive_cpu(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("cpus must be greater than 0")
        return value


ARTIFACT_MOUNT_ROOT = "/opt/langbot-artifacts"
MAX_ARTIFACT_ARCHIVE_BYTES = 64 * 1024 * 1024


class BoxArtifactMountSpec(pydantic.BaseModel):
    """A prepared Runtime-owned immutable artifact, never a caller host path."""

    content_digest: str = pydantic.Field(pattern=r"^sha256:[0-9a-f]{64}$")
    model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

    @property
    def mount_path(self) -> str:
        return f"{ARTIFACT_MOUNT_ROOT}/{self.content_digest[7:]}"


class BoxArtifactDescriptor(BoxArtifactMountSpec):
    manifest: dict
    archive_size: int = pydantic.Field(ge=0, le=MAX_ARTIFACT_ARCHIVE_BYTES, strict=True)
    archive_sha256: str = pydantic.Field(pattern=r"^[0-9a-f]{64}$")

    @pydantic.model_validator(mode="after")
    def validate_manifest(self):
        from langbot_plugin.artifact import validate_tree_manifest

        digest, _ = validate_tree_manifest(
            self.manifest, max_files=2048, max_total_bytes=256 * 1024 * 1024
        )
        if digest != self.content_digest:
            raise ValueError("Artifact manifest does not match content_digest")
        return self


class BoxMountSpec(pydantic.BaseModel):
    """A generic additional bind mount specification."""

    host_path: str
    mount_path: str
    mode: BoxHostMountMode = BoxHostMountMode.READ_WRITE
    content_digest: str | None = None
    manifest_path: str | None = None

    @pydantic.field_validator("host_path")
    @classmethod
    def validate_host_path(cls, value: str) -> str:
        value = value.strip()
        if not (posixpath.isabs(value) or ntpath.isabs(value)):
            raise ValueError("host_path must be an absolute host path")
        return value

    @pydantic.field_validator("mount_path")
    @classmethod
    def validate_mount_path(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith("/"):
            raise ValueError("mount_path must be an absolute path inside the sandbox")
        if posixpath.normpath(value) != value:
            raise ValueError("mount_path must be normalized")
        return value

    @pydantic.field_validator("content_digest")
    @classmethod
    def validate_content_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value.startswith("sha256:"):
            raise ValueError("content_digest must use sha256:<hex>")
        digest = value[len("sha256:") :]
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError("content_digest must use sha256:<64 lowercase hex>")
        return value

    @pydantic.field_validator("manifest_path")
    @classmethod
    def validate_manifest_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not (posixpath.isabs(value) or ntpath.isabs(value)):
            raise ValueError("manifest_path must be an absolute host path")
        return value

    @property
    def is_content_addressed(self) -> bool:
        return bool(
            self.mode == BoxHostMountMode.READ_ONLY
            and self.content_digest
            and self.manifest_path
            and self.mount_path == f"{ARTIFACT_MOUNT_ROOT}/{self.content_digest[7:]}"
        )

    @pydantic.model_validator(mode="after")
    def validate_artifact_path(self):
        if (
            self.mount_path == ARTIFACT_MOUNT_ROOT
            or self.mount_path.startswith(ARTIFACT_MOUNT_ROOT + "/")
        ) and not self.is_content_addressed:
            raise ValueError(
                "Artifact paths require a read-only digest-addressed mount and manifest"
            )
        return self


DEFAULT_E2B_API_URL = "https://api.e2b.app"
DEFAULT_E2B_SANDBOX_URL = "https://sandbox.e2b.app"


class E2BConnectionConfig(pydantic.BaseModel):
    api_url: str = pydantic.Field(
        default=DEFAULT_E2B_API_URL, min_length=1, max_length=2048
    )
    sandbox_url: str = pydantic.Field(
        default=DEFAULT_E2B_SANDBOX_URL, min_length=1, max_length=2048
    )
    api_key: str = pydantic.Field(min_length=1, max_length=8192, repr=False)
    template: str = pydantic.Field(default="base", max_length=255)
    model_config = pydantic.ConfigDict(extra="forbid")

    @pydantic.field_validator("api_url", "sandbox_url")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        from urllib.parse import urlsplit

        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        _ = parts.port
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "E2B endpoints must be HTTP(S) URLs without credentials, query or fragment"
            )
        return value


class BoxSpec(pydantic.BaseModel):
    _managed_mount: tuple[str, str, int, int] | None = pydantic.PrivateAttr(
        default=None
    )
    # Runtime-only bind sources must not be auto-created by a container daemon.
    _workspace_bind_identity: tuple[int, int] | None = pydantic.PrivateAttr(
        default=None
    )
    _start_backend_session_id: str | None = pydantic.PrivateAttr(default=None)
    _start_container_name: str | None = pydantic.PrivateAttr(default=None)
    _start_session_dir: str | None = pydantic.PrivateAttr(default=None)
    _start_resolved: bool = pydantic.PrivateAttr(default=False)
    _workspace_start_pending: bool = pydantic.PrivateAttr(default=False)
    _local_workspace: LocalWorkspace | None = pydantic.PrivateAttr(default=None)
    e2b_config: E2BConnectionConfig | None = pydantic.Field(default=None, repr=False)
    backend: Literal["docker", "nsjail", "e2b", "opensandbox", "host"] | None = None
    cmd: str = ""
    workdir: str = DEFAULT_BOX_MOUNT_PATH
    timeout_sec: int = 30
    network: BoxNetworkMode = BoxNetworkMode.OFF
    session_id: str
    # Only conditional CREATE_SESSION requests carry this field on the wire.
    recover_from_generation: str | None = pydantic.Field(
        default=None, min_length=1, exclude=True
    )
    # Bound executions must target one Runtime incarnation, never auto-create.
    expected_session_generation: str | None = pydantic.Field(default=None, min_length=1)
    preserve_existing: bool = False
    env: dict[str, str] = pydantic.Field(default_factory=dict)
    image: str = DEFAULT_BOX_IMAGE
    host_path: str | None = None
    host_path_mode: BoxHostMountMode = BoxHostMountMode.READ_WRITE
    mount_path: str = DEFAULT_BOX_MOUNT_PATH
    extra_mounts: list[BoxMountSpec] = pydantic.Field(default_factory=list)
    artifact_mounts: list[BoxArtifactMountSpec] = pydantic.Field(
        default_factory=list, max_length=256
    )
    persistent: bool = False
    # Name of a workspace that outlives its session: the Runtime keeps the files
    # until it is told to delete them. One per Workspace and name.
    durable_workspace: str | None = pydantic.Field(
        default=None, pattern=r"^[a-z][a-z0-9-]{0,31}$"
    )
    # Cooperative ownership for a turn using a named durable workspace.
    durable_turn_id: str | None = pydantic.Field(
        default=None, pattern=r"^[a-f0-9]{32}$", exclude=True
    )
    managed_turn_id: str | None = pydantic.Field(
        default=None, pattern=r"^[a-f0-9]{32}$", exclude=True
    )
    workspace_max_sessions: int | None = pydantic.Field(
        default=None, ge=1, le=1024, strict=True
    )
    idle_ttl_sec: int | None = pydantic.Field(default=None, ge=1, le=86400, strict=True)
    # Resource limits
    cpus: float = 1.0
    memory_mb: int = 512
    pids_limit: int = 128
    read_only_rootfs: bool = True
    workspace_quota_mb: int = 0
    sandbox_config_revision: int | None = pydantic.Field(default=None, ge=1)
    platform_connection_id: str | None = pydantic.Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        repr=False,
        exclude_if=lambda v: v is None,
    )
    credential_source: Literal["platform", "workspace", "local"] = "local"
    managed_assistant: bool = pydantic.Field(
        default=False, exclude_if=lambda value: not value
    )
    require_workspace_files: bool = pydantic.Field(
        default=False, exclude_if=lambda value: not value
    )

    model_config = pydantic.ConfigDict(extra="forbid")

    @pydantic.field_validator("artifact_mounts")
    @classmethod
    def validate_artifact_mounts(
        cls, value: list[BoxArtifactMountSpec]
    ) -> list[BoxArtifactMountSpec]:
        if len({mount.content_digest for mount in value}) != len(value):
            raise ValueError("Artifact mounts must be unique")
        return value

    @pydantic.model_validator(mode="before")
    @classmethod
    def populate_workdir_from_mount_path(cls, data):
        if not isinstance(data, dict):
            return data
        if data.get("workdir") not in (None, ""):
            return data
        mount_path = data.get("mount_path")
        if isinstance(mount_path, str) and mount_path.strip():
            data = dict(data)
            data["workdir"] = mount_path
        return data

    @pydantic.field_validator("cmd")
    @classmethod
    def validate_cmd(cls, value: str) -> str:
        return value.strip()

    @pydantic.field_validator("workdir")
    @classmethod
    def validate_workdir(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith("/"):
            raise ValueError("workdir must be an absolute path inside the sandbox")
        return value

    @pydantic.field_validator("timeout_sec")
    @classmethod
    def validate_timeout_sec(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("timeout_sec must be greater than 0")
        return value

    @pydantic.field_validator("cpus")
    @classmethod
    def validate_cpus(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("cpus must be greater than 0")
        return value

    @pydantic.field_validator("memory_mb")
    @classmethod
    def validate_memory_mb(cls, value: int) -> int:
        if value < 32:
            raise ValueError("memory_mb must be at least 32")
        return value

    @pydantic.field_validator("pids_limit")
    @classmethod
    def validate_pids_limit(cls, value: int) -> int:
        if value < 1:
            raise ValueError("pids_limit must be at least 1")
        return value

    @pydantic.field_validator("workspace_quota_mb")
    @classmethod
    def validate_workspace_quota_mb(cls, value: int) -> int:
        if value < 0:
            raise ValueError("workspace_quota_mb must be greater than or equal to 0")
        return value

    @pydantic.field_validator("session_id")
    @classmethod
    def validate_session_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("session_id must not be empty")
        return value

    @pydantic.field_validator("env")
    @classmethod
    def validate_env(cls, value: dict[str, str]) -> dict[str, str]:
        return {str(k): str(v) for k, v in value.items()}

    @pydantic.field_validator("host_path")
    @classmethod
    def validate_host_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not (posixpath.isabs(value) or ntpath.isabs(value)):
            raise ValueError("host_path must be an absolute host path")
        return value

    @pydantic.field_validator("mount_path")
    @classmethod
    def validate_mount_path(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith("/"):
            raise ValueError("mount_path must be an absolute path inside the sandbox")
        return value

    @pydantic.model_validator(mode="after")
    def validate_host_mount_consistency(self) -> "BoxSpec":
        if self.host_path is None:
            return self
        if self.host_path_mode == BoxHostMountMode.NONE:
            return self
        if self.workdir != self.mount_path and not self.workdir.startswith(
            f"{self.mount_path}/"
        ):
            raise ValueError(
                "workdir must stay under mount_path when host_path is provided"
            )
        return self

    @pydantic.model_validator(mode="after")
    def validate_e2b_backend(self):
        if self.e2b_config is not None and self.backend != "e2b":
            raise ValueError("E2B configuration requires the E2B backend")
        if self.e2b_config is not None:
            self.image = self.e2b_config.template or "base"
        return self


class BoxProfile(pydantic.BaseModel):
    """Preset sandbox configuration.

    Provides default values for BoxSpec fields and optionally locks fields
    so that tool-call parameters cannot override them.
    """

    name: str
    image: str = DEFAULT_BOX_IMAGE
    network: BoxNetworkMode = BoxNetworkMode.OFF
    timeout_sec: int = 30
    host_path_mode: BoxHostMountMode = BoxHostMountMode.READ_WRITE
    max_timeout_sec: int = 120
    # Resource limits
    cpus: float = 1.0
    memory_mb: int = 512
    pids_limit: int = 128
    read_only_rootfs: bool = True
    workspace_quota_mb: int = 0
    credential_source: Literal["platform", "workspace", "local"] = "local"
    locked: frozenset[str] = frozenset()

    model_config = pydantic.ConfigDict(frozen=True)


BUILTIN_PROFILES: dict[str, BoxProfile] = {
    "default": BoxProfile(
        name="default",
        network=BoxNetworkMode.ON,
        host_path_mode=BoxHostMountMode.READ_WRITE,
        cpus=1.0,
        memory_mb=512,
        pids_limit=128,
        read_only_rootfs=True,
        max_timeout_sec=120,
    ),
    "offline": BoxProfile(
        name="offline",
        network=BoxNetworkMode.OFF,
        host_path_mode=BoxHostMountMode.READ_WRITE,
        cpus=1.0,
        memory_mb=512,
        pids_limit=128,
        read_only_rootfs=True,
        max_timeout_sec=120,
    ),
    "offline_readonly": BoxProfile(
        name="offline_readonly",
        network=BoxNetworkMode.OFF,
        host_path_mode=BoxHostMountMode.READ_ONLY,
        cpus=0.5,
        memory_mb=256,
        pids_limit=64,
        read_only_rootfs=True,
        max_timeout_sec=60,
        locked=frozenset({"network", "host_path_mode", "read_only_rootfs"}),
    ),
    "network_basic": BoxProfile(
        name="network_basic",
        network=BoxNetworkMode.ON,
        host_path_mode=BoxHostMountMode.READ_WRITE,
        cpus=1.0,
        memory_mb=512,
        pids_limit=128,
        read_only_rootfs=True,
        max_timeout_sec=120,
    ),
    "network_extended": BoxProfile(
        name="network_extended",
        network=BoxNetworkMode.ON,
        host_path_mode=BoxHostMountMode.READ_WRITE,
        cpus=2.0,
        memory_mb=1024,
        pids_limit=256,
        read_only_rootfs=False,
        max_timeout_sec=300,
    ),
}


class BoxSessionInfo(pydantic.BaseModel):
    _admission_required: bool = pydantic.PrivateAttr(default=False)
    _runtime_workspace_owner: tuple[str, int, int] | None = pydantic.PrivateAttr(
        default=None
    )
    _runtime_image_id: str | None = pydantic.PrivateAttr(default=None)
    _workspace_cleanup_container: str | None = pydantic.PrivateAttr(default=None)
    # The owner of the durable workspace, and whether stopping deletes it.
    _durable_owner: str | None = pydantic.PrivateAttr(default=None)
    _durable_purge: bool = pydantic.PrivateAttr(default=False)
    _require_confirmed_stop: bool = pydantic.PrivateAttr(default=False)
    _e2b_timeout_sec: int | None = pydantic.PrivateAttr(default=None)
    _e2b_managed_owner: str | None = pydantic.PrivateAttr(default=None)
    _e2b_session_marker: str | None = pydantic.PrivateAttr(default=None)

    session_id: str
    backend_name: str
    backend_session_id: str
    # Assigned by Runtime, independent of reusable backend names/container IDs.
    session_generation: str = ""
    image: str
    network: BoxNetworkMode
    host_path: str | None = None
    host_path_mode: BoxHostMountMode = BoxHostMountMode.READ_WRITE
    mount_path: str = DEFAULT_BOX_MOUNT_PATH
    persistent: bool = False
    durable_workspace: str | None = None
    cpus: float = 1.0
    memory_mb: int = 512
    pids_limit: int = 128
    read_only_rootfs: bool = True
    workspace_quota_mb: int = 0
    credential_source: Literal["platform", "workspace", "local"] = "local"
    created_at: dt.datetime
    last_used_at: dt.datetime


class SandboxUsageRecord(pydantic.BaseModel):
    backend: str | None = pydantic.Field(default=None, exclude_if=lambda v: v is None)
    event_id: str
    workspace_uuid: str
    session_id: str
    session_generation: str | None = pydantic.Field(
        default=None, pattern=r"^[0-9a-f]{32}$", exclude_if=lambda v: v is None
    )
    cumulative_active_ms: int | None = pydantic.Field(
        default=None, gt=0, exclude_if=lambda v: v is None
    )
    sandbox_id: str
    template: str = ""
    cpus: float
    memory_mb: int
    duration_seconds: int
    window_index: int = 0
    sandbox_config_revision: int | None = None
    credential_source: Literal["platform", "workspace", "local"] = "local"
    started_at: str
    ended_at: str


class BoxManagedProcessSpec(pydantic.BaseModel):
    process_id: str = "default"
    command: str
    args: list[str] = pydantic.Field(default_factory=list)
    env: dict[str, str] = pydantic.Field(default_factory=dict)
    cwd: str = DEFAULT_BOX_MOUNT_PATH
    # Per-process memory override in MB. 0 = inherit from session default.
    memory_mb: int = 0

    @pydantic.field_validator("command")
    @classmethod
    def validate_command(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("command must not be empty")
        return value

    @pydantic.field_validator("args")
    @classmethod
    def validate_args(cls, value: list[str]) -> list[str]:
        return [str(item) for item in value]

    @pydantic.field_validator("env")
    @classmethod
    def validate_env(cls, value: dict[str, str]) -> dict[str, str]:
        return {str(k): str(v) for k, v in value.items()}

    @pydantic.field_validator("cwd")
    @classmethod
    def validate_cwd(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith("/"):
            raise ValueError("cwd must be an absolute path inside the sandbox")
        return value


class BoxManagedProcessInfo(pydantic.BaseModel):
    # Older Runtimes report only a reusable process_id.
    process_generation: str | None = pydantic.Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )
    session_id: str
    process_id: str = "default"
    status: BoxManagedProcessStatus
    command: str
    args: list[str]
    cwd: str
    env_keys: list[str]
    attached: bool = False
    started_at: dt.datetime
    exited_at: dt.datetime | None = None
    exit_code: int | None = None
    stderr_preview: str = ""


class BoxExecutionResult(pydantic.BaseModel):
    session_id: str
    backend_name: str
    status: BoxExecutionStatus
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int

    @property
    def ok(self) -> bool:
        return self.status == BoxExecutionStatus.COMPLETED and self.exit_code == 0


class BoxFileOperationResult(BoxExecutionResult):
    """The guest's response is separate from display-only stdout and stderr."""

    file_result: dict | None = None


class BoxCheckpointRequest(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)

    spec: BoxSpec
    restore: bool
    identity: bool = False
    verify: bool = False
    replace_digest: str | None = pydantic.Field(default=None, pattern=r"^[0-9a-f]{64}$")
    attempt: str = pydantic.Field(default="", pattern=r"^(?:[0-9a-f]{32})?$")
    first: bool = True
    last: bool = True
    abort: bool = False
    known: list[Annotated[str, pydantic.Field(pattern=r"^[0-9a-f]{64}$")]] = (
        pydantic.Field(max_length=16384)
    )
    file_key: str = pydantic.Field(pattern=r"^ft1_[0-9a-f]{64}$")


class BoxFileRequest(pydantic.BaseModel):
    """One bounded file operation on an existing Workspace sandbox."""

    model_config = pydantic.ConfigDict(extra="forbid", strict=True)

    session_id: str = pydantic.Field(min_length=1)
    expected_session_generation: str | None = pydantic.Field(default=None, min_length=1)
    path: str = pydantic.Field(min_length=1, max_length=4096)
    file_key: str = pydantic.Field(pattern=r"^ft1_[0-9a-f]{64}$")


class BoxFileUploadRequest(BoxFileRequest):
    size: int = pydantic.Field(ge=0)
    sha256: str = pydantic.Field(pattern=r"^[0-9a-f]{64}$")


class BoxFileDownloadRequest(BoxFileRequest):
    directory_archive: bool = False


class BoxRunFilesCleanupRequest(pydantic.BaseModel):
    """Delete only the fixed IO directories belonging to one run scope."""

    model_config = pydantic.ConfigDict(extra="forbid", strict=True)

    session_id: str = pydantic.Field(min_length=1)
    expected_session_generation: str | None = pydantic.Field(default=None, min_length=1)
    io_scope: str = pydantic.Field(min_length=1, max_length=512)

    @pydantic.field_validator("io_scope")
    @classmethod
    def validate_io_scope(cls, value: str) -> str:
        if value in {".", ".."} or any(char in value for char in "/\\\x00"):
            raise ValueError("io_scope must be one directory component")
        return value
