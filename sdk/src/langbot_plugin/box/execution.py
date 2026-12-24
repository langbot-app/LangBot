"""Internal execution types. BoxSpec remains the v1/v2 wire and legacy provider adapter."""

from __future__ import annotations

from dataclasses import dataclass, field, fields

from .errors import BoxSessionConflictError
from .models import BoxHostMountMode, BoxNetworkMode, BoxSessionInfo, BoxSpec


@dataclass(frozen=True, slots=True)
class EnvironmentSpec:
    """Normalized creation attributes immutable for one session incarnation.

    Provider selection, admission, connection identity and artifact projection are
    verified separately before reuse. Commands and turn tokens never enter the key.
    """

    network: BoxNetworkMode
    image: str
    host_path: str | None = field(repr=False)
    host_path_mode: BoxHostMountMode
    mount_path: str
    persistent: bool
    durable_workspace: str | None
    cpus: float
    memory_mb: int
    pids_limit: int
    read_only_rootfs: bool
    workspace_quota_mb: int
    credential_source: str

    @classmethod
    def from_spec(
        cls,
        spec: BoxSpec,
        *,
        session: BoxSessionInfo | None = None,
        image: str | None = None,
    ) -> EnvironmentSpec:
        """Project resolved reuse attributes without copying the entire BoxSpec."""
        values = {key: getattr(spec, key) for key in _ENVIRONMENT_FIELDS}
        if session is not None:
            values["host_path"] = session.host_path
        if image is not None:
            values["image"] = image
        return cls(**values)

    def require_compatible(self, session: BoxSessionInfo) -> None:
        for key in _ENVIRONMENT_FIELDS:
            current = getattr(session, key)
            if current != getattr(self, key):
                display = getattr(current, "value", current)
                raise BoxSessionConflictError(
                    f"Box session {session.session_id} already exists with {key}={display}"
                )


_ENVIRONMENT_FIELDS = tuple(f.name for f in fields(EnvironmentSpec))


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """One command, isolated from session creation and backend launch state."""

    command: str = field(repr=False)
    workdir: str
    timeout_sec: int
    env: tuple[tuple[str, str], ...] = field(repr=False)
    expected_session_generation: str | None

    @classmethod
    def from_spec(
        cls, spec: BoxSpec, *, command: str | None = None
    ) -> ExecutionRequest:
        return cls(
            spec.cmd if command is None else command,
            spec.workdir,
            spec.timeout_sec,
            tuple(spec.env.items()),
            spec.expected_session_generation,
        )

    @classmethod
    def split(cls, spec: BoxSpec) -> tuple[BoxSpec, ExecutionRequest]:
        request = cls.from_spec(spec)
        # Keep the requested timeout for provider lease sizing, and the expected
        # generation for atomic lookup. Never install one command's env on a VM.
        return spec.model_copy(update={"cmd": "", "env": {}}), request

    def for_backend(self, session_spec: BoxSpec, session: BoxSessionInfo) -> BoxSpec:
        """Project onto the existing backend ABI only at invocation time."""
        return session_spec.model_copy(
            update={
                "host_path": session.host_path,
                "cmd": self.command,
                "workdir": self.workdir,
                "timeout_sec": self.timeout_sec,
                "env": dict(self.env),
                "expected_session_generation": self.expected_session_generation,
            }
        )
