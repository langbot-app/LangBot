"""Run-scoped capability assembly for the local-agent runner."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langbot_plugin.api.agent_tools.external_tools import AgentRunExternalTools
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool
from langbot_plugin.api.entities.builtin.runner import RunnerContext

from pkg.agent_core import AgentLoopHooks, LangBotContextHooks, LangBotToolExecutor
from pkg.agent_core.langbot import LangBotSteeringPuller
from pkg.box import SANDBOX_TOOLS, LocalAgentBox
from pkg.config import (
    get_max_tool_iterations,
    get_max_tool_result_chars,
    get_remove_think,
    get_tool_execution_mode,
    model_reasoning_levels,
    parse_model_config,
)
from pkg.context_pipeline import (
    ContextAssembler,
    ContextBudget,
    ContextCompactor,
    HostContextTokenCounter,
    LLMContextSummarizer,
)
from pkg.model_calling import build_llm_tools
from pkg.workspace_tools import WorkspaceToolsManager

NO_AUTHORIZED_MODEL_MESSAGE = (
    "No available model for local-agent: the configured model is missing, deleted or temporarily "
    "unavailable. Check the model selection in this pipeline's Agent settings."
)


class NoAuthorizedModelError(Exception):
    """Raised when no configured model is available for this run."""


@dataclass(frozen=True)
class AgentRunAssembly:
    """Everything the LangBot adapter needs to construct an AgentLoop."""

    model_ids: list[str]
    tools: list[LLMTool]
    tool_executor: LangBotToolExecutor
    hooks: AgentLoopHooks
    streaming: bool
    max_tool_iterations: int
    tool_execution_mode: str
    remove_think: bool


class AgentRunAssembler:
    """Assemble LangBot-authorized run capabilities into AgentLoop inputs."""

    def __init__(self, api: Any, ctx: RunnerContext):
        self.api = api
        self.ctx = ctx

    async def assemble(self, box: LocalAgentBox | None = None) -> AgentRunAssembly:
        model_ids = self._resolve_model_ids()
        if not model_ids:
            raise NoAuthorizedModelError(NO_AUTHORIZED_MODEL_MESSAGE)

        allowed_tools = self._allowed_tool_names()
        input_tools = AgentRunExternalTools(self.api, self.ctx)
        readers = [
            tool
            for tool in input_tools.mcp_tools()
            if tool["name"] == "langbot_read_input_attachment"
            or (tool["name"] == "langbot_read_run_file" and self.ctx.config.get("box-enabled", True))
        ]
        allowed_tools.difference_update(tool["name"] for tool in readers)

        max_tool_iterations = get_max_tool_iterations(self.ctx.config)
        max_tool_result_chars = get_max_tool_result_chars(self.ctx.config)
        tool_execution_mode = get_tool_execution_mode(self.ctx.config)
        remove_think = get_remove_think(self.ctx.config)
        workspace_manager = await WorkspaceToolsManager.discover(self.api, self.ctx)
        workspace_manager.resolve_conflicts(allowed_tools)

        tools = await self._build_tools(allowed_tools)
        tools.extend(workspace_manager.tools)
        all_allowed_tools = allowed_tools | workspace_manager._tool_names
        local_tools = {}

        def reader(name):
            async def read(**arguments):
                return await input_tools.call_tool(name, arguments)

            return read

        for spec in readers:
            read = reader(spec["name"])
            tools.append(
                LLMTool(
                    name=spec["name"],
                    human_desc=spec["description"],
                    description=spec["description"],
                    parameters=spec["inputSchema"],
                    func=read,
                )
            )
            all_allowed_tools.add(spec["name"])
            local_tools[spec["name"]] = read

        tool_executor = LangBotToolExecutor(
            box or self.api,
            all_allowed_tools,
            max_result_chars=max_tool_result_chars,
            workspace_manager=workspace_manager,
        )
        tool_executor.local_tools.update(local_tools)
        if box:
            box.install_tool(tools, tool_executor)

        # Resolve only attempted models, after all request-level tool schemas are known.
        levels = model_reasoning_levels(self.ctx.config)
        contexts = self.ctx.runtime.metadata.get("model_contexts") or {}

        def model_context(model_id: str) -> ContextCompactor:
            hints = contexts.get(model_id, {})
            level = levels.get(model_id, "provider_default")
            funcs = [] if hints.get("supports_tools") is False else tools
            return ContextCompactor(
                ContextBudget.from_context(self.ctx, hints),
                summarizer=LLMContextSummarizer(self.api, model_id, remove_think=remove_think, reasoning_level=level),
                token_counter=HostContextTokenCounter(self.api, model_id, funcs, reasoning_level=level),
            )

        primary = model_context(model_ids[0])
        source = ContextAssembler(
            self.api,
            self.ctx,
            budget=primary.budget,
            workspace_manager=workspace_manager,
        )
        initial_frame = await source.load_frame()

        return AgentRunAssembly(
            model_ids=model_ids,
            tools=tools,
            tool_executor=tool_executor,
            hooks=LangBotContextHooks(
                primary.budget,
                summarizer=primary.summarizer,
                token_counter=primary.token_counter,
                steering_puller=LangBotSteeringPuller(self.api),
                fallback_context=model_context,
                initial_frame=initial_frame,
                store_checkpoint=source.store_checkpoint,
            ),
            streaming=self._streaming_supported(),
            max_tool_iterations=max_tool_iterations,
            tool_execution_mode=tool_execution_mode,
            remove_think=remove_think,
        )

    def _resolve_model_ids(self) -> list[str]:
        allowed_model_ids = {model.model_id for model in self.api.get_allowed_models()}
        return parse_model_config(self.ctx.config.get("model"), allowed_model_ids)

    def _allowed_tool_names(self) -> set[str]:
        names = {tool.tool_name for tool in self.api.get_allowed_tools()}
        if not self.ctx.config.get("box-enabled", True) or not self.ctx.context.available_apis.box:
            names -= SANDBOX_TOOLS
        return names

    def _streaming_supported(self) -> bool:
        metadata = getattr(self.ctx.runtime, "metadata", {}) or {}
        if not isinstance(metadata, dict):
            runtime_supported = True
        else:
            runtime_supported = bool(metadata.get("streaming_supported", True))
        delivery = getattr(self.ctx, "delivery", None)
        delivery_supported = bool(getattr(delivery, "supports_streaming", False))
        return runtime_supported and delivery_supported

    async def _build_tools(self, allowed_tools: set[str]) -> list[LLMTool]:
        resources = getattr(self.ctx, "resources", None)
        tool_resources = getattr(resources, "tools", None) if resources else None
        return await build_llm_tools(self.api, allowed_tools, tool_resources)


__all__ = ["AgentRunAssembler", "AgentRunAssembly", "NoAuthorizedModelError"]
