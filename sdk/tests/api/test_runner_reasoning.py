import pytest

from langbot_plugin.api.agent_tools.reasoning import (
    ResponseBudget,
    ThinkingFilter,
    positive_timeout,
    strict_bool,
)


def test_runner_options_are_strict():
    assert strict_bool({}, "enabled", True)
    assert not strict_bool({"enabled": False}, "enabled")
    with pytest.raises(ValueError, match="enabled must be a boolean"):
        strict_bool({"enabled": "false"}, "enabled")
    assert positive_timeout({}) == 120
    assert positive_timeout({"timeout": "0.5"}) == 0.5
    for invalid in (True, 0, -1, "nan", "inf", None):
        with pytest.raises(ValueError, match="finite positive"):
            positive_timeout({"timeout": invalid})


def test_thinking_filter_keeps_tool_markup_across_chunk_boundaries():
    text = " a<think>hidden🤔inner💬</think><tool_call/>b<thin"
    filtered = ThinkingFilter(True, (("🤔", "💬"),))
    output = "".join(filtered.feed(char) for char in text)
    assert output + filtered.feed("", final=True) == " a<tool_call/>b<thin"
    assert ThinkingFilter(True).feed("ok<think/>unfinished", final=True) == "ok"
    assert ThinkingFilter(False).feed(text) == text


def test_budget_counts_hidden_deltas_but_does_not_recharge_snapshots():
    class VendorError(Exception):
        def __init__(self, message, *, code):
            self.code = code
            super().__init__(message)

    full = "x" * (1024 * 1024)
    budget = ResponseBudget(VendorError, "vendor.response_limit")
    budget.add("x", full[1:])
    budget.check_rendered(full)
    with pytest.raises(VendorError) as error:
        budget.add("x")
    assert error.value.code == "vendor.response_limit"
    with pytest.raises(VendorError):
        budget.check_rendered(full + "x")
