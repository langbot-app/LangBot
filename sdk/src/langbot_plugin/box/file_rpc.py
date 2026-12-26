"""Wire boundary for operations on an already bound workspace."""

from __future__ import annotations

import json

from .errors import BoxExecutionOutcomeUnknownError, BoxValidationError
from .models import BoxExecutionResult, BoxFileOperationResult, BoxSpec

from .file_batches import (
    Batch,
    SnapshotFiles,
    BATCH_OPS,
    guest_record,
    parse_batch,
    validate_batch_result,
)
from .file_operations import FILE_MUTATIONS, FileRequest, parse_request, validate_result

# Session policy is composed by Core. The operation carries no shell fields,
# creation recovery options or caller-selected command environment.
_OMIT = {"cmd", "workdir", "env", "recover_from_generation"}
_SESSION_FIELDS = BoxSpec.model_fields.keys() - _OMIT


def encode_request(spec: BoxSpec, request: FileRequest | Batch) -> dict:
    if spec.cmd or spec.env or spec.recover_from_generation is not None:
        raise BoxValidationError(
            "Unexpected command or recovery fields in file operation"
        )
    if not spec.expected_session_generation:
        raise BoxValidationError("File operations require a bound session generation")
    return {
        "session": spec.model_dump(mode="json", exclude=_OMIT, exclude_none=True),
        "operation": request.model_dump(mode="json"),
    }


def decode_request(data: dict) -> tuple[BoxSpec, FileRequest | Batch]:
    if data.keys() != {"session", "operation"}:
        raise BoxValidationError("Expected a file operation and session policy")
    session = data["session"]
    if not isinstance(session, dict) or session.keys() - _SESSION_FIELDS:
        raise BoxValidationError("Unexpected file session fields")
    spec = BoxSpec.model_validate(session)
    if not spec.expected_session_generation:
        raise BoxValidationError("File operations require a bound session generation")
    operation = data["operation"]
    if (
        isinstance(operation, dict)
        and isinstance(operation.get("op"), str)
        and operation["op"] in BATCH_OPS
    ):
        return spec, parse_batch(operation)
    return spec, parse_request(operation)


def _invalid_response(request: FileRequest | Batch) -> dict:
    if request.op in FILE_MUTATIONS or (
        isinstance(request, Batch) and not isinstance(request, SnapshotFiles)
    ):
        raise BoxExecutionOutcomeUnknownError(
            "Box file mutation returned an incomplete result. Do not replay it."
        )
    return {"ok": False, "error": "Invalid or incomplete Box file result"}


def checked_record(request: FileRequest | Batch, record: dict | None) -> dict:
    if isinstance(record, dict):
        try:
            if isinstance(request, Batch):
                return validate_batch_result(request, record)
            return validate_result(request, record)
        except (BoxValidationError, ValueError, RecursionError):
            pass
    return _invalid_response(request)


def operation_result(
    request: FileRequest | Batch, result: BoxExecutionResult
) -> BoxFileOperationResult:
    """Decode exactly one bounded response before applying any preview limits."""
    data = result.model_dump()
    if result.ok:
        record = data.get("file_result")
        if record is None and (
            isinstance(request, Batch) or len(result.stdout) <= 1_048_576
        ):
            try:
                if isinstance(request, Batch):
                    record = guest_record(request, result.stdout)
                else:
                    record = json.loads(result.stdout)
            except (ValueError, RecursionError):
                pass
        data["file_result"] = checked_record(request, record)
        data["stdout"] = ""
    return BoxFileOperationResult.model_validate(data)
