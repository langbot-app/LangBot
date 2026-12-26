"""Agent runner ID parsing and formatting."""

from __future__ import annotations

import dataclasses
import re

from ...entity.runtime_harness import RUNTIME_NAME


@dataclasses.dataclass(frozen=True)
class RunnerIdParts:
    """Parsed runner ID components."""

    source: str  # plugin or runtime
    plugin_author: str
    plugin_name: str
    runner_name: str

    def to_plugin_id(self) -> str:
        """Return plugin identifier as author/name."""
        if self.source != 'plugin':
            raise ValueError('A runtime is not an installed plugin')
        return f'{self.plugin_author}/{self.plugin_name}'


def parse_runner_id(runner_id: str) -> RunnerIdParts:
    """Parse runner ID string into components.

    Args:
        runner_id: Runner ID in format 'plugin:author/plugin_name/runner_name' or 'runtime:node/harness'

    Returns:
        RunnerIdParts with parsed components

    Raises:
        ValueError: If runner_id format is invalid
    """
    if runner_id.startswith('runtime:'):
        match = re.fullmatch(rf'runtime:({RUNTIME_NAME})/({RUNTIME_NAME})', runner_id)
        if not match:
            raise ValueError('Expected runtime:<node>/<harness>')
        return RunnerIdParts('runtime', 'runtime', *match.groups())
    if runner_id.startswith('plugin:'):
        source, value = runner_id.split(':', 1)
        parts = value.split('/')
        if len(parts) != 3:
            raise ValueError(
                f'Invalid plugin runner ID format: {runner_id}. Expected: plugin:author/plugin_name/runner_name'
            )
        plugin_author, plugin_name, runner_name = parts
        if not plugin_author or not plugin_name or not runner_name:
            raise ValueError(
                f'Invalid plugin runner ID: {runner_id}. author, plugin_name, and runner_name must be non-empty'
            )
        return RunnerIdParts(
            source=source,
            plugin_author=plugin_author,
            plugin_name=plugin_name,
            runner_name=runner_name,
        )
    else:
        raise ValueError(
            f'Invalid runner ID format: {runner_id}. Expected plugin:author/plugin_name/runner_name or runtime:node/harness'
        )


def format_runner_id(
    source: str,
    plugin_author: str,
    plugin_name: str,
    runner_name: str,
) -> str:
    """Format runner ID from components.

    Args:
        source: Runner source ('plugin' or 'runtime')
        plugin_author: Plugin author
        plugin_name: Plugin name
        runner_name: Runner component name

    Returns:
        Runner ID string
    """
    if source == 'runtime':
        value = f'runtime:{plugin_name}/{runner_name}'
        parse_runner_id(value)
        return value
    if source == 'plugin':
        return f'{source}:{plugin_author}/{plugin_name}/{runner_name}'
    else:
        raise ValueError(f'Invalid runner source: {source}')


def is_plugin_runner_id(runner_id: str) -> bool:
    """Check if runner ID is a plugin runner.

    Args:
        runner_id: Runner ID string

    Returns:
        True if runner ID starts with 'plugin:'
    """
    return runner_id.startswith('plugin:')
