"""Durable Box working directories. Storage selection is deployment-owned."""

from __future__ import annotations

from abc import ABC, abstractmethod
import hashlib
import os
from pathlib import Path
import stat
import sys
from typing import TYPE_CHECKING
import uuid

from langbot_plugin.entities.io.context import ActionContext

from .errors import BoxSessionConflictError, BoxValidationError
from .tenancy import box_namespace

if TYPE_CHECKING:
    from .models import BoxSpec


def durable_owner(context: ActionContext, name: str) -> str:
    """Keep the on-disk identity stable across placements and storage migrations."""
    return hashlib.sha256(f"{box_namespace(context)}:{name}".encode()).hexdigest()[:40]


class DurableWorkspace(ABC):
    """One owner on one placement. Blocking operations run on the file worker."""

    provider: str
    label: str
    feature: str | None = None
    agent_mount: str | None = None
    volume_backend: str | None = None
    sdk_flag: str | None = None
    supports_checkpoints = False
    version_actions: tuple[str, ...] = ()
    owns_reset = False
    retain_start_handle = False
    store_suffix: str | None = None
    generation: int = 0

    @classmethod
    def features(cls) -> list[str]:
        return [cls.feature] if cls.feature else []

    @classmethod
    def validate_runtime(cls, config: dict) -> None:
        """Reject incompatible runtime settings before accepting sessions."""

    @classmethod
    def require_backend(cls, backend: str) -> None:
        """Validate the backend actually chosen for this session."""

    @classmethod
    @abstractmethod
    def for_owner(
        cls, local_path: Path, generation: int, *, locked: bool, checkpoints: bool
    ) -> DurableWorkspace:
        """Construct a handle without claiming a writer or creating files."""

    @abstractmethod
    def acquire(self, quota_mb: int, max_entries: int) -> tuple[str, int, int] | None:
        """Return directory identity for bind mounts. Provider-owned volumes have no host path."""

    @abstractmethod
    def describe(self, max_entries: int) -> dict:
        """Inspect a sleeping or active workspace without acquiring it."""

    def needs_reset(self) -> bool:
        """A managed provider can avoid provisioning a never-used owner on reset."""
        return True

    def reset(self) -> None:
        """Delete a provider-owned private store after confirmed session teardown."""
        raise BoxValidationError("Workspace provider does not own its reset")

    def discard(self) -> None:
        """Release a stopped writer during explicit reset of its entire store."""
        self.close()

    def operate(self, request: dict, *, quota_mb: int, max_entries: int) -> dict:
        """Run a supported native operation without creating a sandbox."""
        raise BoxValidationError("Native workspace operations are unavailable")

    def prepare_bind(self, spec: BoxSpec, identity: tuple[int, int]) -> None:
        """Only directory-backed providers can bind a host path."""
        raise BoxValidationError(f"{self.label} cannot bind a workspace directory")

    def close(self, stopped: bool = True) -> None:
        """Release a claim, including after partial startup. Keep uncertain writers fenced."""


class MountedWorkspace(DurableWorkspace):
    """A pre-mounted volume needs binding verification and native quota checks."""

    generation: int

    def prepare_bind(self, spec: BoxSpec, identity: tuple[int, int]) -> None:
        spec._workspace_bind_identity = identity

    @classmethod
    def validate_runtime(cls, config: dict) -> None:
        if not sys.platform.startswith("linux"):
            raise ValueError(f"{cls.label} workspaces require a Linux Box Runtime")
        if (config.get("admission") or {}).get("required") or config.get("backend") in (
            "e2b",
            "opensandbox",
            "host",
        ):
            raise ValueError(
                f"{cls.label} workspaces require self-hosted Docker or nsjail"
            )
        if config.get("assistant_workspace_checkpoints") and not cls.version_actions:
            raise ValueError(
                f"{cls.label} workspaces cannot also use assistant workspace checkpoints"
            )

    @classmethod
    def require_backend(cls, backend: str) -> None:
        if backend not in {"docker", "nsjail"}:
            raise BoxValidationError(f"{cls.label} workspaces require Docker or nsjail")

    @classmethod
    def for_owner(
        cls, local_path: Path, generation: int, *, locked: bool, checkpoints: bool
    ) -> MountedWorkspace:
        if not locked:
            raise BoxValidationError(
                f"{cls.label} requires a locked self-hosted Runtime"
            )
        if os.path.lexists(local_path) or os.path.lexists(
            local_path.with_suffix(".opensandbox")
        ):
            raise BoxSessionConflictError(
                f"Migrate the existing local workspace before selecting {cls.label}"
            )
        return cls.from_mount(local_path.name, generation)

    @classmethod
    def from_mount(cls, owner: str, generation: int) -> MountedWorkspace:
        """Resolve the pre-provisioned mount using deployment-owned settings."""
        raise BoxValidationError(f"{cls.label} requires its own workspace handle")

    @abstractmethod
    def usage(self, quota_mb: int, max_entries: int) -> tuple[int, int]:
        """Revalidate the active mount and return charged bytes and entries."""

    @abstractmethod
    def close(self, stopped: bool = True) -> None:
        """Release the volume lock and retire the writer only when stopped."""


class LocalWorkspace(DurableWorkspace):
    """Runtime-owned directory with optional checkpoint activity tracking."""

    provider = "local"
    label = "Local"
    supports_checkpoints = True
    retain_start_handle = True

    def prepare_bind(self, spec: BoxSpec, identity: tuple[int, int]) -> None:
        spec._local_workspace = self

    @classmethod
    def require_backend(cls, backend: str) -> None:
        if backend == "opensandbox":
            raise BoxValidationError(
                "OpenSandbox requires workspace_storage.provider=opensandbox for persistence"
            )

    def __init__(self, path: Path, checkpoints: bool):
        self.path = path
        self.checkpoints = checkpoints
        self._start_identity: tuple[int, int] | None = None

    @classmethod
    def for_owner(
        cls, local_path: Path, generation: int, *, locked: bool, checkpoints: bool
    ) -> LocalWorkspace:
        return cls(local_path, checkpoints)

    @staticmethod
    def checked_path(path: Path, *, create_parent: bool) -> Path:
        # Only local storage may prepare a directory in the Runtime data tree.
        parent = path.parent
        if create_parent:
            parent.mkdir(parents=True, exist_ok=True)
        resolved = parent.resolve()
        if not resolved.is_relative_to(parent.parent.resolve()):
            raise BoxValidationError(
                "Runtime workspace directory escapes its configured root"
            )
        path = resolved / path.name
        if os.path.lexists(path.with_suffix(".opensandbox")):
            raise BoxSessionConflictError(
                "Migrate the existing OpenSandbox volume before selecting local storage"
            )
        if os.path.lexists(path.with_suffix(".docker-start")):
            raise BoxSessionConflictError(
                "Local workspace fenced by an unconfirmed Docker start. Verify the "
                "recorded container has stopped before removing its .docker-start record"
            )
        return path

    def begin_docker_start(self, container: str) -> None:
        """Keep an owner-scoped record outside the bind mount until startup is resolved."""
        marker = self.path.with_suffix(".docker-start")
        try:
            with marker.open("x", encoding="utf-8") as handle:
                info = os.fstat(handle.fileno())
                self._start_identity = info.st_dev, info.st_ino
                handle.write(container + "\n")
        except FileExistsError:
            raise BoxSessionConflictError(
                "Local workspace start already pending"
            ) from None

    def confirm_docker_start(self) -> None:
        if self._start_identity is not None:
            marker = self.path.with_suffix(".docker-start")
            info = marker.lstat()
            if (info.st_dev, info.st_ino) != self._start_identity:
                raise BoxSessionConflictError(
                    "Local workspace start record was replaced"
                )
            marker.unlink()
            self._start_identity = None

    def close(self, stopped: bool = True) -> None:
        if stopped:
            self.confirm_docker_start()

    def acquire(self, quota_mb: int, max_entries: int) -> tuple[str, int, int]:
        self.path = self.checked_path(self.path, create_parent=True)
        self.path.mkdir(mode=0o700, exist_ok=True)
        info = os.stat(self.path, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            raise BoxValidationError("Durable workspace is not a directory")
        if self.checkpoints:
            # The marker is outside the directory mounted in the sandbox.
            self.path.with_suffix(".checkpoint-activity").write_text(uuid.uuid4().hex)
        return str(self.path), info.st_dev, info.st_ino

    def describe(self, max_entries: int) -> dict:
        path = self.checked_path(self.path, create_parent=False)
        if not path.is_dir():
            return {}
        from .file_io import workspace_usage

        used, entries, exceeded = workspace_usage(str(path), 1 << 50, max_entries)
        return dict(
            exists=True, size_bytes=used, entries=entries, partial=bool(exceeded)
        )


def _providers() -> tuple[type[DurableWorkspace], ...]:
    from .juicefs_workspace import JuiceFSWorkspace
    from .layerfs_workspace import LayerFSWorkspace
    from .opensandbox_workspace import OpenSandboxWorkspace

    return LocalWorkspace, JuiceFSWorkspace, OpenSandboxWorkspace, LayerFSWorkspace


def require_unambiguous_owner(path: Path, selected: type[DurableWorkspace]) -> None:
    """A storage setting change must never shadow a private Store with an empty tree."""
    for provider in _providers():
        if (
            provider is not selected
            and provider.store_suffix
            and os.path.lexists(path.with_suffix(provider.store_suffix))
        ):
            raise BoxSessionConflictError(
                f"Migrate or reset the existing {provider.label} workspace first"
            )


def workspace_provider(config: dict) -> type[DurableWorkspace]:
    """Resolve only built-in providers. Never accept paths or class names in config."""

    settings = config.get("workspace_storage", {})
    if not isinstance(settings, dict) or settings.keys() - {"provider"}:
        raise ValueError("box.workspace_storage accepts only provider")
    name = settings.get("provider", LocalWorkspace.provider)
    providers = _providers()
    for provider in providers:
        if name == provider.provider:
            # An older peer cannot acknowledge an unadvertised storage provider.
            if provider is not LocalWorkspace and not provider.feature:
                raise ValueError("Non-local workspace storage requires a capability")
            return provider
    names = " or ".join(p.provider for p in providers)
    raise ValueError(f"box.workspace_storage.provider must be {names}")


def workspace_profiles() -> dict[str, dict]:
    """Expose only static capability metadata. Probing mounts belongs to the Runtime."""
    return {
        cls.provider: {
            "label": cls.provider if cls is LocalWorkspace else cls.label,
            "feature": cls.feature,
            "mounted": issubclass(cls, MountedWorkspace),
            "agent_mount": cls.agent_mount,
            "volume_backend": cls.volume_backend,
            "sdk_flag": cls.sdk_flag,
            "native_actions": tuple(cls.version_actions),
            "portable_snapshots": cls.supports_checkpoints,
        }
        for cls in _providers()
    }
