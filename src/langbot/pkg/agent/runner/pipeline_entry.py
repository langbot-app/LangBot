"""Run a Chat (Pipeline) Runner for a Host event without the Pipeline's inbound stages.

Retry/resume and scheduled system events have no user message to admit, so
they skip the stage chain and build the Query view the Runner needs directly
from the Chat's stored configuration.
"""

from __future__ import annotations

import typing

from langbot_plugin.api.entities.builtin.pipeline import query as pipeline_query
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.provider.prompt import Prompt

from ...api.http.context import ExecutionContext
from ...pipeline.extension_preferences import normalize_extension_preferences
from .config_resolver import RunnerConfigResolver
from .config_schema import extract_prompt_config, uses_host_tools
from .execution_context import build_execution_query, project_mcp_resource_config
from .host_models import AgentBinding, AgentEventEnvelope
from .query_entry_adapter import QueryEntryAdapter
from .resource_policy import ResourcePolicyProjector


async def build_pipeline_query(
    ap: typing.Any,
    context: ExecutionContext,
    event: AgentEventEnvelope,
    pipeline_uuid: str,
    pipeline: dict[str, typing.Any],
) -> tuple[pipeline_query.Query, AgentBinding, list[str] | None]:
    """Return the Query, Runner binding and bound plugins of one Chat run."""
    orchestrator = ap.agent_run_orchestrator
    query = build_execution_query(event, [], context)
    query.pipeline_config = pipeline['config']
    query.pipeline_uuid = pipeline_uuid
    prefs = normalize_extension_preferences(pipeline.get('extensions_preferences', {}))
    bound_plugins = None if prefs['enable_all_plugins'] else [f'{p["author"]}/{p["name"]}' for p in prefs['plugins']]
    query.variables['_pipeline_bound_plugins'] = bound_plugins
    query.variables['_pipeline_bound_mcp_servers'] = None if prefs['enable_all_mcp_servers'] else prefs['mcp_servers']
    query.variables['_pipeline_bound_skills'] = None if prefs['enable_all_skills'] else prefs['skills']
    query.variables['_pipeline_workspace_operations'] = prefs['workspace_operations']
    query.variables['_pipeline_allowed_platform_tools'] = prefs['allowed_platform_tools']
    query.variables['_pipeline_allow_reminders'] = prefs['allow_reminders']
    runner_id = RunnerConfigResolver.resolve_runner_id(pipeline['config'])
    if not runner_id:
        raise ValueError('The Chat has no Runner')
    runner_config = RunnerConfigResolver.resolve_runner_config(pipeline['config'], runner_id)
    descriptor = await orchestrator.registry.get(context, runner_id, bound_plugins)
    query.variables['_pipeline_mcp_resource_attachments'] = runner_config.get('mcp-resources', prefs['mcp_resources'])
    query.variables['_pipeline_mcp_resource_agent_read_enabled'] = runner_config.get(
        'mcp-resource-agent-read-enabled', prefs['mcp_resource_agent_read_enabled']
    )
    if uses_host_tools(descriptor):
        from ...provider.tools.toolmgr import ToolManager

        catalog = await ap.tool_mgr.get_resolved_tool_catalog(
            context,
            bound_plugins,
            query.variables['_pipeline_bound_mcp_servers'],
            include_skill_authoring=True,
            include_mcp_resource_tools=query.variables['_pipeline_mcp_resource_agent_read_enabled'],
        )
        policy = ResourcePolicyProjector.from_runner_config(
            runner_config, resolved_tool_names=ResourcePolicyProjector.extract_tool_names(catalog)
        )
        catalog = ResourcePolicyProjector.filter_tools(catalog, policy)
        ToolManager.bind_query_tool_sources(query, catalog)
        query.use_funcs = ToolManager.tools_from_catalog(catalog)
    config = QueryEntryAdapter.config_to_agent_config(query, runner_id)
    if event.event_type not in config.event_types:
        # A Chat answers messages; Host system events reuse that same binding.
        config.event_types = [*config.event_types, event.event_type]
    binding = orchestrator.binding_resolver.resolve_one(event, [config])
    if binding is not None:
        # The Chat's persona: its prompt, without the Pipeline preprocess stage.
        query.prompt = Prompt(
            name='default',
            messages=[Message(**item) for item in extract_prompt_config(descriptor, binding.runner_config, [])],
        )
        project_mcp_resource_config(query, binding.runner_config)
    return query, binding, bound_plugins


__all__ = ['build_pipeline_query']
