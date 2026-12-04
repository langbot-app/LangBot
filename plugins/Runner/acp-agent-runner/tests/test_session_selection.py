from __future__ import annotations

import asyncio
import copy

import pytest
from pkg.acp_client import AcpError
from pkg.session import apply_session_selection

CLAUDE_NEW = {
    "sessionId": "s1",
    "configOptions": [
        {
            "id": "mode",
            "category": "mode",
            "currentValue": "default",
            "options": [{"value": "default", "name": "Manual"}],
        },
        {
            "id": "model",
            "category": "model",
            "currentValue": "default",
            "options": [{"value": "default", "name": "Default"}, {"value": "sonnet", "name": "Sonnet"}],
        },
        {
            "id": "effort",
            "category": "thought_level",
            "currentValue": "medium",
            "options": [
                {"value": "low", "name": "Low"},
                {"value": "medium", "name": "Medium"},
                {"value": "max", "name": "Max"},
            ],
        },
    ],
}


class FakeClient:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    async def request(self, method, params, *, timeout=None):
        self.calls.append((method, params))
        return self.responses.get((method, params.get("configId")), {})


def _apply(client, result, *, model="", thought_level=""):
    asyncio.run(apply_session_selection(client, result, "s1", model=model, thought_level=thought_level, timeout=5))


def test_sets_model_then_thought_level_from_updated_options():
    # Codex ACP only advertises reasoning levels after the model is chosen.
    initial = copy.deepcopy(CLAUDE_NEW)
    del initial["configOptions"][2]
    after_model = copy.deepcopy(CLAUDE_NEW)
    client = FakeClient({("session/set_config_option", "model"): after_model})
    _apply(client, initial, model="Sonnet", thought_level="max")
    assert client.calls == [
        ("session/set_config_option", {"sessionId": "s1", "configId": "model", "value": "sonnet"}),
        ("session/set_config_option", {"sessionId": "s1", "configId": "effort", "value": "max"}),
    ]


def test_skips_values_already_current_and_noop_when_unset():
    client = FakeClient()
    _apply(client, CLAUDE_NEW, model="default", thought_level="medium")
    _apply(client, CLAUDE_NEW)
    assert client.calls == []


def test_unknown_values_fail_with_available_choices():
    with pytest.raises(AcpError, match="available: default, sonnet"):
        _apply(FakeClient(), CLAUDE_NEW, model="gpt-5.5")
    with pytest.raises(AcpError, match="available: low, medium, max"):
        _apply(FakeClient(), CLAUDE_NEW, thought_level="xhigh")


def test_thought_level_missing_fails():
    result = {"configOptions": [CLAUDE_NEW["configOptions"][1]]}
    with pytest.raises(AcpError, match="thought level"):
        _apply(FakeClient(), result, thought_level="high")


def test_falls_back_to_set_model_for_models_only_runtimes():
    result = {"models": {"currentModelId": "a/x", "availableModels": [{"modelId": "a/x"}, {"modelId": "b/y"}]}}
    client = FakeClient()
    _apply(client, result, model="b/y")
    assert client.calls == [("session/set_model", {"sessionId": "s1", "modelId": "b/y"})]
    with pytest.raises(AcpError, match="does not support model selection"):
        _apply(FakeClient(), {}, model="b/y")
