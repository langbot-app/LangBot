"""Run-scoped transfer operations, independent of the native file tool catalog."""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from .errors import BoxValidationError
from .file_io import workspace_relative_path
from .file_operations import validate_file_session
from .models import (
    ARTIFACT_MOUNT_ROOT,
    BoxHostMountMode,
    BoxRunFilesCleanupRequest,
    BoxSpec,
)
from .protocol import MAX_BATCH_BYTES, MAX_BATCH_FILE_BYTES, MAX_BATCH_FILES

_Path = Annotated[str, Field(min_length=2, max_length=4096)]
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_SnapshotID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class FileBatch(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )

    io_scope: str = Field(min_length=1, max_length=512)

    @field_validator("io_scope")
    @classmethod
    def scope(cls, value: str) -> str:
        return BoxRunFilesCleanupRequest.validate_io_scope(value)


class _Selection(FileBatch):
    max_file_bytes: int = Field(gt=0, le=MAX_BATCH_FILE_BYTES)
    max_total_bytes: int = Field(gt=0, le=MAX_BATCH_BYTES)


class EnsureOutbox(FileBatch):
    """Create only the bound run's output directory, never an arbitrary path."""

    op: Literal["ensure_outbox"] = "ensure_outbox"


class SnapshotFiles(_Selection):
    op: Literal["snapshot"] = "snapshot"
    snapshot_id: _SnapshotID
    paths: list[_Path] = Field(min_length=1, max_length=MAX_BATCH_FILES)

    @property
    def root(self) -> str:
        return _root(self.io_scope, self.snapshot_id)


class DiscardSnapshot(FileBatch):
    op: Literal["discard_snapshot"] = "discard_snapshot"
    snapshot_id: _SnapshotID


class DeleteMatchingFiles(_Selection):
    op: Literal["delete_matching"] = "delete_matching"
    digests: dict[_Path, _Digest] = Field(min_length=1, max_length=MAX_BATCH_FILES)


def _root(scope: str, snapshot: str) -> str:
    return f"/workspace/.langbot-snapshots/{scope}/.langbot-export-{snapshot}"


Batch = SnapshotFiles | DiscardSnapshot | DeleteMatchingFiles | EnsureOutbox
_BATCH = TypeAdapter(Annotated[Batch, Field(discriminator="op")])
BATCH_OPS = frozenset(cls.model_fields["op"].default for cls in get_args(Batch))


def parse_batch(data: dict) -> Batch:
    try:
        batch = _BATCH.validate_python(data)
        if isinstance(batch, (DiscardSnapshot, EnsureOutbox)):
            return batch
        paths = batch.paths if isinstance(batch, SnapshotFiles) else list(batch.digests)
        if len(set(paths)) != len(paths):
            raise ValueError
        for path in paths:
            # A selected file can be outside /workspace in the guest. Internal
            # run directories and read-only artifact mounts have stricter rules.
            parts = workspace_relative_path("/", path).split("/")
            if path.startswith(ARTIFACT_MOUNT_ROOT + "/"):
                raise ValueError
            if parts[0] == "workspace" and len(parts) >= 2:
                if parts[1] in {".skills", ".langbot-snapshots"}:
                    raise ValueError
                if parts[1] in {"inbox", "outbox"} and len(parts) >= 4:
                    suffix = r"(?:-[0-9a-f]{64})?" if parts[1] == "inbox" else ""
                    if not re.fullmatch(re.escape(batch.io_scope) + suffix, parts[2]):
                        raise ValueError
        return batch
    except ValueError:
        raise BoxValidationError("Invalid Box file batch") from None


def guest_spec(spec: BoxSpec, request: Batch) -> BoxSpec:
    """Adapt a validated batch to existing providers under the normal execution lease."""
    from .selected_files import (
        ensure_outbox_script,
        selected_files_cleanup_script,
        selected_files_script,
    )

    if spec.host_path_mode == BoxHostMountMode.READ_ONLY:
        raise BoxValidationError("Box file batches require a writable workspace")
    validate_file_session(spec)
    # Also validate in-process callers and mutable list/dict fields.
    batch = parse_batch(request.model_dump(mode="json"))
    if isinstance(batch, EnsureOutbox):
        script = ensure_outbox_script(batch.io_scope)
    elif isinstance(batch, DiscardSnapshot):
        script = selected_files_cleanup_script(_root(batch.io_scope, batch.snapshot_id))
    else:
        script = selected_files_script(
            batch.paths if isinstance(batch, SnapshotFiles) else list(batch.digests),
            max_file_bytes=batch.max_file_bytes,
            max_total_bytes=batch.max_total_bytes,
            cleanup=batch.digests if isinstance(batch, DeleteMatchingFiles) else None,
            snapshot_root=batch.root if isinstance(batch, SnapshotFiles) else None,
        )
    command = "python3 - <<'LBPY'\n" + script + "\nLBPY"
    if len(command.encode()) > 120 * 1024:
        raise BoxValidationError("Box file batch exceeds the command adapter limit")
    return spec.model_copy(update={"cmd": command})


class _SnapshotEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    index: int = Field(ge=0, lt=MAX_BATCH_FILES)
    filename: str = Field(pattern=r"^[0-9a-f]{32}\.bin$")
    size: int = Field(ge=0, le=MAX_BATCH_FILE_BYTES)
    sha256: _Digest


_ENTRIES = TypeAdapter(
    Annotated[list[_SnapshotEntry], Field(max_length=MAX_BATCH_FILES)]
)


def guest_record(batch: Batch, stdout: str) -> dict:
    """Translate provider paths to opaque filenames before crossing the RPC boundary."""
    if isinstance(batch, SnapshotFiles):
        clipped = re.search(
            r"\n\.\.\. \[(?:raw output clipped at (\d{1,16}) bytes, (\d{1,16}) bytes discarded|output clipped at (\d{1,16}) bytes)\]$",
            stdout[-128:],
        )
        if clipped:
            limit = int(clipped[1] or clipped[3])
            return {
                "ok": False,
                "clipped_at": limit,
                "discarded": int(clipped[2]) if clipped[2] else None,
            }
    if len(stdout) > 1_048_576:
        raise ValueError
    # A no-op journal removal may return no output if the root is gone.
    entries = (
        []
        if isinstance(batch, DiscardSnapshot) and not stdout.strip()
        else json.loads(stdout)
    )
    if not isinstance(entries, list) or len(entries) > MAX_BATCH_FILES:
        raise ValueError
    files = []
    for item in entries:
        if not isinstance(batch, SnapshotFiles) or not isinstance(item, dict):
            raise ValueError
        path = item.get("snapshot_path")
        if not isinstance(path, str):
            raise ValueError
        directory, _, filename = path.rpartition("/")
        # The provider maps /workspace to its physical directory.
        if not directory.endswith(batch.root.removeprefix("/workspace")):
            raise ValueError
        files.append(
            {
                "filename": filename,
                "index": item.get("index"),
                "sha256": item.get("sha256"),
                "size": item.get("size"),
            }
        )
    return {"ok": True, "op": batch.op, "files": files}


class _Clipped(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    ok: Literal[False]
    clipped_at: int = Field(gt=0, lt=10**16)
    discarded: int | None = Field(gt=0, lt=10**16)


def validate_batch_result(batch: Batch, record: dict) -> dict:
    if isinstance(batch, SnapshotFiles) and record.get("ok") is False:
        return _Clipped.model_validate(record).model_dump()
    if (
        record.keys() != {"ok", "op", "files"}
        or record["ok"] is not True
        or record["op"] != batch.op
    ):
        raise ValueError
    entries = _ENTRIES.validate_python(record["files"], strict=True)
    if isinstance(batch, SnapshotFiles):
        if (
            len(entries) != len(batch.paths)
            or len({e.filename for e in entries}) != len(entries)
            or sum(e.size for e in entries) > batch.max_total_bytes
            or any(
                e.index != i or e.size > batch.max_file_bytes
                for i, e in enumerate(entries)
            )
        ):
            raise ValueError
    elif entries:
        raise ValueError
    return record
