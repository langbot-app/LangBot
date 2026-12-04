"""Plugin tool call timeout configuration (``plugin.tool_call_timeout_seconds``)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.core.stages.load_config import (
    _apply_env_overrides_to_config,
    _complete_runtime_policy_defaults,
)
from langbot.pkg.plugin import handler as handler_module
from langbot.pkg.plugin.handler import RuntimeConnectionHandler


def _handler(plugin_config):
    host = RuntimeConnectionHandler.__new__(RuntimeConnectionHandler)
    host.ap = SimpleNamespace(instance_config=SimpleNamespace(data={'plugin': plugin_config}))
    host.resolve_outbound_action_context = lambda _ctx: None
    host.call_action = AsyncMock(return_value={'tool_response': {'ok': True}})
    return host


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('plugin_config', 'expected'),
    [
        ({}, 180.0),
        ({'tool_call_timeout_seconds': 300}, 300.0),
        ({'tool_call_timeout_seconds': 30.5}, 30.5),
        ({'tool_call_timeout_seconds': 0}, 180.0),
        ({'tool_call_timeout_seconds': -5}, 180.0),
        ({'tool_call_timeout_seconds': 'abc'}, 180.0),
        ({'tool_call_timeout_seconds': True}, 180.0),
        ({'tool_call_timeout_seconds': float('inf')}, 180.0),
    ],
)
async def test_call_tool_sends_configured_timeout_and_waits_with_margin(plugin_config, expected):
    host = _handler(plugin_config)

    result = await host.call_tool('sleep', {'s': 1}, {'id': 's'}, 7, query_uuid='q')

    assert result == {'ok': True}
    _action, payload = host.call_action.await_args.args
    assert payload['timeout_seconds'] == expected
    assert host.call_action.await_args.kwargs['timeout'] == expected + handler_module.TOOL_CALL_TIMEOUT_MARGIN_SECONDS


def test_tool_call_timeout_missing_config_falls_back_to_default():
    assert handler_module._tool_call_timeout_seconds(SimpleNamespace()) == 180.0


def test_tool_call_timeout_env_override_keeps_numeric_type(monkeypatch):
    monkeypatch.setenv('PLUGIN__TOOL_CALL_TIMEOUT_SECONDS', '300')
    cfg = _apply_env_overrides_to_config(_complete_runtime_policy_defaults({'plugin': {}}))
    assert cfg['plugin']['tool_call_timeout_seconds'] == 300.0
    assert isinstance(cfg['plugin']['tool_call_timeout_seconds'], float)


def test_template_declares_default_tool_call_timeout():
    import importlib.resources as resources

    import yaml

    template = yaml.safe_load(resources.files('langbot.templates').joinpath('config.yaml').read_text())
    assert template['plugin']['tool_call_timeout_seconds'] == 180.0
