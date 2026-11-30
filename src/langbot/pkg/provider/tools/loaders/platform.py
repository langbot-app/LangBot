"""Run-scoped platform tools exposed through the Host tool loader contract."""

from __future__ import annotations

import copy
import dataclasses
import typing

import langbot_plugin.api.entities.builtin.resource.tool as resource_tool
from langbot_plugin.api.entities.events import pipeline_query

from .. import loader
from ....agent.runner import platform_tools


@dataclasses.dataclass(frozen=True)
class PlatformToolRequest:
    """Inputs for one event-scoped platform catalog projection."""

    execution_context: typing.Any
    event: typing.Any
    selected_names: list[str]
    operations: list[str]
    interaction_enabled: bool = True


class PlatformToolLoader(loader.ToolLoader):
    """Adapt event-scoped platform tools to the common Host loader API."""

    def _context(self, context: typing.Any) -> loader.ToolExecutionContext:
        if isinstance(context, loader.ToolExecutionContext):
            return context
        return loader.ToolExecutionContext(execution_context=context)

    @staticmethod
    def _tool_from_item(item: dict[str, typing.Any]) -> resource_tool.LLMTool:
        return resource_tool.LLMTool(
            name=item['tool_name'] if 'tool_name' in item else item['name'],
            human_desc=item.get('description') or item.get('name', ''),
            description=item.get('description') or '',
            parameters=copy.deepcopy(item.get('parameters') or {}),
            func=lambda parameters: {},
        )

    @staticmethod
    def _resource_items(request: PlatformToolRequest) -> tuple[list[dict[str, typing.Any]], dict[str, typing.Any]]:
        selected = list(request.selected_names)
        if not request.interaction_enabled:
            selected = [name for name in selected if name != platform_tools.PRESENT_INTERACTIVE_CARD_TOOL]
        return platform_tools.build_platform_tool_resources(request.event, selected, request.operations)

    def _resource_items_from_context(self, context: typing.Any) -> list[dict[str, typing.Any]]:
        host_context = self._context(context)
        session = host_context.run_session
        if session is not None:
            return [
                copy.deepcopy(item)
                for item in session.get('authorization', {}).get('resources', {}).get('tools', [])
                if item.get('source') == 'platform'
            ]

        return []

    async def get_platform_tool_resources(
        self,
        request: PlatformToolRequest,
    ) -> tuple[list[dict[str, typing.Any]], dict[str, typing.Any]]:
        resources, capabilities = self._resource_items(request)
        return self._catalog_items(resources), capabilities

    @staticmethod
    def _catalog_items(resources: typing.Iterable[dict[str, typing.Any]]) -> list[dict[str, typing.Any]]:
        return [
            {
                'name': item['tool_name'],
                'description': item.get('description') or '',
                'human_desc': item.get('description') or item['tool_name'],
                'parameters': copy.deepcopy(item.get('parameters') or {}),
                'source': 'platform',
                'source_name': 'LangBot platform events',
                'source_id': item.get('source_id') or item['tool_name'],
            }
            for item in resources
        ]

    async def get_tools(
        self,
        context: typing.Any = None,
        bound_plugins: list[str] | None = None,
    ) -> list[resource_tool.LLMTool]:
        del bound_plugins
        return [self._tool_from_item(item) for item in self._resource_items_from_context(context)]

    async def get_tool_catalog(self, context: typing.Any) -> list[dict[str, typing.Any]]:
        return self._catalog_items(self._resource_items_from_context(context))

    async def get_tool(self, name: str, context: typing.Any = None) -> resource_tool.LLMTool | None:
        return next((tool for tool in await self.get_tools(context) if tool.name == name), None)

    async def has_tool(self, name: str, context: typing.Any = None) -> bool:
        return await self.get_tool(name, context) is not None

    async def invoke_tool(
        self,
        name: str,
        parameters: dict,
        query: pipeline_query.Query,
    ) -> typing.Any:
        session = getattr(query, '_agent_run_session', None)
        if not isinstance(session, dict):
            raise ValueError('Platform tools require a trusted Agent run session')
        from ....pipeline.pool import get_query_execution_context

        return await platform_tools.execute_platform_tool(
            self.ap,
            get_query_execution_context(query),
            session,
            name,
            parameters,
        )

    async def shutdown(self):
        pass
