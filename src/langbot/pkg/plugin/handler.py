from __future__ import annotations

from contextlib import aclosing

import asyncio
import inspect
import typing
from typing import Any, Union
import base64
import contextlib
import contextvars
import copy
import uuid
from dataclasses import dataclass

import pydantic
import sqlalchemy
from langbot_plugin.box.errors import BoxValidationError

from ..persistence.dialect import upsert_insert

from langbot_plugin.runtime.io import handler
from langbot_plugin.runtime.io.connection import Connection
from langbot_plugin.entities.io.context import (
    ActionContext,
    ApplyPluginInstallationRequest,
    InstallationBinding,
    PluginExecutionMode,
    PluginInstallationDesiredState,
    PluginWorkerPolicy,
    ReconcilePluginInstallationsRequest,
    RemovePluginInstallationRequest,
    RuntimeConfig,
    RuntimeIdentity,
)
from langbot_plugin.entities.io.actions.enums import (
    CommonAction,
    RuntimeToLangBotAction,
    LangBotToRuntimeAction,
    PluginToRuntimeAction,
)
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import langbot_plugin.api.entities.builtin.provider.message as provider_message
import langbot_plugin.api.entities.builtin.resource.tool as resource_tool
import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query

from ..api.http.context import ExecutionContext
from ..telemetry import features as telemetry_features
from ..entity.persistence import plugin as persistence_plugin
from ..entity.persistence import bstorage as persistence_bstorage
from ..provider.modelmgr import requester as model_requester
from ..entity.persistence import bot as persistence_bot
from ..entity.persistence import model as persistence_model

from ..core import app
from ..utils import constants
from ..agent.runner.session_registry import get_session_registry
from ..provider.modelmgr.reasoning import model_with_reasoning_level
from ..agent.runner.config_resolver import RunnerConfigResolver
from ..agent.runner import config_schema
from ..agent.runner.platform_tools import execute_platform_tool, get_platform_tool_detail, resolve_platform_api_call
from ..pipeline.pool import get_query_execution_context


from . import agent_pull_actions, runner_actions, agent_state_actions
from .agent_run_support import (
    _validate_agent_run_session,
)


class _RuntimeActionName:
    def __init__(self, value: str):
        self.value = value


def _plugin_runtime_action(name: str, value: str) -> Any:
    return getattr(PluginToRuntimeAction, name, _RuntimeActionName(value))


_HOST_RESERVED_QUERY_VAR_PREFIXES = (
    '_host_',
    '_pipeline_bound_',
    '_pipeline_mcp_',
    '_monitoring_',
    '_sandbox_',
    '_authorized',
    '_permission',
)
_HOST_RESERVED_QUERY_VAR_KEYS = frozenset(
    {
        '_activated_skills',
        '_bot_command_settings',
        '_fallback_model_uuids',
        '_routed_by_rule',
        '_message_route_id',
    }
)


def _is_host_reserved_query_var(key: str) -> bool:
    """Return whether a Query variable controls Host authorization or runtime state."""
    return key in _HOST_RESERVED_QUERY_VAR_KEYS or key.startswith(_HOST_RESERVED_QUERY_VAR_PREFIXES)


_DEFAULT_BINARY_STORAGE_VALUE_BYTES = 10 * 1024 * 1024
_HARD_MAX_BINARY_STORAGE_VALUE_BYTES = 64 * 1024 * 1024


def _binary_storage_value_limit(ap: Any) -> int:
    configured = (
        ap.instance_config.data.get('plugin', {})
        .get('binary_storage', {})
        .get('max_value_bytes', _DEFAULT_BINARY_STORAGE_VALUE_BYTES)
    )
    try:
        configured = int(configured)
    except (TypeError, ValueError):
        configured = _DEFAULT_BINARY_STORAGE_VALUE_BYTES
    if configured < 0:
        configured = _DEFAULT_BINARY_STORAGE_VALUE_BYTES
    return min(configured, _HARD_MAX_BINARY_STORAGE_VALUE_BYTES)


class _RawAction:
    def __init__(self, value: str):
        self.value = value


def _langbot_to_runtime_action(enum_name: str, fallback_value: str) -> Any:
    return getattr(LangBotToRuntimeAction, enum_name, _RawAction(fallback_value))


def _serialize_plugin_api_result(value: Any) -> Any:
    if isinstance(value, pydantic.BaseModel):
        return value.model_dump(mode='json', serialize_as_any=True, exclude={'source_platform_object'})
    if isinstance(value, list):
        return [_serialize_plugin_api_result(item) for item in value]
    if isinstance(value, tuple):
        return [_serialize_plugin_api_result(item) for item in value]
    if isinstance(value, dict):
        return {key: _serialize_plugin_api_result(item) for key, item in value.items()}
    if isinstance(value, bytes):
        return base64.b64encode(value).decode('utf-8')
    return value


def _make_rag_error_response(error: Exception, error_type: str, **extra_context) -> handler.ActionResponse:
    """Create a clean error response for RAG operations.

    Args:
        error: The caught exception.
        error_type: A category string like 'EmbeddingError', 'VectorStoreError'.
        **extra_context: Additional context fields for the error message.
    """
    context_parts = [f'{k}={v}' for k, v in extra_context.items()]
    context_str = f' [{", ".join(context_parts)}]' if context_parts else ''
    message = f'[{error_type}/{type(error).__name__}]{context_str} {str(error)}'
    return handler.ActionResponse.error(message=message)


def _pop_query_llm_usage(query: Any) -> dict[str, Any] | None:
    """Read provider usage stashed on a query by RuntimeProvider."""
    if query is None or not getattr(query, 'variables', None):
        return None
    usage = query.variables.pop(model_requester.LLM_USAGE_QUERY_VARIABLE, None)
    if usage is None:
        return None
    if isinstance(usage, dict):
        return dict(usage)
    return None


def _normalize_uuid_list(values: Any) -> list[str]:
    """Normalize a user/config supplied UUID list while preserving order."""
    if not isinstance(values, list):
        return []
    return list(
        dict.fromkeys(value for value in values if isinstance(value, str) and value not in config_schema.NONE_SENTINELS)
    )


async def _get_pipeline_knowledge_base_uuids(ap: app.Application, query: Any) -> list[str]:
    """Resolve pipeline-scoped KBs from preprocessed variables or runner schema."""
    variables = getattr(query, 'variables', {}) or {}
    if '_knowledge_base_uuids' in variables:
        return _normalize_uuid_list(variables.get('_knowledge_base_uuids'))

    pipeline_config = getattr(query, 'pipeline_config', None)
    if not pipeline_config:
        return []

    runner_id = RunnerConfigResolver.resolve_runner_id(pipeline_config)
    if not runner_id:
        return []

    runner_config = RunnerConfigResolver.resolve_runner_config(pipeline_config, runner_id)
    registry = getattr(ap, 'runner_registry', None)
    if registry is None:
        return []

    bound_plugins = variables.get('_pipeline_bound_plugins')
    try:
        descriptor = await registry.get(
            get_query_execution_context(query),
            runner_id,
            bound_plugins,
        )
    except Exception as e:
        ap.logger.warning(f'Failed to load Runner descriptor for knowledge-base scope: {e}')
        return []

    return config_schema.extract_knowledge_base_uuids(descriptor, runner_config)


async def _validate_run_authorization(
    run_id: str,
    resource_type: str,
    resource_id: str,
    ap: app.Application,
    caller_plugin_identity: str | None = None,
    operation: str | None = None,
    workspace_uuid: str | None = None,
) -> Union[tuple[None, handler.ActionResponse], tuple[Any, None]]:
    """Validate run_id authorization for a resource access.

    Common validation logic for INVOKE_LLM, INVOKE_LLM_STREAM, CALL_TOOL,
    RETRIEVE_KNOWLEDGE_BASE, RETRIEVE_KNOWLEDGE, and storage actions.

    Args:
        run_id: The run_id to validate.
        resource_type: Resource type ('model', 'tool', 'knowledge_base', 'storage').
        resource_id: Resource identifier (model_uuid, tool_name, kb_id, 'plugin'/'workspace').
        ap: Application instance for logging.
        caller_plugin_identity: Plugin identity (author/name) of the caller.
            Required when the run session is bound to a plugin identity.
        operation: Optional resource operation required by the runtime action.

    Returns:
        Tuple of (session, None) if validation passes.
        Tuple of (None, error_response) if validation fails.
    """
    session_registry = get_session_registry()
    session = await session_registry.get(run_id)
    if not session:
        ap.logger.warning(f'{resource_type.upper()}: run_id {run_id} not found in session registry')
        return None, handler.ActionResponse.error(
            message=f'Run session {run_id} not found or expired',
        )

    session_plugin_identity = session.get('plugin_identity')
    if not isinstance(session_plugin_identity, str) or not session_plugin_identity.strip():
        ap.logger.warning(f'{resource_type.upper()}: run_id {run_id} has no plugin_identity')
        return None, handler.ActionResponse.error(
            message=f'Run session {run_id} has no plugin_identity',
        )
    if not caller_plugin_identity:
        return None, handler.ActionResponse.error(
            message=f'caller_plugin_identity is required for run_id {run_id}',
        )
    if caller_plugin_identity != session_plugin_identity:
        ap.logger.warning(
            f'{resource_type.upper()}: caller_plugin_identity {caller_plugin_identity} '
            f'does not match session plugin_identity {session_plugin_identity}'
        )
        return None, handler.ActionResponse.error(
            message=f'Plugin identity mismatch: caller {caller_plugin_identity} is not authorized for run_id {run_id}',
        )

    if workspace_uuid is not None and session['authorization'].get('workspace_id') not in (None, workspace_uuid):
        return None, handler.ActionResponse.error(message='Run session belongs to another Workspace')

    if not session_registry.is_resource_allowed(session, resource_type, resource_id, operation):
        ap.logger.warning(
            f'{resource_type.upper()}: {resource_id} operation {operation or "*"} not allowed for run_id {run_id}'
        )
        operation_suffix = f' for operation {operation}' if operation else ''
        return None, handler.ActionResponse.error(
            message=f'{resource_type} {resource_id} is not authorized{operation_suffix} for this agent run',
        )

    return session, None


def _validate_frozen_tool_source_identity(
    session: Any,
    tool_name: str,
    ap: app.Application,
) -> Union[tuple[None, handler.ActionResponse], tuple[dict[str, str | None], None]]:
    """Resolve the exact Host tool implementation frozen for this run."""
    authorization = session.get('authorization')
    resources = authorization.get('resources') if isinstance(authorization, dict) else None
    tools = resources.get('tools') if isinstance(resources, dict) else None
    matching_tools = (
        [tool for tool in tools if isinstance(tool, dict) and tool.get('tool_name') == tool_name]
        if isinstance(tools, list)
        else []
    )

    source_ref: dict[str, str | None] | None = None
    if len(matching_tools) == 1:
        tool = matching_tools[0]
        source = tool.get('source')
        source_id = tool.get('source_id')
        has_complete_shape = (
            'source' in tool
            and 'source_id' in tool
            and isinstance(source, str)
            and bool(source)
            and source == source.strip()
            and (
                source_id is None or (isinstance(source_id, str) and bool(source_id) and source_id == source_id.strip())
            )
        )
        if has_complete_shape:
            if source in {'builtin', 'native', 'skill'} and source_id is None:
                source_ref = {'source': source, 'source_id': None}
            elif source == 'plugin' and isinstance(source_id, str):
                source_ref = {'source': source, 'source_id': source_id}
            elif source == 'mcp':
                from ..provider.tools.loaders.mcp import MCP_TOOL_LIST_RESOURCES, MCP_TOOL_READ_RESOURCE

                if isinstance(source_id, str) or tool_name in {
                    MCP_TOOL_LIST_RESOURCES,
                    MCP_TOOL_READ_RESOURCE,
                }:
                    source_ref = {'source': source, 'source_id': source_id}
            elif source == 'platform' and source_id == tool_name:
                source_ref = {'source': source, 'source_id': source_id}

    if source_ref is not None:
        return source_ref, None

    run_id = session.get('run_id')
    ap.logger.warning(f'TOOL: {tool_name} has an invalid frozen source identity for run_id {run_id}')
    return None, handler.ActionResponse.error(
        message=f'Tool {tool_name} has an invalid frozen source identity for this agent run',
    )


def _get_cached_query(
    ap: app.Application,
    workspace_uuid: str,
    query_id: int | str | None,
) -> Any | None:
    """Return a cached Query for query-based runtime actions when available."""
    if query_id is None:
        return None

    try:
        if isinstance(query_id, str):
            return ap.query_pool.cached_queries.get((workspace_uuid, query_id))
        query_uuid = ap.query_pool.legacy_query_index.get((workspace_uuid, query_id))
        if query_uuid is None:
            return None
        return ap.query_pool.cached_queries.get((workspace_uuid, query_uuid))
    except Exception:
        return None


def _resolve_action_query(
    data: dict[str, Any],
    session: Any | None,
    ap: app.Application,
    action_context: ActionContext,
) -> Any | None:
    """Resolve the current Query from internal run state or query-based action payload."""
    if session is not None:
        execution_query = session.get('execution_query')
        if execution_query is not None:
            _bind_action_query_context(execution_query, action_context)
            object.__setattr__(execution_query, '_agent_run_session', session)
            return execution_query

    query_id = None
    if session:
        query_id = session.get('query_id')
    if query_id is None:
        query_id = data.get('query_id')
    query = _get_cached_query(ap, action_context.workspace_uuid, query_id)
    if query is not None and session is not None:
        object.__setattr__(query, '_agent_run_session', session)
    if query is not None:
        _bind_action_query_context(query, action_context)
    return query


def _bind_action_query_context(
    query: Any,
    action_context: ActionContext,
) -> None:
    """Bind a trusted Runtime scope without allowing a cached Query to switch tenants."""

    attached = getattr(query, '_execution_context', None)
    if isinstance(attached, ExecutionContext):
        expected = (
            action_context.instance_uuid,
            action_context.workspace_uuid,
            action_context.placement_generation,
        )
        actual = (
            attached.instance_uuid,
            attached.workspace_uuid,
            attached.placement_generation,
        )
        if actual != expected:
            raise ValueError('Runtime action Query does not belong to the trusted Workspace')
        return

    execution_context = ExecutionContext(
        instance_uuid=action_context.instance_uuid,
        workspace_uuid=action_context.workspace_uuid,
        placement_generation=action_context.placement_generation,
        bot_uuid=getattr(query, 'bot_uuid', None),
        pipeline_uuid=getattr(query, 'pipeline_uuid', None),
        query_uuid=getattr(query, 'query_uuid', None),
    )
    object.__setattr__(query, '_execution_context', execution_context)
    for field_name in ('instance_uuid', 'workspace_uuid', 'placement_generation'):
        object.__setattr__(query, field_name, getattr(execution_context, field_name))


def _build_plugin_action_query(
    action_context: ActionContext,
    plugin_identity: _PluginInstallationIdentity | None = None,
) -> pipeline_query.Query:
    """Create a scoped Query for plugin actions that did not originate in a pipeline."""

    query_uuid = str(uuid.uuid4())
    execution_context = ExecutionContext(
        instance_uuid=action_context.instance_uuid,
        workspace_uuid=action_context.workspace_uuid,
        placement_generation=action_context.placement_generation,
        query_uuid=query_uuid,
    )
    query = pipeline_query.Query.model_construct(
        instance_uuid=execution_context.instance_uuid,
        workspace_uuid=execution_context.workspace_uuid,
        placement_generation=execution_context.placement_generation,
        query_id=-1,
        query_uuid=query_uuid,
        bot_uuid=None,
        pipeline_uuid=None,
        variables=_plugin_monitoring_variables(plugin_identity),
        resp_messages=[],
        resp_message_chain=None,
    )
    object.__setattr__(query, '_execution_context', execution_context)
    return query


def _plugin_handler_ref(plugin_identity: _PluginInstallationIdentity | None) -> str:
    from ..pipeline.monitoring_helper import UNKNOWN_PLUGIN_HANDLER, plugin_handler

    if plugin_identity is None:
        return UNKNOWN_PLUGIN_HANDLER
    return plugin_handler(plugin_identity.plugin_author, plugin_identity.plugin_name)


def _plugin_monitoring_variables(
    plugin_identity: _PluginInstallationIdentity | None,
) -> dict[str, Any]:
    """Monitoring labels for a Host-built Query owned by one plugin installation."""
    if plugin_identity is None:
        return {}
    from ..pipeline.monitoring_helper import PLUGIN_ATTRIBUTION_VAR

    plugin_ref = f'{plugin_identity.plugin_author}/{plugin_identity.plugin_name}'
    return {
        PLUGIN_ATTRIBUTION_VAR: plugin_ref,
        '_monitoring_bot_name': 'Plugin',
        '_monitoring_pipeline_name': f'plugin:{plugin_ref}',
    }


def _resolve_remove_think(data: dict[str, Any], query: Any | None) -> bool:
    """Resolve remove-think using explicit action override, then pipeline config."""
    if 'remove_think' in data:
        return bool(data.get('remove_think'))

    if query and getattr(query, 'pipeline_config', None):
        return bool(query.pipeline_config.get('output', {}).get('misc', {}).get('remove-think', False))

    return False


def _merge_model_extra_args(model: Any, call_extra_args: Any, *, llm_policy: bool = False) -> dict[str, Any]:
    """Merge persisted model extra_args with action-level overrides."""
    merged: dict[str, Any] = {}

    model_extra_args = getattr(getattr(model, 'model_entity', None), 'extra_args', None)
    if isinstance(model_extra_args, dict):
        merged.update(model_extra_args)
    if llm_policy:
        # RuntimeProvider resolves model and call policy layers independently.
        # Flattening them here makes a model request_policy.retries override a
        # caller's legacy num_retries=0 (and similarly hides timeout overrides).
        for key in ('request_policy', 'num_retries', 'max_retries', 'timeout'):
            merged.pop(key, None)
    if isinstance(call_extra_args, dict):
        merged.update(call_extra_args)

    return merged


@dataclass(frozen=True, slots=True)
class _PluginInstallationIdentity:
    workspace_uuid: str
    plugin_author: str
    plugin_name: str
    installation_uuid: str
    runtime_revision: int
    artifact_digest: str


_UNTRUSTED_SCOPE_FIELDS = frozenset(
    {
        'context',
        'action_context',
        'instance_uuid',
        'workspace_uuid',
        'placement_generation',
        'installation_uuid',
        'runtime_revision',
        'artifact_digest',
        '_permission_tool_source',
    }
)

# Protocol actions that carry no plugin capability. Stream acknowledgements and
# cancellations are bound by the SDK to the caller's own in-flight action, so
# the installation grants of the original action already apply.
_RUNTIME_SCOPED_ACTIONS = frozenset(
    {
        CommonAction.FILE_CHUNK.value,
        CommonAction.STREAM_ACK.value,
        CommonAction.CANCEL_ACTION.value,
        RuntimeToLangBotAction.INITIALIZE_PLUGIN_SETTINGS.value,
        RuntimeToLangBotAction.GET_PLUGIN_SETTINGS.value,
    }
)
_OUTBOUND_INSTALLATION_CONTEXT_UNSET = object()


class RuntimeConnectionHandler(handler.Handler):
    """Runtime connection handler"""

    ap: app.Application

    def validate_inbound_action_context(
        self,
        action: str,
        action_context: ActionContext | None,
    ) -> ActionContext | None:
        """Require a complete installation tuple on every tenant action."""

        if action == CommonAction.PING.value:
            if action_context is not None:
                raise ValueError('PING does not accept an installation binding')
            return None
        if isinstance(action_context, InstallationBinding):
            return action_context
        if self._allow_legacy_oss_context(action, action_context):
            return action_context
        raise ValueError(f'{action} requires a complete InstallationBinding context')

    def _allow_legacy_oss_context(self, action: str, action_context: ActionContext | None) -> bool:
        """Keep pre-v4 local plugins usable without weakening shared Runtime."""

        if not (
            getattr(getattr(self.ap, 'deployment', None), 'mode', 'oss') == 'oss'
            and isinstance(action_context, ActionContext)
            and not isinstance(action_context, InstallationBinding)
        ):
            return False
        if action in {
            RuntimeToLangBotAction.INITIALIZE_PLUGIN_SETTINGS.value,
            RuntimeToLangBotAction.GET_PLUGIN_SETTINGS.value,
            CommonAction.FILE_CHUNK.value,
        }:
            return True
        # Pre-v4 OSS workers receive this capability from Core's settings
        # response, but their pinned SDK cannot carry revision/digest fields.
        # Shared Runtime never enters this compatibility branch.
        return bool(action_context.installation_uuid)

    def _require_runtime_action_context(self) -> ActionContext:
        action_context = self.current_action_context
        if action_context is None:
            raise ValueError('Plugin Runtime action is missing a trusted Workspace context')
        return action_context

    async def _resolve_installation_identity(
        self,
        action_context: InstallationBinding,
    ) -> _PluginInstallationIdentity:
        cached = self._installation_bindings.get(action_context.installation_uuid)
        if cached is not None:
            cached_binding, identity = cached
            if cached_binding != action_context:
                raise ValueError('Plugin installation revision or artifact is stale')
            return identity

        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(
                persistence_plugin.PluginSetting.plugin_author,
                persistence_plugin.PluginSetting.plugin_name,
                persistence_plugin.PluginSetting.installation_uuid,
                persistence_plugin.PluginSetting.runtime_revision,
                persistence_plugin.PluginSetting.artifact_digest,
            )
            .where(persistence_plugin.PluginSetting.workspace_uuid == action_context.workspace_uuid)
            .where(persistence_plugin.PluginSetting.installation_uuid == action_context.installation_uuid)
        )
        setting = result.first()
        if setting is None:
            raise ValueError('Plugin installation is not registered in this Workspace')
        if (
            setting.runtime_revision != action_context.runtime_revision
            or setting.artifact_digest != action_context.artifact_digest
        ):
            raise ValueError('Plugin installation revision or artifact is stale')
        identity = _PluginInstallationIdentity(
            workspace_uuid=action_context.workspace_uuid,
            plugin_author=setting.plugin_author,
            plugin_name=setting.plugin_name,
            installation_uuid=setting.installation_uuid,
            runtime_revision=setting.runtime_revision,
            artifact_digest=setting.artifact_digest,
        )
        self._installation_bindings[action_context.installation_uuid] = (action_context, identity)
        return identity

    async def _resolve_legacy_oss_installation_identity(
        self,
        action_context: ActionContext,
    ) -> _PluginInstallationIdentity:
        if not action_context.installation_uuid:
            raise ValueError('Legacy OSS plugin action is missing its installation capability')
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(
                persistence_plugin.PluginSetting.plugin_author,
                persistence_plugin.PluginSetting.plugin_name,
                persistence_plugin.PluginSetting.installation_uuid,
                persistence_plugin.PluginSetting.runtime_revision,
                persistence_plugin.PluginSetting.artifact_digest,
            )
            .where(persistence_plugin.PluginSetting.workspace_uuid == action_context.workspace_uuid)
            .where(persistence_plugin.PluginSetting.installation_uuid == action_context.installation_uuid)
        )
        setting = result.first()
        if setting is None:
            raise ValueError('Plugin installation is not registered in this Workspace')
        return _PluginInstallationIdentity(
            workspace_uuid=action_context.workspace_uuid,
            plugin_author=setting.plugin_author,
            plugin_name=setting.plugin_name,
            installation_uuid=setting.installation_uuid,
            runtime_revision=setting.runtime_revision,
            artifact_digest=setting.artifact_digest,
        )

    async def _require_plugin_action_context(
        self,
    ) -> tuple[ActionContext, _PluginInstallationIdentity]:
        action_context = self._require_runtime_action_context()
        if isinstance(action_context, InstallationBinding):
            identity = await self._resolve_installation_identity(action_context)
        elif self._allow_legacy_oss_context('plugin_action', action_context):
            identity = await self._resolve_legacy_oss_installation_identity(action_context)
        else:
            raise ValueError('Plugin action requires a complete InstallationBinding context')
        return action_context, identity

    async def _require_active_action_context(self, action_context: ActionContext) -> None:
        """Fence stale Runtime generations against Core's active projection."""

        workspace_service = getattr(self.ap, 'workspace_service', None)
        if workspace_service is None:
            raise ValueError('Workspace execution service is unavailable')
        binding = await workspace_service.get_execution_binding(
            action_context.workspace_uuid,
            expected_generation=action_context.placement_generation,
        )
        if (
            binding.instance_uuid != action_context.instance_uuid
            or binding.workspace_uuid != action_context.workspace_uuid
            or binding.placement_generation != action_context.placement_generation
        ):
            raise ValueError('Plugin Runtime action uses a stale Workspace execution binding')

    @contextlib.asynccontextmanager
    async def _tenant_action_scope(self, action_context: ActionContext):
        """Bind Runtime-origin work to the trusted Workspace database scope.

        Cloud persistence deliberately rejects unscoped access and PostgreSQL
        RLS reads the Workspace id from each short database transaction. The
        wire envelope is validated before this helper is entered, so plugin
        payload fields can never select the scope. A transaction-free boundary
        avoids reserving one pooled connection across provider and network waits.
        """
        persistence_mgr = getattr(self.ap, 'persistence_mgr', None)
        if persistence_mgr is None:
            yield
            return
        tenant_scope_descriptor = getattr(type(persistence_mgr), 'tenant_scope', None)
        if not callable(tenant_scope_descriptor):
            # Lightweight test doubles and older OSS persistence managers do
            # not expose the transaction-free scope API.
            yield
            return
        async with persistence_mgr.tenant_scope(action_context.workspace_uuid):
            yield

    def _secure_plugin_actions(self) -> None:
        """Wrap plugin-origin actions with installation validation and payload scrubbing."""
        from ..api.application.contracts import ApplicationAPIException
        from ..api.application.execution import EXECUTION_OPERATIONS, ExecutionAPI, ExecutionAPIContext

        if not hasattr(self, '_raw_actions'):
            self._raw_actions = {}
        if not hasattr(self, 'execution_api') or self.execution_api is None:
            self.execution_api = ExecutionAPI(self.ap, handler=self)
            if hasattr(self.ap, 'execution_api') and self.ap.execution_api is None:
                self.ap.execution_api = self.execution_api

        for action_name, action_handler in list(self.actions.items()):
            if getattr(action_handler, '_is_secured', False) is not True:
                self._raw_actions[action_name] = action_handler

        execution_ops = {op.action: op for op in EXECUTION_OPERATIONS}

        for action_name, action_handler in list(self.actions.items()):
            if action_name == CommonAction.PING.value:
                continue

            if action_name in execution_ops:
                operation = execution_ops[action_name]
                if operation.streaming:

                    async def secured_stream_action(
                        data: dict[str, Any],
                        *,
                        _action_name=action_name,
                        _operation=operation,
                    ):
                        action_context = self._require_runtime_action_context()
                        self.validate_inbound_action_context(_action_name, action_context)
                        if not isinstance(action_context, InstallationBinding):
                            if self._allow_legacy_oss_context(_action_name, action_context):
                                identity = await self._resolve_legacy_oss_installation_identity(action_context)
                                action_context = InstallationBinding(
                                    instance_uuid=action_context.instance_uuid,
                                    workspace_uuid=action_context.workspace_uuid,
                                    placement_generation=action_context.placement_generation,
                                    installation_uuid=action_context.installation_uuid,
                                    runtime_revision=identity.runtime_revision,
                                    artifact_digest=identity.artifact_digest,
                                )
                            else:
                                raise ValueError('Plugin action requires a complete InstallationBinding context')

                        exec_context = ExecutionAPIContext(
                            binding=action_context,
                            run_id=data.get('run_id'),
                            claimed_identity=data.get('caller_plugin_identity'),
                            from_handler=True,
                        )
                        payload = {
                            key: value
                            for key, value in data.items()
                            if key not in _UNTRUSTED_SCOPE_FIELDS and key not in ('run_id', 'caller_plugin_identity')
                        }
                        try:
                            async for chunk in self.execution_api.stream(
                                _operation.operation_id, exec_context, payload
                            ):
                                yield handler.ActionResponse.success(data=chunk)
                        except ApplicationAPIException as exc:
                            yield handler.ActionResponse.error(
                                message=exc.error.message, data={'code': exc.error.code, **(exc.error.details or {})}
                            )

                    secured_stream_action._is_secured = True
                    self.actions[action_name] = secured_stream_action
                    continue

                async def secured_action(
                    data: dict[str, Any],
                    *,
                    _action_name=action_name,
                    _operation=operation,
                ) -> handler.ActionResponse:
                    action_context = self._require_runtime_action_context()
                    self.validate_inbound_action_context(_action_name, action_context)
                    if not isinstance(action_context, InstallationBinding):
                        if self._allow_legacy_oss_context(_action_name, action_context):
                            identity = await self._resolve_legacy_oss_installation_identity(action_context)
                            action_context = InstallationBinding(
                                instance_uuid=action_context.instance_uuid,
                                workspace_uuid=action_context.workspace_uuid,
                                placement_generation=action_context.placement_generation,
                                installation_uuid=action_context.installation_uuid,
                                runtime_revision=identity.runtime_revision,
                                artifact_digest=identity.artifact_digest,
                            )
                        else:
                            raise ValueError('Plugin action requires a complete InstallationBinding context')

                    exec_context = ExecutionAPIContext(
                        binding=action_context,
                        run_id=data.get('run_id'),
                        claimed_identity=data.get('caller_plugin_identity'),
                        from_handler=True,
                    )
                    payload = {
                        key: value
                        for key, value in data.items()
                        if key not in _UNTRUSTED_SCOPE_FIELDS and key not in ('run_id', 'caller_plugin_identity')
                    }
                    try:
                        result = await self.execution_api.invoke(_operation.operation_id, exec_context, payload)
                        return handler.ActionResponse.success(data=result)
                    except ApplicationAPIException as exc:
                        return handler.ActionResponse.error(
                            message=exc.error.message, data={'code': exc.error.code, **(exc.error.details or {})}
                        )

                secured_action._is_secured = True
                self.actions[action_name] = secured_action
                continue

            runtime_scoped = action_name in _RUNTIME_SCOPED_ACTIONS
            raw_handler = self._raw_actions.get(action_name, action_handler)
            if inspect.isasyncgenfunction(raw_handler):

                async def secured_internal_stream_action(
                    data: dict[str, Any],
                    *,
                    _action_handler=raw_handler,
                    _runtime_scoped=runtime_scoped,
                    _action_name=action_name,
                ):
                    action_context = self._require_runtime_action_context()
                    async with self._tenant_action_scope(action_context):
                        trusted_plugin_identity = None
                        if not _runtime_scoped:
                            action_context, identity = await self._require_plugin_action_context()
                            trusted_plugin_identity = f'{identity.plugin_author}/{identity.plugin_name}'
                        await self._require_active_action_context(action_context)
                        safe_data = {key: value for key, value in data.items() if key not in _UNTRUSTED_SCOPE_FIELDS}
                        claimed_identity = safe_data.get('caller_plugin_identity')
                        if trusted_plugin_identity is not None and claimed_identity not in {
                            None,
                            trusted_plugin_identity,
                        }:
                            yield handler.ActionResponse.error(
                                message='Caller plugin identity does not match the installation binding'
                            )
                            return
                        if trusted_plugin_identity is not None:
                            safe_data['caller_plugin_identity'] = trusted_plugin_identity
                        if not _runtime_scoped:
                            from ..api.application.plugin_permissions import authorize_action
                            from ..api.application.plugin_audit import audit_action

                            try:
                                async with audit_action(self.ap, action_context, _action_name) as audit:
                                    await authorize_action(self.ap, action_context, _action_name, safe_data)
                                    async with contextlib.aclosing(_action_handler(safe_data)) as responses:
                                        async for response in responses:
                                            audit.observe(response)
                                            yield response
                            except ApplicationAPIException as exc:
                                yield handler.ActionResponse.error(
                                    message=exc.error.message,
                                    data={'code': exc.error.code, **(exc.error.details or {})},
                                )
                            return
                        async with contextlib.aclosing(_action_handler(safe_data)) as responses:
                            async for response in responses:
                                yield response

                secured_internal_stream_action._is_secured = True
                self.actions[action_name] = secured_internal_stream_action
                continue

            async def secured_internal_action(
                data: dict[str, Any],
                *,
                _action_handler=raw_handler,
                _runtime_scoped=runtime_scoped,
                _action_name=action_name,
            ) -> handler.ActionResponse:
                action_context = self._require_runtime_action_context()
                async with self._tenant_action_scope(action_context):
                    trusted_plugin_identity = None
                    if not _runtime_scoped:
                        action_context, identity = await self._require_plugin_action_context()
                        trusted_plugin_identity = f'{identity.plugin_author}/{identity.plugin_name}'
                    await self._require_active_action_context(action_context)
                    safe_data = {key: value for key, value in data.items() if key not in _UNTRUSTED_SCOPE_FIELDS}
                    claimed_identity = safe_data.get('caller_plugin_identity')
                    if trusted_plugin_identity is not None and claimed_identity not in {None, trusted_plugin_identity}:
                        return handler.ActionResponse.error(
                            message='Caller plugin identity does not match the installation binding'
                        )
                    if trusted_plugin_identity is not None:
                        safe_data['caller_plugin_identity'] = trusted_plugin_identity
                    if not _runtime_scoped:
                        from ..api.application.plugin_permissions import authorize_action
                        from ..api.application.plugin_audit import audit_action

                        try:
                            async with audit_action(
                                self.ap,
                                action_context,
                                _action_name,
                                side_effect=_action_name.startswith(('set_', 'delete_')),
                            ) as audit:
                                await authorize_action(self.ap, action_context, _action_name, safe_data)
                                response = _action_handler(safe_data)
                                if inspect.isawaitable(response):
                                    response = await response
                                audit.observe(response)
                                return response
                        except ApplicationAPIException as exc:
                            return handler.ActionResponse.error(
                                message=exc.error.message, data={'code': exc.error.code, **(exc.error.details or {})}
                            )
                    response = _action_handler(safe_data)
                    if inspect.isawaitable(response):
                        response = await response
                    return response

            secured_internal_action._is_secured = True
            self.actions[action_name] = secured_internal_action

    async def _get_plugin_setting(
        self,
        action_context: ActionContext,
        identity: _PluginInstallationIdentity,
    ):
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_plugin.PluginSetting)
            .where(persistence_plugin.PluginSetting.workspace_uuid == action_context.workspace_uuid)
            .where(persistence_plugin.PluginSetting.plugin_author == identity.plugin_author)
            .where(persistence_plugin.PluginSetting.plugin_name == identity.plugin_name)
        )
        setting = result.first()
        if setting is None:
            raise ValueError('Plugin installation setting was not found')
        return setting

    async def _get_plugin_setting_by_name(
        self,
        action_context: ActionContext,
        plugin_author: str,
        plugin_name: str,
    ):
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_plugin.PluginSetting)
            .where(persistence_plugin.PluginSetting.workspace_uuid == action_context.workspace_uuid)
            .where(persistence_plugin.PluginSetting.plugin_author == plugin_author)
            .where(persistence_plugin.PluginSetting.plugin_name == plugin_name)
        )
        return result.first()

    @staticmethod
    def _require_setting_binding(setting, action_context: InstallationBinding) -> None:
        if setting is None:
            raise ValueError('Plugin installation setting was not found')
        if (
            setting.installation_uuid != action_context.installation_uuid
            or setting.runtime_revision != action_context.runtime_revision
            or setting.artifact_digest != action_context.artifact_digest
        ):
            raise ValueError('Plugin installation binding does not match the active setting')

    async def _resolve_origin_query(
        self,
        data: dict[str, Any],
        action_context: ActionContext,
    ):
        """Resolve the Query whose event handler issued this plugin action.

        ``origin_query_uuid`` comes from the plugin SDK and is used for
        monitoring attribution only, never to authorize the action. It must
        name a live Query in the caller's own Workspace generation.
        """
        origin_query_uuid = data.get('origin_query_uuid')
        if not isinstance(origin_query_uuid, str) or not origin_query_uuid:
            return None
        try:
            return await self._resolve_query({'query_uuid': origin_query_uuid}, action_context)
        except Exception:
            return None

    async def _attribute_plugin_query_to_origin(
        self,
        query: Any,
        data: dict[str, Any],
        action_context: ActionContext,
    ) -> None:
        origin = await self._resolve_origin_query(data, action_context)
        if origin is None:
            return
        from ..pipeline.monitoring_helper import attribute_to_origin

        attribute_to_origin(query, origin)

    async def _record_plugin_send(
        self,
        execution_context: ExecutionContext,
        plugin_identity: _PluginInstallationIdentity,
        bot: Any,
        target_type: str,
        target_id: Any,
        message_chain: platform_message.MessageChain,
        origin: Any | None,
        error: BaseException | None = None,
    ) -> None:
        """Record a plugin-initiated ``send_message`` in monitoring."""
        from ..pipeline.monitoring_helper import MonitoringHelper

        origin_variables = (getattr(origin, 'variables', None) or {}) if origin is not None else {}
        target_type_value = getattr(target_type, 'value', target_type)
        bot_entity = getattr(bot, 'bot_entity', None)
        await MonitoringHelper.record_plugin_message(
            self.ap,
            execution_context,
            plugin=_plugin_handler_ref(plugin_identity),
            message_chain=message_chain,
            bot_id=str(getattr(bot_entity, 'uuid', None) or ''),
            bot_name=str(getattr(bot_entity, 'name', None) or ''),
            pipeline_id=str(getattr(origin, 'pipeline_uuid', None) or ''),
            pipeline_name=str(origin_variables.get('_monitoring_pipeline_name') or ''),
            session_id=f'{target_type_value}_{target_id}',
            platform=str(target_type_value),
            user_id=str(target_id) if target_type_value == 'person' else None,
            parent_message_id=origin_variables.get('_monitoring_message_id'),
            error=error,
            error_type='PluginSendError',
        )

    async def _resolve_query(
        self,
        data: dict[str, Any],
        action_context: ActionContext,
    ):
        query_uuid = data.get('query_uuid')
        if query_uuid is not None:
            query = await self.ap.query_pool.get_query(
                action_context.workspace_uuid,
                query_uuid,
            )
        else:
            query = await self.ap.query_pool.get_query_by_legacy_id(
                action_context.workspace_uuid,
                data['query_id'],
            )

        if query is None:
            return None
        if (
            getattr(query, 'instance_uuid', None) != action_context.instance_uuid
            or getattr(query, 'workspace_uuid', None) != action_context.workspace_uuid
            or getattr(query, 'placement_generation', None) != action_context.placement_generation
        ):
            return None
        return query

    async def _resource_exists(
        self,
        model,
        uuid_column,
        resource_uuid: str,
        workspace_uuid: str,
    ) -> bool:
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(uuid_column)
            .select_from(model)
            .where(model.workspace_uuid == workspace_uuid)
            .where(uuid_column == resource_uuid)
            .limit(1)
        )
        return result.first() is not None

    async def _bot_available(self, bot_uuid: str, workspace_uuid: str) -> bool:
        """Whether a plugin may address ``bot_uuid`` in this Workspace.

        Persisted bots are checked against the ``bots`` table. The WebSocket
        debug proxy is in-memory only and never has a row, so it is available
        exactly when this Workspace has a live proxy runtime.
        """
        if bot_uuid == constants.WEBSOCKET_PROXY_BOT_UUID:
            return self.ap.platform_mgr.has_websocket_proxy_bot(workspace_uuid)
        return await self._resource_exists(
            persistence_bot.Bot,
            persistence_bot.Bot.uuid,
            bot_uuid,
            workspace_uuid,
        )

    async def _websocket_proxy_bot_info(self, execution_context: ExecutionContext, bot_uuid: str) -> dict | None:
        """Bot info for the in-memory debug proxy, shaped like ``get_runtime_bot_info``.

        Built from the live runtime object because the proxy has no ``bots``
        row. It carries no adapter config and no webhook.
        """
        runtime_bot = await self.ap.platform_mgr.get_bot_by_uuid(execution_context, bot_uuid)
        if runtime_bot is None:
            return None
        entity = runtime_bot.bot_entity
        return {
            'uuid': entity.uuid,
            'workspace_uuid': entity.workspace_uuid,
            'name': entity.name,
            'description': entity.description or '',
            'adapter': entity.adapter,
            'enable': bool(entity.enable),
            'event_bindings': [],
            'plugin_processors': [],
            'adapter_runtime_values': {
                'bot_account_id': getattr(runtime_bot.adapter, 'bot_account_id', None),
                'webhook_url': None,
                'webhook_full_url': None,
                'extra_webhook_full_url': None,
            },
        }

    @staticmethod
    def _config_contains_file_key(value: Any, file_key: str) -> bool:
        if isinstance(value, dict):
            return any(RuntimeConnectionHandler._config_contains_file_key(item, file_key) for item in value.values())
        if isinstance(value, list):
            return any(RuntimeConnectionHandler._config_contains_file_key(item, file_key) for item in value)
        return isinstance(value, str) and value == file_key

    @staticmethod
    def _execution_context(action_context: ActionContext) -> ExecutionContext:
        """Project the trusted wire binding into Core's runtime context."""

        return ExecutionContext(
            instance_uuid=action_context.instance_uuid,
            workspace_uuid=action_context.workspace_uuid,
            placement_generation=action_context.placement_generation,
        )

    @staticmethod
    def _binary_storage_owner(
        action_context: ActionContext,
        identity: _PluginInstallationIdentity,
        owner_type: str,
    ) -> str:
        """Resolve storage ownership exclusively from the trusted binding."""

        if owner_type == 'workspace':
            return action_context.workspace_uuid
        if owner_type == 'plugin':
            return f'{identity.plugin_author}/{identity.plugin_name}'
        raise ValueError(f'Unsupported binary storage owner_type {owner_type!r}')

    @staticmethod
    def _legacy_binary_storage_key(
        action_context: ActionContext,
        *,
        owner_type: str,
        owner: str,
        key: str,
    ) -> str:
        """Return the pre-tenancy key shape for a row already scoped to this Workspace."""

        legacy_owner = action_context.workspace_uuid if owner_type == 'workspace' else owner
        return f'{owner_type}:{legacy_owner}:{key}'

    @classmethod
    def _binary_storage_key(
        cls,
        action_context: ActionContext,
        *,
        owner_type: str,
        owner: str,
        key: str,
    ) -> str:
        """Use Core's canonical key across every persistent owner dimension."""

        # Import lazily: StorageMgr references the Application type, whose
        # module wires the plugin connector during startup.
        from ..storage.mgr import StorageMgr

        return StorageMgr.canonical_binary_storage_key(
            cls._execution_context(action_context),
            owner_type=owner_type,
            owner=owner,
            key=key,
        )

    def __init__(
        self,
        connection: Connection,
        disconnect_callback: typing.Callable[[], typing.Coroutine[typing.Any, typing.Any, bool]],
        ap: app.Application,
    ):
        super().__init__(connection, disconnect_callback)
        self.ap = ap
        self.supports_event_batch = False
        self._outbound_installation_context: contextvars.ContextVar[InstallationBinding | None | object] = (
            contextvars.ContextVar(
                f'{self.__class__.__name__}_{id(self)}_outbound_installation',
                default=_OUTBOUND_INSTALLATION_CONTEXT_UNSET,
            )
        )
        self._installation_bindings: dict[
            str,
            tuple[InstallationBinding, _PluginInstallationIdentity],
        ] = {}

        @self.action(RuntimeToLangBotAction.INITIALIZE_PLUGIN_SETTINGS)
        async def initialize_plugin_settings(data: dict[str, Any]) -> handler.ActionResponse:
            """Initialize plugin settings"""
            action_context = self._require_runtime_action_context()
            # check if exists plugin setting
            plugin_author = data['plugin_author']
            plugin_name = data['plugin_name']
            install_source = data['install_source']
            install_info = data['install_info']
            from ..api.application.plugin_permissions import read_declaration

            permission_manifest = data.get('manifest', {})
            declaration = read_declaration(permission_manifest)
            if permission_manifest:
                install_info = {**install_info, '_manifest': permission_manifest}

            try:
                setting = await self._get_plugin_setting_by_name(
                    action_context,
                    plugin_author,
                    plugin_name,
                )
                if isinstance(action_context, InstallationBinding):
                    self._require_setting_binding(setting, action_context)
                elif setting is None:
                    # OSS debug and pre-v4 data/plugins are the only callers
                    # allowed to create settings without a desired-state row.
                    await self.ap.persistence_mgr.execute_async(
                        sqlalchemy.insert(persistence_plugin.PluginSetting).values(
                            workspace_uuid=action_context.workspace_uuid,
                            plugin_author=plugin_author,
                            plugin_name=plugin_name,
                            install_source=install_source,
                            install_info=install_info,
                            enabled=False,
                            permission_declaration=declaration,
                            permission_grants={},
                            priority=0,
                            config={},
                        )
                    )
                else:
                    await self.ap.persistence_mgr.execute_async(
                        sqlalchemy.update(persistence_plugin.PluginSetting)
                        .where(persistence_plugin.PluginSetting.workspace_uuid == action_context.workspace_uuid)
                        .where(persistence_plugin.PluginSetting.plugin_author == plugin_author)
                        .where(persistence_plugin.PluginSetting.plugin_name == plugin_name)
                        .values(
                            install_source=install_source, install_info=install_info, permission_declaration=declaration
                        )
                    )

                return handler.ActionResponse.success(
                    data={},
                )
            except Exception as e:
                self.ap.logger.exception(
                    'Failed to initialize plugin settings for %s/%s',
                    plugin_author,
                    plugin_name,
                )
                return handler.ActionResponse.error(
                    message=f'Failed to initialize plugin settings: {e}',
                )

        @self.action(RuntimeToLangBotAction.GET_PLUGIN_SETTINGS)
        async def get_plugin_settings(data: dict[str, Any]) -> handler.ActionResponse:
            """Get plugin settings"""

            action_context = self._require_runtime_action_context()
            plugin_author = data['plugin_author']
            plugin_name = data['plugin_name']

            setting = await self._get_plugin_setting_by_name(
                action_context,
                plugin_author,
                plugin_name,
            )
            if isinstance(action_context, InstallationBinding):
                self._require_setting_binding(setting, action_context)
            elif setting is None:
                installation_uuid = str(uuid.uuid4())
                artifact_digest = hashlib.sha256(f'local:{plugin_author}/{plugin_name}'.encode()).hexdigest()
                await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.insert(persistence_plugin.PluginSetting).values(
                        workspace_uuid=action_context.workspace_uuid,
                        plugin_author=plugin_author,
                        plugin_name=plugin_name,
                        installation_uuid=installation_uuid,
                        artifact_digest=artifact_digest,
                        install_source='local',
                        install_info={},
                        enabled=False,
                        permission_grants={},
                        priority=0,
                        config={},
                    )
                )
                setting = await self._get_plugin_setting_by_name(
                    action_context,
                    plugin_author,
                    plugin_name,
                )

            data = {
                'enabled': True,
                'priority': 0,
                'plugin_config': {},
                'install_source': 'local',
                'install_info': {},
                'installation_uuid': None,
                'runtime_revision': None,
                'artifact_digest': None,
            }

            if setting is not None:
                data['enabled'] = setting.enabled
                data['priority'] = setting.priority
                data['plugin_config'] = setting.config
                data['install_source'] = setting.install_source
                data['install_info'] = setting.install_info
                data['installation_uuid'] = setting.installation_uuid
                data['runtime_revision'] = setting.runtime_revision
                data['artifact_digest'] = setting.artifact_digest

            return handler.ActionResponse.success(
                data=data,
            )

        @self.action(PluginToRuntimeAction.REPLY_MESSAGE)
        async def reply_message(data: dict[str, Any]) -> handler.ActionResponse:
            """Reply message"""
            action_context, plugin_identity = await self._require_plugin_action_context()
            query_id = data['query_id']
            message_chain = data['message_chain']
            quote_origin = data['quote_origin']

            query = await self._resolve_query(data, action_context)
            if query is None:
                return handler.ActionResponse.error(
                    message=f'Query with query_id {query_id} not found',
                )

            message_chain_obj = platform_message.MessageChain.model_validate(message_chain)

            self.ap.logger.debug(f'Reply message: {message_chain_obj.model_dump(serialize_as_any=False)}')

            from ..pipeline.monitoring_helper import MonitoringHelper

            plugin = _plugin_handler_ref(plugin_identity)
            try:
                policy = getattr(query, '_message_policy', None)
                if policy is not None and hasattr(query, '_listener_plugins'):
                    await policy.send_command_reply(query, message_chain_obj, quote_origin)
                else:
                    await query.adapter.reply_message(query.message_event, message_chain_obj, quote_origin)
            except Exception as exc:
                await MonitoringHelper.record_plugin_reply(self.ap, query, plugin, message_chain_obj, error=exc)
                raise
            await MonitoringHelper.record_plugin_reply(self.ap, query, plugin, message_chain_obj)

            return handler.ActionResponse.success(
                data={},
            )

        @self.action(PluginToRuntimeAction.GET_BOT_UUID)
        async def get_bot_uuid(data: dict[str, Any]) -> handler.ActionResponse:
            """Get bot uuid"""
            action_context, _ = await self._require_plugin_action_context()
            query_id = data['query_id']
            query = await self._resolve_query(data, action_context)
            if query is None:
                return handler.ActionResponse.error(
                    message=f'Query with query_id {query_id} not found',
                )

            return handler.ActionResponse.success(
                data={
                    'bot_uuid': query.bot_uuid,
                },
            )

        @self.action(PluginToRuntimeAction.SET_QUERY_VAR)
        async def set_query_var(data: dict[str, Any]) -> handler.ActionResponse:
            """Set query var"""
            action_context, _ = await self._require_plugin_action_context()
            query_id = data['query_id']
            key = data['key']
            value = data['value']

            query = await self._resolve_query(data, action_context)
            if query is None:
                return handler.ActionResponse.error(
                    message=f'Query with query_id {query_id} not found',
                )

            if not isinstance(key, str) or not key:
                return handler.ActionResponse.error(
                    message='Query variable key must be a non-empty string',
                )
            if _is_host_reserved_query_var(key):
                self.ap.logger.warning(f'Plugin attempted to write Host-reserved Query variable {key!r}')
                return handler.ActionResponse.error(
                    message=f'Query variable {key!r} is reserved for LangBot Host',
                )
            query.variables[key] = value

            return handler.ActionResponse.success(
                data={},
            )

        @self.action(PluginToRuntimeAction.GET_QUERY_VAR)
        async def get_query_var(data: dict[str, Any]) -> handler.ActionResponse:
            """Get query var"""
            action_context, _ = await self._require_plugin_action_context()
            query_id = data['query_id']
            key = data['key']

            query = await self._resolve_query(data, action_context)
            if query is None:
                return handler.ActionResponse.error(
                    message=f'Query with query_id {query_id} not found',
                )

            return handler.ActionResponse.success(
                data={
                    'value': query.variables[key],
                },
            )

        @self.action(PluginToRuntimeAction.GET_QUERY_VARS)
        async def get_query_vars(data: dict[str, Any]) -> handler.ActionResponse:
            """Get query vars"""
            action_context, _ = await self._require_plugin_action_context()
            query_id = data['query_id']
            query = await self._resolve_query(data, action_context)
            if query is None:
                return handler.ActionResponse.error(
                    message=f'Query with query_id {query_id} not found',
                )

            return handler.ActionResponse.success(
                data={
                    'vars': query.variables,
                },
            )

        @self.action(PluginToRuntimeAction.CREATE_NEW_CONVERSATION)
        async def create_new_conversation(data: dict[str, Any]) -> handler.ActionResponse:
            """Create new conversation"""
            action_context, _ = await self._require_plugin_action_context()
            query_id = data['query_id']
            query = await self._resolve_query(data, action_context)
            if query is None:
                return handler.ActionResponse.error(
                    message=f'Query with query_id {query_id} not found',
                )

            from ..agent.runner.context_reset import reset_conversation

            await reset_conversation(self.ap, query)

            return handler.ActionResponse.success(
                data={},
            )

        @self.action(PluginToRuntimeAction.GET_LANGBOT_VERSION)
        async def get_langbot_version(data: dict[str, Any]) -> handler.ActionResponse:
            """Get langbot version"""
            return handler.ActionResponse.success(
                data={
                    'version': constants.semantic_version,
                    'api_features': ['llm.reasoning_level'],
                },
            )

        @self.action(PluginToRuntimeAction.GET_BOTS)
        async def get_bots(data: dict[str, Any]) -> handler.ActionResponse:
            """Get bots"""
            action_context, _ = await self._require_plugin_action_context()
            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_bot.Bot).where(
                    persistence_bot.Bot.workspace_uuid == action_context.workspace_uuid
                )
            )
            bots = [
                self.ap.persistence_mgr.serialize_model(
                    persistence_bot.Bot,
                    bot,
                    ['adapter_config'],
                )
                for bot in result.all()
            ]
            return handler.ActionResponse.success(
                data={
                    'bots': bots,
                },
            )

        @self.action(PluginToRuntimeAction.GET_BOT_INFO)
        async def get_bot_info(data: dict[str, Any]) -> handler.ActionResponse:
            """Get bot info"""
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            bot_uuid = data['bot_uuid']
            if not await self._bot_available(bot_uuid, action_context.workspace_uuid):
                return handler.ActionResponse.error(
                    message=f'Bot with bot_uuid {bot_uuid} not found',
                )
            if bot_uuid == constants.WEBSOCKET_PROXY_BOT_UUID:
                bot = await self._websocket_proxy_bot_info(execution_context, bot_uuid)
                if bot is None:
                    return handler.ActionResponse.error(
                        message=f'Bot with bot_uuid {bot_uuid} not found',
                    )
            else:
                bot = await self.ap.bot_service.get_runtime_bot_info(
                    execution_context,
                    bot_uuid,
                    include_secret=False,
                )
            return handler.ActionResponse.success(
                data={
                    'bot': bot,
                },
            )

        async def call_run_platform_api(data):
            action_context, _ = await self._require_plugin_action_context()
            session, error = await _validate_agent_run_session(
                data['run_id'], data.get('caller_plugin_identity'), self.ap, 'call_platform_api'
            )
            if error:
                return error
            output_lock = None
            output_lock_acquired = False
            try:
                if data.get('file_ids') is not None:
                    from ..box.runner import exported_message, binding_for, mark_exported_files

                    query = _resolve_action_query(data, session, self.ap, action_context)
                    output_lock = binding_for(query).lock
                    await output_lock.acquire()
                    output_lock_acquired = True
                    files = await exported_message(self.ap, query, data['file_ids'])
                    data = {**data, 'params': {**(data.get('params') or {}), 'message': files.model_dump(mode='json')}}
                tool_name, parameters, message = resolve_platform_api_call(
                    session, data.get('bot_uuid'), data['action'], data.get('params') or {}, data.get('context_tool')
                )
                session, error = await _validate_run_authorization(
                    data['run_id'], 'tool', tool_name, self.ap, data.get('caller_plugin_identity'), operation='call'
                )
                if error:
                    return error
                _, error = _validate_frozen_tool_source_identity(session, tool_name, self.ap)
                if error:
                    return error
                result = await execute_platform_tool(
                    self.ap,
                    self._execution_context(action_context),
                    session,
                    tool_name,
                    parameters,
                    message_chain=message,
                )
                if data.get('file_ids') is not None:
                    mark_exported_files(query, data['file_ids'])
                return handler.ActionResponse.success(data={'result': _serialize_plugin_api_result(result)})
            except (ValueError, KeyError, TypeError) as exc:
                return handler.ActionResponse.error(message=str(exc))
            finally:
                if output_lock_acquired:
                    output_lock.release()

        @self.action(PluginToRuntimeAction.SEND_MESSAGE)
        async def send_message(data: dict[str, Any]) -> handler.ActionResponse:
            """Send message"""
            action_context, plugin_identity = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            bot_uuid = data['bot_uuid']
            target_type = data['target_type']
            target_id = data['target_id']
            message_chain = data['message_chain']

            if not await self._bot_available(bot_uuid, action_context.workspace_uuid):
                return handler.ActionResponse.error(
                    message=f'Bot with bot_uuid {bot_uuid} not found',
                )

            # Use custom deserializer that properly handles Forward messages
            message_chain_obj = platform_message.MessageChain.model_validate(message_chain)

            bot = await self.ap.platform_mgr.get_bot_by_uuid(
                execution_context,
                bot_uuid,
            )
            if bot is None:
                return handler.ActionResponse.error(
                    message=f'Bot with bot_uuid {bot_uuid} not found',
                )

            origin = await self._resolve_origin_query(data, action_context)
            try:
                result = await bot.adapter.send_message(
                    target_type,
                    target_id,
                    message_chain_obj,
                )
            except Exception as exc:
                await self._record_plugin_send(
                    execution_context, plugin_identity, bot, target_type, target_id, message_chain_obj, origin, exc
                )
                raise
            await self._record_plugin_send(
                execution_context, plugin_identity, bot, target_type, target_id, message_chain_obj, origin
            )

            return handler.ActionResponse.success(
                data={
                    'result': _serialize_plugin_api_result(result),
                },
            )

        @self.action(PluginToRuntimeAction.CALL_PLATFORM_API)
        async def call_platform_api(data: dict[str, Any]) -> handler.ActionResponse:
            """Call a platform adapter API"""
            if data.get('run_id') is not None and (data.get('context_tool') or data.get('file_ids') is not None):
                return await call_run_platform_api(data)
            if data.get('action') == 'send_message' and data.get('bot_uuid'):
                params = data.get('params') or {}
                return await send_message(
                    {
                        **data,
                        'target_type': params['target_type'],
                        'target_id': params['target_id'],
                        'message_chain': params['message'],
                    }
                )
            action_context, _ = await self._require_plugin_action_context()
            bot_uuid = data.get('bot_uuid')
            if not bot_uuid and data.get('run_id'):
                session, error = await _validate_agent_run_session(
                    data['run_id'], data.get('caller_plugin_identity'), self.ap, 'call_platform_api'
                )
                if error:
                    return error
                bot_uuid = (session.get('authorization') or {}).get('bot_id')
            action = data['action']
            params = data.get('params') or {}

            bot = await self.ap.platform_mgr.get_bot_by_uuid(self._execution_context(action_context), bot_uuid)
            if bot is None:
                return handler.ActionResponse.error(
                    message=f'Bot with bot_uuid {bot_uuid} not found',
                )

            supported_apis = bot.adapter.get_supported_apis()
            if action not in supported_apis:
                return handler.ActionResponse.error(
                    message=f'Platform API {action} is not supported by bot {bot_uuid}',
                )

            try:
                if action == 'call_platform_api':
                    platform_action = params['action']
                    platform_params = params.get('params') or {}
                    result = await bot.adapter.call_platform_api(platform_action, platform_params)
                else:
                    api_func = getattr(bot.adapter, action, None)
                    if api_func is None:
                        return handler.ActionResponse.error(
                            message=f'Platform API {action} is declared but not implemented by bot {bot_uuid}',
                        )
                    result = await api_func(**params)
                if isinstance(result, pydantic.BaseModel) and hasattr(result, 'bot_uuid') and not result.bot_uuid:
                    result.bot_uuid = bot_uuid
            except Exception as e:
                return handler.ActionResponse.error(
                    message=f'Platform API {action} failed: {type(e).__name__}: {e}',
                )

            return handler.ActionResponse.success(
                data={
                    'result': _serialize_plugin_api_result(result),
                },
            )

        @self.action(PluginToRuntimeAction.REQUEST_INTERACTION)
        async def request_interaction(data: dict[str, Any]) -> handler.ActionResponse:
            action_context, _ = await self._require_plugin_action_context()
            session, error = await _validate_agent_run_session(
                data.get('run_id'), data.get('caller_plugin_identity'), self.ap, 'request_interaction'
            )
            if error:
                return error
            authorization = session['authorization']
            if authorization.get('workspace_id') != action_context.workspace_uuid:
                return handler.ActionResponse.error('Run belongs to another Workspace')
            if not authorization.get('interactions_enabled') or not authorization.get('interactions_authorized'):
                return handler.ActionResponse.error('Runner did not declare interaction capability and permission')
            bot_id = authorization.get('bot_id')
            if not bot_id:
                return handler.ActionResponse.error('Interaction requires a platform bot')
            bot = await self.ap.platform_mgr.get_bot_by_uuid(self._execution_context(action_context), bot_id)
            if bot is None:
                return handler.ActionResponse.error('Interaction bot is not running')
            manager = self.ap.agent_run_orchestrator.interaction_manager
            try:
                result = await manager.request_interaction(
                    session=session,
                    adapter=bot.adapter,
                    request_payload=data['request'],
                    timeout=float(data['timeout']),
                    on_unsupported=data.get('on_unsupported', 'error'),
                    responders=data.get('responders', 'actor'),
                    target_type=data.get('target_type'),
                    target_id=data.get('target_id'),
                )
                return handler.ActionResponse.success(data=result)
            except (ValueError, KeyError, TypeError, pydantic.ValidationError) as exc:
                return handler.ActionResponse.error(str(exc))

        @self.action(PluginToRuntimeAction.GET_LLM_MODELS)
        async def get_llm_models(data: dict[str, Any]) -> handler.ActionResponse:
            """Get llm models, returns list of UUID strings"""
            action_context, _ = await self._require_plugin_action_context()
            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_model.LLMModel.uuid).where(
                    persistence_model.LLMModel.workspace_uuid == action_context.workspace_uuid
                )
            )
            return handler.ActionResponse.success(
                data={
                    'llm_models': list(result.scalars().all()),
                },
            )

        @self.action(PluginToRuntimeAction.COUNT_TOKENS)
        async def count_tokens(data: dict[str, Any]) -> handler.ActionResponse:
            """Count model input tokens.

            For Runner calls: requires run_id and validates model_uuid against session.resources.models.
            For regular plugin calls: no run_id, unrestricted access (backward compatibility).
            """
            action_context, _ = await self._require_plugin_action_context()
            llm_model_uuid = data['llm_model_uuid']
            messages = data['messages']
            funcs = data.get('funcs', [])
            extra_args = data.get('extra_args', {})
            run_id = data.get('run_id')
            caller_plugin_identity = data.get('caller_plugin_identity')

            session = None
            if run_id:
                session, error = await _validate_run_authorization(
                    run_id,
                    'model',
                    llm_model_uuid,
                    self.ap,
                    caller_plugin_identity,
                    operation='count_tokens',
                    workspace_uuid=action_context.workspace_uuid,
                )
                if error:
                    return error

            try:
                llm_model = await self.ap.model_mgr.get_model_by_uuid(
                    self._execution_context(action_context),
                    llm_model_uuid,
                )
            except ValueError:
                return handler.ActionResponse.error(
                    message=f'LLM model with llm_model_uuid {llm_model_uuid} not found',
                )

            if getattr(llm_model.model_entity, 'workspace_uuid', None) not in (None, action_context.workspace_uuid):
                return handler.ActionResponse.error(message='LLM model belongs to another Workspace')
            # Token counting preserves the requested input representation without
            # validating whether a generation reasoning level is supported.
            if data.get('reasoning_level') is not None:
                llm_model = copy.copy(llm_model)
                llm_model.reasoning_config_override = {'level': data['reasoning_level']}
            messages_obj = [provider_message.Message.model_validate(message) for message in messages]

            async def _placeholder_func(**kwargs):
                pass

            funcs_obj = [resource_tool.LLMTool.model_validate({**func, 'func': _placeholder_func}) for func in funcs]
            count_tokens_method = getattr(llm_model.provider.requester, 'count_tokens', None)
            if not callable(count_tokens_method):
                return handler.ActionResponse.error(message='LLM provider does not support token counting')

            try:
                from ..platform.image_urls import refresh_model_images

                query = _resolve_action_query(data, session, self.ap, action_context)
                messages_obj = await refresh_model_images(
                    self.ap, self._execution_context(action_context), query, messages_obj
                )
                tokens = await count_tokens_method(
                    model=llm_model,
                    messages=messages_obj,
                    funcs=funcs_obj,
                    extra_args=extra_args,
                )
            except Exception as exc:
                return handler.ActionResponse.error(message=f'Token counting failed: {exc}')

            return handler.ActionResponse.success(data={'tokens': tokens})

        @self.action(PluginToRuntimeAction.INVOKE_LLM)
        async def invoke_llm(data: dict[str, Any]) -> handler.ActionResponse:
            """Invoke llm

            For Runner calls: requires run_id and validates model_uuid against session.resources.models.
            For regular plugin calls: no run_id, unrestricted access (backward compatibility).
            """
            action_context, plugin_identity = await self._require_plugin_action_context()
            llm_model_uuid = data['llm_model_uuid']
            messages = data['messages']
            funcs = data.get('funcs', [])
            extra_args = data.get('extra_args', {})
            run_id = data.get('run_id')  # Optional: present for Runner calls
            caller_plugin_identity = data.get('caller_plugin_identity')  # Optional: for cross-plugin validation
            session = None

            # Permission validation for Runner calls
            if run_id:
                session, error = await _validate_run_authorization(
                    run_id,
                    'model',
                    llm_model_uuid,
                    self.ap,
                    caller_plugin_identity,
                    operation='invoke',
                    workspace_uuid=action_context.workspace_uuid,
                )
                if error:
                    return error

            try:
                execution_context = self._execution_context(action_context)
                llm_model = await self.ap.model_mgr.get_model_by_uuid(
                    execution_context,
                    llm_model_uuid,
                )
            except ValueError:
                return handler.ActionResponse.error(
                    message=f'LLM model with llm_model_uuid {llm_model_uuid} not found',
                )
            runtime_workspace_uuid = getattr(
                getattr(llm_model, 'model_entity', None),
                'workspace_uuid',
                None,
            )
            if runtime_workspace_uuid not in (None, action_context.workspace_uuid):
                return handler.ActionResponse.error(
                    message=f'LLM model with llm_model_uuid {llm_model_uuid} not found',
                )

            llm_model = model_with_reasoning_level(llm_model, data.get('reasoning_level'))
            messages_obj = [provider_message.Message.model_validate(message) for message in messages]

            # The func field is excluded during model_dump() in plugin side (marked as exclude=True),
            # but it's a required field for LLMTool validation. We need to provide a placeholder
            # function when reconstructing the LLMTool objects from serialized data.
            async def _placeholder_func(**kwargs):
                pass

            funcs_obj = [resource_tool.LLMTool.model_validate({**func, 'func': _placeholder_func}) for func in funcs]
            query = _resolve_action_query(data, session, self.ap, action_context)
            if query is None:
                query = _build_plugin_action_query(action_context, plugin_identity)
                await self._attribute_plugin_query_to_origin(query, data, action_context)
            effective_extra_args = _merge_model_extra_args(llm_model, extra_args, llm_policy=True)
            remove_think = _resolve_remove_think(data, query)
            effective_funcs = funcs_obj if 'func_call' in (llm_model.model_entity.abilities or []) else []

            result = await llm_model.provider.invoke_llm(
                query=query,
                model=llm_model,
                messages=messages_obj,
                funcs=effective_funcs,
                extra_args=effective_extra_args,
                remove_think=remove_think,
                execution_context=execution_context,
            )

            usage = None
            if isinstance(result, tuple):
                result, usage = result
            if usage is None:
                usage = _pop_query_llm_usage(query)

            response_data = {
                'message': result.model_dump(),
            }
            if usage is not None:
                response_data['usage'] = usage

            return handler.ActionResponse.success(
                data=response_data,
            )

        @self.action(PluginToRuntimeAction.INVOKE_LLM_STREAM)
        async def invoke_llm_stream(data: dict[str, Any]):
            """Invoke llm with streaming response

            For Runner calls: requires run_id and validates model_uuid against session.resources.models.
            For regular plugin calls: no run_id, unrestricted access (backward compatibility).
            """
            action_context, plugin_identity = await self._require_plugin_action_context()
            llm_model_uuid = data['llm_model_uuid']
            messages = data['messages']
            funcs = data.get('funcs', [])
            extra_args = data.get('extra_args', {})
            run_id = data.get('run_id')  # Optional: present for Runner calls
            caller_plugin_identity = data.get('caller_plugin_identity')  # Optional: for cross-plugin validation
            session = None

            # Permission validation for Runner calls
            if run_id:
                session, error = await _validate_run_authorization(
                    run_id,
                    'model',
                    llm_model_uuid,
                    self.ap,
                    caller_plugin_identity,
                    operation='stream',
                    workspace_uuid=action_context.workspace_uuid,
                )
                if error:
                    yield error
                    return

            try:
                execution_context = self._execution_context(action_context)
                llm_model = await self.ap.model_mgr.get_model_by_uuid(
                    execution_context,
                    llm_model_uuid,
                )
            except ValueError:
                yield handler.ActionResponse.error(
                    message=f'LLM model with llm_model_uuid {llm_model_uuid} not found',
                )
                return

            if getattr(llm_model.model_entity, 'workspace_uuid', None) not in (None, action_context.workspace_uuid):
                yield handler.ActionResponse.error(message='LLM model belongs to another Workspace')
                return
            llm_model = model_with_reasoning_level(llm_model, data.get('reasoning_level'))
            messages_obj = [provider_message.Message.model_validate(message) for message in messages]

            # The func field is excluded during model_dump() in plugin side
            # but required by LLMTool validation on Host.
            async def _placeholder_func(**kwargs):
                pass

            funcs_obj = [resource_tool.LLMTool.model_validate({**func, 'func': _placeholder_func}) for func in funcs]
            query = _resolve_action_query(data, session, self.ap, action_context)
            if query is None:
                query = _build_plugin_action_query(action_context, plugin_identity)
                await self._attribute_plugin_query_to_origin(query, data, action_context)
            effective_extra_args = _merge_model_extra_args(llm_model, extra_args, llm_policy=True)
            remove_think = _resolve_remove_think(data, query)
            effective_funcs = funcs_obj if 'func_call' in (llm_model.model_entity.abilities or []) else []

            async with aclosing(
                llm_model.provider.invoke_llm_stream(
                    query=query,
                    model=llm_model,
                    messages=messages_obj,
                    funcs=effective_funcs,
                    extra_args=effective_extra_args,
                    remove_think=remove_think,
                    execution_context=execution_context,
                )
            ) as owned_stream:
                async for chunk in owned_stream:
                    if chunk is None:
                        continue
                    yield handler.ActionResponse.success(
                        data={
                            'chunk': chunk.model_dump(),
                        },
                    )
            usage = _pop_query_llm_usage(query)
            if usage is not None:
                yield handler.ActionResponse.success(
                    data={
                        'usage': usage,
                    },
                )

        async def reply_stream(data: dict[str, Any]) -> handler.ActionResponse:
            """Explicit reply delivery authorized by the frozen event_reply permission."""
            from ..agent.runner.reply_stream import ReplyStreamRequest

            action_context = self._require_runtime_action_context()
            session, error = await _validate_run_authorization(
                data.get('run_id'),
                'tool',
                'event_reply',
                self.ap,
                data.get('caller_plugin_identity'),
                operation='call',
            )
            if error:
                return error
            source_ref, error = _validate_frozen_tool_source_identity(session, 'event_reply', self.ap)
            if error:
                return error
            if source_ref is None or source_ref['source'] != 'platform':
                return handler.ActionResponse.error('event_reply must be a Host platform tool')
            query = session.get('execution_query')
            context = self._execution_context(action_context)
            if query is None or any(
                getattr(query, field, None) != getattr(context, field, None)
                for field in ('instance_uuid', 'workspace_uuid', 'placement_generation')
            ):
                return handler.ActionResponse.error('Reply stream run belongs to another execution scope')
            streams = session.get('reply_streams')
            if streams is None:
                return handler.ActionResponse.error('Streaming replies are unavailable for this run')
            try:
                if not streams.mock:
                    bot_id = session['authorization'].get('bot_id')
                    bot = await self.ap.platform_mgr.get_bot_by_uuid(context, bot_id)
                    if bot is None or bot.adapter is not streams.adapter:
                        return handler.ActionResponse.error('The reply adapter is no longer active')
                    if 'send_message' not in bot.adapter.get_supported_apis():
                        return handler.ActionResponse.error('The reply adapter no longer supports sending messages')
                request = ReplyStreamRequest.model_validate(
                    {key: data[key] for key in ('stream_id', 'operation', 'text') if key in data}
                )
                result = await streams.apply(request)
                return handler.ActionResponse.success(data={'result': result})
            except Exception as exc:
                return handler.ActionResponse.error(f'Streaming reply failed: {exc}')

        reply_stream_action = getattr(PluginToRuntimeAction, 'REPLY_STREAM', None)
        if reply_stream_action is not None:
            self.action(reply_stream_action)(reply_stream)

        @self.action(PluginToRuntimeAction.CALL_TOOL)
        async def call_tool(data: dict[str, Any]) -> handler.ActionResponse:
            """Call a tool under installation grants and the trusted run context."""
            tool_name = data['tool_name']
            run_id = data.get('run_id')  # Optional: present for Runner calls
            caller_plugin_identity = data.get('caller_plugin_identity')  # Optional: for cross-plugin validation
            session = None
            source_ref = data.get('_permission_tool_source')
            is_runner_call = bool(run_id)
            action_context = self._require_runtime_action_context()

            if is_runner_call:
                session, error = await _validate_agent_run_session(run_id, caller_plugin_identity, self.ap, 'call_tool')
                if error:
                    return error
                if 'parameters' not in data:
                    return handler.ActionResponse.error(
                        message='parameters is required for Runner tool calls',
                    )
                parameters = data.get('parameters') or {}
            else:
                parameters = data.get('tool_parameters') or {}

            # Permission validation for Runner calls
            if run_id and source_ref is None:
                session, error = await _validate_run_authorization(
                    run_id, 'tool', tool_name, self.ap, caller_plugin_identity, operation='call'
                )
                if error:
                    return error
                source_ref, error = _validate_frozen_tool_source_identity(session, tool_name, self.ap)
                if error:
                    return error

            # Convert session_data to Session object (simplified)
            # In real implementation, you would reconstruct the full session
            # For now, we'll call the tool manager's execute method
            try:
                if source_ref is not None and source_ref['source'] == 'platform':
                    result = await execute_platform_tool(
                        self.ap,
                        self._execution_context(action_context),
                        session,
                        tool_name,
                        parameters,
                    )
                    return handler.ActionResponse.success(data={'result': _serialize_plugin_api_result(result)})
                query = _resolve_action_query(
                    data,
                    session,
                    self.ap,
                    action_context,
                )
                if query is None:
                    query = _build_plugin_action_query(action_context)
                execute_kwargs: dict[str, Any] = {
                    'name': tool_name,
                    'parameters': parameters,
                    'query': query,
                }
                if source_ref is not None:
                    execute_kwargs['source_ref'] = source_ref
                result = await self.ap.tool_mgr.execute_func_call(
                    **execute_kwargs,
                )
                # Loaders may return Pydantic models (e.g. MCP list[ContentElement]);
                # the action contract requires plain JSON values.
                result = _serialize_plugin_api_result(result)
                if is_runner_call:
                    return handler.ActionResponse.success(data={'result': result})
                return handler.ActionResponse.success(data={'tool_response': result})
            except (ValueError, PermissionError, FileNotFoundError, NotADirectoryError, BoxValidationError) as e:
                self.ap.logger.warning('Tool %s rejected: %s', tool_name, e)
                return handler.ActionResponse.error(
                    message=f'Failed to execute tool {tool_name}: {e}',
                )
            except Exception as e:
                self.ap.logger.exception('Failed to execute tool %s', tool_name)
                return handler.ActionResponse.error(
                    message=f'Failed to execute tool {tool_name}: {e}',
                )

        @self.action(PluginToRuntimeAction.GET_TOOL_DETAIL)
        async def get_tool_detail(data: dict[str, Any]) -> handler.ActionResponse:
            """Get tool detail under installation grants and the trusted run context."""
            tool_name = data['tool_name']
            run_id = data.get('run_id')  # Optional: present for Runner calls
            caller_plugin_identity = data.get('caller_plugin_identity')  # Optional: for cross-plugin validation
            session = None
            source_ref = data.get('_permission_tool_source')
            action_context = self._require_runtime_action_context()

            if run_id:
                session, error = await _validate_agent_run_session(
                    run_id, caller_plugin_identity, self.ap, 'get_tool_detail'
                )
                if error:
                    return error

            # Permission validation for Runner calls
            if run_id and source_ref is None:
                session, error = await _validate_run_authorization(
                    run_id, 'tool', tool_name, self.ap, caller_plugin_identity, operation='detail'
                )
                if error:
                    return error
                source_ref, error = _validate_frozen_tool_source_identity(session, tool_name, self.ap)
                if error:
                    return error

            try:
                if source_ref is not None and source_ref['source'] == 'platform':
                    tool_detail = get_platform_tool_detail(session, tool_name)
                    if tool_detail is None:
                        from ..agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

                        definition = PLATFORM_TOOLS_BY_NAME[tool_name]
                        tool_detail = {
                            'name': tool_name,
                            'description': definition.description.get('en_US', ''),
                            'parameters': definition.parameters,
                        }
                    if tool_detail is None:
                        return handler.ActionResponse.error(
                            message=f'Tool {tool_name} not found',
                        )
                    return handler.ActionResponse.success(data={'tool': tool_detail})
                detail_kwargs: dict[str, Any] = {}
                if source_ref is not None:
                    detail_kwargs['source_ref'] = source_ref
                tool_detail = await self.ap.tool_mgr.get_tool_detail(
                    self._execution_context(action_context),
                    tool_name,
                    **detail_kwargs,
                )
                if tool_detail is None:
                    return handler.ActionResponse.error(
                        message=f'Tool {tool_name} not found',
                    )

                return handler.ActionResponse.success(data={'tool': tool_detail})
            except Exception as e:
                self.ap.logger.exception('Failed to get tool detail for %s', tool_name)
                return handler.ActionResponse.error(
                    message=f'Failed to get tool detail for {tool_name}: {e}',
                )

        # ================= Binary Storage Handlers =================
        # Permission validation:
        # - For Runner calls (with run_id): validates storage permission via session_registry
        # - For regular plugin calls (no run_id): unrestricted access (backward compatibility)
        # - Plugin storage: inherent isolation via owner = plugin identity (set by SDK runtime)
        # - Workspace storage: requires ctx.resources.storage.workspace_storage for Runner

        @self.action(RuntimeToLangBotAction.SET_BINARY_STORAGE)
        async def set_binary_storage(data: dict[str, Any]) -> handler.ActionResponse:
            """Set binary storage with installation and run authorization."""
            action_context, identity = await self._require_plugin_action_context()
            key = data['key']
            owner_type = data['owner_type']
            run_id = data.get('run_id')
            if run_id:
                _, error = await _validate_run_authorization(
                    run_id,
                    'storage',
                    owner_type,
                    self.ap,
                    data.get('caller_plugin_identity'),
                )
                if error:
                    return error
            try:
                owner = self._binary_storage_owner(action_context, identity, owner_type)
                unique_key = self._binary_storage_key(
                    action_context,
                    owner_type=owner_type,
                    owner=owner,
                    key=key,
                )
            except ValueError as e:
                return handler.ActionResponse.error(
                    message=str(e),
                )
            max_value_bytes = _binary_storage_value_limit(self.ap)
            encoded_value = data['value_base64']
            max_encoded_chars = 4 * ((max_value_bytes + 2) // 3) + 4
            if len(encoded_value) > max_encoded_chars:
                return handler.ActionResponse.error(
                    message=f'Binary storage value exceeds the {max_value_bytes}-byte limit',
                )
            value = await asyncio.to_thread(base64.b64decode, encoded_value)
            if len(value) > max_value_bytes:
                return handler.ActionResponse.error(
                    message=f'Binary storage value exceeds limit ({len(value)} > {max_value_bytes} bytes)',
                )

            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_bstorage.BinaryStorage)
                .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                .where(persistence_bstorage.BinaryStorage.unique_key == unique_key)
            )
            storage = result.first()
            if storage is None:
                legacy_key = self._legacy_binary_storage_key(
                    action_context,
                    owner_type=owner_type,
                    owner=owner,
                    key=key,
                )
                result = await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.select(persistence_bstorage.BinaryStorage)
                    .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                    .where(persistence_bstorage.BinaryStorage.unique_key == legacy_key)
                    .where(persistence_bstorage.BinaryStorage.key == key)
                    .where(persistence_bstorage.BinaryStorage.owner_type == owner_type)
                    .where(persistence_bstorage.BinaryStorage.owner == owner)
                )
                storage = result.first()
                if storage is not None:
                    update_result = await self.ap.persistence_mgr.execute_async(
                        sqlalchemy.update(persistence_bstorage.BinaryStorage)
                        .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                        .where(persistence_bstorage.BinaryStorage.unique_key == legacy_key)
                        .where(persistence_bstorage.BinaryStorage.key == key)
                        .where(persistence_bstorage.BinaryStorage.owner_type == owner_type)
                        .where(persistence_bstorage.BinaryStorage.owner == owner)
                        .values(unique_key=unique_key, value=value)
                    )
                    if update_result.rowcount:
                        return handler.ActionResponse.success(data={})
                    canonical_update = await self.ap.persistence_mgr.execute_async(
                        sqlalchemy.update(persistence_bstorage.BinaryStorage)
                        .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                        .where(persistence_bstorage.BinaryStorage.unique_key == unique_key)
                        .where(persistence_bstorage.BinaryStorage.key == key)
                        .where(persistence_bstorage.BinaryStorage.owner_type == owner_type)
                        .where(persistence_bstorage.BinaryStorage.owner == owner)
                        .values(value=value)
                    )
                    if canonical_update.rowcount:
                        return handler.ActionResponse.success(data={})
                    storage = None

            if storage is not None:
                await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.update(persistence_bstorage.BinaryStorage)
                    .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                    .where(persistence_bstorage.BinaryStorage.unique_key == unique_key)
                    .where(persistence_bstorage.BinaryStorage.key == key)
                    .where(persistence_bstorage.BinaryStorage.owner_type == owner_type)
                    .where(persistence_bstorage.BinaryStorage.owner == owner)
                    .values(value=value)
                )
                return handler.ActionResponse.success(data={})

            try:
                insert_statement = upsert_insert(self.ap.persistence_mgr, persistence_bstorage.BinaryStorage)
            except ValueError as exc:
                return handler.ActionResponse.error(message=str(exc))
            await self.ap.persistence_mgr.execute_async(
                insert_statement.values(
                    workspace_uuid=action_context.workspace_uuid,
                    unique_key=unique_key,
                    key=key,
                    owner_type=owner_type,
                    owner=owner,
                    value=value,
                ).on_conflict_do_update(
                    index_elements=['workspace_uuid', 'unique_key'],
                    set_={'value': value},
                )
            )

            return handler.ActionResponse.success(
                data={},
            )

        @self.action(RuntimeToLangBotAction.GET_BINARY_STORAGE)
        async def get_binary_storage(data: dict[str, Any]) -> handler.ActionResponse:
            """Get binary storage with installation and run authorization."""
            action_context, identity = await self._require_plugin_action_context()
            key = data['key']
            owner_type = data['owner_type']
            run_id = data.get('run_id')
            if run_id:
                _, error = await _validate_run_authorization(
                    run_id,
                    'storage',
                    owner_type,
                    self.ap,
                    data.get('caller_plugin_identity'),
                )
                if error:
                    return error
            try:
                owner = self._binary_storage_owner(action_context, identity, owner_type)
                unique_key = self._binary_storage_key(
                    action_context,
                    owner_type=owner_type,
                    owner=owner,
                    key=key,
                )
            except ValueError as e:
                return handler.ActionResponse.error(
                    message=str(e),
                )

            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_bstorage.BinaryStorage)
                .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                .where(persistence_bstorage.BinaryStorage.unique_key == unique_key)
            )

            storage = result.first()
            if storage is None:
                legacy_key = self._legacy_binary_storage_key(
                    action_context,
                    owner_type=owner_type,
                    owner=owner,
                    key=key,
                )
                result = await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.select(persistence_bstorage.BinaryStorage)
                    .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                    .where(persistence_bstorage.BinaryStorage.unique_key == legacy_key)
                    .where(persistence_bstorage.BinaryStorage.key == key)
                    .where(persistence_bstorage.BinaryStorage.owner_type == owner_type)
                    .where(persistence_bstorage.BinaryStorage.owner == owner)
                )
                storage = result.first()
                if storage is None:
                    retry_result = await self.ap.persistence_mgr.execute_async(
                        sqlalchemy.select(persistence_bstorage.BinaryStorage)
                        .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                        .where(persistence_bstorage.BinaryStorage.unique_key == unique_key)
                    )
                    storage = retry_result.first()
            if storage is None:
                return handler.ActionResponse.error(
                    message=f'Storage with key {key} not found',
                )
            max_value_bytes = _binary_storage_value_limit(self.ap)
            if len(storage.value) > max_value_bytes:
                return handler.ActionResponse.error(
                    message=f'Binary storage value exceeds the {max_value_bytes}-byte limit',
                )

            return handler.ActionResponse.success(
                data={
                    'value_base64': (await asyncio.to_thread(base64.b64encode, storage.value)).decode('utf-8'),
                },
            )

        @self.action(RuntimeToLangBotAction.DELETE_BINARY_STORAGE)
        async def delete_binary_storage(data: dict[str, Any]) -> handler.ActionResponse:
            """Delete binary storage with installation and run authorization."""
            action_context, identity = await self._require_plugin_action_context()
            key = data['key']
            owner_type = data['owner_type']
            run_id = data.get('run_id')
            if run_id:
                _, error = await _validate_run_authorization(
                    run_id,
                    'storage',
                    owner_type,
                    self.ap,
                    data.get('caller_plugin_identity'),
                )
                if error:
                    return error
            try:
                owner = self._binary_storage_owner(action_context, identity, owner_type)
                unique_key = self._binary_storage_key(
                    action_context,
                    owner_type=owner_type,
                    owner=owner,
                    key=key,
                )
            except ValueError as e:
                return handler.ActionResponse.error(
                    message=str(e),
                )

            legacy_key = self._legacy_binary_storage_key(
                action_context,
                owner_type=owner_type,
                owner=owner,
                key=key,
            )
            await self.ap.persistence_mgr.execute_async(
                sqlalchemy.delete(persistence_bstorage.BinaryStorage)
                .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                .where(persistence_bstorage.BinaryStorage.unique_key.in_((unique_key, legacy_key)))
                .where(persistence_bstorage.BinaryStorage.key == key)
                .where(persistence_bstorage.BinaryStorage.owner_type == owner_type)
                .where(persistence_bstorage.BinaryStorage.owner == owner)
            )

            return handler.ActionResponse.success(
                data={},
            )

        @self.action(RuntimeToLangBotAction.GET_BINARY_STORAGE_KEYS)
        async def get_binary_storage_keys(data: dict[str, Any]) -> handler.ActionResponse:
            """Get binary storage keys with installation and run authorization."""
            action_context, identity = await self._require_plugin_action_context()
            owner_type = data['owner_type']
            run_id = data.get('run_id')
            if run_id:
                _, error = await _validate_run_authorization(
                    run_id,
                    'storage',
                    owner_type,
                    self.ap,
                    data.get('caller_plugin_identity'),
                )
                if error:
                    return error
            try:
                owner = self._binary_storage_owner(action_context, identity, owner_type)
            except ValueError as e:
                return handler.ActionResponse.error(
                    message=str(e),
                )

            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_bstorage.BinaryStorage.key)
                .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
                .where(persistence_bstorage.BinaryStorage.owner_type == owner_type)
                .where(persistence_bstorage.BinaryStorage.owner == owner)
            )

            return handler.ActionResponse.success(
                data={
                    'keys': list(dict.fromkeys(result.scalars().all())),
                },
            )

        @self.action(PluginToRuntimeAction.GET_CONFIG_FILE)
        async def get_config_file(data: dict[str, Any]) -> handler.ActionResponse:
            """Get a config file by file key"""
            action_context, identity = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            file_key = data['file_key']

            try:
                setting = await self._get_plugin_setting(action_context, identity)
                if not self._config_contains_file_key(setting.config, file_key):
                    raise ValueError('Config file does not belong to this plugin installation')
                # The persisted config is user-controlled and therefore cannot
                # turn an arbitrary opaque object key into authority. Validate
                # every trusted scope dimension before touching the provider.
                file_bytes = await self.ap.storage_mgr.load_scoped_object_key(
                    execution_context,
                    file_key,
                    expected_owner_type='plugin_config',
                )

                return handler.ActionResponse.success(
                    data={
                        'file_base64': (await asyncio.to_thread(base64.b64encode, file_bytes)).decode('utf-8'),
                    },
                )
            except Exception as e:
                return handler.ActionResponse.error(
                    message=f'Failed to load config file {file_key}: {e}',
                )

        # ================= RAG Capability Handlers =================

        @self.action(PluginToRuntimeAction.INVOKE_EMBEDDING)
        async def invoke_embedding(data: dict[str, Any]) -> handler.ActionResponse:
            action_context, _ = await self._require_plugin_action_context()
            embedding_model_uuid = data['embedding_model_uuid']
            texts = data['texts']
            if data.get('run_id') is not None:
                _, error = await _validate_run_authorization(
                    data['run_id'],
                    'model',
                    embedding_model_uuid,
                    self.ap,
                    data.get('caller_plugin_identity'),
                    operation='invoke',
                )
                if error:
                    return error

            if not await self._resource_exists(
                persistence_model.EmbeddingModel,
                persistence_model.EmbeddingModel.uuid,
                embedding_model_uuid,
                action_context.workspace_uuid,
            ):
                return handler.ActionResponse.error(
                    message=f'Embedding model with embedding_model_uuid {embedding_model_uuid} not found',
                )
            try:
                execution_context = self._execution_context(action_context)
                embedding_model = await self.ap.model_mgr.get_embedding_model_by_uuid(
                    execution_context,
                    embedding_model_uuid,
                )
            except ValueError:
                return handler.ActionResponse.error(
                    message=f'Embedding model with embedding_model_uuid {embedding_model_uuid} not found',
                )
            runtime_workspace_uuid = getattr(
                getattr(embedding_model, 'model_entity', None),
                'workspace_uuid',
                None,
            )
            if runtime_workspace_uuid not in (None, action_context.workspace_uuid):
                return handler.ActionResponse.error(
                    message=f'Embedding model with embedding_model_uuid {embedding_model_uuid} not found',
                )

            try:
                vectors = await embedding_model.provider.invoke_embedding(
                    embedding_model,
                    texts,
                    execution_context=execution_context,
                )
                return handler.ActionResponse.success(data={'vectors': vectors})
            except Exception as e:
                return _make_rag_error_response(e, 'EmbeddingError', embedding_model_uuid=embedding_model_uuid)

        @self.action(PluginToRuntimeAction.INVOKE_RERANK)
        async def invoke_rerank(data: dict[str, Any]) -> handler.ActionResponse:
            """Invoke rerank model, with run-scoped authorization for agent runner calls."""
            action_context, _ = await self._require_plugin_action_context()
            run_id = data.get('run_id')
            rerank_model_uuid = data['rerank_model_uuid']
            query = data['query']
            documents = data['documents']
            top_k = data.get('top_k')
            caller_plugin_identity = data.get('caller_plugin_identity')

            if run_id:
                _, error = await _validate_run_authorization(
                    run_id, 'model', rerank_model_uuid, self.ap, caller_plugin_identity, operation='rerank'
                )
                if error:
                    return error

            if not await self._resource_exists(
                persistence_model.RerankModel,
                persistence_model.RerankModel.uuid,
                rerank_model_uuid,
                action_context.workspace_uuid,
            ):
                return handler.ActionResponse.error(
                    message=f'Rerank model with rerank_model_uuid {rerank_model_uuid} not found',
                )
            try:
                execution_context = self._execution_context(action_context)
                rerank_model = await self.ap.model_mgr.get_rerank_model_by_uuid(
                    execution_context,
                    rerank_model_uuid,
                )
            except ValueError:
                return handler.ActionResponse.error(
                    message=f'Rerank model with rerank_model_uuid {rerank_model_uuid} not found',
                )
            runtime_workspace_uuid = getattr(
                getattr(rerank_model, 'model_entity', None),
                'workspace_uuid',
                None,
            )
            if runtime_workspace_uuid not in (None, action_context.workspace_uuid):
                return handler.ActionResponse.error(
                    message=f'Rerank model with rerank_model_uuid {rerank_model_uuid} not found',
                )

            try:
                documents_capped = documents[:64]
                scores = await rerank_model.provider.invoke_rerank(
                    model=rerank_model,
                    query=query,
                    documents=documents_capped,
                    extra_args=_merge_model_extra_args(rerank_model, data.get('extra_args', {})),
                    execution_context=execution_context,
                )
                scored = sorted(scores, key=lambda x: x.get('relevance_score', 0), reverse=True)
                if top_k is not None:
                    scored = scored[: int(top_k)]
                return handler.ActionResponse.success(data={'results': scored})
            except Exception as e:
                return _make_rag_error_response(e, 'RerankError', rerank_model_uuid=rerank_model_uuid)

        @self.action(PluginToRuntimeAction.VECTOR_UPSERT)
        async def vector_upsert(data: dict[str, Any]) -> handler.ActionResponse:
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            collection_id = data['collection_id']
            vectors = data['vectors']
            ids = data['ids']
            metadata = data.get('metadata')
            documents = data.get('documents')
            if len(vectors) != len(ids):
                return handler.ActionResponse.error(message='vectors and ids must have same length')
            if metadata and len(metadata) != len(vectors):
                return handler.ActionResponse.error(message='metadata must match vectors length')
            if documents and len(documents) != len(vectors):
                return handler.ActionResponse.error(message='documents must match vectors length')
            try:
                await self.ap.rag_runtime_service.vector_upsert(
                    execution_context,
                    collection_id,
                    vectors,
                    ids,
                    metadata,
                    documents,
                )
                return handler.ActionResponse.success(data={})
            except Exception as e:
                return _make_rag_error_response(
                    e,
                    'VectorStoreError',
                    collection_id=collection_id,
                )

        @self.action(PluginToRuntimeAction.VECTOR_SEARCH)
        async def vector_search(data: dict[str, Any]) -> handler.ActionResponse:
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            collection_id = data['collection_id']
            query_vector = data['query_vector']
            top_k = data['top_k']
            filters = data.get('filters')
            search_type = data.get('search_type', 'vector')
            query_text = data.get('query_text', '')
            vector_weight = data.get('vector_weight')
            try:
                results = await self.ap.rag_runtime_service.vector_search(
                    execution_context,
                    collection_id,
                    query_vector,
                    top_k,
                    filters,
                    search_type,
                    query_text,
                    vector_weight=vector_weight,
                )
                return handler.ActionResponse.success(data={'results': results})
            except Exception as e:
                return _make_rag_error_response(
                    e,
                    'VectorStoreError',
                    collection_id=collection_id,
                )

        @self.action(PluginToRuntimeAction.VECTOR_DELETE)
        async def vector_delete(data: dict[str, Any]) -> handler.ActionResponse:
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            collection_id = data['collection_id']
            file_ids = data.get('file_ids')
            filters = data.get('filters')
            try:
                count = await self.ap.rag_runtime_service.vector_delete(
                    execution_context,
                    collection_id,
                    file_ids,
                    filters,
                )
                return handler.ActionResponse.success(data={'count': count})
            except Exception as e:
                return _make_rag_error_response(
                    e,
                    'VectorStoreError',
                    collection_id=collection_id,
                )

        @self.action(PluginToRuntimeAction.VECTOR_LIST)
        async def vector_list(data: dict[str, Any]) -> handler.ActionResponse:
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            collection_id = data['collection_id']
            filters = data.get('filters')
            limit = data.get('limit', 20)
            offset = data.get('offset', 0)
            try:
                items, total = await self.ap.rag_runtime_service.vector_list(
                    execution_context,
                    collection_id,
                    filters,
                    limit,
                    offset,
                )
                return handler.ActionResponse.success(data={'items': items, 'total': total})
            except Exception as e:
                return _make_rag_error_response(
                    e,
                    'VectorStoreError',
                    collection_id=collection_id,
                )

        @self.action(PluginToRuntimeAction.GET_KNOWLEDEGE_FILE_STREAM)
        async def get_knowledge_file_stream(data: dict[str, Any]) -> handler.ActionResponse:
            action_context, identity = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            installation_binding = InstallationBinding(
                instance_uuid=action_context.instance_uuid,
                workspace_uuid=action_context.workspace_uuid,
                placement_generation=action_context.placement_generation,
                installation_uuid=identity.installation_uuid,
                runtime_revision=identity.runtime_revision,
                artifact_digest=identity.artifact_digest,
            )
            storage_path = data['storage_path']
            try:
                content_bytes = await self.ap.rag_runtime_service.get_file_stream(
                    execution_context,
                    storage_path,
                    plugin_id=f'{identity.plugin_author}/{identity.plugin_name}',
                )
                # Storage I/O may outlive installation/grant revocation. Never start
                # the binary transfer under stale authority after the await.
                await self._require_plugin_action_context()
                await self._require_active_action_context(action_context)
                from ..api.application.plugin_permissions import authorize_action

                await authorize_action(
                    self.ap, installation_binding, PluginToRuntimeAction.GET_KNOWLEDEGE_FILE_STREAM.value, data
                )
                file_key = await self.send_file(
                    content_bytes,
                    '',
                    action_context=installation_binding,
                )
                return handler.ActionResponse.success(data={'file_key': file_key})
            except Exception as e:
                return _make_rag_error_response(e, 'FileServiceError', storage_path=storage_path)

        @self.action(PluginToRuntimeAction.LIST_PARSERS)
        async def list_parsers(data: dict[str, Any]) -> handler.ActionResponse:
            """Plugin requests host to list available parser plugins."""
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            mime_type = data.get('mime_type')
            try:
                parsers = await self.ap.knowledge_service.list_parsers(
                    execution_context,
                    mime_type,
                )
                return handler.ActionResponse.success(data={'parsers': parsers})
            except Exception as e:
                return _make_rag_error_response(e, 'ParserDiscoveryError', mime_type=mime_type)

        @self.action(PluginToRuntimeAction.INVOKE_PARSER)
        async def invoke_parser(data: dict[str, Any]) -> handler.ActionResponse:
            """Plugin requests host to invoke a parser plugin."""
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            plugin_author = data['plugin_author']
            plugin_name = data['plugin_name']
            storage_path = data['storage_path']
            mime_type = data.get('mime_type', 'application/octet-stream')
            filename = data.get('filename', '')
            metadata = data.get('metadata', {})
            try:
                # Read file from storage
                file_bytes = await self.ap.rag_runtime_service.get_file_stream(
                    execution_context,
                    storage_path,
                )
                context_data = {
                    'mime_type': mime_type,
                    'filename': filename,
                    'metadata': metadata,
                }
                await self.ap.plugin_connector.require_workspace_context(execution_context)
                result = await self.ap.plugin_connector.call_parser(
                    f'{plugin_author}/{plugin_name}', context_data, file_bytes
                )
                return handler.ActionResponse.success(data=result)
            except Exception as e:
                return _make_rag_error_response(e, 'ParserError')

        # ================= Knowledge Base Query APIs =================

        @self.action(PluginToRuntimeAction.LIST_KNOWLEDGE_BASES)
        async def list_knowledge_bases(data: dict[str, Any]) -> handler.ActionResponse:
            """List knowledge bases visible to the bound Workspace."""
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            details = await self.ap.rag_mgr.get_all_knowledge_base_details(execution_context)
            knowledge_bases = [
                {
                    'uuid': kb['uuid'],
                    'name': kb['name'],
                    'description': kb.get('description') or '',
                }
                for kb in details
            ]
            return handler.ActionResponse.success(data={'knowledge_bases': knowledge_bases})

        @self.action(PluginToRuntimeAction.RETRIEVE_KNOWLEDGE)
        async def retrieve_knowledge(data: dict[str, Any]) -> handler.ActionResponse:
            """Retrieve documents from any knowledge base.

            For Runner calls: requires run_id and validates kb_id against session.resources.knowledge_bases.
            For regular plugin calls: no run_id, unrestricted access (backward compatibility).

            Note: SDK RunnerAPIProxy.retrieve_knowledge calls this action with run_id.
            """
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            kb_id = data['kb_id']
            query_text = data['query_text']
            top_k = data.get('top_k', 5)
            filters = data.get('filters') or {}
            run_id = data.get('run_id')  # Optional: present for Runner calls
            caller_plugin_identity = data.get('caller_plugin_identity')  # Optional: for cross-plugin validation

            # Permission validation for Runner calls
            if run_id:
                session, error = await _validate_run_authorization(
                    run_id, 'knowledge_base', kb_id, self.ap, caller_plugin_identity, operation='retrieve'
                )
                if error:
                    return error

            kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(
                execution_context,
                kb_id,
            )
            if not kb:
                return handler.ActionResponse.error(
                    message=f'Knowledge base {kb_id} not found',
                )

            try:
                telemetry_features.increment(self.ap, 'kb', 'retrievals', execution_id=run_id or '')
                entries = await kb.retrieve(
                    execution_context,
                    query_text,
                    settings={
                        'top_k': top_k,
                        'filters': filters,
                    },
                )
                results = [entry.model_dump(mode='json') for entry in entries]
                return handler.ActionResponse.success(data={'results': results})
            except Exception as e:
                # The error only travels back to the calling plugin; log it so
                # operators can see why retrievals fail (kb.retrieve telemetry
                # carries no error text).
                self.ap.logger.warning(
                    f'Knowledge base retrieval failed: kb={kb_id} '
                    f'engine={kb.get_knowledge_engine_plugin_id()} {type(e).__name__}: {e}'
                )
                return _make_rag_error_response(e, 'RetrievalError', kb_id=kb_id)

        @self.action(PluginToRuntimeAction.LIST_PIPELINE_KNOWLEDGE_BASES)
        async def list_pipeline_knowledge_bases(data: dict[str, Any]) -> handler.ActionResponse:
            """List knowledge bases configured for the current query's pipeline."""
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            query_id = data['query_id']

            query = await self._resolve_query(data, action_context)
            if query is None:
                return handler.ActionResponse.error(
                    message=f'Query with query_id {query_id} not found',
                )

            kb_uuids = await _get_pipeline_knowledge_base_uuids(self.ap, query)

            knowledge_bases = []
            for kb_uuid in kb_uuids:
                kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(
                    execution_context,
                    kb_uuid,
                )
                if kb:
                    knowledge_bases.append(
                        {
                            'uuid': kb.get_uuid(),
                            'name': kb.get_name(),
                            'description': kb.knowledge_base_entity.description or '',
                        }
                    )

            return handler.ActionResponse.success(data={'knowledge_bases': knowledge_bases})

        @self.action(PluginToRuntimeAction.RETRIEVE_KNOWLEDGE_BASE)
        async def retrieve_knowledge_base(data: dict[str, Any]) -> handler.ActionResponse:
            """Retrieve documents from a knowledge base within the current run or query scope.

            For Runner calls: requires run_id and validates kb_id against session.resources.knowledge_bases.
            For regular plugin calls: no run_id, validates against pipeline's configured knowledge bases.

            Note: This action has dual validation paths:
            - Runner: uses session_registry for permission check
            - Regular plugin: uses RunnerConfigResolver.resolve_runner_config for pipeline-level check
            """
            action_context, _ = await self._require_plugin_action_context()
            execution_context = self._execution_context(action_context)
            query_id = data.get('query_id')
            kb_id = data['kb_id']
            query_text = data['query_text']
            top_k = data.get('top_k', 5)
            filters = data.get('filters') or {}
            run_id = data.get('run_id')  # Optional: present for Runner calls
            caller_plugin_identity = data.get('caller_plugin_identity')  # Optional: for cross-plugin validation
            session = None
            query = None

            # Permission validation for Runner calls
            if run_id:
                session, error = await _validate_run_authorization(
                    run_id, 'knowledge_base', kb_id, self.ap, caller_plugin_identity, operation='retrieve'
                )
                if error:
                    return error
                query = _resolve_action_query(
                    data,
                    session,
                    self.ap,
                    self._require_runtime_action_context(),
                )
            else:
                query = await self._resolve_query(data, action_context)
                if query is None:
                    return handler.ActionResponse.error(
                        message=f'Query with query_id {query_id} not found',
                    )

                # Regular plugin call: validate against the runner binding's
                # schema-defined KB selectors or the preprocessed query scope.
                allowed_kb_uuids = await _get_pipeline_knowledge_base_uuids(self.ap, query)

                if kb_id not in allowed_kb_uuids:
                    return handler.ActionResponse.error(
                        message=f'Knowledge base {kb_id} is not configured for this pipeline',
                    )

            kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(
                execution_context,
                kb_id,
            )
            if not kb:
                return handler.ActionResponse.error(
                    message=f'Knowledge base {kb_id} not found',
                )

            try:
                settings: dict[str, Any] = {
                    'top_k': top_k,
                    'filters': filters,
                }
                if query is not None:
                    session_name = f'{query.session.launcher_type.value}_{query.session.launcher_id}'
                    settings.update(
                        {
                            'session_name': session_name,
                            'bot_uuid': query.bot_uuid or '',
                            'sender_id': str(query.sender_id),
                        }
                    )
                telemetry_features.increment(self.ap, 'kb', 'retrievals', query=query, execution_id=run_id or '')
                entries = await kb.retrieve(
                    execution_context,
                    query_text,
                    settings=settings,
                )
                results = [entry.model_dump(mode='json') for entry in entries]
                return handler.ActionResponse.success(data={'results': results})
            except Exception as e:
                # The error only travels back to the calling plugin; log it so
                # operators can see why retrievals fail (kb.retrieve telemetry
                # carries no error text).
                self.ap.logger.warning(
                    f'Knowledge base retrieval failed: kb={kb_id} '
                    f'engine={kb.get_knowledge_engine_plugin_id()} {type(e).__name__}: {e}'
                )
                return _make_rag_error_response(e, 'RetrievalError', kb_id=kb_id)

        # ================= Agent History/Event APIs =================

        @self.action(PluginToRuntimeAction.GET_PROMPT)
        async def get_prompt(data: dict[str, Any]) -> handler.ActionResponse:
            """Return the current run's effective prompt after PromptPreProcessing."""
            run_id = data.get('run_id')
            caller_plugin_identity = data.get('caller_plugin_identity')

            if not run_id:
                return handler.ActionResponse.error(message='run_id is required')

            session, error = await _validate_agent_run_session(
                run_id,
                caller_plugin_identity,
                self.ap,
                'Get prompt',
                api_capability='prompt_get',
            )
            if error:
                return error

            query = _resolve_action_query(
                data,
                session,
                self.ap,
                self._require_runtime_action_context(),
            )
            if query is None:
                return handler.ActionResponse.error(
                    message=f'Query for run_id {run_id} not found or expired',
                )

            prompt = getattr(query, 'prompt', None)
            messages = getattr(prompt, 'messages', []) or []
            from ..pipeline.preproc.prompt_context import PREPROCESSED_SYSTEM_CONTEXT

            system_context = (getattr(query, 'variables', None) or {}).get(PREPROCESSED_SYSTEM_CONTEXT, [])
            return handler.ActionResponse.success(
                data={
                    'prompt': [
                        message.model_dump(mode='json') if hasattr(message, 'model_dump') else message
                        for message in messages
                    ]
                    + system_context,
                }
            )

        agent_pull_actions.register(self)
        runner_actions.register(self)
        from . import box_actions, input_attachment_actions

        box_actions.register(self)
        input_attachment_actions.register(self)
        agent_state_actions.register(self)

        @self.action(CommonAction.PING)
        async def ping(data: dict[str, Any]) -> handler.ActionResponse:
            """Ping"""
            return handler.ActionResponse.success(
                data={
                    'pong': 'pong',
                },
            )

        @self.action(PluginToRuntimeAction.LIST_PLUGINS_MANIFEST)
        async def list_plugins_manifest(data: dict[str, Any]) -> handler.ActionResponse:
            await self.ap.plugin_connector.require_workspace_context(
                self._execution_context(self.current_action_context)
            )
            plugins = await self.ap.plugin_connector.list_plugins()
            return handler.ActionResponse.success(data={'plugins': [plugin['manifest'] for plugin in plugins]})

        @self.action(PluginToRuntimeAction.LIST_COMMANDS)
        async def list_commands(data: dict[str, Any]) -> handler.ActionResponse:
            await self.ap.plugin_connector.require_workspace_context(
                self._execution_context(self.current_action_context)
            )
            commands = await self.ap.plugin_connector.list_commands()
            return handler.ActionResponse.success(data={'commands': [command.model_dump() for command in commands]})

        @self.action(PluginToRuntimeAction.LIST_TOOLS)
        async def list_tools(data: dict[str, Any]) -> handler.ActionResponse:
            from ..api.application.plugin_permissions import effective_grants, load_installation

            binding = self.current_action_context
            setting = await load_installation(self.ap, binding.workspace_uuid, binding.installation_uuid)
            grants = effective_grants(self.ap, setting)['capabilities']
            execution = self._execution_context(binding)
            await self.ap.plugin_connector.require_workspace_context(execution)
            tools = []
            if 'plugin_tools' in grants:
                tools.extend(tool.to_plain_dict() for tool in await self.ap.plugin_connector.list_tools())
            catalog = await self.ap.tool_mgr.get_resolved_tool_catalog(execution, include_mcp_resource_tools=True)
            tools.extend(
                item
                for item in catalog
                if {'mcp': 'mcp', 'builtin': 'sandbox', 'skill': 'sandbox'}.get(item['source']) in grants
            )
            return handler.ActionResponse.success(data={'tools': tools})

        @self.action(PluginToRuntimeAction.LIST_APPLICATION_OPERATIONS)
        async def list_application_operations(data: dict[str, Any]) -> handler.ActionResponse:
            from ..api.application.plugin_permissions import installation_context
            from ..api.application.granted_operations import list_granted, domains

            context = await installation_context(self.ap, self.current_action_context, run_id=data.get('run_id'))
            operations = list_granted(self.ap, context, consumer='processor')
            return handler.ActionResponse.success(
                data={
                    'operations': [operation.as_dict() for operation in operations],
                    'domains': domains(operations),
                }
            )

        @self.action(PluginToRuntimeAction.CALL_APPLICATION_OPERATION)
        async def call_application_operation(data: dict[str, Any]) -> handler.ActionResponse:
            from ..api.application.plugin_permissions import installation_context, fail
            from ..api.application.granted_operations import call

            context = await installation_context(self.ap, self.current_action_context, run_id=data.get('run_id'))
            operation_id = data['operation_id']
            if operation_id not in context.allowed_operation_ids:
                fail('permission_denied', 'Workspace operation has not been granted', denied_operations=[operation_id])
            if operation_id.startswith('artifact.') and data.get('run_id'):
                session, error = await _validate_agent_run_session(
                    data['run_id'], data.get('caller_plugin_identity'), self.ap, 'Artifact'
                )
                if error:
                    return error
                frozen = {item['id'] for item in session['authorization'].get('workspace_operations', [])}
                if operation_id not in frozen:
                    fail(
                        'permission_denied',
                        'Workspace operation has not been granted',
                        denied_operations=[operation_id],
                    )
            if operation_id.startswith('schedule.') and data.get('run_id'):
                session, error = await _validate_agent_run_session(
                    data['run_id'], data.get('caller_plugin_identity'), self.ap, 'Scheduled task'
                )
                if error:
                    return error
                frozen = {item['id'] for item in session['authorization'].get('workspace_operations', [])}
                if operation_id not in frozen:
                    fail(
                        'permission_denied',
                        'Workspace operation has not been granted for this agent run',
                        denied_operations=[operation_id],
                    )
                origin = data.get('origin_schedule_task_uuid')
                if origin:
                    from importlib import import_module

                    guard = import_module('langbot.pkg.schedule.spi').RecursionGuard(max_depth=2)
                    arguments = data.get('arguments') or {}
                    target = arguments.get('schedule_uuid') or arguments.get('task_uuid')
                    guard.check(
                        origin_schedule_task_uuid=str(origin),
                        target_task_uuid=str(target) if target is not None else None,
                        trigger_depth=int(data.get('trigger_depth', 0) or 0),
                        explicit_allow=bool(data.get('allow_schedule_recursion')),
                    ) or fail('permission_denied', 'Recursive scheduled task operation is not allowed')
            result = await call(self.ap, context, operation_id, data.get('arguments', {}), consumer='processor')
            return handler.ActionResponse.success(data=result)

        self._secure_plugin_actions()

    @contextlib.contextmanager
    def installation_scope(self, binding: InstallationBinding | None):
        """Attach one immutable installation tuple to nested wire actions."""

        token = self._outbound_installation_context.set(binding)
        try:
            yield
        finally:
            self._outbound_installation_context.reset(token)

    def register_installation_binding(
        self,
        binding: InstallationBinding,
        *,
        plugin_author: str,
        plugin_name: str,
    ) -> None:
        """Install Core's current desired-state fence for inbound actions."""

        existing = self._installation_bindings.get(binding.installation_uuid)
        if existing is not None:
            existing_binding = existing[0]
            if existing_binding.workspace_uuid != binding.workspace_uuid:
                raise ValueError('Plugin installation cannot move between Workspaces')
            if binding.placement_generation < existing_binding.placement_generation or (
                binding.placement_generation == existing_binding.placement_generation
                and binding.runtime_revision < existing_binding.runtime_revision
            ):
                raise ValueError('Cannot register a stale plugin installation binding')
        self._installation_bindings[binding.installation_uuid] = (
            binding,
            _PluginInstallationIdentity(
                workspace_uuid=binding.workspace_uuid,
                plugin_author=plugin_author,
                plugin_name=plugin_name,
                installation_uuid=binding.installation_uuid,
                runtime_revision=binding.runtime_revision,
                artifact_digest=binding.artifact_digest,
            ),
        )

    def unregister_installation_binding(self, binding: InstallationBinding) -> None:
        existing = self._installation_bindings.get(binding.installation_uuid)
        if existing is not None and existing[0] == binding:
            self._installation_bindings.pop(binding.installation_uuid, None)

    def _outbound_action_data(self, data: dict[str, Any]) -> dict[str, Any]:
        """Only Core-issued correlations may enter a new outbound invocation."""
        return data

    def resolve_outbound_action_context(
        self,
        action_context: InstallationBinding | ActionContext | dict[str, Any] | None,
    ) -> InstallationBinding | ActionContext | None:
        if action_context is not None:
            return super().resolve_outbound_action_context(action_context)
        scoped_context = self._outbound_installation_context.get()
        if scoped_context is not _OUTBOUND_INSTALLATION_CONTEXT_UNSET:
            return typing.cast(InstallationBinding | None, scoped_context)
        inbound_context = self.current_action_context
        if inbound_context is not None:
            return inbound_context
        return None

    def require_outbound_installation_context(self) -> InstallationBinding:
        binding = self._outbound_installation_context.get(None)
        if not isinstance(binding, InstallationBinding):
            raise ValueError('Host plugin action requires an InstallationBinding scope')
        return binding

    async def ping(self) -> dict[str, Any]:
        """Ping the runtime"""
        with self.installation_scope(None):
            return await self.call_action(
                CommonAction.PING,
                {},
                timeout=10,
            )

    async def set_runtime_config(
        self,
        *,
        runtime_identity: RuntimeIdentity,
        worker_policy: PluginWorkerPolicy,
        runtime_profile: typing.Literal['oss_dev', 'shared'],
        cloud_service_url: str | None,
    ) -> dict[str, Any]:
        """Push the instance-scoped, immutable Runtime handshake."""

        runtime_config = RuntimeConfig(
            runtime_identity=runtime_identity,
            worker_policy=worker_policy,
            runtime_profile=runtime_profile,
            cloud_service_url=cloud_service_url,
        )
        self.supports_event_batch = False
        with self.installation_scope(None):
            result = await self.call_action(
                LangBotToRuntimeAction.SET_RUNTIME_CONFIG,
                runtime_config.model_dump(exclude_none=True),
                timeout=10,
            )
        self.supports_event_batch = result.get('event_batch') is True
        self.supports_log_trace = result.get('log_trace') is True
        return result

    async def get_storage_analysis(self) -> dict[str, Any]:
        """Return instance-scoped filesystem usage measured by Plugin Runtime."""

        with self.installation_scope(None):
            return await self.call_action(
                LangBotToRuntimeAction.GET_STORAGE_ANALYSIS,
                {},
                timeout=60,
            )

    async def reconcile_plugin_installations(
        self,
        installations: tuple[PluginInstallationDesiredState, ...],
        *,
        timeout: float = 300,
    ) -> dict[str, Any]:
        request = ReconcilePluginInstallationsRequest(installations=installations)
        with self.installation_scope(None):
            return await self.call_action(
                LangBotToRuntimeAction.RECONCILE_PLUGIN_INSTALLATIONS,
                request.model_dump(),
                timeout=timeout,
            )

    async def apply_plugin_installation(
        self,
        binding: InstallationBinding,
        *,
        artifact_package: bytes | None,
        enabled: bool,
        execution_mode: PluginExecutionMode = PluginExecutionMode.DEDICATED,
    ) -> dict[str, Any]:
        with self.installation_scope(binding):
            artifact_file_key = None
            if artifact_package is not None:
                artifact_file_key = await self.send_file(artifact_package, 'lbpkg')
            request = ApplyPluginInstallationRequest(
                artifact_file_key=artifact_file_key,
                enabled=enabled,
                execution_mode=execution_mode,
            )
            return await self.call_action(
                LangBotToRuntimeAction.APPLY_PLUGIN_INSTALLATION,
                request.model_dump(exclude_none=True),
                timeout=600,  # dependency install can be slow
            )

    async def remove_plugin_installation(
        self,
        binding: InstallationBinding,
    ) -> dict[str, Any]:
        with self.installation_scope(binding):
            return await self.call_action(
                LangBotToRuntimeAction.REMOVE_PLUGIN_INSTALLATION,
                RemovePluginInstallationRequest().model_dump(),
                timeout=120,
            )

    async def install_plugin(
        self, install_source: str, install_info: dict[str, Any]
    ) -> typing.AsyncGenerator[dict[str, Any], None]:
        """Install plugin"""
        gen = self.call_action_generator(
            LangBotToRuntimeAction.INSTALL_PLUGIN,
            {
                'install_source': install_source,
                'install_info': install_info,
            },
            timeout=600,  # dependency install can be slow
        )

        async for ret in gen:
            yield ret

    async def upgrade_plugin(self, plugin_author: str, plugin_name: str) -> typing.AsyncGenerator[dict[str, Any], None]:
        """Upgrade plugin"""
        gen = self.call_action_generator(
            LangBotToRuntimeAction.UPGRADE_PLUGIN,
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
            },
            timeout=600,  # dependency install can be slow
        )

        async for ret in gen:
            yield ret

    async def delete_plugin(self, plugin_author: str, plugin_name: str) -> typing.AsyncGenerator[dict[str, Any], None]:
        """Delete plugin"""
        gen = self.call_action_generator(
            LangBotToRuntimeAction.DELETE_PLUGIN,
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
            },
        )

        async for ret in gen:
            yield ret

    async def list_plugins(self) -> list[dict[str, Any]]:
        """List plugins"""
        result = await self.call_action(
            LangBotToRuntimeAction.LIST_PLUGINS,
            {},
            timeout=10,
        )

        return result['plugins']

    async def get_plugin_info(self, author: str, plugin_name: str) -> dict[str, Any]:
        """Get plugin"""
        result = await self.call_action(
            LangBotToRuntimeAction.GET_PLUGIN_INFO,
            {
                'author': author,
                'plugin_name': plugin_name,
            },
            timeout=10,
        )
        return result['plugin']

    async def set_plugin_config(self, plugin_author: str, plugin_name: str, config: dict[str, Any]) -> dict[str, Any]:
        """Set plugin config"""
        action_context = self.require_outbound_installation_context()
        # update plugin setting
        await self.ap.persistence_mgr.execute_async(
            sqlalchemy.update(persistence_plugin.PluginSetting)
            .where(persistence_plugin.PluginSetting.workspace_uuid == action_context.workspace_uuid)
            .where(persistence_plugin.PluginSetting.plugin_author == plugin_author)
            .where(persistence_plugin.PluginSetting.plugin_name == plugin_name)
            .values(config=config)
        )

        # restart plugin
        gen = self.call_action_generator(
            LangBotToRuntimeAction.RESTART_PLUGIN,
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
            },
        )
        async for ret in gen:
            pass

        return {}

    async def emit_event(
        self,
        event_context: dict[str, Any],
        include_plugins: list[str] | None = None,
        *,
        installation_bindings: list[InstallationBinding] | None = None,
    ) -> dict[str, Any]:
        """Emit one event, optionally across an ordered negotiated installation batch."""
        data = {'event_context': event_context, 'include_plugins': include_plugins}
        if installation_bindings is not None:
            data['installation_bindings'] = [binding.model_dump() for binding in installation_bindings]
        return await self.call_action(
            LangBotToRuntimeAction.EMIT_EVENT,
            data,
            timeout=180 * (len(installation_bindings) if installation_bindings else 1),
            cancel_peer_on_cancel=installation_bindings is not None,
        )

    async def notify_plugin_diagnostic(self, diagnostic: dict[str, Any]) -> dict[str, Any]:
        """Notify the plugin runtime about a best-effort plugin diagnostic.

        This intentionally uses the raw protocol string instead of a SDK enum so
        LangBot can keep running with older langbot-plugin versions.
        """
        return await self.call_action(
            _langbot_to_runtime_action('PLUGIN_DIAGNOSTIC', 'plugin_diagnostic'),
            diagnostic,
            timeout=5,
        )

    async def list_tools(self, include_plugins: list[str] | None = None) -> list[dict[str, Any]]:
        """List tools"""
        result = await self.call_action(
            LangBotToRuntimeAction.LIST_TOOLS,
            {
                'include_plugins': include_plugins,
            },
            timeout=20,
        )

        return result['tools']

    async def list_runners(self, include_plugins: list[str] | None = None) -> list[dict[str, Any]]:
        """List agent runners from plugin runtime.

        Returns list of dicts with:
        - plugin_author
        - plugin_name
        - runner_name
        - manifest
        """
        result = await self.call_action(
            LangBotToRuntimeAction.LIST_RUNNERS,
            {
                'include_plugins': include_plugins,
            },
            timeout=20,
        )

        return result['runners']

    async def run_runner(
        self,
        plugin_author: str,
        plugin_name: str,
        runner_name: str,
        context: dict[str, Any],
    ) -> typing.AsyncGenerator[dict[str, Any], None]:
        """Run an Runner component.

        Yields RunnerResult dicts.
        """
        gen = self.call_action_generator(
            LangBotToRuntimeAction.RUN_RUNNER,
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
                'runner_name': runner_name,
                'context': context,
            },
            timeout=None,
        )

        async with contextlib.aclosing(gen):
            async for ret in gen:
                yield ret

    async def get_plugin_icon(self, plugin_author: str, plugin_name: str) -> dict[str, Any]:
        """Get plugin icon"""
        result = await self.call_action(
            LangBotToRuntimeAction.GET_PLUGIN_ICON,
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
            },
        )

        plugin_icon_file_key = result['plugin_icon_file_key']
        mime_type = result['mime_type']

        plugin_icon_bytes = await self.read_local_file(plugin_icon_file_key)

        await self.delete_local_file(plugin_icon_file_key)

        return {
            'plugin_icon_base64': (await asyncio.to_thread(base64.b64encode, plugin_icon_bytes)).decode('utf-8'),
            'mime_type': mime_type,
        }

    async def get_plugin_readme(self, plugin_author: str, plugin_name: str, language: str = 'en') -> str:
        """Get plugin readme"""
        try:
            result = await self.call_action(
                LangBotToRuntimeAction.GET_PLUGIN_README,
                {
                    'plugin_author': plugin_author,
                    'plugin_name': plugin_name,
                    'language': language,
                },
                timeout=20,
            )
        except Exception:
            self.ap.logger.exception('Failed to read plugin README for %s/%s', plugin_author, plugin_name)
            return ''

        readme_file_key = result.get('readme_file_key')
        if not readme_file_key:
            return ''

        readme_bytes = await self.read_local_file(readme_file_key)
        await self.delete_local_file(readme_file_key)

        return readme_bytes.decode('utf-8')

    async def get_plugin_logs(
        self,
        plugin_author: str,
        plugin_name: str,
        limit: int = 200,
        level: str | None = None,
    ) -> list[dict[str, Any]]:
        """Get recent log lines captured from the plugin's stderr."""
        try:
            result = await self.call_action(
                LangBotToRuntimeAction.GET_PLUGIN_LOGS,
                {
                    'plugin_author': plugin_author,
                    'plugin_name': plugin_name,
                    'limit': limit,
                    'level': level,
                },
                timeout=20,
            )
        except Exception:
            self.ap.logger.exception('Failed to read plugin logs for %s/%s', plugin_author, plugin_name)
            return []

        return result.get('logs', [])

    async def get_plugin_assets(self, plugin_author: str, plugin_name: str, filepath: str) -> dict[str, Any]:
        """Get plugin assets"""
        result = await self.call_action(
            LangBotToRuntimeAction.GET_PLUGIN_ASSETS_FILE,
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
                'file_path': filepath,
            },
            timeout=20,
        )
        asset_file_key = result['file_file_key']
        if not asset_file_key:
            return {
                'asset_base64': '',
                'mime_type': '',
            }
        mime_type = result['mime_type']
        asset_bytes = await self.read_local_file(asset_file_key)
        await self.delete_local_file(asset_file_key)
        return {
            'asset_base64': (await asyncio.to_thread(base64.b64encode, asset_bytes)).decode('utf-8'),
            'mime_type': mime_type,
        }

    async def handle_page_api(
        self,
        plugin_author: str,
        plugin_name: str,
        page_id: str,
        endpoint: str,
        method: str,
        body: Any = None,
    ) -> dict[str, Any]:
        """Forward a page API call to the plugin via runtime."""
        result = await self.call_action(
            LangBotToRuntimeAction.PAGE_API,
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
                'page_id': page_id,
                'endpoint': endpoint,
                'method': method,
                'body': body,
            },
            timeout=30,
        )
        return result

    async def handle_webhook_request(
        self,
        plugin_author: str,
        plugin_name: str,
        webhook_name: str,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        """Forward one public webhook request to the plugin via runtime."""
        return await self.call_action(
            LangBotToRuntimeAction.WEBHOOK_REQUEST,
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
                'webhook_name': webhook_name,
                'request': request,
            },
            timeout=35,
        )

    async def cleanup_plugin_data(self, plugin_author: str, plugin_name: str) -> None:
        """Cleanup plugin settings and binary storage"""
        action_context = self.require_outbound_installation_context()
        # Delete plugin settings
        await self.ap.persistence_mgr.execute_async(
            sqlalchemy.delete(persistence_plugin.PluginSetting)
            .where(persistence_plugin.PluginSetting.workspace_uuid == action_context.workspace_uuid)
            .where(persistence_plugin.PluginSetting.plugin_author == plugin_author)
            .where(persistence_plugin.PluginSetting.plugin_name == plugin_name)
        )

        # Delete all binary storage for this plugin
        owner = f'{plugin_author}/{plugin_name}'
        await self.ap.persistence_mgr.execute_async(
            sqlalchemy.delete(persistence_bstorage.BinaryStorage)
            .where(persistence_bstorage.BinaryStorage.workspace_uuid == action_context.workspace_uuid)
            .where(persistence_bstorage.BinaryStorage.owner_type == 'plugin')
            .where(persistence_bstorage.BinaryStorage.owner == owner)
        )

    async def call_tool(
        self,
        tool_name: str,
        parameters: dict[str, Any],
        session: dict[str, Any],
        query_id: int,
        include_plugins: list[str] | None = None,
        query_uuid: str | None = None,
    ) -> dict[str, Any]:
        """Call tool"""
        query_ref: dict[str, Any] = {'query_id': query_id}
        if query_uuid is not None:
            query_ref['query_uuid'] = query_uuid
        from ..api.application.plugin_audit import outbound_tool_call
        from langbot_plugin.api.proxies.invocation import AUDIT_CORRELATION_FIELD

        binding = self.resolve_outbound_action_context(None)
        scope = (
            outbound_tool_call(self.ap, binding)
            if isinstance(binding, InstallationBinding)
            else contextlib.nullcontext(None)
        )
        with scope as correlation:
            result = await self.call_action(
                LangBotToRuntimeAction.CALL_TOOL,
                {
                    'tool_name': tool_name,
                    'tool_parameters': parameters,
                    'session': session,
                    **query_ref,
                    'include_plugins': include_plugins,
                    **({AUDIT_CORRELATION_FIELD: correlation} if correlation is not None else {}),
                },
                timeout=180,
            )

        return result['tool_response']

    async def list_plugin_registrations(self, include_plugins):
        from langbot_plugin.entities.io.errors import ActionCallError

        action = getattr(LangBotToRuntimeAction, 'LIST_PLUGIN_REGISTRATIONS', None)
        if action is None:
            return None
        try:
            result = await self.call_action(action, {'include_plugins': include_plugins}, timeout=10)
        except ActionCallError as exc:
            if f'Action {action.value} not found' in str(exc):
                return None
            raise
        return result['plugins']

    async def list_commands(self, include_plugins: list[str] | None = None) -> list[dict[str, Any]]:
        """List commands"""
        result = await self.call_action(
            LangBotToRuntimeAction.LIST_COMMANDS,
            {
                'include_plugins': include_plugins,
            },
            timeout=10,
        )
        return result['commands']

    async def execute_command(
        self, command_context: dict[str, Any], include_plugins: list[str] | None = None
    ) -> typing.AsyncGenerator[dict[str, Any], None]:
        """Execute command"""
        gen = self.call_action_generator(
            LangBotToRuntimeAction.EXECUTE_COMMAND,
            {
                'command_context': command_context,
                'include_plugins': include_plugins,
            },
            timeout=180,
        )

        async with contextlib.aclosing(gen):
            async for ret in gen:
                yield ret

    async def retrieve_knowledge(
        self,
        plugin_author: str,
        plugin_name: str,
        retriever_name: str,
        retrieval_context: dict[str, Any],
    ) -> dict[str, Any]:
        """Retrieve knowledge"""
        result = await self.call_action(
            LangBotToRuntimeAction.RETRIEVE_KNOWLEDGE,
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
                'retriever_name': retriever_name,
                'retrieval_context': retrieval_context,
            },
            timeout=180,
        )
        return result

    async def get_debug_info(self, execution_context: ExecutionContext) -> dict[str, Any]:
        """Get debug information including debug key and WS URL"""
        action_context = ActionContext(
            instance_uuid=execution_context.instance_uuid,
            workspace_uuid=execution_context.workspace_uuid,
            placement_generation=execution_context.placement_generation,
        )
        result = await self.call_action(
            LangBotToRuntimeAction.GET_DEBUG_INFO,
            {},
            timeout=10,
            action_context=action_context,
        )
        return result

    async def get_plugin_package(
        self,
        plugin_author: str,
        plugin_name: str,
        *,
        manifest_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a ``.lbpkg`` from a debug plugin's live source tree.

        The Runtime returns the package over the file-transfer channel; the
        bytes are read back here so callers receive the package inline.
        """
        result = await self.call_action(
            _langbot_to_runtime_action('BUILD_PLUGIN_PACKAGE', 'build_plugin_package'),
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
                'manifest_overrides': manifest_overrides or {},
            },
            timeout=300,
        )
        package_file_key = result.get('package_file_key')
        package_bytes = b''
        if package_file_key:
            package_bytes = await self.read_local_file(package_file_key)
            await self.delete_local_file(package_file_key)
        return {
            'package': package_bytes,
            'filename': result.get('filename', ''),
            'metadata': result.get('metadata', {}),
            'manifest': result.get('manifest', {}),
        }

    async def git_sync_plugin(
        self,
        plugin_author: str,
        plugin_name: str,
        *,
        repo_url: str = '',
        token: str = '',
        branch: str = '',
        commit_message: str = '',
        manifest_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Commit and push a debug plugin's working directory to GitHub."""
        return await self.call_action(
            _langbot_to_runtime_action('GIT_SYNC_PLUGIN', 'git_sync_plugin'),
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
                'repo_url': repo_url,
                'token': token,
                'branch': branch,
                'commit_message': commit_message,
                'manifest_overrides': manifest_overrides or {},
            },
            timeout=300,
        )

    # ================= RAG Capability Callers (LangBot -> Runtime) =================

    async def rag_ingest_document(
        self, plugin_author: str, plugin_name: str, context_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Send INGEST_DOCUMENT action to runtime."""
        result = await self.call_action(
            LangBotToRuntimeAction.RAG_INGEST_DOCUMENT,
            {'plugin_author': plugin_author, 'plugin_name': plugin_name, 'context': context_data},
            timeout=1200,  # Ingestion can be slow for large documents
        )
        return result

    async def rag_delete_document(self, plugin_author: str, plugin_name: str, document_id: str, kb_id: str) -> bool:
        result = await self.call_action(
            LangBotToRuntimeAction.RAG_DELETE_DOCUMENT,
            {'plugin_author': plugin_author, 'plugin_name': plugin_name, 'document_id': document_id, 'kb_id': kb_id},
            timeout=30,
        )
        return result.get('success', False)

    async def rag_on_kb_create(
        self, plugin_author: str, plugin_name: str, kb_id: str, config: dict[str, Any]
    ) -> dict[str, Any]:
        """Notify plugin about KB creation."""
        result = await self.call_action(
            LangBotToRuntimeAction.RAG_ON_KB_CREATE,
            {'plugin_author': plugin_author, 'plugin_name': plugin_name, 'kb_id': kb_id, 'config': config},
            timeout=30,
        )
        return result

    async def rag_on_kb_delete(self, plugin_author: str, plugin_name: str, kb_id: str) -> dict[str, Any]:
        """Notify plugin about KB deletion."""
        result = await self.call_action(
            LangBotToRuntimeAction.RAG_ON_KB_DELETE,
            {'plugin_author': plugin_author, 'plugin_name': plugin_name, 'kb_id': kb_id},
            timeout=30,
        )
        return result

    async def get_rag_creation_schema(self, plugin_author: str, plugin_name: str) -> dict[str, Any]:
        return await self.call_action(
            LangBotToRuntimeAction.GET_RAG_CREATION_SETTINGS_SCHEMA,
            {'plugin_author': plugin_author, 'plugin_name': plugin_name},
            timeout=10,
        )

    async def get_rag_retrieval_schema(self, plugin_author: str, plugin_name: str) -> dict[str, Any]:
        return await self.call_action(
            LangBotToRuntimeAction.GET_RAG_RETRIEVAL_SETTINGS_SCHEMA,
            {'plugin_author': plugin_author, 'plugin_name': plugin_name},
            timeout=10,
        )

    async def list_knowledge_engines(self) -> list[dict[str, Any]]:
        """List all available Knowledge Engines from plugins."""
        result = await self.call_action(LangBotToRuntimeAction.LIST_KNOWLEDGE_ENGINES, {}, timeout=60)
        return result.get('engines', [])

    # ================= Parser Capability Callers (LangBot -> Runtime) =================

    async def list_parsers(self) -> list[dict[str, Any]]:
        """List all available parsers from plugins."""
        result = await self.call_action(LangBotToRuntimeAction.LIST_PARSERS, {}, timeout=60)
        return result.get('parsers', [])

    async def parse_document(
        self, plugin_author: str, plugin_name: str, context_data: dict[str, Any], file_bytes: bytes
    ) -> dict[str, Any]:
        """Send PARSE_DOCUMENT action to runtime.

        Sends file content via chunked FILE_CHUNK transfer, then invokes
        the PARSE_DOCUMENT action with a file_key reference.
        """
        # Send file to runtime via chunked transfer
        file_key = await self.send_file(file_bytes, '')

        # Include file_key in context_data for the runtime to read
        context_data['file_key'] = file_key

        result = await self.call_action(
            LangBotToRuntimeAction.PARSE_DOCUMENT,
            {'plugin_author': plugin_author, 'plugin_name': plugin_name, 'context': context_data},
            timeout=300,
        )
        return result
