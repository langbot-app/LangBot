"""Docker named volumes for a co-located OpenSandbox server and Box Runtime."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

from .errors import BoxError, BoxSessionConflictError, BoxValidationError
from .workspace_storage import DurableWorkspace
from .opensandbox_snapshot import SnapshotStore

_LABEL = "io.langbot.opensandbox.claim"


def _docker(*args: str) -> str:
    # Called on the bounded file worker. Never return daemon diagnostics to RPC.
    try:
        return subprocess.run(
            ["docker", *args], check=True, capture_output=True, text=True, timeout=10
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise BoxError("OpenSandbox workspace Docker operation failed") from None


class OpenSandboxWorkspace(DurableWorkspace):
    """A Runtime-owned PVC. Only an opaque claim name crosses the service boundary."""

    provider = "opensandbox"
    volume_backend = "opensandbox"
    label = "OpenSandbox"
    feature = "opensandbox_workspace"

    @classmethod
    def validate_runtime(cls, config: dict) -> None:
        if (
            config.get("backend") != "opensandbox"
            or (config.get("admission") or {}).get("required")
            or config.get("assistant_workspace_checkpoints")
        ):
            raise ValueError(
                "OpenSandbox volumes require a self-hosted OpenSandbox backend without checkpoints"
            )
        mode = os.environ.get("LANGBOT_OPENSANDBOX_STORAGE", "docker")
        if mode == "snapshot":
            if os.environ.get("LANGBOT_OPENSANDBOX_DOCKER_VOLUMES") == "1":
                raise ValueError("Select only one OpenSandbox workspace storage mode")
            return
        if mode != "docker":
            raise ValueError("Unknown OpenSandbox workspace storage mode")
        if os.environ.get(
            "LANGBOT_OPENSANDBOX_DOCKER_VOLUMES"
        ) != "1" or not shutil.which("docker"):
            raise ValueError(
                "Enable LANGBOT_OPENSANDBOX_DOCKER_VOLUMES=1 on a Box Runtime with Docker CLI"
            )

    @classmethod
    def require_backend(cls, backend: str) -> None:
        if backend != "opensandbox":
            raise BoxValidationError(
                "OpenSandbox volumes require the OpenSandbox backend"
            )

    @classmethod
    def for_owner(
        cls, local_path: Path, generation: int, *, locked: bool, checkpoints: bool
    ) -> OpenSandboxWorkspace:
        if not locked or checkpoints:
            raise BoxValidationError(
                "OpenSandbox volumes require a locked Runtime without checkpoints"
            )
        if os.path.lexists(local_path) or os.path.lexists(
            local_path.with_suffix(".docker-start")
        ):
            raise BoxSessionConflictError(
                "Migrate the existing local workspace before selecting OpenSandbox"
            )
        return cls(local_path, generation)

    def __init__(self, path: Path, generation: int):
        if not re.fullmatch("[a-f0-9]{40}", path.name):
            raise BoxValidationError("Invalid OpenSandbox workspace owner")
        self.name = "langbot-osb-" + path.name
        self.receipt = path.with_suffix(".opensandbox")
        self.generation = generation
        self.snapshots = (
            SnapshotStore(self.receipt, generation)
            if os.environ.get("LANGBOT_OPENSANDBOX_STORAGE") == "snapshot"
            else None
        )

    def _save(self, nonce: str, phase: str) -> None:
        self.receipt.parent.mkdir(parents=True, exist_ok=True)
        temp = self.receipt.with_suffix("." + uuid.uuid4().hex)
        try:
            with temp.open("x", encoding="utf-8") as output:
                json.dump(
                    {"nonce": nonce, "generation": self.generation, "phase": phase},
                    output,
                )
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, self.receipt)
        finally:
            temp.unlink(missing_ok=True)

    def _record(self) -> tuple[str, str] | None:
        if self.snapshots:
            raise BoxSessionConflictError(
                "Snapshot workspaces cannot use Docker volumes"
            )
        if not os.path.lexists(self.receipt):
            return None
        if self.receipt.is_symlink() or not self.receipt.is_file():
            raise BoxSessionConflictError("Invalid OpenSandbox workspace receipt")
        try:
            record = json.loads(self.receipt.read_text(encoding="utf-8"))
            nonce, generation, phase = (
                record["nonce"],
                record["generation"],
                record["phase"],
            )
            if (
                not re.fullmatch("[0-9a-f]{32}", nonce)
                or type(generation) is not int
                or phase not in ("provisioning", "starting", "ready", "deleting")
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise BoxSessionConflictError(
                "Invalid OpenSandbox workspace receipt"
            ) from None
        if generation > self.generation:
            raise BoxSessionConflictError(
                "OpenSandbox workspace belongs to a newer placement"
            )
        return nonce, phase

    def _exists(self, record: tuple[str, str] | None) -> bool:
        if not _docker("volume", "ls", "-q", "--filter", f"name=^{self.name}$"):
            if record and record[1] in ("ready", "starting"):
                raise BoxSessionConflictError(
                    "OpenSandbox volume is missing; check the Docker daemon"
                )
            return False
        info = json.loads(
            _docker("volume", "inspect", self.name, "--format", "{{json .}}")
        )
        if (
            record is None
            or info.get("Name") != self.name
            or info.get("Driver") != "local"
            or info.get("Options")
            or (info.get("Labels") or {}).get(_LABEL) != record[0]
        ):
            raise BoxSessionConflictError(
                "Cannot verify ownership of the OpenSandbox volume"
            )
        return True

    def _consumers(self) -> list[str]:
        return _docker(
            "ps",
            "-a",
            "--filter",
            f"volume={self.name}",
            "--format",
            '{{.ID}} {{.Label "opensandbox.io/id"}}',
        ).splitlines()

    def acquire(self, quota_mb: int, max_entries: int) -> None:
        record = self._record()
        if record and record[1] in ("starting", "deleting"):
            raise BoxSessionConflictError(
                "OpenSandbox workspace has an unconfirmed start or reset"
            )
        if not self._exists(record):
            nonce = record[0] if record else uuid.uuid4().hex
            self._save(nonce, "provisioning")
            record = (nonce, "provisioning")
            _docker(
                "volume",
                "create",
                "--driver",
                "local",
                "--label",
                f"{_LABEL}={nonce}",
                self.name,
            )
            if not self._exists(record):
                raise BoxError("Docker did not provision the OpenSandbox volume")
        if self._consumers():
            raise BoxSessionConflictError("OpenSandbox volume is still attached")
        assert record is not None
        # A lost create response can leave a writer even if the service is unreachable.
        self._save(record[0], "starting")

    def confirm_rejection(self) -> None:
        record = self._record()
        if (
            record
            and record[1] == "starting"
            and self._exists(record)
            and not self._consumers()
        ):
            self._save(record[0], "ready")

    def confirm_start(self, sandbox_id: str) -> None:
        record = self._record()
        consumers = self._consumers()
        if (
            not record
            or record[1] != "starting"
            or len(consumers) != 1
            or consumers[0].split()[1:] != [sandbox_id]
            or not self._exists(record)
        ):
            raise BoxSessionConflictError(
                "OpenSandbox did not attach the expected Docker volume"
            )
        self._save(record[0], "ready")

    def describe(self, max_entries: int) -> dict:
        if self.snapshots:
            return {"exists": bool(self.snapshots.load())}
        record = self._record()
        exists = self._exists(record)
        # Pending operations must retain the owner's directory slot until reconciled.
        return {"exists": exists or record is not None}

    def delete(self) -> None:
        record = self._record()
        if record and record[1] == "starting":
            raise BoxSessionConflictError(
                "Verify the unconfirmed OpenSandbox start before resetting"
            )
        if self._exists(record):
            if self._consumers():
                raise BoxSessionConflictError("OpenSandbox volume is still attached")
            assert record is not None
            self._save(record[0], "deleting")
            _docker("volume", "rm", self.name)
            if self._exists((record[0], "deleting")):
                raise BoxError("OpenSandbox volume removal was not confirmed")
        self.receipt.unlink(missing_ok=True)
