"""LANG-877: remove-think lives only in the selected Runner config."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from langbot.pkg.plugin.handler import _resolve_remove_think

RUNNER = 'plugin:langbot-team/LocalAgent/default'


def _query(runner_value=None, *, legacy_pipeline_value=None):
    runner_config = {} if runner_value is None else {'remove-think': runner_value}
    config = {'ai': {'runner': {'id': RUNNER}, 'runner_config': {RUNNER: runner_config}}}
    if legacy_pipeline_value is not None:
        config['output'] = {'misc': {'remove-think': legacy_pipeline_value}}
    return SimpleNamespace(pipeline_config=config)


@pytest.mark.parametrize(
    ('data', 'query', 'expected'),
    [
        # Runners send their own value; it is the only source of truth.
        ({'remove_think': True}, _query(False), True),
        ({'remove_think': False}, _query(True), False),
        # A stale pipeline-level key (pre-0067 data) is ignored.
        ({'remove_think': False}, _query(False, legacy_pipeline_value=True), False),
        ({}, _query(None, legacy_pipeline_value=True), False),
        # Plugins calling the model without a value inherit the selected Runner's setting.
        ({}, _query(True), True),
        ({}, _query(False), False),
        ({}, _query('true'), False),
        ({}, None, False),
        ({'remove_think': True}, None, True),
    ],
)
def test_remove_think_comes_from_runner_config(data, query, expected):
    assert _resolve_remove_think(data, query) is expected


def test_remove_think_ignores_unselected_runner_configs():
    query = SimpleNamespace(
        pipeline_config={
            'ai': {
                'runner': {'id': 'plugin:alice/other/default'},
                'runner_config': {RUNNER: {'remove-think': True}},
            }
        }
    )
    assert _resolve_remove_think({}, query) is False
