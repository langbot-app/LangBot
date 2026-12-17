import pytest

from langbot_plugin.box import errors
from langbot_plugin.box.client import _translate_action_error
from langbot_plugin.box.error_codec import decode_box_error, encode_box_error
from langbot_plugin.entities.io.errors import ActionCallError


@pytest.mark.parametrize(
    "cls",
    [
        errors.BoxExecutionOutcomeUnknownError,
        errors.BoxRuntimeUnavailableError,
        errors.BoxSessionRetiredByTimeoutError,
        errors.BoxStalePlacementError,
        errors.BoxFenceCapacityError,
        errors.BoxCapacityExceededError,
        errors.BoxArtifactNotPreparedError,
    ],
)
def test_structured_and_legacy_roundtrip(cls):
    retired = cls is errors.BoxSessionRetiredByTimeoutError
    error = cls("failure", retired_generation="g1") if retired else cls("failure")
    assert (
        type(_translate_action_error(ActionCallError(f"{cls.__name__}: failure")))
        is cls
    )
    wire = encode_box_error(error)
    assert wire == {
        "v": 1,
        "code": cls.__name__,
        "phase": "preflight" if retired else wire["phase"],
        "details": {"retired_generation": "g1"} if retired else {},
    }
    assert wire["phase"] in {
        "preflight",
        "execution",
        "cleanup",
        "transport",
        "unknown",
    }
    decoded = _translate_action_error(
        ActionCallError("BoxValidationError: misleading", {"box_error": wire})
    )
    assert type(decoded) is cls
    if retired:
        assert decoded.retired_generation == "g1"


@pytest.mark.parametrize("phase", ["execution", "cleanup", "transport", "unknown"])
def test_retirement_requires_preflight(phase):
    wire = encode_box_error(
        errors.BoxSessionRetiredByTimeoutError("gone", retired_generation="g1")
    )
    wire["phase"] = phase
    assert type(decode_box_error(wire, "gone")) is errors.BoxError


@pytest.mark.parametrize("generation", [None, "", "   ", 123])
def test_retirement_requires_nonblank_generation(generation):
    wire = encode_box_error(
        errors.BoxSessionRetiredByTimeoutError("gone", retired_generation=generation)
    )
    assert wire["details"] == {}
    assert type(decode_box_error(wire, "gone")) is errors.BoxError
    wire["details"]["retired_generation"] = generation
    assert type(decode_box_error(wire, "gone")) is errors.BoxError


def test_null_action_data_uses_legacy_error(monkeypatch):
    exc = ActionCallError("BoxValidationError: invalid", data=None)
    # The constructor normalizes None to {}, so simulate a raw null payload.
    monkeypatch.setattr(exc, "data", None)
    assert type(_translate_action_error(exc)) is errors.BoxValidationError


def test_generation_is_the_only_retired_detail():
    error = errors.BoxSessionRetiredByTimeoutError("gone", retired_generation="g1")
    error.extra = "private"
    wire = encode_box_error(error)
    assert wire["phase"] == "preflight"
    assert wire["details"] == {"retired_generation": "g1"}
    wire["details"]["extra"] = "ignored"
    decoded = _translate_action_error(ActionCallError("gone", {"box_error": wire}))
    assert isinstance(decoded, errors.BoxSessionNotFoundError)
    assert decoded.retired_generation == "g1"
    assert not hasattr(decoded, "extra")


@pytest.mark.parametrize(
    "wire",
    [
        None,
        [],
        {"code": "BoxSessionNotFoundError"},
        {"v": 1, "code": "future", "phase": "execution", "details": {}},
        {"v": 2, "code": "BoxValidationError", "phase": "execution", "details": {}},
        {
            "v": 1,
            "code": "BoxArtifactNotPreparedError",
            "phase": "execution",
            "details": {},
        },
    ],
)
def test_invalid_or_unknown_wire_never_falls_back_to_legacy(wire):
    assert (
        type(
            _translate_action_error(
                ActionCallError(
                    "BoxArtifactNotPreparedError: missing", {"box_error": wire}
                )
            )
        )
        is errors.BoxError
    )


def test_fence_compatibility():
    assert isinstance(errors.BoxStalePlacementError(), PermissionError)
    assert isinstance(errors.BoxFenceCapacityError(), PermissionError)
    assert isinstance(errors.BoxFenceCapacityError(), errors.BoxCapacityExceededError)


def test_unknown_execution_outcome_roundtrips_as_transport_failure():
    wire = encode_box_error(errors.BoxExecutionOutcomeUnknownError("lost reply"))
    assert wire == {
        "v": 1,
        "code": "BoxExecutionOutcomeUnknownError",
        "phase": "transport",
        "details": {},
    }
    decoded = decode_box_error(wire, "lost reply")
    assert type(decoded) is errors.BoxExecutionOutcomeUnknownError
    assert str(decoded) == "lost reply"


def test_unregistered_box_subclass_uses_base_wire_code():
    class CustomError(errors.BoxError):
        pass

    for cls in (errors.BoxError, CustomError):
        wire = encode_box_error(cls("failure"))
        assert wire == {"v": 1, "code": "BoxError", "phase": "unknown", "details": {}}
        assert type(decode_box_error(wire, "failure")) is errors.BoxError
