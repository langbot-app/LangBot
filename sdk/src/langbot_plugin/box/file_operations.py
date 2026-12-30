"""Typed, bounded file actions. Only the backend chooses how to run them."""

from __future__ import annotations

import base64
import inspect
import json
import re
import shlex
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .errors import BoxValidationError
from .models import ARTIFACT_MOUNT_ROOT, BoxArtifactMountSpec, BoxSpec

READ_MAX_BYTES = 2048
EDIT_MAX_BYTES = 1024 * 1024
FILE_WALK_MAX_ENTRIES = 100_000
GREP_REGEX_TIMEOUT_SECONDS = 0.25
_OUTPUT_BYTES = 50 * 1024
_WORKSPACE = "/workspace"
_ARTIFACT = re.compile(re.escape(ARTIFACT_MOUNT_ROOT) + r"/[0-9a-f]{64}")
_Path = Annotated[str, Field(min_length=1, max_length=4096)]
_Offset = Annotated[int, Field(ge=0, le=2**63 - 1)]


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True
    )


class _Readable(_Record):
    path: _Path
    allowed_root: _Path = _WORKSPACE


class ReadFile(_Readable):
    op: Literal["read"]
    encoding: Literal["text", "base64"] = "text"
    offset: int = Field(default=1, ge=1, le=2**63 - 1)
    byte_offset: _Offset = 0
    max_lines: int = Field(default=2000, ge=1, le=10_000)
    max_bytes: int = Field(default=READ_MAX_BYTES, ge=1, le=READ_MAX_BYTES)


class StatFile(_Readable):
    op: Literal["stat"]


class ListDirectory(_Readable):
    op: Literal["list"]
    offset: int = Field(default=0, ge=0, lt=FILE_WALK_MAX_ENTRIES)
    limit: int = Field(default=100, ge=1, le=1000)


class GlobFiles(_Readable):
    op: Literal["glob"]
    pattern: str = Field(min_length=1, max_length=4096)


class GrepFiles(_Readable):
    op: Literal["grep"]
    pattern: str = Field(max_length=1024)
    include: str | None = Field(default=None, max_length=4096)


class WriteFile(_Record):
    op: Literal["write"]
    path: _Path
    content: str = Field(max_length=2 * EDIT_MAX_BYTES, repr=False)
    encoding: Literal["text", "base64"] = "text"
    mode: Literal["overwrite", "append"] = "overwrite"


class EditFile(_Record):
    op: Literal["edit"]
    path: _Path
    old_string: str = Field(min_length=1, max_length=EDIT_MAX_BYTES, repr=False)
    new_string: str = Field(max_length=EDIT_MAX_BYTES, repr=False)


FileRequest = Annotated[
    ReadFile | StatFile | ListDirectory | GlobFiles | GrepFiles | WriteFile | EditFile,
    Field(discriminator="op"),
]
_REQUEST = TypeAdapter(FileRequest)
# Local policy shared by path resolution, mount checks and receipt handling.
# Never accept the effect of an operation from its caller.
FILE_MUTATIONS = frozenset({"write", "edit"})


def _under(path: str, root: str) -> bool:
    return (
        (path == root or path.startswith(root + "/"))
        and not {"", ".", ".."}.intersection(path.split("/")[1:])
        and "\0" not in path
        and "\\" not in path
    )


def parse_request(data: dict) -> FileRequest:
    """Validate both the operation schema and its virtual namespace."""
    try:
        request = _REQUEST.validate_python(data)
    except ValidationError:
        raise BoxValidationError("Invalid Box file request fields") from None
    _check_paths(request)
    return request


def _check_paths(request: FileRequest) -> str:
    root = request.allowed_root if isinstance(request, _Readable) else _WORKSPACE
    if root != _WORKSPACE and not _ARTIFACT.fullmatch(root):
        raise BoxValidationError("Invalid Box file root")
    if not _under(request.path, root):
        raise BoxValidationError("Invalid Box file path")
    if request.op in FILE_MUTATIONS and (
        request.path == root or _under(request.path, _WORKSPACE + "/.skills")
    ):
        raise BoxValidationError("A writable Workspace file is required")
    if isinstance(request, (GlobFiles, GrepFiles)):
        glob = request.pattern if isinstance(request, GlobFiles) else request.include
        if glob and (
            glob.startswith("/")
            or "\\" in glob
            or "\0" in glob
            or ".." in glob.split("/")
        ):
            raise BoxValidationError("A relative Box file pattern is required")
    return root


def validate_file_session(spec: BoxSpec) -> None:
    """Typed requests and the legacy batch adapter require a bound session."""
    if spec.cmd or spec.env or spec.recover_from_generation is not None:
        raise BoxValidationError(
            "Unexpected command or recovery fields in file operation"
        )
    if not spec.expected_session_generation:
        raise BoxValidationError("File operations require a bound session generation")


def validate_mounts(request: FileRequest, mounts: list[BoxArtifactMountSpec]) -> None:
    """A cached digest alone does not grant access to its files."""
    root = _check_paths(request)
    if root != _WORKSPACE and not any(m.mount_path == root for m in mounts):
        raise BoxValidationError("Box file root is not a pinned artifact mount")


class _Failure(_Record):
    ok: Literal[False]
    error: str = Field(min_length=1, max_length=8192)


class _Success(_Record):
    ok: Literal[True]


class _Written(_Success):
    path: _Path


class _Stat(_Written):
    kind: Literal["file", "directory", "other"]
    size_bytes: _Offset
    mtime_ns: int


class _Page(_Success):
    entries: list[_Path] = Field(max_length=1000)
    offset: _Offset
    next_offset: _Offset | None
    has_more: bool


class _Directory(_Success):
    content: str = Field(max_length=_OUTPUT_BYTES)
    is_directory: Literal[True]
    total: int = Field(ge=0, le=10_001)
    truncated: bool
    truncated_by: Literal["entries", "bytes"] | None


class _Text(_Success):
    content: str = Field(max_length=READ_MAX_BYTES)
    truncated: bool
    truncated_by: Literal["lines", "bytes"] | None
    start_line: int
    end_line: int
    next_offset: _Offset | None
    max_lines: int
    max_bytes: int


class _Binary(_Success):
    content: str = Field(max_length=4 * ((READ_MAX_BYTES + 2) // 3))
    encoding: Literal["base64"]
    byte_offset: _Offset
    length: _Offset
    size_bytes: _Offset
    has_more: bool
    next_byte_offset: _Offset | None
    max_bytes: int


class _Matches(_Success):
    total: int = Field(ge=0, le=FILE_WALK_MAX_ENTRIES)
    truncated: bool


class _Glob(_Matches):
    truncated_by: Literal["scan", "bytes", "matches"] | None
    preview: str = Field(max_length=_OUTPUT_BYTES)
    matches: list[_Path] = Field(max_length=100)


class _Hit(_Record):
    file: _Path
    line: int = Field(ge=1)
    content: str = Field(max_length=515)


class _Grep(_Matches):
    truncated_by: Literal["scan", "bytes", "matches", "line"] | None
    matches: list[_Hit] = Field(max_length=200)


_RESULT: dict[str, type[_Record]] = {
    "stat": _Stat,
    "list": _Page,
    "write": _Written,
    "edit": _Written,
    "grep": _Grep,
    "glob": _Glob,
}


def _consistent(request: FileRequest, result: _Record) -> bool:
    if isinstance(result, _Written):
        return result.path == request.path
    if isinstance(result, _Page):
        assert isinstance(request, ListDirectory)
        end = result.offset + len(result.entries)
        return (
            result.offset == request.offset
            and len(result.entries) <= request.limit
            and result.entries == sorted(set(result.entries))
            and all(
                "/" not in name and name not in (".", "..") for name in result.entries
            )
            and len("\n".join(result.entries).encode()) <= _OUTPUT_BYTES
            and end <= FILE_WALK_MAX_ENTRIES
            and (
                not result.has_more
                or (bool(result.entries) and end < FILE_WALK_MAX_ENTRIES)
            )
            and result.next_offset == (end if result.has_more else None)
        )
    if isinstance(result, _Binary):
        assert isinstance(request, ReadFile)
        remaining = max(result.size_bytes - request.byte_offset, 0)
        return (
            result.byte_offset == request.byte_offset
            and result.max_bytes == request.max_bytes
            and result.length == min(remaining, request.max_bytes)
            and result.length == len(base64.b64decode(result.content, validate=True))
            and result.has_more == (remaining > request.max_bytes)
            and result.next_byte_offset
            == (result.byte_offset + result.length if result.has_more else None)
        )
    if isinstance(result, _Text):
        assert isinstance(request, ReadFile)
        if (
            result.start_line != request.offset
            or result.max_bytes != request.max_bytes
            or result.max_lines != request.max_lines
            or result.truncated != (result.truncated_by is not None)
            or result.next_offset != (result.end_line + 1 if result.truncated else None)
        ):
            return False
        lines = result.end_line - result.start_line + 1
        if lines == 0:
            # Only EOF and a single oversized line can return no lines.
            return (not result.truncated and not result.content) or (
                result.truncated_by == "bytes"
                and result.content
                == f"[Line {request.offset} exceeds the {request.max_bytes}B read limit]"
            )
        return (
            lines == result.content.count("\n") + 1
            and lines <= request.max_lines
            and (result.truncated_by != "lines" or lines == request.max_lines)
            and len(result.content.encode()) <= request.max_bytes
        )
    if isinstance(result, _Directory):
        return len(result.content.encode()) <= _OUTPUT_BYTES and result.truncated == (
            result.truncated_by is not None
        )
    if isinstance(result, (_Glob, _Grep)):
        if result.truncated != (result.truncated_by is not None):
            return False
        if isinstance(result, _Glob):
            return (
                result.total >= len(result.matches)
                and result.preview == "\n".join(result.matches)
                and len(result.preview.encode()) <= _OUTPUT_BYTES
                and all(_under(m, request.path) for m in result.matches)
            )
        if isinstance(result, _Grep):
            return (
                result.total == len(result.matches)
                and all(_under(m.file, request.path) for m in result.matches)
                and sum(
                    len(json.dumps(m.model_dump(), ensure_ascii=False).encode()) + 1
                    for m in result.matches
                )
                <= _OUTPUT_BYTES
            )
    return isinstance(result, _Failure)


def validate_result(request: FileRequest, record: dict) -> dict:
    """Reject a malformed or mismatched response without exposing its contents."""
    try:
        if not isinstance(record, dict) or type(record.get("ok")) is not bool:
            raise ValueError
        model: type[_Record]
        if not record["ok"]:
            model = _Failure
        elif isinstance(request, ReadFile):
            if record.get("is_directory") is True:
                model = _Directory
            else:
                model = _Binary if request.encoding == "base64" else _Text
        else:
            model = _RESULT[request.op]
        result = model.model_validate(record)
        if not _consistent(request, result):
            raise ValueError
        return result.model_dump(mode="json")
    except (ValidationError, ValueError):
        raise BoxValidationError("Invalid or incomplete Box file result") from None


@lru_cache(maxsize=1)
def guest_source() -> str:
    """The worker is fixed, independent of user-controlled file contents."""
    from . import _file_guest

    return inspect.getsource(_file_guest)


def worker_input(
    request: FileRequest, *, mount: tuple[str, str] | None = None
) -> bytes:
    """Encode one request for the isolated worker. Keep virtual output paths."""
    root = _check_paths(request)
    virtual, physical = mount or (root, root)
    data = request.model_dump(mode="json")
    data["allowed_root"] = virtual
    # Some command adapters map logical paths in the script. Only the
    # physical root should be mapped, never path-like text inside files.
    payload = json.dumps(data, ensure_ascii=False).replace("/", r"\u002f")
    settings = json.dumps(
        [
            physical,
            FILE_WALK_MAX_ENTRIES,
            GREP_REGEX_TIMEOUT_SECONDS,
            EDIT_MAX_BYTES,
            _OUTPUT_BYTES,
        ]
    )
    return ("[" + payload + "," + settings[1:]).encode()


def build_command(request: FileRequest) -> str:
    """Fallback for providers whose guest interface accepts only a command."""
    command = (
        "PYTHON_BIN=$(command -v python3 || true); "
        'if [ -z "$PYTHON_BIN" ]; then '
        'printf \'%s\\n\' \'{"ok": false, "error": "Python 3 interpreter not found in Box (python3 required for native file tools)"}\'; '
        "exit 0; fi; "
        '"$PYTHON_BIN" -I -S -c '
        + shlex.quote(guest_source())
        + " <<'PY'\n"
        + worker_input(request).decode()
        + "\nPY"
    )
    # Leave space for provider cwd and wrapper text under Linux MAX_ARG_STRLEN.
    if len(command.encode()) > 120 * 1024:
        raise BoxValidationError(
            "Box file operation exceeds the 120 KiB command adapter limit"
        )
    return command
