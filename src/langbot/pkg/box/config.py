"""Instance-wide Box configuration. Workspace settings live in settings.py."""

from collections.abc import Mapping
from typing import Any

from langbot_plugin.box.errors import BoxValidationError

from .backend_policy import AGENT_BACKENDS, validate_workspace_config


def _box_section(ap: Any) -> Any:
    # LoadConfigStage has already applied environment overrides.
    data = getattr(getattr(ap, 'instance_config', None), 'data', None)
    return data.get('box') if isinstance(data, Mapping) else None


def get_raw_box_config(ap: Any) -> dict:
    """Read simple keys without validating unrelated deployment policies."""
    section = _box_section(ap)
    return dict(section) if isinstance(section, Mapping) else {}


def get_assistant_retention_days(ap: Any, default: int = 30) -> int:
    value = get_raw_box_config(ap).get('assistant_sandbox_retention_days', default)
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return default


def get_box_config(ap: Any) -> dict:
    """Validate workspace policies before using the deployment configuration."""
    config = dict(_box_section(ap) or {})
    if type(config.get('allow_workspace_capacity_expansion', True)) is not bool:
        raise BoxValidationError('box.allow_workspace_capacity_expansion must be a boolean')
    agent = config.get('agent_workspaces', {})
    if (
        not isinstance(agent, dict)
        or agent.keys() - {'enabled', 'max_directories', 'retention_days'}
        or type(agent.get('enabled', False)) is not bool
        or type(agent.get('max_directories', 32)) is not int
        or not 1 <= agent.get('max_directories', 32) <= 1024
        or type(agent.get('retention_days', 30)) is not int
        or not 0 <= agent.get('retention_days', 30) <= 36500
    ):
        raise BoxValidationError('Invalid box.agent_workspaces settings')
    multi_workspace = getattr(getattr(ap, 'deployment', None), 'multi_workspace_enabled', False)
    if agent.get('enabled') and (
        multi_workspace
        or (config.get('admission') or {}).get('required')
        or config.get('backend', 'local') not in ('local', *AGENT_BACKENDS)
    ):
        raise BoxValidationError('Agent workspaces require a self-hosted Docker, nsjail or OpenSandbox Box')
    validate_workspace_config(config, multi_workspace=multi_workspace)
    return config
