from __future__ import annotations

import typing

from langbot_plugin.api.entities.events import pipeline_query

from .. import loader
import langbot_plugin.api.entities.builtin.resource.tool as resource_tool


# @loader.loader_class('plugin-tool-loader')
class PluginToolLoader(loader.ToolLoader):
    """插件工具加载器。

    本加载器中不存储工具信息，仅负责从插件系统中获取工具信息。
    """

    def __init__(self, ap):
        super().__init__(ap)
        self._reported_invalid_tools: set[tuple[str, str, str]] = set()

    def _tool_schema(self, tool: typing.Any) -> tuple[str, dict[str, typing.Any]] | None:
        """Return ``(llm_prompt, parameters)`` for a plugin tool, or ``None`` if its spec is unusable.

        A single third-party tool with a malformed manifest (missing ``llm_prompt`` or
        ``parameters`` that is not a JSON-schema object) must not abort the whole tool
        catalog, otherwise every query of every pipeline bound to that plugin fails
        in the preprocessing stage. Such tools are skipped and reported once.
        """
        spec = tool.spec if isinstance(tool.spec, dict) else {}
        llm_prompt = spec.get('llm_prompt')
        parameters = spec.get('parameters')
        problems = []
        if not isinstance(llm_prompt, str):
            problems.append('spec.llm_prompt must be a string')
        if not isinstance(parameters, dict):
            problems.append(f'spec.parameters must be an object (JSON schema), got {type(parameters).__name__}')
        if not problems:
            return llm_prompt, parameters

        key = (str(tool.owner), str(tool.metadata.name), '; '.join(problems))
        if key not in self._reported_invalid_tools:
            self._reported_invalid_tools.add(key)
            self.ap.logger.warning(
                'Skipping plugin tool %s from %s: invalid manifest (%s)',
                key[1],
                key[0],
                key[2],
            )
        return None

    @staticmethod
    def _human_desc(tool: typing.Any) -> str:
        description = getattr(tool.metadata, 'description', None)
        return getattr(description, 'en_US', None) or tool.metadata.name

    async def get_tools(self, bound_plugins: list[str] | None = None) -> list[resource_tool.LLMTool]:
        # 从插件系统获取工具（内容函数）
        all_functions: list[resource_tool.LLMTool] = []

        for tool in await self.ap.plugin_connector.list_tools(bound_plugins):
            schema = self._tool_schema(tool)
            if schema is None:
                continue
            llm_prompt, parameters = schema
            tool_obj = resource_tool.LLMTool(
                name=tool.metadata.name,
                human_desc=self._human_desc(tool),
                description=llm_prompt,
                parameters=parameters,
                func=lambda parameters: {},
            )
            all_functions.append(tool_obj)

        return all_functions

    async def get_tool_catalog(self, bound_plugins: list[str] | None = None) -> list[dict[str, typing.Any]]:
        catalog: list[dict[str, typing.Any]] = []

        for tool in await self.ap.plugin_connector.list_tools(bound_plugins):
            schema = self._tool_schema(tool)
            if schema is None:
                continue
            llm_prompt, parameters = schema
            catalog.append(
                {
                    'name': tool.metadata.name,
                    'description': llm_prompt,
                    'human_desc': self._human_desc(tool),
                    'parameters': parameters,
                    'source': 'plugin',
                    'source_name': tool.owner,
                    'source_id': tool.owner,
                }
            )

        return catalog

    async def get_tool(
        self,
        name: str,
        source_id: str | None = None,
    ) -> resource_tool.LLMTool | None:
        tools = await self.get_tools([source_id] if source_id else None)
        return next((tool for tool in tools if tool.name == name), None)

    async def has_tool(self, name: str, source_id: str | None = None) -> bool:
        """检查工具是否存在"""
        for tool in await self.ap.plugin_connector.list_tools([source_id] if source_id else None):
            if tool.metadata.name == name:
                return True
        return False

    async def invoke_tool(
        self,
        name: str,
        parameters: dict,
        query: pipeline_query.Query,
        source_id: str | None = None,
    ) -> typing.Any:
        try:
            session = query.session
            # Scope metadata is for one authorized tool, never the whole session.
            grant = (getattr(query, '_delegated_tool_context', None) or {}).get((source_id, name))
            if grant:
                session = session.model_copy(update=grant)
            return await self.ap.plugin_connector.call_tool(
                name,
                parameters,
                session=session,
                query_id=query.query_id,
                bound_plugins=[source_id] if source_id else None,
                query_uuid=query.query_uuid,
            )
        except Exception as e:
            self.ap.logger.exception('Failed to execute plugin tool %s', name)
            return f'error occurred when executing function {name}: {e}'

    async def shutdown(self):
        """关闭工具"""
        pass
