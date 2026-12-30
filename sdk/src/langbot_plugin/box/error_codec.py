"""Versioned Box errors. Only confirmed preflight rejections permit replay."""

from __future__ import annotations

from typing import Any

from . import errors

_PHASES = {"preflight", "execution", "cleanup", "transport", "unknown"}
_CODES: dict[str, type[errors.BoxError]] = {
    cls.__name__: cls
    for cls in (
        errors.BoxError,
        errors.BoxValidationError,
        errors.BoxQueueFullError,
        errors.BoxQueueTimeoutError,
        errors.BoxArtifactNotPreparedError,
        errors.BoxBackendUnavailableError,
        errors.BoxRuntimeUnavailableError,
        errors.BoxRuntimeCompatibilityError,
        errors.BoxAdmissionError,
        errors.BoxReadinessError,
        errors.BoxCapacityExceededError,
        errors.BoxQueueFullError,
        errors.BoxQueueTimeoutError,
        errors.BoxExecutionInterruptedError,
        errors.BoxSessionConflictError,
        errors.BoxSessionNotFoundError,
        errors.BoxManagedProcessConflictError,
        errors.BoxManagedProcessNotFoundError,
        errors.BoxExecutionOutcomeUnknownError,
        errors.BoxSessionRetiredByTimeoutError,
        errors.BoxStalePlacementError,
        errors.BoxFenceCapacityError,
    )
}


def legacy_error_type(message: str) -> type[errors.BoxError]:
    for code, cls in _CODES.items():
        if message.startswith(f"{code}:"):
            return cls
    return errors.BoxError


def encode_box_error(exc: Exception | str) -> dict[str, Any]:
    if isinstance(exc, str):
        # Explicit ActionResponse.error messages are authored by Box handlers.
        cls = legacy_error_type(exc)
    elif isinstance(exc, errors.BoxError) and type(exc) in _CODES.values():
        cls = type(exc)
    else:
        cls = errors.BoxError
    details = {}
    phase = "unknown"
    if cls is errors.BoxSessionRetiredByTimeoutError:
        phase = "preflight"
        if (
            isinstance(exc, errors.BoxSessionRetiredByTimeoutError)
            and isinstance(exc.retired_generation, str)
            and exc.retired_generation.strip()
        ):
            details["retired_generation"] = exc.retired_generation
    elif cls in {
        errors.BoxArtifactNotPreparedError,
        errors.BoxAdmissionError,
        errors.BoxReadinessError,
        errors.BoxValidationError,
        errors.BoxStalePlacementError,
        errors.BoxFenceCapacityError,
    }:
        phase = "preflight"
    elif cls in {
        errors.BoxExecutionOutcomeUnknownError,
        errors.BoxExecutionInterruptedError,
    }:
        phase = "transport"
    return {"v": 1, "code": cls.__name__, "phase": phase, "details": details}


def decode_box_error(wire: object, message: str) -> errors.BoxError:
    if (
        not isinstance(wire, dict)
        or type(wire.get("v")) is not int
        or wire["v"] != 1
        or not isinstance(wire.get("code"), str)
        or not isinstance(wire.get("phase"), str)
        or wire["phase"] not in _PHASES
        or not isinstance(wire.get("details"), dict)
    ):
        return errors.BoxError(message)
    cls = _CODES.get(wire["code"], errors.BoxError)
    if (
        cls
        in {
            errors.BoxArtifactNotPreparedError,
            errors.BoxSessionRetiredByTimeoutError,
        }
        and wire["phase"] != "preflight"
    ):
        return errors.BoxError(message)
    if cls is errors.BoxSessionRetiredByTimeoutError:
        generation = wire["details"].get("retired_generation")
        if not isinstance(generation, str) or not generation.strip():
            return errors.BoxError(message)
        return errors.BoxSessionRetiredByTimeoutError(
            message, retired_generation=generation
        )
    return cls(message)
