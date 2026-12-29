"""Validated file and version operations on a sleeping workspace."""

from __future__ import annotations

import base64
import hashlib
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .errors import BoxExecutionOutcomeUnknownError
from .models import BoxSpec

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
        "merge",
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

    @model_validator(mode="after")
    def check_arguments(self):
        required = {
            "list": set(),
            "files": {"version"},
            "read": {"version", "path"},
            "search": {"version", "path", "text"},
            "write": {"expected_revision", "path", "content_base64"},
            "edit": {"expected_revision", "path", "text", "replacement"},
            "diff": {"version"},
            "merge": {"expected_revision", "branch"},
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
        if self.path is not None and (
            "\\" in self.path
            or "\x00" in self.path
            or any(p in ("", ".", "..") for p in self.path.split("/"))
        ):
            raise ValueError("Expected a relative project file path")
        if self.content_base64 is not None:
            try:
                data = base64.b64decode(self.content_base64, validate=True)
            except ValueError as exc:
                raise ValueError("Invalid base64 workspace content") from exc
            if len(data) > FILE_LIMIT:
                raise ValueError("Workspace writes cannot exceed 1 MiB")
        return self


class NativeWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    spec: BoxSpec
    operation: WorkspaceOperation


def validate_receipt(request: WorkspaceOperation, result: dict) -> None:
    """A missing or stale acknowledgement must never be treated as a successful update."""
    valid = False
    if request.action in ("diff", "files"):
        entries = result.get("entries")
        valid = isinstance(entries, list) and len(entries) <= 100
    elif request.action == "read":
        entry = result.get("entry")
        encoded = result.get("content_base64")
        if (
            isinstance(entry, dict)
            and entry.get("path") == request.path
            and isinstance(encoded, str)
        ):
            try:
                data = base64.b64decode(encoded, validate=True)
                valid = (
                    len(data) <= FILE_LIMIT
                    and len(data) == entry.get("size")
                    and hashlib.sha256(data).hexdigest() == entry.get("sha256")
                )
            except ValueError:
                pass
    else:
        revision = result.get("revision")
        active = result.get("active")
        branches = result.get("branches")
        valid = (
            isinstance(revision, str)
            and re.fullmatch(REVISION, revision) is not None
            and revision != request.expected_revision
            and isinstance(active, str)
            and isinstance(branches, dict)
            and active in branches
            and isinstance(result.get("versions"), list)
            and all(
                isinstance(v, str)
                and re.fullmatch(REVISION, v)
                and v in result["versions"]
                for v in branches.values()
            )
        )
    if request.action == "list":
        actions = result.get("actions")
        valid = (
            valid
            and isinstance(actions, list)
            and "list" in actions
            and all(isinstance(action, str) for action in actions)
        )
    if not valid:
        raise BoxExecutionOutcomeUnknownError(
            "Unconfirmed workspace operation. Refresh the version list"
        )
