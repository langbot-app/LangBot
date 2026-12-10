"""Shared Hypothesis profiles and scaling helpers for PR vs nightly fuzz runs."""

from __future__ import annotations

import os
from typing import Any

import pytest
from hypothesis import settings

DEFAULT_NIGHTLY_SCALE = 8
DEFAULT_NIGHTLY_STEP_SCALE = 2
_MAX_EXAMPLES_CAP = 500
_MAX_STATEFUL_STEPS_CAP = 80


def _parse_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'{name} must be a positive integer, got {raw!r}') from exc
    if value < 1:
        raise ValueError(f'{name} must be >= 1, got {value}')
    return value


def _active_profile_name() -> str:
    env_profile = os.environ.get('HYPOTHESIS_PROFILE', '').strip()
    if env_profile:
        return env_profile
    return getattr(settings, '_current_profile', 'default')


def is_nightly_profile() -> bool:
    return _active_profile_name() == 'nightly'


def register_hypothesis_profiles() -> None:
    """Register 'ci' and 'nightly' Hypothesis profiles."""
    scale = _parse_positive_int('HYPOTHESIS_SCALE', DEFAULT_NIGHTLY_SCALE)
    step_scale = _parse_positive_int('HYPOTHESIS_STEP_SCALE', DEFAULT_NIGHTLY_STEP_SCALE)

    settings.register_profile(
        'ci',
        deadline=None,
        derandomize=True,
    )
    settings.register_profile(
        'nightly',
        deadline=None,
        derandomize=False,
        max_examples=min(50 * scale, _MAX_EXAMPLES_CAP),
        stateful_step_count=min(25 * step_scale, _MAX_STATEFUL_STEPS_CAP),
    )

    env_profile = os.environ.get('HYPOTHESIS_PROFILE', '').strip()
    if env_profile:
        settings.load_profile(env_profile)


def scaled_settings(
    *,
    max_examples: int | None = None,
    stateful_step_count: int | None = None,
    derandomize: bool | None = None,
    deadline: int | None = None,
    **kwargs: Any,
) -> settings:
    """Return Hypothesis settings that stay fast in PR CI and auto-scale in nightly fuzzing."""
    nightly = is_nightly_profile()
    resolved: dict[str, Any] = {'deadline': deadline, **kwargs}

    if max_examples is not None:
        if nightly:
            scale = _parse_positive_int('HYPOTHESIS_SCALE', DEFAULT_NIGHTLY_SCALE)
            resolved['max_examples'] = min(max_examples * scale, _MAX_EXAMPLES_CAP)
        else:
            resolved['max_examples'] = max_examples

    if stateful_step_count is not None:
        if nightly:
            step_scale = _parse_positive_int('HYPOTHESIS_STEP_SCALE', DEFAULT_NIGHTLY_STEP_SCALE)
            resolved['stateful_step_count'] = min(stateful_step_count * step_scale, _MAX_STATEFUL_STEPS_CAP)
        else:
            resolved['stateful_step_count'] = stateful_step_count

    if derandomize is not None:
        resolved['derandomize'] = False if nightly else derandomize
    elif nightly:
        resolved['derandomize'] = False

    return settings(**resolved)


def _is_state_machine_testcase(item: pytest.Item) -> bool:
    cls = getattr(item, 'cls', None)
    if cls is None:
        return False
    run_test = getattr(cls, 'runTest', None)
    return getattr(run_test, '__module__', '') == 'hypothesis.stateful'


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Ensure RuleBasedStateMachine.TestCase items carry the 'hypothesis' marker."""
    for item in items:
        if _is_state_machine_testcase(item) and item.get_closest_marker('hypothesis') is None:
            item.add_marker(pytest.mark.hypothesis)


# Register profiles at import time so Hypothesis's pytest_configure can load --hypothesis-profile=nightly.
register_hypothesis_profiles()
