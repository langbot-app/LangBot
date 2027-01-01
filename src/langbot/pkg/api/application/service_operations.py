"""Explicit service-backed operations; schemas follow their business signatures."""

from __future__ import annotations

import importlib
import inspect
import typing
from dataclasses import dataclass, replace
from functools import lru_cache
from uuid import UUID

from pydantic import Field, create_model, model_validator

from ..authz import Permission, require_permission
from ..context import PrincipalType
from ..http.service.session_push_inputs import CreateHook, EditHook
from ...workspace.errors import WorkspaceNotFoundError
from .contracts import AuthorizationOrder, Input, Operation


def _require_resource(_arguments, result):
    if result is None:
        raise WorkspaceNotFoundError('Resource not found')
    return result


def _pipeline_result(arguments, result):
    from ...message_policy.schema import ignored_config_keys

    ignored = ignored_config_keys(arguments['pipeline_data'].get('config'))
    if 'pipeline_uuid' in arguments and arguments.get('expected_revision') is not None:
        return {'revision': result, **({'ignored_keys': ignored} if ignored else {})}
    if not ignored:
        return result
    return {'ignored_keys': ignored} if 'pipeline_uuid' in arguments else {'uuid': result, 'ignored_keys': ignored}


@dataclass(frozen=True, slots=True, kw_only=True)
class _ServicePolicy:
    principals: frozenset[PrincipalType] | None = None
    authorization_order: AuthorizationOrder = 'principal_first'
    secret_permission: Permission | None = None
    adapt_result: typing.Callable[[dict, typing.Any], typing.Any] | None = None


_RESOURCE = _ServicePolicy(adapt_result=_require_resource)
_PIPELINE_WRITE = _ServicePolicy(adapt_result=_pipeline_result)
_PROVIDER = _ServicePolicy(secret_permission=Permission.PROVIDER_SECRET_MANAGE)
_PROVIDER_RESOURCE = replace(_PROVIDER, adapt_result=_require_resource)
_MANAGED = _ServicePolicy(secret_permission=Permission.RESOURCE_MANAGE)
_MANAGED_RESOURCE = replace(_MANAGED, adapt_result=_require_resource)
_MEMBER = _ServicePolicy(principals=frozenset({PrincipalType.ACCOUNT, PrincipalType.API_KEY}))
_MEMBER_RESOURCE = replace(_MEMBER, adapt_result=_require_resource)
_DOCUMENT_EDITOR = _ServicePolicy(principals=_MEMBER.principals | {PrincipalType.PROCESSOR})
_DOCUMENT_READER = replace(_DOCUMENT_EDITOR, adapt_result=_require_resource)
_PLUGIN = _ServicePolicy(principals=frozenset({PrincipalType.PLUGIN}), authorization_order='permission_first')
_PLUGIN_RESOURCE = replace(_PLUGIN, adapt_result=_require_resource)


# Only these service methods are public. Adding a service method never exposes it.
_BINDINGS = (
    (
        'schedule.self.upsert',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'upsert_self_schedule',
        'RESOURCE_MANAGE',
        True,
        _PLUGIN,
    ),
    (
        'schedule.self.schedule_once',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'schedule_once_self_schedule',
        'RESOURCE_MANAGE',
        True,
        _PLUGIN,
    ),
    (
        'schedule.self.list',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'list_self_schedules',
        'RESOURCE_VIEW',
        False,
        _PLUGIN,
    ),
    (
        'schedule.self.get',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'get_self_schedule',
        'RESOURCE_VIEW',
        False,
        _PLUGIN_RESOURCE,
    ),
    (
        'schedule.self.pause',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'pause_self_schedule',
        'RESOURCE_MANAGE',
        True,
        _PLUGIN,
    ),
    (
        'schedule.self.resume',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'resume_self_schedule',
        'RESOURCE_MANAGE',
        True,
        _PLUGIN,
    ),
    (
        'schedule.self.delete',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'delete_self_schedule',
        'RESOURCE_MANAGE',
        True,
        _PLUGIN,
    ),
    (
        'schedule.self.trigger',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'trigger_self_schedule',
        'RESOURCE_MANAGE',
        True,
        _PLUGIN,
    ),
    (
        'schedule.self.preview',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'preview_self_schedule',
        'RESOURCE_VIEW',
        False,
        _PLUGIN,
    ),
    ('schedule.list', 'schedule_service', 'schedule', 'ScheduleService', 'list_schedules', 'RESOURCE_VIEW', False),
    (
        'schedule.get',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'get_schedule',
        'RESOURCE_VIEW',
        False,
        _RESOURCE,
    ),
    ('schedule.preview', 'schedule_service', 'schedule', 'ScheduleService', 'preview_schedule', 'RESOURCE_VIEW', False),
    ('schedule.create', 'schedule_service', 'schedule', 'ScheduleService', 'create_schedule', 'RESOURCE_MANAGE', True),
    ('schedule.update', 'schedule_service', 'schedule', 'ScheduleService', 'update_schedule', 'RESOURCE_MANAGE', True),
    ('schedule.pause', 'schedule_service', 'schedule', 'ScheduleService', 'pause_schedule', 'RESOURCE_MANAGE', True),
    ('schedule.resume', 'schedule_service', 'schedule', 'ScheduleService', 'resume_schedule', 'RESOURCE_MANAGE', True),
    (
        'schedule.archive',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'archive_schedule',
        'RESOURCE_MANAGE',
        True,
    ),
    ('schedule.delete', 'schedule_service', 'schedule', 'ScheduleService', 'delete_schedule', 'RESOURCE_MANAGE', True),
    (
        'schedule.trigger',
        'schedule_service',
        'schedule',
        'ScheduleService',
        'trigger_schedule',
        'RESOURCE_MANAGE',
        True,
    ),
    ('schedule.runs', 'schedule_service', 'schedule', 'ScheduleService', 'list_runs', 'RESOURCE_VIEW', False),
    ('schedule.run_cancel', 'schedule_service', 'schedule', 'ScheduleService', 'cancel_run', 'RESOURCE_MANAGE', True),
    (
        'monitoring.session.reset',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'reset_session_context',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'pipeline.list',
        'pipeline_service',
        'pipeline',
        'PipelineService',
        'get_pipelines',
        'RESOURCE_VIEW',
        False,
        _MANAGED,
    ),
    (
        'pipeline.get',
        'pipeline_service',
        'pipeline',
        'PipelineService',
        'get_pipeline',
        'RESOURCE_VIEW',
        False,
        _MANAGED_RESOURCE,
    ),
    (
        'pipeline.create',
        'pipeline_service',
        'pipeline',
        'PipelineService',
        'create_pipeline',
        'RESOURCE_MANAGE',
        True,
        _PIPELINE_WRITE,
    ),
    (
        'pipeline.update',
        'pipeline_service',
        'pipeline',
        'PipelineService',
        'update_pipeline',
        'RESOURCE_MANAGE',
        True,
        _PIPELINE_WRITE,
    ),
    ('pipeline.delete', 'pipeline_service', 'pipeline', 'PipelineService', 'delete_pipeline', 'RESOURCE_MANAGE', True),
    ('pipeline.copy', 'pipeline_service', 'pipeline', 'PipelineService', 'copy_pipeline', 'RESOURCE_MANAGE', True),
    (
        'pipeline.metadata',
        'pipeline_service',
        'pipeline',
        'PipelineService',
        'get_pipeline_metadata',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'pipeline.defaults',
        'pipeline_service',
        'pipeline',
        'PipelineService',
        'get_default_pipeline_config',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'pipeline.extensions.get',
        'pipeline_service',
        'pipeline',
        'PipelineService',
        'get_pipeline_extensions',
        'RESOURCE_VIEW',
        False,
        _RESOURCE,
    ),
    (
        'pipeline.extensions.update',
        'pipeline_service',
        'pipeline',
        'PipelineService',
        'update_pipeline_extensions',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'model.llm.list',
        'llm_model_service',
        'model',
        'LLMModelsService',
        'get_llm_models',
        'RESOURCE_VIEW',
        False,
        _PROVIDER,
    ),
    (
        'model.llm.list_by_provider',
        'llm_model_service',
        'model',
        'LLMModelsService',
        'get_llm_models_by_provider',
        'RESOURCE_VIEW',
        False,
        _PROVIDER,
    ),
    (
        'model.llm.get',
        'llm_model_service',
        'model',
        'LLMModelsService',
        'get_llm_model',
        'RESOURCE_VIEW',
        False,
        _PROVIDER_RESOURCE,
    ),
    (
        'model.llm.create',
        'llm_model_service',
        'model',
        'LLMModelsService',
        'create_llm_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'model.llm.update',
        'llm_model_service',
        'model',
        'LLMModelsService',
        'update_llm_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    ('model.llm.delete', 'llm_model_service', 'model', 'LLMModelsService', 'delete_llm_model', 'RESOURCE_MANAGE', True),
    (
        'model.llm.test',
        'llm_model_service',
        'model',
        'LLMModelsService',
        'test_llm_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'model.llm.starred.get',
        'llm_model_service',
        'model',
        'LLMModelsService',
        'get_starred_model',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'model.llm.starred.set',
        'llm_model_service',
        'model',
        'LLMModelsService',
        'set_starred_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'model.llm.default.get',
        'llm_model_service',
        'model',
        'LLMModelsService',
        'get_default_model',
        'RESOURCE_MANAGE',
        False,
    ),
    (
        'model.embedding.list',
        'embedding_models_service',
        'model',
        'EmbeddingModelsService',
        'get_embedding_models',
        'RESOURCE_VIEW',
        False,
        _PROVIDER,
    ),
    (
        'model.embedding.list_by_provider',
        'embedding_models_service',
        'model',
        'EmbeddingModelsService',
        'get_embedding_models_by_provider',
        'RESOURCE_VIEW',
        False,
        _PROVIDER,
    ),
    (
        'model.embedding.get',
        'embedding_models_service',
        'model',
        'EmbeddingModelsService',
        'get_embedding_model',
        'RESOURCE_VIEW',
        False,
        _PROVIDER_RESOURCE,
    ),
    (
        'model.embedding.create',
        'embedding_models_service',
        'model',
        'EmbeddingModelsService',
        'create_embedding_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'model.embedding.update',
        'embedding_models_service',
        'model',
        'EmbeddingModelsService',
        'update_embedding_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'model.embedding.delete',
        'embedding_models_service',
        'model',
        'EmbeddingModelsService',
        'delete_embedding_model',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'model.embedding.test',
        'embedding_models_service',
        'model',
        'EmbeddingModelsService',
        'test_embedding_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'model.rerank.list',
        'rerank_models_service',
        'model',
        'RerankModelsService',
        'get_rerank_models',
        'RESOURCE_VIEW',
        False,
        _PROVIDER,
    ),
    (
        'model.rerank.list_by_provider',
        'rerank_models_service',
        'model',
        'RerankModelsService',
        'get_rerank_models_by_provider',
        'RESOURCE_VIEW',
        False,
        _PROVIDER,
    ),
    (
        'model.rerank.get',
        'rerank_models_service',
        'model',
        'RerankModelsService',
        'get_rerank_model',
        'RESOURCE_VIEW',
        False,
        _PROVIDER_RESOURCE,
    ),
    (
        'model.rerank.create',
        'rerank_models_service',
        'model',
        'RerankModelsService',
        'create_rerank_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'model.rerank.update',
        'rerank_models_service',
        'model',
        'RerankModelsService',
        'update_rerank_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'model.rerank.delete',
        'rerank_models_service',
        'model',
        'RerankModelsService',
        'delete_rerank_model',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'model.rerank.test',
        'rerank_models_service',
        'model',
        'RerankModelsService',
        'test_rerank_model',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'provider.list',
        'provider_service',
        'provider',
        'ModelProviderService',
        'get_providers',
        'RESOURCE_VIEW',
        False,
        _PROVIDER,
    ),
    (
        'provider.get',
        'provider_service',
        'provider',
        'ModelProviderService',
        'get_provider',
        'RESOURCE_VIEW',
        False,
        _PROVIDER_RESOURCE,
    ),
    (
        'provider.create',
        'provider_service',
        'provider',
        'ModelProviderService',
        'create_provider',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'provider.update',
        'provider_service',
        'provider',
        'ModelProviderService',
        'update_provider',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'provider.delete',
        'provider_service',
        'provider',
        'ModelProviderService',
        'delete_provider',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'provider.models.scan',
        'provider_service',
        'provider',
        'ModelProviderService',
        'scan_provider_models',
        'PROVIDER_SECRET_MANAGE',
        True,
    ),
    (
        'provider.models.count',
        'provider_service',
        'provider',
        'ModelProviderService',
        'get_provider_model_counts',
        'RESOURCE_VIEW',
        False,
    ),
    ('agent.list', 'agent_service', 'agent', 'AgentService', 'get_agents', 'RESOURCE_VIEW', False),
    (
        'agent.delegation.submit',
        'agent_service',
        'agent',
        'AgentService',
        'submit_delegation',
        'RUNTIME_OPERATE',
        True,
        _PLUGIN,
    ),
    (
        'agent.delegation.receipt',
        'agent_service',
        'agent',
        'AgentService',
        'delegation_receipt',
        'RESOURCE_VIEW',
        False,
        _PLUGIN,
    ),
    (
        'agent.delegation.cancel',
        'agent_service',
        'agent',
        'AgentService',
        'cancel_delegation',
        'RUNTIME_OPERATE',
        True,
        _PLUGIN,
    ),
    ('agent.get', 'agent_service', 'agent', 'AgentService', 'get_agent', 'RESOURCE_VIEW', False, _RESOURCE),
    ('agent.create', 'agent_service', 'agent', 'AgentService', 'create_agent', 'RESOURCE_MANAGE', True),
    ('agent.update', 'agent_service', 'agent', 'AgentService', 'update_agent', 'RESOURCE_MANAGE', True),
    ('agent.delete', 'agent_service', 'agent', 'AgentService', 'delete_agent', 'RESOURCE_MANAGE', True),
    ('agent.metadata', 'agent_service', 'agent', 'AgentService', 'get_agent_metadata', 'RESOURCE_VIEW', False),
    ('agent.debug', 'agent_service', 'agent', 'AgentService', 'debug_agent', 'RUNTIME_OPERATE', True),
    ('agent.runs.list', 'agent_service', 'agent', 'AgentService', 'get_processor_runs', 'RESOURCE_VIEW', False),
    ('agent.runs.events', 'agent_service', 'agent', 'AgentService', 'get_processor_run_events', 'RESOURCE_VIEW', False),
    ('bot.list', 'bot_service', 'bot', 'BotService', 'get_bots', 'RESOURCE_VIEW', False, _MANAGED),
    ('bot.get', 'bot_service', 'bot', 'BotService', 'get_bot', 'RESOURCE_VIEW', False, _MANAGED_RESOURCE),
    (
        'bot.runtime.get',
        'bot_service',
        'bot',
        'BotService',
        'get_runtime_bot_info',
        'RESOURCE_VIEW',
        False,
        _MANAGED_RESOURCE,
    ),
    ('bot.create', 'bot_service', 'bot', 'BotService', 'create_bot', 'RESOURCE_MANAGE', True),
    ('bot.update', 'bot_service', 'bot', 'BotService', 'update_bot', 'RESOURCE_MANAGE', True),
    ('bot.routes.bind', 'bot_service', 'bot', 'BotService', 'bind_event_route', 'RESOURCE_MANAGE', True, _MEMBER),
    ('bot.upgrade.checks', 'bot_service', 'bot', 'BotService', 'list_upgrade_checks', 'RESOURCE_VIEW', False),
    ('bot.upgrade.confirm', 'bot_service', 'bot', 'BotService', 'confirm_upgrade_checks', 'RESOURCE_MANAGE', True),
    ('bot.upgrade.action', 'bot_service', 'bot', 'BotService', 'apply_upgrade_action', 'RESOURCE_MANAGE', True),
    ('bot.upgrade.promote', 'bot_service', 'bot', 'BotService', 'promote_route_policy', 'RESOURCE_MANAGE', True),
    ('bot.delete', 'bot_service', 'bot', 'BotService', 'delete_bot', 'RESOURCE_MANAGE', True),
    ('bot.logs', 'bot_service', 'bot', 'BotService', 'list_event_logs', 'RESOURCE_VIEW', False),
    ('bot.routes.status', 'bot_service', 'bot', 'BotService', 'list_event_route_statuses', 'RESOURCE_VIEW', False),
    (
        'bot.group_filter.preview',
        'bot_service',
        'bot',
        'BotService',
        'preview_group_filter_migration',
        'RESOURCE_MANAGE',
        False,
    ),
    (
        'bot.group_filter.apply',
        'bot_service',
        'bot',
        'BotService',
        'apply_group_filter_migration',
        'RESOURCE_MANAGE',
        True,
    ),
    ('bot.message.send', 'bot_service', 'bot', 'BotService', 'send_message', 'RUNTIME_OPERATE', True),
    ('bot.message.test', 'bot_service', 'bot', 'BotService', 'send_http_bot_test_message', 'RESOURCE_MANAGE', True),
    (
        'bot.platform_api.call',
        'bot_service',
        'bot',
        'BotService',
        'call_platform_api',
        'RESOURCE_MANAGE',
        True,
        _MEMBER,
    ),
    ('bot.admins.list', 'bot_service', 'bot', 'BotService', 'get_bot_admins', 'RESOURCE_VIEW', False),
    ('bot.admins.add', 'bot_service', 'bot', 'BotService', 'add_bot_admin', 'RESOURCE_MANAGE', True),
    ('bot.admins.delete', 'bot_service', 'bot', 'BotService', 'delete_bot_admin', 'RESOURCE_MANAGE', True),
    (
        'knowledge.base.list',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'get_knowledge_bases',
        'RESOURCE_VIEW',
        False,
        _MANAGED,
    ),
    (
        'knowledge.base.get',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'get_knowledge_base',
        'RESOURCE_VIEW',
        False,
        _MANAGED_RESOURCE,
    ),
    (
        'knowledge.base.create',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'create_knowledge_base',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'knowledge.base.update',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'update_knowledge_base',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'knowledge.base.delete',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'delete_knowledge_base',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'knowledge.base.retrieve',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'retrieve_knowledge_base',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'knowledge.vector_index.get',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'get_vector_index',
        'RESOURCE_VIEW',
        False,
        _MEMBER_RESOURCE,
    ),
    (
        'knowledge.vector_index.set',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'set_vector_index',
        'RESOURCE_MANAGE',
        True,
        _MEMBER,
    ),
    (
        'knowledge.image.create',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'create_document_image',
        'RESOURCE_MANAGE',
        True,
        _MEMBER,
    ),
    (
        'knowledge.image.get',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'read_document_image',
        'RESOURCE_VIEW',
        False,
        _MEMBER_RESOURCE,
    ),
    (
        'knowledge.document.create',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'create_document',
        'RESOURCE_MANAGE',
        True,
        _DOCUMENT_EDITOR,
    ),
    (
        'knowledge.document.get',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'read_document',
        'RESOURCE_VIEW',
        False,
        _DOCUMENT_READER,
    ),
    (
        'knowledge.document.save',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'save_document',
        'RESOURCE_MANAGE',
        True,
        _MEMBER,
    ),
    (
        'knowledge.document.edit',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'edit_document',
        'RESOURCE_MANAGE',
        True,
        _DOCUMENT_EDITOR,
    ),
    (
        'knowledge.document.versions',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'list_document_versions',
        'RESOURCE_VIEW',
        False,
        _MEMBER,
    ),
    (
        'knowledge.document.version',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'read_document_version',
        'RESOURCE_VIEW',
        False,
        _MEMBER,
    ),
    (
        'knowledge.document.restore',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'restore_document_version',
        'RESOURCE_MANAGE',
        True,
        _MEMBER,
    ),
    (
        'knowledge.file.list',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'get_files_by_knowledge_base',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'knowledge.file.rename',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'rename_file',
        'RESOURCE_MANAGE',
        True,
        _MEMBER,
    ),
    (
        'knowledge.file.original',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'read_file_original',
        'RESOURCE_VIEW',
        False,
        _MEMBER,
    ),
    (
        'knowledge.file.chunks',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'list_file_chunks',
        'RESOURCE_VIEW',
        False,
        _MEMBER,
    ),
    (
        'knowledge.file.store_artifact',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'store_artifact',
        'RESOURCE_MANAGE',
        True,
        _MEMBER,
    ),
    (
        'knowledge.file.store',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'store_file',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'knowledge.file.delete',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'delete_file',
        'RESOURCE_MANAGE',
        True,
    ),
    (
        'knowledge.engine.list',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'list_knowledge_engines',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'knowledge.engine.creation_schema',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'get_engine_creation_schema',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'knowledge.engine.retrieval_schema',
        'knowledge_service',
        'knowledge',
        'KnowledgeService',
        'get_engine_retrieval_schema',
        'RESOURCE_VIEW',
        False,
    ),
    ('mcp.server.list', 'mcp_service', 'mcp', 'MCPService', 'get_mcp_servers', 'RESOURCE_VIEW', False),
    ('mcp.server.get', 'mcp_service', 'mcp', 'MCPService', 'get_mcp_server_by_name', 'RESOURCE_VIEW', False, _RESOURCE),
    ('mcp.server.create', 'mcp_service', 'mcp', 'MCPService', 'create_mcp_server', 'RESOURCE_MANAGE', True),
    ('mcp.server.update', 'mcp_service', 'mcp', 'MCPService', 'update_mcp_server', 'RESOURCE_MANAGE', True),
    ('mcp.server.delete', 'mcp_service', 'mcp', 'MCPService', 'delete_mcp_server', 'RESOURCE_MANAGE', True),
    ('mcp.server.test', 'mcp_service', 'mcp', 'MCPService', 'test_mcp_server', 'RESOURCE_MANAGE', True),
    ('mcp.server.logs', 'mcp_service', 'mcp', 'MCPService', 'get_mcp_server_logs', 'AUDIT_VIEW', False),
    ('mcp.server.runtime', 'mcp_service', 'mcp', 'MCPService', 'get_runtime_info', 'RESOURCE_VIEW', False),
    ('mcp.resource.list', 'mcp_service', 'mcp', 'MCPService', 'get_mcp_server_resources', 'RESOURCE_VIEW', False),
    (
        'mcp.resource.templates',
        'mcp_service',
        'mcp',
        'MCPService',
        'get_mcp_server_resource_templates',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'mcp.resource.read',
        'mcp_service',
        'mcp',
        'MCPService',
        'read_mcp_server_resource_envelope',
        'RESOURCE_VIEW',
        False,
    ),
    ('skill.list', 'skill_service', 'skill', 'SkillService', 'list_skills', 'RESOURCE_VIEW', False),
    ('skill.get', 'skill_service', 'skill', 'SkillService', 'get_skill', 'RESOURCE_VIEW', False, _RESOURCE),
    (
        'skill.package.get',
        'skill_service',
        'skill',
        'SkillService',
        'get_skill_package',
        'RESOURCE_VIEW',
        False,
        _RESOURCE,
    ),
    (
        'skill.package.preview',
        'skill_service',
        'skill',
        'SkillService',
        'preview_skill_package',
        'RESOURCE_VIEW',
        False,
        _MEMBER,
    ),
    (
        'skill.package.publish',
        'skill_service',
        'skill',
        'SkillService',
        'publish_skill_package',
        'RESOURCE_MANAGE',
        True,
        _MEMBER,
    ),
    ('skill.create', 'skill_service', 'skill', 'SkillService', 'create_skill', 'RESOURCE_MANAGE', True),
    ('skill.update', 'skill_service', 'skill', 'SkillService', 'update_skill', 'RESOURCE_MANAGE', True),
    ('skill.delete', 'skill_service', 'skill', 'SkillService', 'delete_skill', 'RESOURCE_MANAGE', True),
    ('skill.file.list', 'skill_service', 'skill', 'SkillService', 'list_skill_files', 'RESOURCE_VIEW', False),
    ('skill.file.read', 'skill_service', 'skill', 'SkillService', 'read_skill_file', 'RESOURCE_VIEW', False),
    ('skill.file.write', 'skill_service', 'skill', 'SkillService', 'write_skill_file', 'RESOURCE_MANAGE', True),
    ('skill.github.install', 'skill_service', 'skill', 'SkillService', 'install_from_github', 'RESOURCE_MANAGE', True),
    (
        'skill.github.preview',
        'skill_service',
        'skill',
        'SkillService',
        'preview_install_from_github',
        'RESOURCE_MANAGE',
        False,
    ),
    ('skill.zip.install', 'skill_service', 'skill', 'SkillService', 'install_from_zip_upload', 'RESOURCE_MANAGE', True),
    (
        'skill.zip.preview',
        'skill_service',
        'skill',
        'SkillService',
        'preview_install_from_zip_upload',
        'RESOURCE_MANAGE',
        False,
    ),
    (
        'skill.directory.scan',
        'skill_service',
        'skill',
        'SkillService',
        'scan_directory_async',
        'RESOURCE_MANAGE',
        False,
    ),
    (
        'skill.directory.import',
        'skill_service',
        'skill',
        'SkillService',
        'import_skill_directory',
        'RESOURCE_MANAGE',
        True,
    ),
    ('skill.reload', 'skill_service', 'skill', 'SkillService', 'reload_skills', 'RESOURCE_MANAGE', True),
    ('api_key.list', 'apikey_service', 'apikey', 'ApiKeyService', 'get_api_keys', 'API_KEY_MANAGE', False),
    ('api_key.get', 'apikey_service', 'apikey', 'ApiKeyService', 'get_api_key', 'API_KEY_MANAGE', False, _RESOURCE),
    ('api_key.create', 'apikey_service', 'apikey', 'ApiKeyService', 'create_api_key', 'API_KEY_MANAGE', True),
    ('api_key.update', 'apikey_service', 'apikey', 'ApiKeyService', 'update_api_key', 'API_KEY_MANAGE', True),
    ('api_key.delete', 'apikey_service', 'apikey', 'ApiKeyService', 'delete_api_key', 'API_KEY_MANAGE', True),
    ('webhook.list', 'webhook_service', 'webhook', 'WebhookService', 'get_webhooks', 'RESOURCE_VIEW', False, _MANAGED),
    (
        'webhook.get',
        'webhook_service',
        'webhook',
        'WebhookService',
        'get_webhook',
        'RESOURCE_VIEW',
        False,
        _MANAGED_RESOURCE,
    ),
    ('webhook.create', 'webhook_service', 'webhook', 'WebhookService', 'create_webhook', 'RESOURCE_MANAGE', True),
    ('webhook.update', 'webhook_service', 'webhook', 'WebhookService', 'update_webhook', 'RESOURCE_MANAGE', True),
    ('webhook.delete', 'webhook_service', 'webhook', 'WebhookService', 'delete_webhook', 'RESOURCE_MANAGE', True),
    (
        'monitoring.overview',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_overview_metrics',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.executions',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_executions',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.inflight',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_inflight_snapshot',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.tokens',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_token_statistics',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.messages',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_messages',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.llm_calls',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_llm_calls',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.tool_calls',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_tool_calls',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.embedding_calls',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_embedding_calls',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.session_candidates',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_session_candidates',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.sessions',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_sessions',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.errors',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_errors',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.session.analysis',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_session_analysis',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.message.detail',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_message_details',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.feedback.stats',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_feedback_stats',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.feedback.list',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'get_feedback_list',
        'RESOURCE_VIEW',
        False,
    ),
    (
        'monitoring.export.messages',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'export_messages',
        'DATA_EXPORT',
        False,
    ),
    (
        'monitoring.export.llm_calls',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'export_llm_calls',
        'DATA_EXPORT',
        False,
    ),
    (
        'monitoring.export.embedding_calls',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'export_embedding_calls',
        'DATA_EXPORT',
        False,
    ),
    (
        'monitoring.export.errors',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'export_errors',
        'DATA_EXPORT',
        False,
    ),
    (
        'monitoring.export.sessions',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'export_sessions',
        'DATA_EXPORT',
        False,
    ),
    (
        'monitoring.export.feedback',
        'monitoring_service',
        'monitoring',
        'MonitoringService',
        'export_feedback',
        'DATA_EXPORT',
        False,
    ),
    (
        'monitoring.execution.detail',
        'monitoring_service',
        'monitoring_execution_details',
        'ExecutionDetailsMixin',
        'get_execution_detail',
        'RESOURCE_VIEW',
        False,
    ),
)

# These methods predate annotated service contracts. Specify their public types explicitly.
_FIELD_TYPES = {
    'processor_id': str,
    'run_id': str,
    'before_id': int | None,
    'after_sequence': int | None,
    'source': str,
    'execution_id': str,
    'section': str | None,
    'scopes': list[str] | None,
}
_OUTPUT_TYPES = {
    'create_pipeline': str | dict,
    'update_pipeline': type(None) | dict,
    'get_processor_runs': dict,
    'get_processor_run_events': dict,
    'get_execution_detail': dict,
    'get_engine_creation_schema': dict | list[dict],
    'get_engine_retrieval_schema': dict | list[dict],
}
_INTERNAL_PARAMETERS = {'preserve_uuid', 'default', 'on_result', 'for_inflight', 'handling'}


_LIST_OPS_BY_ENTITY = {
    'pipeline': 'pipeline.list',
    'bot': 'bot.list',
    'agent': 'agent.list',
    'model': 'model.llm.list',
    'embedding_model': 'model.embedding.list',
    'provider': 'provider.list',
    'server': 'mcp.server.list',
    'kb': 'knowledge.base.list',
    'knowledge_base': 'knowledge.base.list',
    'adapter': 'adapter.list',
    'account': 'workspace.member.list',
    'workspace': 'workspace.current',
    'api_key': 'api_key.list',
    'webhook': 'webhook.list',
    'invitation': 'workspace.invitation.list',
}


def _field_description(name: str, operation_id: str) -> str | None:
    if name == 'expected_revision':
        field = {'schedule.update': 'schedule_version', 'pipeline.extensions.update': 'revision'}.get(
            operation_id, 'config_revision'
        )
        return f'Pass the {field} from the original read as a string to reject stale edits.'
    if name == 'convert_to_markdown':
        return 'Create editable Markdown for Word and PDF uploads in editable LangRAG bases. False keeps the original and indexes it without creating a revision.'
    if name == 'run_uuid' and operation_id == 'schedule.run_cancel':
        return 'UUID of the scheduled run; get it from schedule.runs'
    if name == 'include_secret':
        return 'Whether to include secret values (e.g. API keys or tokens) in the response'
    if name in {'limit', 'max_count', 'max_entries'}:
        return 'Maximum number of items to return in the response'
    if name in {'offset', 'from_index'}:
        return 'Number of items to skip before returning results'
    if name == 'after_sequence':
        return 'Sequence number to resume pagination after'
    if name == 'before_id':
        return 'Event or record ID to fetch items before'
    if name in {'start_time', 'end_time'}:
        return 'ISO 8601 timestamp or Unix epoch representing the time boundary'
    if name in {'query', 'keyword', 'user_query'}:
        return 'Search query string used to filter results'
    if name == 'model_uuid':
        if operation_id.startswith('model.embedding.'):
            list_op = 'model.embedding.list'
        elif operation_id.startswith('model.rerank.'):
            list_op = 'model.rerank.list'
        else:
            list_op = 'model.llm.list'
        return f'UUID of the model; get it from {list_op}'
    if name == 'server_uuid':
        return 'UUID of the MCP server; get it from mcp.server.list'
    if name == 'target_uuid' and operation_id == 'bot.routes.bind':
        return 'For an Agent, get it from agent.list. For a Pipeline, get it from pipeline.list.'
    if name.endswith('_uuid'):
        entity = name[:-5]
        list_op = _LIST_OPS_BY_ENTITY.get(entity, f'{entity}.list')
        return f'UUID of the {entity.replace("_", " ")}; get it from {list_op}'
    if name.endswith('_id') and not name.startswith('_'):
        entity = name[:-3]
        if entity in {'bot', 'pipeline', 'agent'}:
            return f'ID of the {entity}; get it from {entity}.list'
        if entity == 'run':
            return 'ID of the execution run; get it from agent.runs.list'
        if entity == 'session':
            return 'Unique session identifier'
    return None


class _KnowledgeUploadInput(Input):
    # Old clients included this field even when no parser was selected.
    # Keep it out of discovery and never pass it to a service or plugin.
    @model_validator(mode='before')
    @classmethod
    def ignore_removed_parser(cls, value):
        if isinstance(value, dict) and 'parser_plugin_id' in value:
            return {key: item for key, item in value.items() if key != 'parser_plugin_id'}
        return value


def _contract(operation_id, method):
    signature = inspect.signature(method)
    hints = typing.get_type_hints(method)
    fields = {}
    for name, parameter in signature.parameters.items():
        if name in {'self', 'context', 'ctx'} | _INTERNAL_PARAMETERS:
            continue
        annotation = _FIELD_TYPES.get(name, hints.get(name))
        default = parameter.default
        if annotation is None:
            if default is inspect.Parameter.empty or default is None:
                raise TypeError(f'Missing application input type: {operation_id}.{name}')
            annotation = type(default)
        if default is None:
            annotation = annotation | None
        default = ... if default is inspect.Parameter.empty else default
        constraints = {}
        if operation_id == 'bot.create' and name == 'bot_data':
            constraints['json_schema_extra'] = {
                'required': ['name', 'adapter', 'adapter_config'],
                'properties': {
                    'name': {'type': 'string', 'minLength': 1},
                    'adapter': {'type': 'string', 'minLength': 1},
                    'adapter_config': {'type': 'object'},
                },
            }
        if operation_id == 'agent.delegation.submit' and name == 'timeout_seconds':
            constraints = {'ge': 1, 'le': 86400, 'strict': True}
        elif operation_id.startswith('knowledge.document.') and name in {'version', 'expected_version'}:
            # MCP builds a separate argument model from field metadata, outside Input's strict config.
            constraints = {'ge': 1, 'strict': True}
        elif operation_id == 'knowledge.file.chunks' and name == 'limit':
            constraints = {'ge': 1, 'le': 100}
        elif name in {'limit', 'max_count', 'max_entries'}:
            constraints = {'ge': 1, 'le': 100_000 if '.export.' in operation_id else 1000}
        elif name in {'offset', 'from_index', 'after_sequence', 'before_id'}:
            constraints = {'ge': 0}
        elif annotation is str and (name.endswith(('_uuid', '_id')) or name in {'query', 'uri'}):
            constraints = {'min_length': 1}
        desc = _field_description(name, operation_id)
        if desc is not None:
            constraints['description'] = desc
        fields[name] = (annotation, Field(default=default, **constraints))
    model_name = ''.join(part.title() for part in operation_id.split('.')) + 'Input'
    base = _KnowledgeUploadInput if operation_id in {'knowledge.file.store', 'knowledge.file.store_artifact'} else Input
    model = create_model(model_name, __base__=base, **fields)
    output = _OUTPUT_TYPES.get(method.__name__, hints.get('return', inspect.Parameter.empty))
    if output is inspect.Parameter.empty:
        raise TypeError(f'Missing application output type: {operation_id}')
    return model, output


def _operation(operation_id, service_name, method, permission, side_effect, policy=_ServicePolicy()):
    input_type, output_type = _contract(operation_id, method)
    if 'include_secret' in input_type.model_fields and policy.secret_permission is None:
        raise TypeError(f'Missing secret permission for {operation_id}')

    async def invoke(ap, context, payload):
        arguments = payload.model_dump()
        if arguments.get('include_secret'):
            require_permission(context, policy.secret_permission)
        service = getattr(ap, service_name)
        result = await getattr(service, method.__name__)(context, **arguments)
        return policy.adapt_result(arguments, result) if policy.adapt_result else result

    return Operation(
        operation_id,
        Permission[permission],
        invoke,
        input_type,
        output_type,
        side_effect,
        principals=policy.principals,
        authorization_order=policy.authorization_order,
    )


@lru_cache(maxsize=1)
def operations() -> tuple[Operation, ...]:
    result = []
    for operation_id, service_name, module, cls, method_name, permission, side_effect, *options in _BINDINGS:
        service_module = importlib.import_module('langbot.pkg.api.http.service.' + module)
        method = getattr(getattr(service_module, cls), method_name)
        result.append(_operation(operation_id, service_name, method, permission, side_effect, *options))
    result.extend(_special_operations())
    return tuple(result)


class PipelineRunInput(Input):
    pipeline_uuid: str = Field(min_length=1, description='UUID of the pipeline; get it from pipeline.list')
    text: str = Field(
        min_length=1, max_length=100_000, description='Input message or query text to trigger the pipeline execution'
    )
    timeout: float = Field(default=60.0, gt=0, le=300, description='Maximum execution time in seconds')


class WorkflowListInput(Input):
    sort_by: typing.Literal['created_at', 'updated_at', 'name'] = 'created_at'
    sort_order: typing.Literal['ASC', 'DESC'] = 'DESC'


class WorkflowInput(Input):
    workflow_uuid: str = Field(min_length=1, description='UUID of the workflow; get it from workflow.list')


class WorkflowGetInput(WorkflowInput):
    include_secret: bool = False


class WorkflowCreateInput(Input):
    workflow_data: dict = Field(description='name, description, emoji, graph and timezone; all optional')
    include_secret: bool = False


class WorkflowUpdateInput(WorkflowGetInput):
    workflow_data: dict = Field(description='Fields to change; a supplied graph replaces the whole graph')


class WorkflowRunsInput(WorkflowInput):
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    status: str | None = None


class WorkflowRunGetInput(WorkflowGetInput):
    execution_uuid: str = Field(min_length=1, description='UUID of the run; get it from workflow.execution.list')


class WorkflowRunInput(WorkflowInput):
    text: str = Field(default='', max_length=100_000)
    artifact_ids: list[str] = Field(default_factory=list, max_length=100)


class WorkflowDispatchReceiptInput(WorkflowInput):
    execution_uuid: str = Field(min_length=1, description='UUID of the original workflow execution')
    seq: int = Field(ge=1, le=1000, description='Sequence number of the call step in workflow.execution.get')


class WorkflowTestInput(WorkflowGetInput):
    text: str = Field(default='', max_length=100_000, description='The message to test with')
    session_type: typing.Literal['person', 'group'] = 'person'
    graph: dict | None = Field(default=None, description='An unsaved graph to test; requires resource.manage')
    triggers: list | None = None
    event: dict | None = Field(default=None, description='A simulated platform event: type and data')
    start: str | None = Field(default=None, description='Id of the start step to run')
    payload: dict | None = Field(default=None, description='Webhook payload')
    memory: dict | None = None
    history: list | None = None
    session_id: str | None = None
    simulate: bool = Field(default=True, description='Simulate tools, writes and requests other than GET')
    interactive: bool = Field(
        default=False,
        description='Stop at ask steps with status waiting and a question, instead of taking the first choice',
    )
    answer: dict | None = Field(
        default=None,
        description='Answer the question of a waiting test: interaction_id plus action_id (choice), '
        'values (form) or cancel: true; the run goes on to its next question or end',
    )


def _workflow_result(context, payload, data):
    """Secret settings never leave; other secrets only for members who may edit and ask for them."""
    from ..http.service.workflow import public_workflow
    from ..secrets import redact_secrets

    data = public_workflow(data)
    if not payload.include_secret:
        return redact_secrets(data)
    require_permission(context, Permission.RESOURCE_MANAGE)
    return data


async def _workflow_response(ap, context, workflow_uuid):
    from ..http.service.workflow import public_workflow

    if await ap.workflow_service.get_workflow(context, workflow_uuid) is None:
        raise WorkspaceNotFoundError('Workflow not found')
    return public_workflow(await ap.workflow_service.workflow_response(context, workflow_uuid))


async def _workflow_get(ap, context, payload):
    return _workflow_result(context, payload, await _workflow_response(ap, context, payload.workflow_uuid))


async def _workflow_list(ap, context, payload):
    return {'workflows': await ap.workflow_service.get_workflows(context, payload.sort_by, payload.sort_order)}


async def _workflow_create(ap, context, payload):
    workflow_uuid = await ap.workflow_service.create_workflow(context, payload.workflow_data)
    return _workflow_result(context, payload, await _workflow_response(ap, context, workflow_uuid))


async def _workflow_update(ap, context, payload):
    if await ap.workflow_service.get_workflow(context, payload.workflow_uuid) is None:
        raise WorkspaceNotFoundError('Workflow not found')
    await ap.workflow_service.update_workflow(context, payload.workflow_uuid, payload.workflow_data)
    return _workflow_result(context, payload, await _workflow_response(ap, context, payload.workflow_uuid))


async def _workflow_copy(ap, context, payload):
    if await ap.workflow_service.get_workflow(context, payload.workflow_uuid) is None:
        raise WorkspaceNotFoundError('Workflow not found')
    workflow_uuid = await ap.workflow_service.copy_workflow(context, payload.workflow_uuid)
    return _workflow_result(context, payload, await _workflow_response(ap, context, workflow_uuid))


class WorkflowVersionInput(WorkflowInput):
    version: int = Field(ge=1, description='Version number; get it from workflow.version.list')


class WorkflowRestoreInput(WorkflowVersionInput):
    expected_revision: str | None = Field(
        default=None, description='Current config_revision from workflow.get when the restore was requested'
    )


async def _workflow_versions(ap, context, payload):
    if await ap.workflow_service.get_workflow(context, payload.workflow_uuid) is None:
        raise WorkspaceNotFoundError('Workflow not found')
    return {'versions': await ap.workflow_service.list_versions(context, payload.workflow_uuid)}


async def _workflow_version_get(ap, context, payload):
    from ..http.service.workflow import public_graph
    from ..secrets import redact_secrets

    found = await ap.workflow_service.get_version(context, payload.workflow_uuid, payload.version)
    if found is None:
        raise WorkspaceNotFoundError('Version not found')
    return {'version': redact_secrets({**found, 'graph': public_graph(found['graph'])})}


async def _workflow_version_restore(ap, context, payload):
    if await ap.workflow_service.get_version(context, payload.workflow_uuid, payload.version) is None:
        raise WorkspaceNotFoundError('Version not found')
    options = {'expected_revision': payload.expected_revision} if payload.expected_revision is not None else {}
    await ap.workflow_service.restore_version(context, payload.workflow_uuid, payload.version, **options)
    return _workflow_result(
        context,
        WorkflowGetInput(workflow_uuid=payload.workflow_uuid),
        await _workflow_response(ap, context, payload.workflow_uuid),
    )


class TableInput(Input):
    table_uuid: str = Field(min_length=1, description='UUID of the table; get it from workflow.table.list')


class TableColumn(Input):
    key: str = Field(min_length=1, max_length=64, description='Identifier used in steps, e.g. phone')
    label: str = Field(default='', max_length=100)
    type: typing.Literal['text', 'number', 'boolean', 'date'] = 'text'


class TableCreateInput(Input):
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(default='', max_length=2000)
    columns: list[TableColumn] = Field(min_length=1, max_length=50)


class TableUpdateInput(TableInput):
    name: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    columns: list[TableColumn] | None = Field(
        default=None, max_length=50, description='Replaces all columns; values of removed columns are hidden'
    )


class TableFilter(Input):
    column: str = Field(min_length=1, description='Column key, or id')
    op: typing.Literal[
        'equals', 'not_equals', 'contains', 'not_contains', 'gt', 'gte', 'lt', 'lte', 'is_empty', 'not_empty'
    ] = 'equals'
    value: typing.Any = None


class TableRowsInput(TableInput):
    filters: list[TableFilter] = Field(default_factory=list, description='Rows must match every filter')
    order_by: str | None = Field(default=None, description='Column key or created_at')
    descending: bool = False
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=200)


class TableRowAddInput(TableInput):
    values: dict = Field(description='Column key to value')


class TableRowChangeInput(TableInput):
    row_id: str | None = Field(default=None, description='One row by id; otherwise the rows matching filters')
    filters: list[TableFilter] = Field(default_factory=list)


class TableRowUpdateInput(TableRowChangeInput):
    values: dict = Field(description='Column key to new value; other columns keep theirs')


def _tables(ap):
    from ..http.service.workflow_tables import shared_tables

    return shared_tables(ap)


def _filters(payload):
    return [item.model_dump() for item in payload.filters]


async def _table_list(ap, context, payload):
    return {'tables': await _tables(ap).list_tables(context)}


async def _table_get(ap, context, payload):
    return {'table': await _tables(ap).get_table(context, payload.table_uuid)}


async def _table_create(ap, context, payload):
    columns = [item.model_dump() for item in payload.columns]
    return {'table': await _tables(ap).create_table(context, payload.name, columns, payload.description)}


async def _table_update(ap, context, payload):
    columns = None if payload.columns is None else [item.model_dump() for item in payload.columns]
    table = await _tables(ap).update_table(
        context, payload.table_uuid, name=payload.name, description=payload.description, columns=columns
    )
    return {'table': table}


async def _table_delete(ap, context, payload):
    await _tables(ap).delete_table(context, payload.table_uuid)


async def _table_rows(ap, context, payload):
    return await _tables(ap).list_rows(
        context,
        payload.table_uuid,
        filters=_filters(payload),
        order_by=payload.order_by,
        descending=payload.descending,
        offset=payload.offset,
        limit=payload.limit,
    )


async def _table_row_add(ap, context, payload):
    return {'row': await _tables(ap).add_row(context, payload.table_uuid, payload.values)}


async def _table_row_update(ap, context, payload):
    rows = await _tables(ap).update_rows(
        context, payload.table_uuid, payload.values, filters=_filters(payload), row_id=payload.row_id
    )
    return {'rows': rows, 'count': len(rows)}


async def _table_row_delete(ap, context, payload):
    count = await _tables(ap).delete_rows(context, payload.table_uuid, filters=_filters(payload), row_id=payload.row_id)
    return {'count': count}


async def _workflow_delete(ap, context, payload):
    await ap.workflow_service.delete_workflow(context, payload.workflow_uuid)


async def _workflow_options(ap, context, payload):
    from ...agent.runner.platform_tools import platform_tool_catalog

    return {
        'node_types': await ap.workflow_service.get_node_types(),
        'platform_tools': platform_tool_catalog(),
        'operations': ap.workflow_service.get_operations(context),
    }


async def _workflow_runs(ap, context, payload):
    return await ap.workflow_service.get_executions(
        context, payload.workflow_uuid, payload.limit, payload.offset, payload.status
    )


async def _workflow_run_get(ap, context, payload):
    execution = await ap.workflow_service.get_execution(context, payload.workflow_uuid, payload.execution_uuid)
    if execution is None:
        raise WorkspaceNotFoundError('Execution not found')
    return _workflow_result(context, payload, {'execution': execution})


async def _workflow_run(ap, context, payload):
    from ..http.service.workflow_run import run_saved_workflow

    return await run_saved_workflow(ap, context, payload.workflow_uuid, payload.text, payload.artifact_ids)


async def _workflow_dispatch_receipt(ap, context, payload):
    from ..http.service.workflow_run import get_dispatch_receipt

    return await get_dispatch_receipt(ap, context, payload.workflow_uuid, payload.execution_uuid, payload.seq)


async def _workflow_test(ap, context, payload):
    from ..http.service.workflow_run import run_workflow

    arguments = payload.model_dump(exclude={'workflow_uuid', 'text', 'include_secret'})
    if payload.include_secret:
        require_permission(context, Permission.RESOURCE_MANAGE)
    return _workflow_result(
        context, payload, await run_workflow(ap, context, payload.workflow_uuid, payload.text, **arguments)
    )


class ModelListInput(Input):
    include_secret: bool = False


class BotUUIDInput(Input):
    bot_uuid: str = Field(min_length=1, description='UUID of the bot; get it from bot.list')


class PushListInput(BotUUIDInput):
    session_id: str | None = None


class PushHookInput(BotUUIDInput):
    hook_uuid: str = Field(min_length=1)


class PushCreateInput(BotUUIDInput):
    config: CreateHook


class PushUpdateInput(PushHookInput):
    changes: EditHook


class PushRotateInput(PushHookInput):
    reset_secret: bool = False


class BotPluginRegistrationsInput(BotUUIDInput):
    route_id: str | None = None
    include_disabled: bool = False


async def _list_media_models(ap, context, payload, service_name: str, method_name: str):
    if payload.include_secret:
        require_permission(context, Permission.PROVIDER_SECRET_MANAGE)
    service = getattr(ap, service_name)
    return await getattr(service, method_name)(context, include_secret=payload.include_secret)


async def _sync_platform_commands(ap, context, payload):
    return await ap.bot_service.sync_platform_commands(context, payload.bot_uuid)


async def _list_plugin_commands(ap, context, payload):
    await ap.plugin_connector.require_workspace_context(context)
    commands = await ap.plugin_connector.list_commands()
    return {'commands': [command.model_dump() for command in commands]}


async def _list_bot_plugin_registrations(ap, context, payload):
    result = await ap.bot_service.get_plugin_registrations(
        context,
        payload.bot_uuid,
        payload.route_id,
        include_disabled=payload.include_disabled,
    )
    if result is None:
        raise WorkspaceNotFoundError('Bot not found')
    return result


async def _pipeline_run(ap, context, payload):
    from ..http.service.pipeline_run import run_pipeline

    return await run_pipeline(ap, context, **payload.model_dump())


class CodexProviderInput(Input):
    provider: str = Field(min_length=1)


class CodexAttemptInput(CodexProviderInput):
    authorization_id: str = Field(min_length=1)


class ConversationInput(Input):
    conversation_id: str = Field(min_length=1)


class StopInput(ConversationInput):
    revision: int = Field(ge=0)


class TurnInput(StopInput):
    text: str | None = Field(default=None, min_length=1, max_length=8000)
    approved: bool | None = None
    model_uuid: str | None = None


def _assistant_service(ap):
    from ..http.service.assistant import shared_service

    return shared_service(ap)


def _validate_turn(payload):
    if (payload.text is None) == (payload.approved is None) or (payload.text is not None and not payload.text.strip()):
        raise ValueError('Provide text or an approval decision')


async def _assistant(ap, context, payload, method):
    service = _assistant_service(ap)
    arguments = payload.model_dump()
    if method == 'turn':
        _validate_turn(payload)
    result = await getattr(service, method)(context, **arguments)
    return service.public_view(result) if method in {'create', 'turn'} else result


class RoutePreviewInput(Input):
    bot_uuid: str = Field(min_length=1, description='UUID of the bot; get it from bot.list')
    event_type: str = Field(min_length=1, description='Event type name to simulate routing for')
    event_data: dict | None = Field(default=None, description='Event payload data to simulate')
    event_context: dict | None = Field(default=None, description='Event context metadata')
    event_bindings: list[dict] | None = Field(default=None, description='Optional custom route bindings')


async def _route_preview(ap, context, payload):
    return await ap.bot_service.dry_run_event_route(
        context,
        payload.bot_uuid,
        payload.event_type,
        event_data=payload.event_data,
        context=payload.event_context,
        event_bindings=payload.event_bindings,
    )


class OperationLogInput(Input):
    search: str | None = Field(default=None, max_length=100)
    action: str | None = Field(default=None, max_length=64)
    resource_type: str | None = Field(default=None, max_length=64)
    actor: str | None = Field(default=None, max_length=64, description='Exact actor account UUID')
    limit: int = Field(default=20, ge=1, le=50)


async def _operation_logs(ap, context, payload):
    return await ap.workspace_settings_service.list_operation_summaries(context.workspace_uuid, **payload.model_dump())


ResourceUUID = typing.Annotated[UUID, Field(strict=False)]


class ConfigureLocalAgentInput(Input):
    pipeline_uuid: ResourceUUID
    model_uuid: ResourceUUID
    system_prompt: str = Field(min_length=1, max_length=8000)
    knowledge_base_uuids: list[ResourceUUID] = Field(max_length=8)


async def _configure_local_agent(ap, context, payload):
    return await ap.pipeline_service.configure_local_agent(context, **payload.model_dump(mode='json'))


class MigrationInput(Input):
    body: dict


def _migration_service(ap):
    from ..http.service.pipeline_migration import PipelineMigrationService

    service = getattr(ap, '_application_pipeline_migration_service', None)
    if service is None:
        service = ap._application_pipeline_migration_service = PipelineMigrationService(ap)
    return service


async def _migration_preview(ap, context, payload):
    return await _migration_service(ap).preview(context)


async def _migration_execute(ap, context, payload):
    return await _migration_service(ap).execute(context, payload.body)


async def _assistant_start(ap, context, payload):
    _validate_turn(payload)
    service = _assistant_service(ap)
    await service.get(context, payload.conversation_id)
    service.start_run(context, payload.conversation_id, payload)
    return {'conversation_id': payload.conversation_id, 'revision': payload.revision + 1}


def _special_operations():
    from ..http.service.session_push import SessionPushService

    account = frozenset({PrincipalType.ACCOUNT})
    members = frozenset({PrincipalType.ACCOUNT, PrincipalType.API_KEY})
    result = [
        Operation(
            'bot.push_webhook.list',
            Permission.RESOURCE_VIEW,
            lambda ap, ctx, payload: SessionPushService(ap).list(ctx, payload.bot_uuid, payload.session_id, False),
            PushListInput,
            list[dict],
            principals=members,
        ),
        Operation(
            'bot.push_webhook.create',
            Permission.RESOURCE_MANAGE,
            lambda ap, ctx, payload: SessionPushService(ap).create(ctx, payload.bot_uuid, payload.config.model_dump()),
            PushCreateInput,
            dict,
            True,
            principals=members,
        ),
        Operation(
            'bot.push_webhook.update',
            Permission.RESOURCE_MANAGE,
            lambda ap, ctx, payload: SessionPushService(ap).change(
                ctx, payload.bot_uuid, payload.hook_uuid, payload.changes.model_dump(exclude_unset=True)
            ),
            PushUpdateInput,
            dict,
            True,
            principals=members,
        ),
        Operation(
            'bot.push_webhook.rotate',
            Permission.RESOURCE_MANAGE,
            lambda ap, ctx, payload: SessionPushService(ap).rotate(
                ctx, payload.bot_uuid, payload.hook_uuid, payload.reset_secret
            ),
            PushRotateInput,
            dict,
            True,
            principals=members,
        ),
        Operation(
            'bot.push_webhook.delete',
            Permission.RESOURCE_MANAGE,
            lambda ap, ctx, payload: SessionPushService(ap).delete(ctx, payload.bot_uuid, payload.hook_uuid),
            PushHookInput,
            type(None),
            True,
            principals=members,
        ),
        Operation(
            'bot.push_webhook.test',
            Permission.RESOURCE_MANAGE,
            lambda ap, ctx, payload: SessionPushService(ap).test(ctx, payload.bot_uuid, payload.hook_uuid),
            PushHookInput,
            dict,
            True,
            principals=members,
        ),
        Operation(
            'model.asr.list',
            Permission.RESOURCE_VIEW,
            lambda ap, context, payload: _list_media_models(
                ap, context, payload, 'asr_models_service', 'get_asr_models'
            ),
            ModelListInput,
            list[dict],
        ),
        Operation(
            'model.tts.list',
            Permission.RESOURCE_VIEW,
            lambda ap, context, payload: _list_media_models(
                ap, context, payload, 'tts_models_service', 'get_tts_models'
            ),
            ModelListInput,
            list[dict],
        ),
        Operation(
            'bot.platform_commands.sync',
            Permission.RESOURCE_MANAGE,
            _sync_platform_commands,
            BotUUIDInput,
            dict,
            True,
        ),
        Operation('plugin.commands.list', Permission.RESOURCE_VIEW, _list_plugin_commands, Input, dict),
        Operation(
            'bot.plugin.registrations.list',
            Permission.RESOURCE_VIEW,
            _list_bot_plugin_registrations,
            BotPluginRegistrationsInput,
            dict,
        ),
        Operation(
            'monitoring.operation_logs',
            Permission.AUDIT_VIEW,
            _operation_logs,
            OperationLogInput,
            dict,
            principals=account,
        ),
        Operation(
            'pipeline.configure_local_agent',
            Permission.RESOURCE_MANAGE,
            _configure_local_agent,
            ConfigureLocalAgentInput,
            str,
            True,
            principals=account,
        ),
        Operation('pipeline.run', Permission.RUNTIME_OPERATE, _pipeline_run, PipelineRunInput, dict, True),
        Operation(
            'workflow.run',
            Permission.RUNTIME_OPERATE,
            _workflow_run,
            WorkflowRunInput,
            dict,
            True,
            principals=frozenset({PrincipalType.API_KEY}),
            include_in_plugin_wildcard=False,
        ),
        Operation(
            'workflow.dispatch.receipt',
            Permission.RUNTIME_OPERATE,
            _workflow_dispatch_receipt,
            WorkflowDispatchReceiptInput,
            dict,
            False,
            principals=frozenset({PrincipalType.API_KEY}),
            include_in_plugin_wildcard=False,
        ),
        Operation('workflow.test', Permission.RUNTIME_OPERATE, _workflow_test, WorkflowTestInput, dict, True),
        Operation('workflow.get', Permission.RESOURCE_VIEW, _workflow_get, WorkflowGetInput, dict),
        Operation('workflow.list', Permission.RESOURCE_VIEW, _workflow_list, WorkflowListInput, dict),
        Operation('workflow.options', Permission.RESOURCE_VIEW, _workflow_options, Input, dict),
        Operation('workflow.create', Permission.RESOURCE_MANAGE, _workflow_create, WorkflowCreateInput, dict, True),
        Operation('workflow.update', Permission.RESOURCE_MANAGE, _workflow_update, WorkflowUpdateInput, dict, True),
        Operation('workflow.copy', Permission.RESOURCE_MANAGE, _workflow_copy, WorkflowGetInput, dict, True),
        Operation('workflow.delete', Permission.RESOURCE_MANAGE, _workflow_delete, WorkflowInput, type(None), True),
        Operation('workflow.execution.list', Permission.RESOURCE_VIEW, _workflow_runs, WorkflowRunsInput, dict),
        Operation('workflow.execution.get', Permission.RESOURCE_VIEW, _workflow_run_get, WorkflowRunGetInput, dict),
        Operation('workflow.version.list', Permission.RESOURCE_VIEW, _workflow_versions, WorkflowInput, dict),
        Operation('workflow.version.get', Permission.RESOURCE_VIEW, _workflow_version_get, WorkflowVersionInput, dict),
        Operation(
            'workflow.version.restore',
            Permission.RESOURCE_MANAGE,
            _workflow_version_restore,
            WorkflowRestoreInput,
            dict,
            True,
        ),
        Operation('workflow.table.list', Permission.RESOURCE_VIEW, _table_list, Input, dict),
        Operation('workflow.table.get', Permission.RESOURCE_VIEW, _table_get, TableInput, dict),
        Operation('workflow.table.create', Permission.RESOURCE_MANAGE, _table_create, TableCreateInput, dict, True),
        Operation('workflow.table.update', Permission.RESOURCE_MANAGE, _table_update, TableUpdateInput, dict, True),
        Operation('workflow.table.delete', Permission.RESOURCE_MANAGE, _table_delete, TableInput, type(None), True),
        Operation('workflow.table.row.list', Permission.RESOURCE_VIEW, _table_rows, TableRowsInput, dict),
        Operation('workflow.table.row.add', Permission.RESOURCE_MANAGE, _table_row_add, TableRowAddInput, dict, True),
        Operation(
            'workflow.table.row.update', Permission.RESOURCE_MANAGE, _table_row_update, TableRowUpdateInput, dict, True
        ),
        Operation(
            'workflow.table.row.delete', Permission.RESOURCE_MANAGE, _table_row_delete, TableRowChangeInput, dict, True
        ),
        Operation('bot.routes.preview', Permission.RESOURCE_MANAGE, _route_preview, RoutePreviewInput, dict),
        Operation(
            'pipeline.migration.preview', Permission.RESOURCE_VIEW, _migration_preview, Input, dict, principals=account
        ),
        Operation(
            'pipeline.migration.execute',
            Permission.RESOURCE_MANAGE,
            _migration_execute,
            MigrationInput,
            dict,
            True,
            principals=account,
        ),
        Operation(
            'assistant.run.start',
            Permission.RUNTIME_OPERATE,
            _assistant_start,
            TurnInput,
            dict,
            True,
            principals=account,
        ),
    ]
    for method in ('status', 'start', 'poll', 'disconnect', 'cancel'):

        async def invoke(ap, context, payload, method=method):
            return await getattr(ap.provider_service.codex_auth, method)(context, **payload.model_dump())

        result.append(
            Operation(
                'provider.codex.' + method,
                Permission.PROVIDER_SECRET_MANAGE,
                invoke,
                CodexAttemptInput if method in {'poll', 'cancel'} else CodexProviderInput,
                type(None) if method in {'disconnect', 'cancel'} else dict,
                method != 'status',
                principals=frozenset({PrincipalType.ACCOUNT}),
            )
        )
    for name, method, model, output, permission, write in (
        ('list', 'list_conversations', Input, list[dict], Permission.RESOURCE_VIEW, False),
        ('get', 'progress', ConversationInput, dict, Permission.RESOURCE_VIEW, False),
        ('create', 'create', Input, dict, Permission.RUNTIME_OPERATE, True),
        ('stop', 'stop', StopInput, dict, Permission.RUNTIME_OPERATE, True),
        ('turn', 'turn', TurnInput, dict, Permission.RUNTIME_OPERATE, True),
        ('recommended_model', 'recommended_model', Input, dict, Permission.RUNTIME_OPERATE, False),
    ):

        async def invoke(ap, context, payload, method=method):
            return await _assistant(ap, context, payload, method)

        result.append(
            Operation(
                'assistant.' + name,
                permission,
                invoke,
                model,
                output,
                write,
                principals=frozenset({PrincipalType.ACCOUNT}),
            )
        )
    return result
