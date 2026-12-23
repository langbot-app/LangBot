"""Declarative exposure of Workspace operations through the MCP boundary."""

from __future__ import annotations

import base64
import binascii
import inspect
import json
import typing
import copy
from dataclasses import dataclass

from mcp import types as mcp_types
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel
from pydantic.fields import PydanticUndefined

from ..application.artifact_operations import MAX_ARTIFACT_BYTES
from ..application.contracts import Operation
from ..application.operation_docs import get_operation_doc


_MCP_HIDDEN_FIELDS = frozenset({'include_secret'})
_MCP_DEFAULT_FACTORY_SENTINEL = ()


@dataclass(frozen=True, slots=True)
class MCPExposure:
    """The small, explicit MCP allowlist layered over the operation catalog."""

    operation_id: str
    tool_name: str
    description: str | None = None


# Existing MCP names remain stable where the operation contract already matches.
# The input schema and permission always come from the referenced Operation.
MCP_EXPOSURES: tuple[MCPExposure, ...] = tuple(
    MCPExposure(operation_id, tool_name)
    for operation_id, tool_name in {
        'artifact.publication.get': 'get_artifact_publication',
        'artifact.publication.set': 'set_artifact_publication',
        'artifact.publication.disable': 'disable_artifact_publication',
        'artifact.skill_resource.create': 'create_skill_resource_artifact',
        'artifact.get': 'get_artifact',
        'artifact.retain': 'retain_artifact',
        'artifact.release': 'release_artifact',
        'artifact.delete': 'delete_artifact',
        'plugin.webhooks': 'list_plugin_webhooks',
        'plugin.webhooks.deliveries': 'list_plugin_webhook_deliveries',
        'plugin.permissions.get': 'get_plugin_permissions',
        'plugin.permissions.update': 'revoke_plugin_permissions',
        'workspace.language.get': 'get_workspace_message_language',
        'workspace.language.update': 'set_workspace_message_language',
        'workspace.timezone.get': 'get_workspace_timezone',
        'workspace.timezone.update': 'set_workspace_timezone',
        'workspace.sandbox.get': 'get_workspace_sandbox',
        'workspace.sandbox.update': 'set_workspace_sandbox',
        'workspace.sandbox.check': 'check_workspace_sandbox',
        'workspace.sandbox.test': 'test_workspace_sandbox',
        'system.info': 'get_system_info',
        'agent.list': 'list_processors',
        'agent.get': 'get_processor',
        'agent.create': 'create_processor',
        'agent.update': 'update_processor',
        'agent.delete': 'delete_processor',
        'agent.metadata': 'get_processor_metadata',
        'agent.runs.list': 'list_processor_runs',
        'agent.runs.events': 'get_processor_run_events',
        'agent.debug': 'debug_agent',
        'bot.list': 'list_bots',
        'bot.get': 'get_bot',
        'bot.create': 'create_bot',
        'bot.update': 'update_bot',
        'bot.delete': 'delete_bot',
        'bot.platform_commands.sync': 'sync_bot_platform_commands',
        'bot.plugin.registrations.list': 'list_bot_plugin_registrations',
        'bot.routes.status': 'list_bot_event_route_statuses',
        'bot.upgrade.checks': 'list_message_upgrade_checks',
        'bot.group_filter.preview': 'preview_bot_group_filter_migration',
        'bot.group_filter.apply': 'apply_bot_group_filter_migration',
        'knowledge.base.list': 'list_knowledge_bases',
        'knowledge.base.get': 'get_knowledge_base',
        'knowledge.base.retrieve': 'retrieve_knowledge_base',
        'knowledge.file.list': 'list_knowledge_files',
        'knowledge.document.get': 'get_knowledge_document',
        'knowledge.document.create': 'create_knowledge_document',
        'knowledge.document.edit': 'edit_knowledge_document',
        'knowledge.document.versions': 'list_knowledge_document_versions',
        'knowledge.document.version': 'get_knowledge_document_version',
        'knowledge.file.store_artifact': 'add_knowledge_file_artifact',
        'knowledge.engine.list': 'list_knowledge_engines',
        'knowledge.engine.creation_schema': 'get_knowledge_creation_schema',
        'knowledge.engine.retrieval_schema': 'get_knowledge_retrieval_schema',
        'knowledge.parser.list': 'list_knowledge_parsers',
        'mcp.server.list': 'list_mcp_servers',
        'plugin.list': 'list_plugins',
        'plugin.commands.list': 'list_plugin_commands',
        'model.llm.list': 'list_llm_models',
        'model.llm.get': 'get_llm_model',
        'model.llm.starred.get': 'get_starred_model',
        'model.llm.starred.set': 'set_starred_model',
        'model.llm.default.get': 'get_default_model',
        'model.embedding.list': 'list_embedding_models',
        'model.asr.list': 'list_asr_models',
        'model.tts.list': 'list_tts_models',
        'provider.list': 'list_model_providers',
        'skill.list': 'list_skills',
        'skill.get': 'get_skill',
        'monitoring.executions': 'get_monitoring_executions',
        'monitoring.execution.detail': 'get_monitoring_execution_detail',
        'monitoring.inflight': 'get_inflight_executions',
        'monitoring.messages': 'get_monitoring_messages',
        'monitoring.llm_calls': 'get_monitoring_llm_calls',
        'monitoring.tool_calls': 'get_monitoring_tool_calls',
        'monitoring.embedding_calls': 'get_monitoring_embedding_calls',
        'monitoring.sessions': 'get_monitoring_sessions',
        'monitoring.session_candidates': 'get_monitoring_session_candidates',
        'monitoring.errors': 'get_monitoring_errors',
        'monitoring.message.detail': 'get_monitoring_message_detail',
        'monitoring.session.analysis': 'get_monitoring_session_analysis',
        'monitoring.session.reset': 'reset_session_context',
        'pipeline.list': 'list_pipelines',
        'pipeline.get': 'get_pipeline',
        'pipeline.create': 'create_pipeline',
        'pipeline.update': 'update_pipeline',
        'pipeline.delete': 'delete_pipeline',
        'pipeline.extensions.get': 'get_pipeline_extensions',
        'pipeline.extensions.update': 'update_pipeline_extensions',
        'pipeline.run': 'run_pipeline',
        'workflow.list': 'list_workflows',
        'workflow.get': 'get_workflow',
        'workflow.options': 'get_workflow_options',
        'workflow.create': 'create_workflow',
        'workflow.update': 'update_workflow',
        'workflow.test': 'test_workflow',
        'workflow.copy': 'copy_workflow',
        'workflow.delete': 'delete_workflow',
        'workflow.execution.list': 'list_workflow_runs',
        'workflow.execution.get': 'get_workflow_run',
        'workflow.version.list': 'list_workflow_versions',
        'workflow.version.get': 'get_workflow_version',
        'workflow.version.restore': 'restore_workflow_version',
        'workflow.table.list': 'list_workflow_data_tables',
        'workflow.table.get': 'get_workflow_data_table',
        'workflow.table.create': 'create_workflow_data_table',
        'workflow.table.update': 'update_workflow_data_table',
        'workflow.table.delete': 'delete_workflow_data_table',
        'workflow.table.row.list': 'list_workflow_data_table_rows',
        'workflow.table.row.add': 'add_workflow_data_table_row',
        'workflow.table.row.update': 'update_workflow_data_table_rows',
        'workflow.table.row.delete': 'delete_workflow_data_table_rows',
        'box.status': 'get_sandbox_status',
        'box.sessions.list': 'list_sandbox_sessions',
        'box.errors.list': 'list_sandbox_errors',
        'platform.setup.slack.start': 'start_slack_setup',
        'platform.setup.slack.status': 'get_slack_setup_status',
        'platform.setup.slack.cancel': 'cancel_slack_setup',
        'schedule.list': 'list_schedules',
        'schedule.get': 'get_schedule',
        'schedule.preview': 'preview_schedule',
        'schedule.create': 'create_schedule',
        'schedule.update': 'update_schedule',
        'schedule.pause': 'pause_schedule',
        'schedule.resume': 'resume_schedule',
        'schedule.archive': 'archive_schedule',
        'schedule.delete': 'delete_schedule',
        'schedule.trigger': 'trigger_schedule',
        'schedule.runs': 'list_schedule_runs',
        'schedule.run_cancel': 'cancel_schedule_run',
        'schedule.reminder.list': 'list_reminders',
        'schedule.reminder.cancel': 'cancel_reminder',
    }.items()
)


def _tool_signature(input_type: type[BaseModel]) -> inspect.Signature:
    parameters = []
    for name, field in input_type.model_fields.items():
        if name in _MCP_HIDDEN_FIELDS:
            continue
        annotation = _field_annotation(field)
        if field.is_required():
            default = inspect.Parameter.empty
        elif field.default_factory is not None:
            default = _MCP_DEFAULT_FACTORY_SENTINEL
        else:
            default = field.default
        parameters.append(
            inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation, default=default)
        )
    return inspect.Signature(parameters, return_annotation=str)


def _field_annotation(field):
    metadata = copy.copy(field)
    metadata.default = PydanticUndefined
    metadata.default_factory = None
    return typing.Annotated[field.annotation, metadata]


def _dump(value: typing.Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _operation_function(server, exposure: MCPExposure, spec: Operation):
    factory_fields = frozenset(
        name for name, field in spec.input_type.model_fields.items() if field.default_factory is not None
    )

    async def invoke(**kwargs):
        if _MCP_HIDDEN_FIELDS.intersection(kwargs):
            raise ToolError('MCP cannot set hidden operation fields.')
        kwargs = {
            name: value
            for name, value in kwargs.items()
            if name not in factory_fields or value is not _MCP_DEFAULT_FACTORY_SENTINEL
        }
        result = await server.execute_operation(exposure.operation_id, kwargs)
        return _dump(result)

    invoke.__name__ = exposure.tool_name
    invoke.__qualname__ = exposure.tool_name
    invoke.__signature__ = _tool_signature(spec.input_type)
    invoke.__annotations__ = {
        **{
            name: _field_annotation(field)
            for name, field in spec.input_type.model_fields.items()
            if name not in _MCP_HIDDEN_FIELDS
        },
        'return': str,
    }
    return invoke


def register_operation_tools(server) -> None:
    """Register the allowlisted operations using their Pydantic contracts."""

    for exposure in MCP_EXPOSURES:
        spec = server.application_api.operation(exposure.operation_id)
        doc = get_operation_doc(exposure.operation_id, side_effect=spec.side_effect)
        description = exposure.description or doc.description or doc.summary
        server.tool(name=exposure.tool_name, description=description)(_operation_function(server, exposure, spec))


async def execute_artifact_adapter(server, operation_id: str, payload: dict):
    """Keep only MCP-specific binary/base64 conversions at this boundary."""

    if operation_id == 'artifact.create':
        encoded = payload.pop('content_base64')
        if len(encoded) > 4 * ((MAX_ARTIFACT_BYTES + 2) // 3):
            raise ToolError('Artifact exceeds the size limit.')
        try:
            payload['content'] = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ToolError('Invalid base64 file content') from exc
    result = await server.execute_operation(operation_id, payload)
    if operation_id != 'artifact.read_content':
        return result
    blocks = []
    for element in result:
        if element['type'] == 'text':
            blocks.append(mcp_types.TextContent(type='text', text=element['text']))
            continue
        data_url = element.get('image_base64') or element['file_base64']
        header, blob = data_url.split(';base64,', 1)
        mime = header[5:]
        if element['type'] == 'image_base64':
            blocks.append(mcp_types.ImageContent(type='image', data=blob, mimeType=mime))
        else:
            blocks.append(
                mcp_types.EmbeddedResource(
                    type='resource',
                    resource=mcp_types.BlobResourceContents(
                        uri=f'artifact://{payload["artifact_id"]}', blob=blob, mimeType=mime
                    ),
                )
            )
    return mcp_types.CallToolResult(content=blocks)
