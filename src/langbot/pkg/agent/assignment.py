"""Host policy shared by scheduled assignments and direct Agent delegations."""

from __future__ import annotations

import hashlib
from typing import Annotated, Any, Literal

from langbot_plugin.api.entities.permissions import PluginOwner, ToolName
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..schedule.schemas import AgentActionSpec, SandboxScope
from ..storage.artifact_references import MAX_INPUT_FILES
from ..schedule.spi import SchedulePlugin, ScheduledExecutionContext
from .runner.config_resolver import RunnerConfigResolver
from .runner.host_models import AgentBinding, AgentEventEnvelope, BindingScope, ResourcePolicy
from .schedule_event import build_schedule_event


class DelegationSpec(BaseModel):
    """An installed caller selects a saved Agent and can only narrow its resources."""

    model_config = ConfigDict(strict=True, extra='forbid')

    type: Literal['agent'] = 'agent'
    agent_uuid: str = Field(min_length=1, max_length=255)
    prompt_template: str = Field(min_length=1, max_length=100_000)
    requested_tools: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=32
    )
    requested_tool_sources: dict[ToolName, PluginOwner] = Field(default_factory=dict, max_length=25)
    sandbox_scope: SandboxScope | None = None
    memory_scope: SandboxScope | None = None
    retrieval_query: str | None = Field(default=None, max_length=4096)
    private_files: bool = False
    artifact_ids: list[str] = Field(default_factory=list, max_length=MAX_INPUT_FILES)

    @model_validator(mode='after')
    def validate_assignment(self):
        if not self.prompt_template.strip():
            raise ValueError('An instruction is required')
        if self.artifact_ids:
            self.private_files = True
        if self.private_files and self.sandbox_scope:
            raise ValueError('File assignments require a private directory')
        if self.memory_scope and not self.requested_tool_sources:
            raise ValueError('A memory scope requires explicitly delegated tools')
        if self.requested_tool_sources and (
            not self.sandbox_scope or not self.requested_tool_sources.keys() <= set(self.requested_tools)
        ):
            raise ValueError('Tool sources require a sandbox and corresponding requested tools')
        return self


def _value(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def assignment_plugin(workspace_uuid, installation, scope, setting, grants) -> SchedulePlugin:
    """Keep a plugin's approved directory stable across scheduled and direct assignments."""
    owner = f'{setting.plugin_author}/{setting.plugin_name}'
    operations = frozenset(grants['workspace_operations'])
    if scope is None:
        return SchedulePlugin(owner, installation_uuid=installation, workspace_operations=operations)
    if 'schedule.sandbox' not in grants['capabilities']:
        raise PermissionError('Scheduled sandbox permission unavailable')
    # The label is local to one installation. Never accept a Box ID from the caller.
    identity = f'{workspace_uuid}\0{installation}\0{scope}'
    tools = grants.get('delegated_tools', {}) if 'schedule.plugin_tools' in grants['capabilities'] else {}
    sandbox = 'scheduled-' + hashlib.sha256(identity.encode()).hexdigest()
    return SchedulePlugin(owner, sandbox, tools, installation, operations)


def assignment_binding(
    agent: Any, agent_uuid: str, requested_tools: list[str] | None = None, *, member: bool = False
) -> AgentBinding:
    config = _value(agent, 'config', {}) or {}
    runner_id = _value(agent, 'runner_id') or config.get('runner_id') or config.get('runner', {}).get('id')
    if not runner_id:
        runner_id = _value(agent, 'component_ref')
    if not runner_id:
        raise ValueError('agent has no runner')
    runner_config = config.get('runner_config', {}) if isinstance(config, dict) else {}
    if config.get('runner', {}).get('id') and 'runner_config' in config:
        # Agent configs store a map by Runner ID. Pass only the selected
        # entry or a real Runner loses its model, tools and prompt settings.
        _, runner_id, runner_config = RunnerConfigResolver.resolve_agent_config(config)
    # Never promote an assignment request into a grant. Only explicit Agent selections qualify.
    selected = config.get('allowed_tools') if isinstance(config, dict) else None
    allowed = {name for name in selected if isinstance(name, str)} if isinstance(selected, list) else set()
    choices = (requested_tools or sorted(allowed)) if member else (requested_tools or [])
    names = list(dict.fromkeys(name for name in choices if name in allowed and name.strip()))
    return AgentBinding(
        binding_id=f'schedule_{agent_uuid}',
        max_concurrent_runs=config.get('max_concurrent_runs', 0),
        resource_policy=ResourcePolicy(
            allowed_tool_names=names or None,
            allowed_skill_names=config.get('allowed_skills'),
        ),
        scope=BindingScope(scope_type='agent', scope_id=agent_uuid),
        event_types=['schedule.triggered'],
        runner_id=runner_id,
        runner_config=runner_config,
        agent_id=agent_uuid,
        processor_id=agent_uuid,
        processor_type='agent',
    )


def pin_assignment_tools(policy, requested, creator, catalog, pinned, *, private_sandbox=False):
    """Intersect Agent selections with approved implementations for one installation."""
    from ..provider.tools.loaders.native import SANDBOX_TOOL_NAMES

    sources = {}
    for item in catalog:
        name = item.get('name')
        if name not in requested:
            continue
        if name in pinned:
            # A queued request cannot switch owners or fall back to a creator callback.
            if (
                name not in SANDBOX_TOOL_NAMES
                and creator.sandbox_scope
                and creator.delegated_tools.get(name) == pinned[name]
                and item.get('source') == 'plugin'
                and item.get('source_id') == pinned[name]
            ):
                sources[name] = {'source': 'plugin', 'source_id': pinned[name]}
        elif (creator.sandbox_scope or private_sandbox) and name in SANDBOX_TOOL_NAMES:
            # A plugin callback with the same name cannot substitute for a native tool.
            if item.get('source') == 'builtin' and not item.get('source_id'):
                sources[name] = {'source': 'builtin', 'source_id': None}
        elif item.get('source') == 'plugin' and item.get('source_id') == creator.owner:
            sources[name] = {'source': 'plugin', 'source_id': creator.owner}
    policy.allowed_tool_names = list(sources) or None
    policy.allowed_tool_sources = sources or None


def assignment_event(context: ScheduledExecutionContext, spec: AgentActionSpec | DelegationSpec) -> AgentEventEnvelope:
    """A ``schedule.triggered`` event in the task's own conversation; never a user message."""
    return build_schedule_event(
        workspace_uuid=context.workspace_uuid,
        task_uuid=context.task_uuid,
        run_uuid=context.run_uuid,
        task_name=context.task_name,
        trigger_source=context.trigger_source,
        scheduled_for=context.scheduled_for,
        timezone_name=context.timezone,
        instruction=spec.prompt_template,
        instruction_author='member' if context.is_member_agent_task else 'agent',
        allow_skip=False,
        origin_schedule_task_uuid=context.origin_schedule_task_uuid,
        trigger_depth=context.trigger_depth,
        extra={
            'artifact_ids': list(spec.artifact_ids),
            'task_mode': 'internal' if context.author[0] == 'plugin' else 'isolated',
        },
    )
