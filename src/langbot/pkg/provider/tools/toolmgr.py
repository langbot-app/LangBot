from __future__ import annotations

import typing
import time
import asyncio
import inspect
from typing import TYPE_CHECKING

import langbot_plugin.api.entities.builtin.resource.tool as resource_tool
from langbot_plugin.api.entities.events import pipeline_query

from . import loader as tool_loader
from .errors import ToolNotFoundError
from ...pipeline.pool import get_query_execution_context
from ...api.http.service.tenant import TenantContext
from ...telemetry import features as telemetry_features

if TYPE_CHECKING:
    from ...core import app
    from langbot.pkg.provider.tools.loaders import (
        mcp as mcp_loader,
        native as native_loader,
        plugin as plugin_loader,
        skill_authoring as skill_authoring_loader,
    )


TOOL_SOURCE_REFS_QUERY_KEY = '_host_tool_source_refs'


class ToolSourceRef(typing.TypedDict):
    """Stable Host-side identity for one tool implementation."""

    source: str
    source_id: str | None


class ToolManager:
    """LLM工具管理器"""

    ap: app.Application

    native_tool_loader: native_loader.NativeToolLoader
    plugin_tool_loader: plugin_loader.PluginToolLoader
    mcp_tool_loader: mcp_loader.MCPLoader
    skill_tool_loader: skill_authoring_loader.SkillToolLoader
    platform_tool_loader: typing.Any

    def __init__(self, ap: app.Application):
        self.ap = ap

    @staticmethod
    def _host_context(context: typing.Any) -> tool_loader.ToolExecutionContext:
        if isinstance(context, tool_loader.ToolExecutionContext):
            return context
        return tool_loader.ToolExecutionContext(execution_context=context)

    @classmethod
    def _execution_context(cls, context: typing.Any) -> typing.Any:
        return cls._host_context(context).execution_context

    @classmethod
    def _query_tool_context(cls, query: pipeline_query.Query) -> tool_loader.ToolExecutionContext:
        return tool_loader.ToolExecutionContext(
            execution_context=get_query_execution_context(query),
            query=query,
            run_session=getattr(query, '_agent_run_session', None),
        )

    async def get_platform_tool_resources(
        self,
        execution_context: typing.Any,
        event: typing.Any,
        selected_names: list[str],
        operations: list[str],
        interaction_enabled: bool = True,
    ) -> tuple[list[dict[str, typing.Any]], dict[str, typing.Any]]:
        """Project one Run/Event platform tool grant through the platform loader."""
        platform_loader = getattr(self, 'platform_tool_loader', None)
        if platform_loader is None:
            return [], {}
        from langbot.pkg.provider.tools.loaders.platform import PlatformToolRequest

        return await platform_loader.get_platform_tool_resources(
            PlatformToolRequest(
                execution_context=execution_context,
                event=event,
                selected_names=selected_names,
                operations=operations,
                interaction_enabled=interaction_enabled,
            )
        )

    async def _bind_plugin_workspace(self, context: TenantContext) -> None:
        """Select the tenant before any plugin catalog lookup.

        Tool discovery happens before invocation, so relying on ``call_tool``
        to bind the Workspace is too late and can expose another task's
        catalog in a shared Runtime.
        """

        context = self._execution_context(context)
        connector = getattr(self.ap, 'plugin_connector', None)
        require_context = getattr(connector, 'require_workspace_context', None)
        if require_context is None:
            return
        result = require_context(context)
        if inspect.isawaitable(result):
            await result

    async def _workspace_sandbox_available(self, context: TenantContext) -> bool:
        """Resolve the Workspace capability before exposing sandbox tools."""

        context = self._execution_context(context)
        box_service = getattr(self.ap, 'box_service', None)
        checker = getattr(box_service, 'is_workspace_sandbox_available', None)
        if not callable(checker):
            # Compatibility for OSS embedders and isolated manager tests. The
            # BoxService execution path remains the final authority.
            return True
        try:
            return bool(await checker(context))
        except Exception:
            return False

    @staticmethod
    def _sandbox_unavailable_result(name: str) -> dict[str, typing.Any]:
        return {
            'ok': False,
            'code': 'sandbox_unavailable',
            'tool': name,
            'message': 'This operation requires Box execution, but Box is not configured or available.',
        }

    async def initialize(self):
        from langbot.pkg.utils import importutil
        from langbot.pkg.provider.tools import loaders
        from langbot.pkg.provider.tools.loaders import (
            mcp as mcp_loader,
            native as native_loader,
            plugin as plugin_loader,
            skill_authoring as skill_authoring_loader,
        )

        importutil.import_modules_in_pkg(loaders)

        self.native_tool_loader = native_loader.NativeToolLoader(self.ap)
        await self.native_tool_loader.initialize()

        self.plugin_tool_loader = plugin_loader.PluginToolLoader(self.ap)
        await self.plugin_tool_loader.initialize()
        self.mcp_tool_loader = mcp_loader.MCPLoader(self.ap)
        await self.mcp_tool_loader.initialize()
        self.skill_tool_loader = skill_authoring_loader.SkillToolLoader(self.ap)
        await self.skill_tool_loader.initialize()
        from langbot.pkg.provider.tools.loaders import platform as platform_loader

        self.platform_tool_loader = platform_loader.PlatformToolLoader(self.ap)
        await self.platform_tool_loader.initialize()

    async def get_all_tools(
        self,
        context: TenantContext,
        bound_plugins: list[str] | None = None,
        bound_mcp_servers: list[str] | None = None,
        include_skill_authoring: bool = False,
        include_mcp_resource_tools: bool = True,
    ) -> list[resource_tool.LLMTool]:
        host_context = self._host_context(context)
        context = host_context.execution_context
        await self._bind_plugin_workspace(host_context)
        all_functions: list[resource_tool.LLMTool] = []

        sandbox_available = await self._workspace_sandbox_available(context)
        if sandbox_available:
            all_functions.extend(await self.native_tool_loader.get_tools())
        if include_skill_authoring:
            all_functions.extend(await self.skill_tool_loader.get_tools(sandbox_available=sandbox_available))
        all_functions.extend(await self.plugin_tool_loader.get_tools(bound_plugins))
        all_functions.extend(
            await self.mcp_tool_loader.get_tools(
                context,
                bound_mcp_servers,
                include_resource_tools=include_mcp_resource_tools,
            )
        )
        platform_loader = getattr(self, 'platform_tool_loader', None)
        if platform_loader is not None:
            all_functions.extend(await platform_loader.get_tools(host_context))

        return all_functions

    async def get_tool_catalog(
        self,
        context: TenantContext,
        bound_plugins: list[str] | None = None,
        bound_mcp_servers: list[str] | None = None,
        include_skill_authoring: bool = False,
        include_mcp_resource_tools: bool = False,
    ) -> list[dict[str, typing.Any]]:
        host_context = self._host_context(context)
        context = host_context.execution_context
        await self._bind_plugin_workspace(host_context)
        catalog: list[dict[str, typing.Any]] = []

        def append_tools(source: str, source_name: str, tools: list[resource_tool.LLMTool]) -> None:
            for tool in tools:
                catalog.append(
                    {
                        'name': tool.name,
                        'description': tool.description,
                        'human_desc': tool.human_desc,
                        'parameters': tool.parameters,
                        'source': source,
                        'source_name': source_name,
                    }
                )

        sandbox_available = await self._workspace_sandbox_available(context)
        if sandbox_available:
            append_tools('builtin', 'LangBot', await self.native_tool_loader.get_tools())
        if include_skill_authoring:
            append_tools(
                'skill',
                'LangBot',
                await self.skill_tool_loader.get_tools(sandbox_available=sandbox_available),
            )
        catalog.extend(await self.plugin_tool_loader.get_tool_catalog(bound_plugins))

        if self.mcp_tool_loader:
            for item in await self.mcp_tool_loader.get_tool_catalog(
                context,
                bound_mcp_servers,
                include_resource_tools=include_mcp_resource_tools,
            ):
                catalog.append(item)

        platform_loader = getattr(self, 'platform_tool_loader', None)
        if platform_loader is not None:
            catalog.extend(await platform_loader.get_tool_catalog(host_context))

        return catalog

    async def get_resolved_tool_catalog(
        self,
        context: TenantContext,
        bound_plugins: list[str] | None = None,
        bound_mcp_servers: list[str] | None = None,
        include_skill_authoring: bool = True,
        include_mcp_resource_tools: bool = False,
    ) -> list[dict[str, typing.Any]]:
        """Return scoped tools with one unambiguous implementation per name.

        LLM tool calls only carry a function name. If two implementations with
        the same name remain inside the current Host scope, choosing one by
        loader or registration order would authorize one resource and execute
        another. Such names are therefore omitted until the scope is narrowed.
        """
        catalog = await self.get_tool_catalog(
            context,
            bound_plugins,
            bound_mcp_servers,
            include_skill_authoring=include_skill_authoring,
            include_mcp_resource_tools=include_mcp_resource_tools,
        )
        tools_by_name: dict[str, list[dict[str, typing.Any]]] = {}
        for item in catalog:
            name = item.get('name')
            if isinstance(name, str) and name:
                tools_by_name.setdefault(name, []).append(item)

        resolved: list[dict[str, typing.Any]] = []
        for name, candidates in tools_by_name.items():
            implementations = {
                (str(item.get('source') or ''), self._normalize_source_id(item.get('source_id'))) for item in candidates
            }
            if len(implementations) != 1:
                self.ap.logger.warning(
                    f'Tool {name} is hidden because multiple implementations are visible: '
                    f'{sorted(implementations, key=lambda item: (item[0], item[1] or ""))}'
                )
                continue
            resolved.append(candidates[0])
        return resolved

    @staticmethod
    def _normalize_source_id(source_id: typing.Any) -> str | None:
        return source_id if isinstance(source_id, str) and source_id else None

    @classmethod
    def source_ref_from_catalog_item(cls, item: dict[str, typing.Any]) -> ToolSourceRef | None:
        source = item.get('source')
        if not isinstance(source, str) or not source:
            return None
        return {
            'source': source,
            'source_id': cls._normalize_source_id(item.get('source_id')),
        }

    @classmethod
    def source_refs_from_catalog(
        cls,
        catalog: typing.Iterable[dict[str, typing.Any]],
    ) -> dict[str, ToolSourceRef]:
        refs: dict[str, ToolSourceRef] = {}
        for item in catalog:
            name = item.get('name')
            ref = cls.source_ref_from_catalog_item(item)
            if isinstance(name, str) and name and ref is not None:
                refs[name] = ref
        return refs

    @staticmethod
    def tools_from_catalog(
        catalog: typing.Iterable[dict[str, typing.Any]],
    ) -> list[resource_tool.LLMTool]:
        """Materialize LLM schemas from an already authorized Host catalog."""
        return [
            resource_tool.LLMTool(
                name=item['name'],
                human_desc=item.get('human_desc') or item.get('description') or item['name'],
                description=item.get('description') or '',
                parameters=item.get('parameters') or {},
                func=lambda parameters: {},
            )
            for item in catalog
        ]

    @classmethod
    def bind_query_tool_sources(
        cls,
        query: pipeline_query.Query,
        catalog: typing.Iterable[dict[str, typing.Any]],
    ) -> None:
        catalog = list(catalog)
        query.variables = query.variables or {}
        query.variables[TOOL_SOURCE_REFS_QUERY_KEY] = cls.source_refs_from_catalog(catalog)
        # Keep Host metadata off the plugin wire; invocation still resolves its live source.
        object.__setattr__(query, '_host_tool_catalog', tuple(catalog))

    @staticmethod
    def get_query_tool_source(
        query: pipeline_query.Query,
        name: str,
    ) -> ToolSourceRef | None:
        variables = getattr(query, 'variables', None)
        if not isinstance(variables, dict):
            return None
        refs = variables.get(TOOL_SOURCE_REFS_QUERY_KEY)
        if not isinstance(refs, dict):
            return None
        ref = refs.get(name)
        if not isinstance(ref, dict):
            return None
        source = ref.get('source')
        if not isinstance(source, str) or not source:
            return None
        source_id = ref.get('source_id')
        return {
            'source': source,
            'source_id': source_id if isinstance(source_id, str) and source_id else None,
        }

    async def get_tool_by_name(self, context: TenantContext, name: str) -> tool_loader.ToolLookupResult | None:
        """Get tool by name from any active loader."""
        host_context = self._host_context(context)
        context = host_context.execution_context
        await self._bind_plugin_workspace(host_context)
        sandbox_available = await self._workspace_sandbox_available(context)
        if sandbox_available:
            tool = await self.native_tool_loader.get_tool(name)
            if tool:
                return tool
        for active_loader in (self.plugin_tool_loader,):
            tool = await active_loader.get_tool(name)
            if tool:
                return tool
        tool = await self.skill_tool_loader.get_tool(name, sandbox_available=sandbox_available)
        if tool:
            return tool

        platform_loader = getattr(self, 'platform_tool_loader', None)
        if platform_loader is not None:
            tool = await platform_loader.get_tool(name, host_context)
            if tool:
                return tool

        return await self.mcp_tool_loader.get_tool(context, name)

    async def get_tool_schema(
        self,
        context: TenantContext,
        name: str,
        source_ref: ToolSourceRef | None = None,
    ) -> tuple[str | None, dict | None]:
        """Return (description, parameters JSON schema) for a tool by name.

        Used by the host to prefill ToolResource so a runner can build LLM tool
        definitions without a separate get_tool_detail round-trip. All loaders
        return resource_tool.LLMTool, so no per-shape branching is needed.
        Returns (None, None) when the tool is not found.
        """
        host_context = self._host_context(context)
        tool = (
            await self.get_tool_by_source(host_context, name, source_ref)
            if source_ref
            else await self.get_tool_by_name(host_context, name)
        )
        if tool is None:
            return None, None
        return tool.description, (tool.parameters or None)

    async def get_tool_detail(
        self,
        context: TenantContext,
        name: str,
        source_ref: ToolSourceRef | None = None,
    ) -> dict | None:
        """Return the host-level tool detail shape for a tool by name.

        All loaders return resource_tool.LLMTool, so the shape is uniform:
        {name, description, human_desc, parameters}. Returns None when the tool
        is not found.
        """
        host_context = self._host_context(context)
        tool = (
            await self.get_tool_by_source(host_context, name, source_ref)
            if source_ref
            else await self.get_tool_by_name(host_context, name)
        )
        if tool is None:
            return None
        return {
            'name': tool.name,
            'description': tool.description,
            'human_desc': tool.human_desc,
            'parameters': tool.parameters or {},
        }

    async def get_tool_by_source(
        self,
        context: TenantContext,
        name: str,
        source_ref: ToolSourceRef,
    ) -> tool_loader.ToolLookupResult | None:
        """Resolve a tool only from the implementation frozen at authorization."""
        host_context = self._host_context(context)
        context = host_context.execution_context
        source = source_ref['source']
        source_id = source_ref.get('source_id')
        if source in {'builtin', 'native'}:
            if not await self._workspace_sandbox_available(context):
                return None
            return await self.native_tool_loader.get_tool(name)
        if source == 'skill':
            sandbox_available = await self._workspace_sandbox_available(context)
            return await self.skill_tool_loader.get_tool(name, sandbox_available=sandbox_available)
        if source == 'plugin':
            if not source_id:
                return None
            await self._bind_plugin_workspace(host_context)
            return await self.plugin_tool_loader.get_tool(name, source_id=source_id)
        if source == 'mcp':
            return await self.mcp_tool_loader.get_tool(context, name, source_id=source_id)
        if source == 'knowledge':
            from ...agent.runner.knowledge_tools import frozen_tool

            item = frozen_tool(host_context.run_session, 'detail', name)
            if source_id != name or not item:
                return None
            return resource_tool.LLMTool(
                name=name,
                human_desc=item['description'],
                description=item['description'],
                parameters=item['parameters'],
                func=lambda parameters: {},
            )
        if source == 'platform':
            platform_loader = getattr(self, 'platform_tool_loader', None)
            if platform_loader is None:
                return None
            return await platform_loader.get_tool(name, host_context)
        return None

    async def generate_tools_for_openai(self, use_funcs: list[resource_tool.LLMTool]) -> list:
        tools = []

        for function in use_funcs:
            function_schema = {
                'type': 'function',
                'function': {
                    'name': function.name,
                    'description': function.description,
                    'parameters': function.parameters,
                },
            }
            tools.append(function_schema)

        return tools

    def _get_query_session_id(self, query: pipeline_query.Query) -> str | None:
        launcher_type = getattr(query, 'launcher_type', None)
        launcher_id = getattr(query, 'launcher_id', None)
        if launcher_type is None or launcher_id is None:
            return None

        from ...pipeline.monitoring_helper import build_monitoring_session_id

        return build_monitoring_session_id(
            launcher_type,
            launcher_id,
            getattr(query, 'sender_id', None),
        )

    async def _record_tool_call(
        self,
        *,
        name: str,
        source: str,
        parameters: dict,
        query: pipeline_query.Query,
        duration_ms: int,
        status: str,
        result: typing.Any = None,
        error_message: str | None = None,
    ) -> None:
        monitoring_service = getattr(self.ap, 'monitoring_service', None)
        if not monitoring_service:
            return

        if source == 'knowledge':
            # Keep the receipt, not a second copy of Markdown, search terms or file listings.
            parameters = {
                key: parameters[key]
                for key in ('action', 'kb_uuid', 'file_id', 'expected_version')
                if key in parameters
            }
            if isinstance(result, dict):
                result = {key: result[key] for key in ('file_id', 'version', 'next_offset') if key in result}
        variables = getattr(query, 'variables', {}) or {}
        message_id = variables.get('_monitoring_message_id') if isinstance(variables, dict) else None
        bot_name = variables.get('_monitoring_bot_name') if isinstance(variables, dict) else None
        pipeline_name = variables.get('_monitoring_pipeline_name') if isinstance(variables, dict) else None

        try:
            await monitoring_service.record_tool_call(
                get_query_execution_context(query),
                tool_name=name,
                tool_source=source,
                duration=duration_ms,
                status=status,
                bot_id=getattr(query, 'bot_uuid', None),
                bot_name=bot_name,
                pipeline_name=pipeline_name,
                session_id=self._get_query_session_id(query),
                message_id=message_id,
                arguments=parameters,
                result=result,
                error_message=error_message,
            )
        except Exception as e:
            self.ap.logger.warning(f'Failed to record tool call: {e}')

    async def _invoke_tool_with_monitoring(
        self,
        *,
        source: str,
        name: str,
        parameters: dict,
        query: pipeline_query.Query,
        invoke: typing.Callable[[], typing.Awaitable[typing.Any]],
        source_id: str | None = None,
    ) -> typing.Any:
        from ...pipeline.activity import activity_enabled, notify_activity

        if activity_enabled(query, 'tool'):
            catalog = getattr(query, '_host_tool_catalog', ()) or ()
            matches = [
                entry
                for entry in catalog
                if entry.get('name') == name
                and entry.get('source') == source
                and (source_id is None or entry.get('source_id') == source_id)
            ]
            source_name = str(matches[0].get('source_name') or '') if len(matches) == 1 else ''
            if not source_name and source == 'plugin' and source_id:
                source_name = source_id
            await notify_activity(self.ap, query, 'tool', name, source=source, source_name=source_name)
        start_time = time.perf_counter()
        telemetry_features.increment(self.ap, 'tool_calls', source, query=query)
        try:
            result = await invoke()
        except asyncio.CancelledError:
            duration_ms = int((time.perf_counter() - start_time) * 1000)
            await self._record_tool_call(
                name=name,
                source=source,
                parameters=parameters,
                query=query,
                duration_ms=duration_ms,
                status='error',
                error_message='cancelled',
            )
            self._trace_tool_call(source=source, name=name, query=query, outcome='cancelled', error='cancelled')
            raise
        except Exception as e:
            duration_ms = int((time.perf_counter() - start_time) * 1000)
            await self._record_tool_call(
                name=name,
                source=source,
                parameters=parameters,
                query=query,
                duration_ms=duration_ms,
                status='error',
                error_message=str(e),
            )
            outcome = 'timeout' if isinstance(e, TimeoutError) else 'failed'
            self._trace_tool_call(
                source=source,
                name=name,
                query=query,
                outcome=outcome,
                error=str(e) or type(e).__name__,
            )
            raise

        duration_ms = int((time.perf_counter() - start_time) * 1000)
        outcome = 'success'
        failure = None
        if source == 'native' and isinstance(result, dict) and result.get('ok') is False:
            # Keep command output in the tool result, never in the shared trace.
            outcome = 'timeout' if result.get('status') == 'timed_out' else 'failed'
            failure = 'sandbox_timeout' if outcome == 'timeout' else 'sandbox_tool_failed'
            if type(result.get('exit_code')) is int:
                failure += f' exit_code={result["exit_code"]}'
        await self._record_tool_call(
            name=name,
            source=source,
            parameters=parameters,
            query=query,
            duration_ms=duration_ms,
            status='success' if outcome == 'success' else 'error',
            result=result,
            error_message=failure,
        )
        self._trace_tool_call(source=source, name=name, query=query, outcome=outcome, error=failure or '')
        return result

    def _trace_tool_call(
        self,
        *,
        source: str,
        name: str,
        query: pipeline_query.Query,
        outcome: str,
        error: str = '',
    ) -> None:
        """Report one tool invocation as its own step of the execution chain.

        Every tool call a Run makes - sandbox, skill, plugin or MCP - is the
        observable action of that Run, so the chain shows it under the step that
        issued it instead of collapsing the Run into a single opaque node.

        An Agent's tool call is executed for the Runtime's RPC task, which never
        inherited the chain context. The Run id the caller already carries is the
        alias that task's record resolves the owning execution through.
        """
        # Imported here: telemetry pulls the application, and the tool manager is
        # constructed while the application is still assembling.
        from ...telemetry.execution import record as record_execution
        from ...telemetry.platform import processing_mode

        try:
            record_execution(
                self.ap,
                get_query_execution_context(query),
                execution_id=self._trace_execution_id(query),
                family='tool',
                operation=name,
                adapter=source,
                mode=processing_mode.get(),
                outcome=outcome,
                error=error,
            )
        except Exception as e:
            self.ap.logger.warning(f'Failed to record tool call trace: {e}')

    @staticmethod
    def _trace_execution_id(query: pipeline_query.Query) -> str:
        """The execution chain this call belongs to, when the caller knows it.

        ``''`` lets the emitter fall back to the task's own trace context, which
        is what a Pipeline-lane tool call has.
        """
        session = getattr(query, '_agent_run_session', None)
        if not isinstance(session, dict):
            return ''
        return str(session.get('run_id') or '').strip()

    async def execute_func_call(
        self,
        name: str,
        parameters: dict,
        query: pipeline_query.Query,
        source_ref: ToolSourceRef | None = None,
    ) -> typing.Any:
        source_ref = source_ref or self.get_query_tool_source(query, name)
        if source_ref is not None:
            execution_context = get_query_execution_context(query)
            host_context = self._query_tool_context(query)
            if source_ref['source'] == 'knowledge':
                from ...agent.runner.knowledge_tools import execute_knowledge_tool

                if source_ref.get('source_id') != name:
                    raise ToolNotFoundError(name)
                return await self._invoke_tool_with_monitoring(
                    source='knowledge',
                    name=name,
                    parameters=parameters,
                    query=query,
                    source_id=name,
                    invoke=lambda: execute_knowledge_tool(
                        self.ap, execution_context, host_context.run_session, query, name, parameters
                    ),
                )
            await self._bind_plugin_workspace(execution_context)
            sandbox_available = await self._workspace_sandbox_available(execution_context)
            source = source_ref['source']
            source_id = source_ref.get('source_id')
            uses_source_id = False
            if source in {'builtin', 'native'}:
                if not sandbox_available:
                    raise ToolNotFoundError(name)
                loader = self.native_tool_loader
                telemetry_source = 'native'
                exists = await loader.has_tool(name)
            elif source == 'skill':
                if not sandbox_available and self.skill_tool_loader.is_sandbox_tool(name):
                    raise ToolNotFoundError(name)
                loader = self.skill_tool_loader
                telemetry_source = 'skill'
                exists = await loader.has_tool(name, sandbox_available=sandbox_available)
            elif source == 'plugin' and source_id:
                loader = self.plugin_tool_loader
                telemetry_source = 'plugin'
                uses_source_id = True
                exists = await loader.has_tool(name, source_id=source_id)
            elif source == 'mcp':
                loader = self.mcp_tool_loader
                telemetry_source = 'mcp'
                uses_source_id = True
                exists = await loader.has_tool(
                    execution_context,
                    name,
                    source_id=source_id,
                )
            elif source == 'platform':
                loader = getattr(self, 'platform_tool_loader', None)
                if loader is None:
                    raise ToolNotFoundError(name)
                telemetry_source = 'platform'
                exists = await loader.has_tool(name, host_context)
            else:
                raise ToolNotFoundError(name)

            if not exists:
                raise ToolNotFoundError(name)

            if source == 'skill' and isinstance(getattr(query, 'variables', None), dict):
                query.variables['_skill_execution_available'] = sandbox_available

            async def invoke_selected_tool() -> typing.Any:
                if source == 'mcp':
                    return await loader.invoke_tool(
                        name,
                        parameters,
                        query,
                        source_id=source_id,
                    )
                if source == 'platform':
                    return await loader.invoke_tool(name, parameters, query)
                if uses_source_id:
                    return await loader.invoke_tool(name, parameters, query, source_id=source_id)
                return await loader.invoke_tool(name, parameters, query)

            return await self._invoke_tool_with_monitoring(
                source=telemetry_source,
                name=name,
                parameters=parameters,
                query=query,
                invoke=invoke_selected_tool,
                source_id=source_id,
            )

        execution_context = get_query_execution_context(query)
        await self._bind_plugin_workspace(execution_context)
        sandbox_available = await self._workspace_sandbox_available(execution_context)
        if sandbox_available and await self.native_tool_loader.has_tool(name):
            return await self._invoke_tool_with_monitoring(
                source='native',
                name=name,
                parameters=parameters,
                query=query,
                invoke=lambda: self.native_tool_loader.invoke_tool(name, parameters, query),
            )
        if await self.plugin_tool_loader.has_tool(name):
            return await self._invoke_tool_with_monitoring(
                source='plugin',
                name=name,
                parameters=parameters,
                query=query,
                invoke=lambda: self.plugin_tool_loader.invoke_tool(name, parameters, query),
            )
        if await self.mcp_tool_loader.has_tool(execution_context, name):
            return await self._invoke_tool_with_monitoring(
                source='mcp',
                name=name,
                parameters=parameters,
                query=query,
                invoke=lambda: self.mcp_tool_loader.invoke_tool(name, parameters, query),
            )
        if await self.skill_tool_loader.has_tool(name, sandbox_available=sandbox_available):
            variables = getattr(query, 'variables', None)
            if isinstance(variables, dict):
                variables['_skill_execution_available'] = sandbox_available
            return await self._invoke_tool_with_monitoring(
                source='skill',
                name=name,
                parameters=parameters,
                query=query,
                invoke=lambda: self.skill_tool_loader.invoke_tool(name, parameters, query),
            )
        recognizes_native = getattr(self.native_tool_loader, 'recognizes_tool', None)
        is_sandbox_skill_tool = getattr(self.skill_tool_loader, 'is_sandbox_tool', None)
        if not sandbox_available and (
            (callable(recognizes_native) and recognizes_native(name) is True)
            or (callable(is_sandbox_skill_tool) and is_sandbox_skill_tool(name) is True)
        ):
            return self._sandbox_unavailable_result(name)
        raise ToolNotFoundError(name)

    async def shutdown(self):
        await self.native_tool_loader.shutdown()
        await self.plugin_tool_loader.shutdown()
        await self.mcp_tool_loader.shutdown()
        await self.skill_tool_loader.shutdown()
        platform_loader = getattr(self, 'platform_tool_loader', None)
        if platform_loader is not None:
            await platform_loader.shutdown()
