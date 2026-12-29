"""Validated file and version operations on a sleeping workspace."""

from __future__ import annotations

import base64
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

FILE_LIMIT = 1024 * 1024
REVISION = r"^[0-9a-f]{32}$"


class WorkspaceOperation(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        revalidate_instances="always",
        hide_input_in_errors=True,
    )
    action: Literal[
        "list",
        "files",
        "read",
        "write",
        "edit",
        "search",
        "retain",
        "fork",
        "switch",
        "rollback",
        "drop",
        "cancel",
        "load",
        "diff",
    ]
    expected_revision: str | None = Field(default=None, pattern=REVISION)
    version: str | None = Field(default=None, pattern=REVISION)
    branch: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,31}$")
    keep: int | None = Field(default=None, ge=1, le=16)
    path: str | None = Field(default=None, min_length=1, max_length=4096)
    offset: int | None = Field(default=None, ge=0, le=200_000)
    roots: list[Annotated[str, Field(min_length=1, max_length=255)]] | None = Field(
        default=None, max_length=128
    )
    content_base64: str | None = Field(
        default=None, max_length=4 * ((FILE_LIMIT + 2) // 3)
    )
    text: str | None = Field(default=None, min_length=1, max_length=4096)
    replacement: str | None = Field(default=None, max_length=FILE_LIMIT)

    _decoded: tuple[str, bytes] | None = PrivateAttr(default=None)

    @property
    def content_bytes(self) -> bytes:
        """Use the bytes validated at the wire boundary, never a stale copy."""
        if self._decoded is None or self._decoded[0] != self.content_base64:
            raise ValueError("Expected validated workspace content")
        return self._decoded[1]

    @field_validator("path")
    @classmethod
    def validate_path(cls, path: str | None) -> str | None:
        if path is None:
            return None
        parts = path.split("/")
        if "\\" in path or "\x00" in path or any(p in ("", ".", "..") for p in parts):
            raise ValueError("Expected a relative project file path")
        if any(len(part.encode("utf-8")) > 255 for part in parts):
            raise ValueError("Workspace file names cannot exceed 255 UTF-8 bytes")
        return path

    @model_validator(mode="after")
    def check_arguments(self):
        required = {
            "list": set(),
            "files": {"version"},
            "read": {"version", "path"},
            "search": {"version", "path", "text"},
            "write": {"expected_revision", "path", "content_base64"},
            "edit": {"expected_revision", "path", "text", "replacement"},
            "diff": {"version", "expected_revision"}
            if self.offset or self.expected_revision is not None
            else {"version"},
            "retain": {"expected_revision", "keep"},
            "fork": {"expected_revision", "branch", "version"},
            "switch": {"expected_revision", "branch"},
            "rollback": {"expected_revision", "version"},
            "drop": {"expected_revision", "branch"},
            "cancel": {"expected_revision"},
            "load": {"expected_revision", "roots"},
        }[self.action]
        supplied = set(self.model_dump(exclude_none=True)) - {"action"}
        if self.action in ("files", "diff"):
            supplied.discard("offset")
        if supplied != required:
            raise ValueError(f"Invalid arguments for {self.action}")
        if self.content_base64 is not None:
            try:
                data = base64.b64decode(self.content_base64, validate=True)
            except ValueError as exc:
                raise ValueError("Invalid base64 workspace content") from exc
            if len(data) > FILE_LIMIT:
                raise ValueError("Workspace writes cannot exceed 1 MiB")
            self._decoded = (self.content_base64, data)
        return self
