"""LANG-877: the pipeline's remove-think switch must win over a stale Runner copy."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from langbot.pkg.plugin.handler import _resolve_remove_think


def _query(remove_think):
    misc = {} if remove_think is None else {'remove-think': remove_think}
    return SimpleNamespace(pipeline_config={'output': {'misc': misc}})


@pytest.mark.parametrize(
    ('data', 'pipeline', 'expected'),
    [
        # LocalAgent sends its hidden runner value; the visible pipeline switch is on.
        ({'remove_think': False}, True, True),
        ({'remove_think': True}, False, True),
        ({'remove_think': False}, False, False),
        ({'remove_think': True}, None, True),
        ({}, True, True),
        ({}, False, False),
        ({}, None, False),
        # Only a real boolean turns the pipeline policy on.
        ({'remove_think': False}, 'true', False),
    ],
)
def test_remove_think_pipeline_switch_or_explicit(data, pipeline, expected):
    assert _resolve_remove_think(data, _query(pipeline)) is expected


def test_remove_think_without_query_uses_explicit_value():
    assert _resolve_remove_think({'remove_think': True}, None) is True
    assert _resolve_remove_think({'remove_think': False}, None) is False
    assert _resolve_remove_think({}, None) is False
