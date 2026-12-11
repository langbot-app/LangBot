"""Unit tests for Hypothesis profile registration and nightly scaling."""

from __future__ import annotations

import pytest
from hypothesis import settings

from tests.utils.hypothesis_profiles import (
    _MAX_EXAMPLES_CAP,
    _MAX_STATEFUL_STEPS_CAP,
    scaled_settings,
)


def test_scaled_settings_keeps_base_budget_outside_nightly(monkeypatch):
    monkeypatch.delenv('HYPOTHESIS_PROFILE', raising=False)
    monkeypatch.delenv('HYPOTHESIS_SCALE', raising=False)
    monkeypatch.delenv('HYPOTHESIS_STEP_SCALE', raising=False)
    monkeypatch.setattr(settings, '_current_profile', 'default')

    cfg = scaled_settings(max_examples=15, stateful_step_count=16, derandomize=True, deadline=None)
    assert cfg.max_examples == 15
    assert cfg.stateful_step_count == 16
    assert cfg.derandomize is True
    assert cfg.deadline is None


def test_scaled_settings_scales_and_randomizes_under_nightly(monkeypatch):
    monkeypatch.setenv('HYPOTHESIS_PROFILE', 'nightly')
    monkeypatch.setenv('HYPOTHESIS_SCALE', '8')
    monkeypatch.setenv('HYPOTHESIS_STEP_SCALE', '2')

    cfg = scaled_settings(max_examples=20, stateful_step_count=16, derandomize=True, deadline=None)
    assert cfg.max_examples == 160
    assert cfg.stateful_step_count == 32
    assert cfg.derandomize is False
    assert cfg.deadline is None


def test_scaled_settings_caps_large_budgets_under_nightly(monkeypatch):
    monkeypatch.setenv('HYPOTHESIS_PROFILE', 'nightly')
    monkeypatch.setenv('HYPOTHESIS_SCALE', '50')
    monkeypatch.setenv('HYPOTHESIS_STEP_SCALE', '10')

    cfg = scaled_settings(max_examples=100, stateful_step_count=25, deadline=None)
    assert cfg.max_examples == _MAX_EXAMPLES_CAP
    assert cfg.stateful_step_count == _MAX_STATEFUL_STEPS_CAP


def test_scaled_settings_rejects_invalid_scale_env(monkeypatch):
    monkeypatch.setenv('HYPOTHESIS_PROFILE', 'nightly')
    monkeypatch.setenv('HYPOTHESIS_SCALE', '0')

    with pytest.raises(ValueError, match='HYPOTHESIS_SCALE'):
        scaled_settings(max_examples=10)
