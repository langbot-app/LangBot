"""Agent resource builder for constructing authorized resources."""

from __future__ import annotations

import typing

from ...core import app
from ...utils import perf
from ...api.http.context import ExecutionContext
from .descriptor import RunnerDescriptor
from .context_builder import (
    AgentResources,
    ModelResource,
    ToolResource,
    KnowledgeBaseResource,
    SkillResource,
    StorageResource,
    model_context,
)
from . import config_schema
from .host_models import AgentEventEnvelope, AgentBinding
from .resource_policy import ResourcePolicyProjector
from ...provider.tools.loaders.mcp import MCP_TOOL_LIST_RESOURCES, MCP_TOOL_READ_RESOURCE
from ...provider.tools.toolmgr import ToolSourceRef
from ...provider.modelmgr.reasoning import REASONING_LEVELS


class AgentResourceBuilder:
    """Builder for constructing run-scoped AgentResources with permission filtering.

    Responsibilities:
    - Apply manifest permissions intersected with binding resource policy
    - Build models list from authorized models
    - Build tools list from bound plugins/MCP servers
    - Build knowledge_bases list from config
    - Build storage access summary

    Note: This only builds the resource declaration. The actual proxy actions
    in handler.py must still validate against ctx.resources at runtime.

    Resource field names match the plugin SDK payload:
    - ModelResource: model_id, model_type, provider
    - ToolResource: tool_name, tool_type, description
    - KnowledgeBaseResource: kb_id, kb_name, kb_type
    - SkillResource: skill_name, display_name, description
    - StorageResource: plugin_storage, workspace_storage
    """

    ap: app.Application

    def __init__(self, ap: app.Application):
        self.ap = ap

    async def installations_for_run(self, execution_context: ExecutionContext, descriptor: RunnerDescriptor):
        """Resolve the current installation once, outside the cached Runner descriptor."""
        connector = self.ap.plugin_connector
        lookup = getattr(connector, 'runner_installations', None)
        if not callable(lookup):
            return None, ()
        return await lookup(execution_context, descriptor.plugin_author, descriptor.plugin_name)

    @staticmethod
    def automatic_knowledge_config(execution, descriptor, binding, resources, settings, kb_owners, variables):
        """Suppress engine-managed KBs even when no context callback can or should run."""
        managed = (
            {
                f'{row.plugin_author}/{row.plugin_name}'
                for row in settings
                if row.workspace_uuid == execution.workspace_uuid
                and ((row.permission_declaration or {}).get('agent_context') or {}).get('managed_knowledge') is True
            }
            if kb_owners
            else set()
        )
        authorized = [kb['kb_id'] for kb in resources.get('knowledge_bases', ())]
        selected = authorized
        if binding.processor_type == 'pipeline' and '_knowledge_base_uuids' in variables:
            selected = variables['_knowledge_base_uuids']
            if not isinstance(selected, list):
                selected = []
        elif not managed:
            return binding.runner_config
        return config_schema.project_automatic_knowledge_bases(
            descriptor,
            binding.runner_config,
            [key for key in selected if isinstance(key, str) and kb_owners.get(key) not in managed],
            authorized,
        )

    @perf.timed('runner.resources')
    async def build_resources_from_binding(
        self,
        execution_context: ExecutionContext,
        event: AgentEventEnvelope,
        binding: AgentBinding,
        descriptor: RunnerDescriptor,
        tool_catalog: typing.Iterable[dict[str, typing.Any]] | None = None,
        installation=None,
    ) -> AgentResources:
        """Build AgentResources from event and binding.

        This is the main entry point for Protocol v1.

        Args:
            event: Event envelope
            binding: Agent binding with resource policy
            descriptor: Runner descriptor with capabilities, permissions, and config schema

        Returns:
            AgentResources dict with filtered resource lists
        """
        resource_policy = binding.resource_policy
        runner_config = binding.runner_config
        manifest_perms = descriptor.permissions

        runner_uses_host_tools = config_schema.uses_host_tools(descriptor)
        selected_platform_tools = list(resource_policy.allowed_platform_tool_names or [])
        platform_interaction_enabled = (
            binding.processor_type in {'agent', 'pipeline'}
            and binding.delivery_policy.enable_interactions
            and descriptor.supports_interactions()
        )
        host_tool_operations = (
            [operation for operation in ('detail', 'call') if operation in set(manifest_perms.tools)]
            if runner_uses_host_tools
            else []
        )
        get_platform_resources = getattr(getattr(self.ap, 'tool_mgr', None), 'get_platform_tool_resources', None)
        if callable(get_platform_resources):
            platform_catalog, platform_capabilities = await get_platform_resources(
                execution_context,
                event,
                selected_platform_tools,
                host_tool_operations,
                platform_interaction_enabled,
            )
        else:
            platform_catalog, platform_capabilities = [], {}

        # Build each resource category
        models = await self._build_models_from_binding(
            execution_context,
            manifest_perms,
            resource_policy,
            descriptor,
            runner_config,
        )
        tools = await self._build_tools_from_binding(
            execution_context,
            manifest_perms,
            resource_policy,
            descriptor,
            runner_config,
            tool_catalog,
            platform_tool_catalog=platform_catalog,
        )
        knowledge_bases = await self._build_knowledge_bases_from_binding(
            execution_context,
            manifest_perms,
            resource_policy,
            descriptor,
            runner_config,
        )
        if knowledge_bases and 'call' in host_tool_operations:
            from .knowledge_lookup import lookup_config, lookup_tool
            from .knowledge_tools import document_tool

            existing = {tool['tool_name'] for tool in tools}
            for item in (
                lookup_tool(lookup_config(descriptor, runner_config), knowledge_bases, host_tool_operations),
                document_tool(binding, event, knowledge_bases, host_tool_operations),
            ):
                if (
                    item
                    and item['tool_name'] not in existing
                    and item['tool_name'] not in resource_policy.excluded_tool_names
                ):
                    tools.append(item)
        if getattr(self.ap, 'skill_mgr', None) is not None:
            await self.ap.skill_mgr.reload_skills(execution_context)
        skills = self._build_skills_from_binding(
            execution_context,
            resource_policy,
            descriptor,
        )
        storage = self._build_storage_from_binding(manifest_perms, binding)
        workspace_operations = await self._build_workspace_operations_from_binding(
            execution_context, event, binding, descriptor, installation
        )

        resources: AgentResources = {
            'models': models,
            'tools': tools,
            'knowledge_bases': knowledge_bases,
            'skills': skills,
            'storage': storage,
            'platform_capabilities': platform_capabilities,
        }
        if workspace_operations is not None:
            resources['workspace_operations'] = workspace_operations

        return resources

    def apply_installation_grants(self, resources: AgentResources, setting) -> bool:
        """Intersect resolved resources with current grants and return Box availability."""
        from ...api.application.plugin_capabilities import TOOL_SOURCE_CAPABILITIES
        from ...api.application.plugin_permissions import effective_grants
        from .platform_tools import PLATFORM_TOOLS_BY_NAME

        grants = set(effective_grants(self.ap, setting)['capabilities'])

        def allowed(tool: ToolResource) -> bool:
            if tool['tool_type'] == 'knowledge':
                return 'knowledge.read' in grants
            if tool['tool_type'] == 'platform':
                definition = PLATFORM_TOOLS_BY_NAME.get(tool['tool_name'])
                if not definition:
                    return False
                if definition.scope == 'event':
                    return True
                return ('bot.message.send' if definition.api == 'send_message' else 'bot.platform_api') in grants
            return TOOL_SOURCE_CAPABILITIES.get(tool['tool_type'] or '') in grants

        resources['tools'] = [tool for tool in resources['tools'] if allowed(tool)]
        platform = resources['platform_capabilities']
        if 'authorized_tools' in platform:
            visible = [tool['tool_name'] for tool in resources['tools'] if tool['tool_type'] == 'platform']
            platform.setdefault('unavailable_tools', []).extend(
                {'name': name, 'reason': 'installation_permission_missing'}
                for name in platform['authorized_tools']
                if name not in visible
            )
            platform['authorized_tools'] = visible
        if 'models.invoke' not in grants:
            resources['models'] = []
        if 'knowledge.read' not in grants:
            resources['knowledge_bases'] = []
        if 'sandbox' not in grants:
            resources['skills'] = []
        if 'storage.plugin' not in grants:
            resources['storage']['plugin_storage'] = False
        if 'storage.workspace' not in grants:
            resources['storage']['workspace_storage'] = False
        return 'sandbox' in grants

    async def _build_workspace_operations_from_binding(
        self,
        execution_context: ExecutionContext,
        event: AgentEventEnvelope,
        binding: AgentBinding,
        descriptor: RunnerDescriptor,
        setting=None,
    ) -> list[dict[str, typing.Any]] | None:
        """Deliver the selected subset of installation grants as model preferences."""
        from ...api.application.plugin_permissions import installation_context
        from ...api.application.granted_operations import list_granted

        selected = binding.resource_policy.allowed_workspace_operations or []
        if not selected:
            return []
        if setting is None:
            setting, _ = await self.installations_for_run(execution_context, descriptor)
        installation = self.ap.plugin_connector._binding_from_setting(execution_context, setting)
        context = await installation_context(self.ap, installation, run_id=event.event_id)
        operations = list_granted(self.ap, context, consumer='processor', granted=selected)
        return [operation.as_dict() for operation in operations]

    async def _build_models_from_binding(
        self,
        execution_context: ExecutionContext,
        manifest_perms: typing.Any,
        resource_policy: typing.Any,
        descriptor: RunnerDescriptor,
        runner_config: dict[str, typing.Any],
    ) -> list[ModelResource]:
        """Build models list from binding."""
        models: list[ModelResource] = []
        seen_model_ids: set[str] = set()

        model_perms = set(manifest_perms.models)
        include_llm = bool({'invoke', 'stream', 'count_tokens'} & model_perms)
        include_rerank = 'rerank' in model_perms
        llm_operations = [operation for operation in ('invoke', 'stream', 'count_tokens') if operation in model_perms]
        if not include_llm and not include_rerank:
            return models

        # Get additional model UUID grants from resource policy.
        allowed_uuids = resource_policy.allowed_model_uuids

        # Add model resources from Agent/runner config schema
        await self._append_config_declared_model_resources(
            execution_context=execution_context,
            models=models,
            seen_model_ids=seen_model_ids,
            descriptor=descriptor,
            runner_config=runner_config,
            include_llm=include_llm,
            include_rerank=include_rerank,
            llm_operations=llm_operations,
        )

        # Add explicitly allowed models
        if allowed_uuids and include_llm:
            for model_uuid in allowed_uuids:
                await self._append_llm_model_resource(
                    execution_context,
                    models,
                    seen_model_ids,
                    model_uuid,
                    llm_operations,
                )

        return models

    async def _build_tools_from_binding(
        self,
        execution_context: ExecutionContext,
        manifest_perms: typing.Any,
        resource_policy: typing.Any,
        descriptor: RunnerDescriptor,
        runner_config: dict[str, typing.Any],
        tool_catalog: typing.Iterable[dict[str, typing.Any]] | None = None,
        platform_tool_catalog: typing.Iterable[dict[str, typing.Any]] | None = None,
    ) -> list[ToolResource]:
        """Build tools list from binding."""
        tools: list[ToolResource] = []
        tool_perms = set(manifest_perms.tools)
        if not ({'detail', 'call'} & tool_perms):
            return tools

        if not config_schema.uses_host_tools(descriptor):
            return tools

        allowed_names = resource_policy.allowed_tool_names
        allowed_sources = resource_policy.allowed_tool_sources
        catalog_by_name = {item['name']: item for item in [*(tool_catalog or ()), *(platform_tool_catalog or ())]}
        platform_names = [item['name'] for item in (platform_tool_catalog or ())]
        if resource_policy.allow_all_tools or allowed_sources is None:
            get_catalog = getattr(getattr(self.ap, 'tool_mgr', None), 'get_resolved_tool_catalog', None)
            if get_catalog is None:
                return tools
            try:
                catalog = await get_catalog(
                    execution_context,
                    include_skill_authoring=True,
                    include_mcp_resource_tools=True,
                )
            except Exception as e:
                self.ap.logger.warning(f'Failed to resolve visible Host tools: {e}')
                return tools

            catalog = ResourcePolicyProjector.filter_tools(catalog, resource_policy)
            catalog.extend(platform_tool_catalog or ())
            allowed_names = ResourcePolicyProjector.extract_tool_names(catalog)
            catalog_by_name = {item['name']: item for item in catalog}
            allowed_sources = {
                item['name']: ref for item in catalog if (ref := self._catalog_source_ref(item)) is not None
            }
        elif platform_names:
            if allowed_sources is None:
                allowed_sources = {}
            allowed_sources.update(
                {
                    item['name']: ref
                    for item in platform_tool_catalog or ()
                    if (ref := self._catalog_source_ref(item)) is not None
                }
            )
            allowed_names = list(dict.fromkeys([*(allowed_names or []), *platform_names]))

        if runner_config.get('mcp-resource-agent-read-enabled', True) is not True:
            denied_resource_tools = {MCP_TOOL_LIST_RESOURCES, MCP_TOOL_READ_RESOURCE}
            allowed_names = [
                name
                for name in (allowed_names or [])
                if not (
                    name in denied_resource_tools
                    and allowed_sources
                    and (source_ref := allowed_sources.get(name)) is not None
                    and source_ref['source'] == 'mcp'
                    and source_ref.get('source_id') is None
                )
            ]

        tool_operations = [operation for operation in ('detail', 'call') if operation in tool_perms]

        # Prefill full tool schema (best-effort) so runners can build LLM tool
        # definitions without a per-tool get_tool_detail round-trip. Degrades to
        # None when no tool manager is available.
        get_tool_schema = getattr(getattr(self.ap, 'tool_mgr', None), 'get_tool_schema', None)
        if allowed_names:
            for tool_name in allowed_names:
                source_ref = allowed_sources.get(tool_name) if allowed_sources else None
                if source_ref is None:
                    self.ap.logger.warning(f'Tool {tool_name} is not authorized because its Host source is unresolved')
                    continue
                catalog_item = catalog_by_name.get(tool_name)
                if (
                    catalog_item is not None
                    and self._catalog_source_ref(catalog_item) == source_ref
                    and 'parameters' in catalog_item
                ):
                    description = catalog_item.get('description')
                    parameters = catalog_item['parameters'] or None
                elif get_tool_schema is not None:
                    description, parameters = await get_tool_schema(
                        execution_context,
                        tool_name,
                        source_ref=source_ref,
                    )
                else:
                    description, parameters = None, None
                tools.append(
                    {
                        'tool_name': tool_name,
                        'tool_type': source_ref['source'],
                        'description': description,
                        'operations': tool_operations,
                        'parameters': parameters,
                        'source': source_ref['source'],
                        'source_id': source_ref.get('source_id'),
                    }
                )

        return tools

    @staticmethod
    def _catalog_source_ref(item: dict[str, typing.Any]) -> ToolSourceRef | None:
        source = item.get('source')
        if not isinstance(source, str) or not source:
            return None
        source_id = item.get('source_id')
        return {
            'source': source,
            'source_id': source_id if isinstance(source_id, str) and source_id else None,
        }

    async def _build_knowledge_bases_from_binding(
        self,
        execution_context: ExecutionContext,
        manifest_perms: typing.Any,
        resource_policy: typing.Any,
        descriptor: RunnerDescriptor,
        runner_config: dict[str, typing.Any],
    ) -> list[KnowledgeBaseResource]:
        """Build knowledge bases list from binding."""
        kb_resources: list[KnowledgeBaseResource] = []
        kb_perms = set(manifest_perms.knowledge_bases)
        if not ({'list', 'retrieve'} & kb_perms):
            return kb_resources
        kb_operations = [operation for operation in ('list', 'retrieve') if operation in kb_perms]

        if not config_schema.uses_host_knowledge_bases(descriptor):
            return kb_resources

        # Get KB UUID grants from schema-defined config fields.
        kb_uuids = config_schema.extract_knowledge_base_uuids(descriptor, runner_config)

        # Also include resource policy grants.
        allowed_uuids = resource_policy.allowed_kb_uuids
        if allowed_uuids:
            kb_uuids = list(dict.fromkeys([*kb_uuids, *allowed_uuids]))

        for kb_uuid in kb_uuids:
            try:
                kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(
                    execution_context,
                    kb_uuid,
                )
                if kb:
                    engine = getattr(kb.knowledge_base_entity, 'knowledge_engine_plugin_id', None)
                    kb_resources.append(
                        {
                            'kb_id': kb_uuid,
                            **({'_engine': engine} if isinstance(engine, str) and engine else {}),
                            'kb_name': kb.get_name(),
                            'kb_type': kb.knowledge_base_entity.kb_type
                            if hasattr(kb.knowledge_base_entity, 'kb_type')
                            else None,
                            'operations': kb_operations,
                        }
                    )
            except Exception as e:
                self.ap.logger.warning(f'Failed to build knowledge base resource {kb_uuid}: {e}')

        return kb_resources

    def _build_skills_from_binding(
        self,
        execution_context: ExecutionContext,
        resource_policy: typing.Any,
        descriptor: RunnerDescriptor,
    ) -> list[SkillResource]:
        """Build pipeline-visible skill resource facts.

        Skills are exposed as authorized tools (activate / register_skill / native
        exec), so skill facts are surfaced to every run that has a skill manager,
        not gated by the ``skill_authoring`` capability. The capability is now a
        semantic declaration only.
        """
        skill_mgr = getattr(self.ap, 'skill_mgr', None)
        if skill_mgr is None:
            return []

        loaded_skills = skill_mgr.get_skills(execution_context)
        allowed_names = resource_policy.allowed_skill_names
        if allowed_names is None:
            names = sorted(loaded_skills.keys())
        else:
            names = sorted(name for name in allowed_names if name in loaded_skills)

        skills: list[SkillResource] = []
        for skill_name in names:
            skill_data = loaded_skills.get(skill_name) or {}
            skills.append(
                {
                    'skill_name': skill_name,
                    'display_name': skill_data.get('display_name') or skill_data.get('name') or skill_name,
                    'description': skill_data.get('description') or None,
                }
            )
        return skills

    def _build_storage_from_binding(
        self,
        manifest_perms: typing.Any,
        binding: AgentBinding,
    ) -> StorageResource:
        """Build storage access summary from manifest and binding policy."""
        resource_policy = binding.resource_policy
        storage_perms = set(manifest_perms.storage)

        return {
            'plugin_storage': 'plugin' in storage_perms and resource_policy.allow_plugin_storage,
            'workspace_storage': 'workspace' in storage_perms and resource_policy.allow_workspace_storage,
        }

    async def _append_config_declared_model_resources(
        self,
        execution_context: ExecutionContext,
        models: list[ModelResource],
        seen_model_ids: set[str],
        descriptor: RunnerDescriptor,
        runner_config: dict[str, typing.Any],
        include_llm: bool,
        include_rerank: bool,
        llm_operations: list[str],
    ) -> None:
        """Authorize model-like values selected through DynamicForm fields."""
        for model_type, model_uuid in config_schema.iter_config_model_refs(descriptor, runner_config):
            if model_type == 'llm' and include_llm:
                await self._append_llm_model_resource(
                    execution_context,
                    models,
                    seen_model_ids,
                    model_uuid,
                    llm_operations,
                )
            elif model_type == 'rerank' and include_rerank:
                await self._append_rerank_model_resource(
                    execution_context,
                    models,
                    seen_model_ids,
                    model_uuid,
                )

    async def _append_llm_model_resource(
        self,
        execution_context: ExecutionContext,
        models: list[ModelResource],
        seen_model_ids: set[str],
        model_uuid: str | None,
        operations: list[str],
    ) -> None:
        """Append an LLM model resource if it exists and has not been added."""
        if not model_uuid or model_uuid == '__none__' or model_uuid in seen_model_ids:
            return

        try:
            model = await self.ap.model_mgr.get_model_by_uuid(
                execution_context,
                model_uuid,
            )
            if model and model.model_entity:
                resource: ModelResource = {
                    'model_id': model_uuid,
                    'model_type': getattr(model.model_entity, 'model_type', None),
                    'provider': getattr(getattr(model, 'provider_entity', None), 'name', None),
                    'operations': operations,
                }
                hints = model_context(model.model_entity)
                get_budget_hints = getattr(
                    getattr(getattr(model, 'provider', None), 'requester', None), 'request_budget_hints', None
                )
                if callable(get_budget_hints):
                    # Capability discovery is advisory: a legacy/broken requester must
                    # not remove an otherwise authorized fallback from this run.
                    try:
                        budget_hints = get_budget_hints(model)
                    except Exception as exc:
                        self.ap.logger.warning('Request budget hints unavailable (%s)', type(exc).__name__)
                        budget_hints = None
                    if isinstance(budget_hints, dict) and budget_hints.get('request_budget_supported') is True:
                        hints['request_budget_supported'] = True
                        for key in ('max_output_tokens', 'min_output_tokens'):
                            cap = budget_hints.get(key)
                            if type(cap) is int and cap > 0:
                                hints[key] = cap
                        floors = budget_hints.get('min_output_tokens_by_reasoning_level')
                        if isinstance(floors, dict):
                            hints['min_output_tokens_by_reasoning_level'] = {
                                level: floor
                                for level, floor in floors.items()
                                if level in REASONING_LEVELS and type(floor) is int and floor > 0
                            }
                if hints:
                    resource['_context'] = hints
                models.append(resource)
                seen_model_ids.add(model_uuid)
        except Exception as e:
            self.ap.logger.warning(f'Failed to build LLM model resource {model_uuid}: {e}')

    async def _append_rerank_model_resource(
        self,
        execution_context: ExecutionContext,
        models: list[ModelResource],
        seen_model_ids: set[str],
        model_uuid: str | None,
    ) -> None:
        """Append a rerank model resource if it exists and has not been added."""
        if not model_uuid or model_uuid == '__none__' or model_uuid in seen_model_ids:
            return

        try:
            model = await self.ap.model_mgr.get_rerank_model_by_uuid(
                execution_context,
                model_uuid,
            )
            if model and model.model_entity:
                models.append(
                    {
                        'model_id': model_uuid,
                        'model_type': getattr(model.model_entity, 'model_type', 'rerank') or 'rerank',
                        'provider': getattr(model.provider_entity, 'name', None)
                        if hasattr(model, 'provider_entity')
                        else None,
                        'operations': ['rerank'],
                    }
                )
                seen_model_ids.add(model_uuid)
        except Exception as e:
            self.ap.logger.warning(f'Failed to build rerank model resource {model_uuid}: {e}')
