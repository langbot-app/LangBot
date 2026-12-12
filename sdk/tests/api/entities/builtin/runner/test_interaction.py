"""Tests for Runner structured interaction Protocol v1 entities."""

from __future__ import annotations

import pydantic
import pytest
import yaml

from langbot_plugin.cli.gen import renderer
from langbot_plugin.api.entities.builtin.runner import (
    AgentInput,
    RunnerCapabilities,
    RunnerPermissions,
    DeliveryContext,
    InteractionAction,
    InteractionDeliveryCapabilities,
    InteractionField,
    InteractionOption,
    InteractionRequest,
    InteractionSubmission,
)


def _request() -> InteractionRequest:
    return InteractionRequest(
        interaction_id="approval-1",
        kind="form",
        title="Approve deployment?",
        fields=[
            InteractionField(
                id="priority",
                label="Priority",
                type="select",
                required=True,
                options=[
                    InteractionOption(value="normal", label="Normal"),
                    InteractionOption(value="urgent", label="Urgent"),
                ],
                default="normal",
            )
        ],
        actions=[InteractionAction(id="approve", label="Approve", style="primary")],
        fallback_text="Reply with a priority and approval action.",
    )


def test_interaction_request_is_strict_and_json_serializable() -> None:
    request = _request()

    dumped = request.model_dump(mode="json")
    assert dumped["fields"][0]["options"][1]["value"] == "urgent"
    assert dumped["actions"][0]["style"] == "primary"

    with pytest.raises(pydantic.ValidationError):
        InteractionRequest.model_validate(
            {
                **dumped,
                "provider_form_token": "must-not-cross-the-host-boundary",
            }
        )


def test_submission_accepts_nested_json_values() -> None:
    submission = InteractionSubmission(
        interaction_id="approval-1",
        action_id="approve",
        values={
            "metadata": {
                "attempt": 2,
                "flags": [True, None, "reviewed"],
            }
        },
        submitted_at=1_700_000_000,
    )

    assert submission.values["metadata"] == {
        "attempt": 2,
        "flags": [True, None, "reviewed"],
    }


def test_input_and_delivery_expose_typed_interactions() -> None:
    submission = InteractionSubmission(interaction_id="approval-1", action_id="approve")
    agent_input = AgentInput(text="approve", interaction=submission)
    delivery = DeliveryContext(
        surface="platform",
        interactions=InteractionDeliveryCapabilities(
            field_types=["select"],
            action_styles=["default", "primary", "danger"],
            max_fields=1,
        ),
    )

    assert agent_input.interaction is submission
    assert delivery.interactions is not None
    assert delivery.interactions.field_types == ["select"]


def test_manifest_declares_interaction_capability_and_permission() -> None:
    capabilities = RunnerCapabilities(interactions=True)
    permissions = RunnerPermissions(interactions=["request"])

    assert capabilities.interactions is True
    assert permissions.interactions == ["request"]
    with pytest.raises(pydantic.ValidationError):
        RunnerPermissions(interactions=["submit"])


def test_runner_template_leaves_interactions_disabled_by_default() -> None:
    manifest_source = renderer.render_template(
        "components/runner/{runner_name}.yaml.example",
        runner_name="default",
        runner_label="Default Runner",
        runner_description="Default runner description",
        runner_attr="DefaultRunner",
    )
    spec = yaml.safe_load(manifest_source)["spec"]
    assert RunnerCapabilities.model_validate(spec["capabilities"]).interactions is False
    assert RunnerPermissions.model_validate(spec["permissions"]).interactions == []
