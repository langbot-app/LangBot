"""Run-scoped platform tools exposed through the Host tool loader contract."""

from __future__ import annotations

import copy
import typing

import langbot_plugin.api.entities.builtin.resource.tool as resource_tool
from langbot_plugin.api.entities.events import pipeline_query

from .. import loader
from ....agent.runner import platform_tools


PRESENT_INTERACTIVE_CARD_TOOL = platform_tools.PRESENT_INTERACTIVE_CARD_TOOL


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

    def _resource_items(self, context: typing.Any) -> list[dict[str, typing.Any]]:
        host_context = self._context(context)
        session = host_context.run_session
        if session is not None:
            return [
                copy.deepcopy(item)
                for item in session.get('authorization', {}).get('resources', {}).get('tools', [])
                if item.get('source') == 'platform'
            ]

        event = host_context.event
        if event is None:
            return []
        selected = host_context.platform_tool_names
        if not host_context.platform_interaction_enabled:
            selected = [name for name in (selected or []) if name != platform_tools.PRESENT_INTERACTIVE_CARD_TOOL]
        resources, capabilities = platform_tools.build_platform_tool_resources(
            event,
            selected,
            host_context.platform_operations,
        )
        host_context.platform_capabilities.clear()
        host_context.platform_capabilities.update(capabilities)
        return resources

    async def get_tools(
        self,
        context: typing.Any = None,
        bound_plugins: list[str] | None = None,
    ) -> list[resource_tool.LLMTool]:
        del bound_plugins
        return [self._tool_from_item(item) for item in self._resource_items(context)]

    async def get_tool_catalog(self, context: typing.Any) -> list[dict[str, typing.Any]]:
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
            for item in self._resource_items(context)
        ]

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
