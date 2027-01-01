"""Run-scoped capability assembly for the local-agent runner."""

from __future__ import annotations

from typing import Any

from langbot_plugin.api.agent_tools.external_tools import AgentRunExternalTools
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool
from langbot_plugin.api.entities.builtin.runner import RunnerContext

from pkg.agent_core import AgentLoop, LangBotContextHooks, LangBotModelAdapter, LangBotToolExecutor
from pkg.agent_core.langbot import LangBotSteeringPuller
from pkg.agent_core.loop import RunUsage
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
    candidate_budget_hints,
)
from pkg.model_calling import build_llm_tools
from pkg.request_presentation import CandidateToolPresentation
from pkg.workspace_tools import WorkspaceToolsManager

NO_AUTHORIZED_MODEL_MESSAGE = (
    "No available model for local-agent: the configured model is missing, deleted or temporarily "
    "unavailable. Check the model selection in this pipeline's Agent settings."
)


class NoAuthorizedModelError(Exception):
    """Raised when no configured model is available for this run."""


class AgentRunAssembler:
    """Build one executable loop from the resources granted to this run."""

    def __init__(self, api: Any, ctx: RunnerContext):
        self.api = api
        self.ctx = ctx
        self.box = LocalAgentBox(ctx, api)

    async def assemble(self) -> AgentLoop:
        model_ids = self._resolve_model_ids()
        if not model_ids:
            raise NoAuthorizedModelError(NO_AUTHORIZED_MODEL_MESSAGE)

        allowed_tools = {tool.tool_name for tool in self.api.get_allowed_tools()}
        box = self.box if self.box.needed(allowed_tools) else None
        if box is None:
            allowed_tools -= SANDBOX_TOOLS
        box_tools = box.tool_names if box else set()
        allowed_tools.difference_update(box_tools)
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

        tools = await self._build_tools(allowed_tools)
        all_allowed_tools = allowed_tools.copy()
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
            self.api,
            all_allowed_tools,
            max_result_chars=max_tool_result_chars,
            workspace_manager=workspace_manager,
            call_tool=box.call_tool if box else None,
        )
        tool_executor.local_tools.update(local_tools)
        if box:
            box.install_tool(tools, tool_executor)

        # Resolve only attempted models, after all request-level tool schemas are known.
        levels = model_reasoning_levels(self.ctx.config)
        model_contexts = self.ctx.runtime.metadata.get("model_contexts") or {}
        contexts = {
            mid: candidate_budget_hints(model_contexts[mid], levels.get(mid, "provider_default"))
            for mid in model_ids
            if isinstance(model_contexts.get(mid), dict)
        }
        usage = RunUsage()

        # Legacy Host metadata belongs only to the primary; modern per-candidate
        # hints always take precedence and must never leak to a fallback.
        budgets = {
            model_id: ContextBudget.from_context(
                self.ctx, contexts.get(model_id) if index == 0 else contexts.get(model_id, {})
            )
            for index, model_id in enumerate(model_ids)
        }
        request_options = {mid: budget.invocation_args(contexts.get(mid, {})) for mid, budget in budgets.items()}
        existing = {tool.name for tool in tools} | allowed_tools | box_tools
        workspace_manager.resolve_conflicts(existing)
        initial_tools = tools + workspace_manager.tools
        base_grants = all_allowed_tools.copy()
        tool_executor.allowed_tools = base_grants | workspace_manager._tool_names
        presentations = [workspace_manager]
        threshold = self.ctx.config.get("workspace-direct-threshold", -1)
        if workspace_manager.mode and threshold == -1:
            alternative = workspace_manager.alternative()
            alternative.resolve_conflicts(existing)
            presentations.append(alternative)

        def model_context(model_id: str) -> ContextCompactor:
            budget = budgets[model_id]
            hints = contexts.get(model_id, {})
            level = levels.get(model_id, "provider_default")
            return ContextCompactor(
                budget,
                summarizer=LLMContextSummarizer(
                    self.api,
                    model_id,
                    record_usage=usage.record,
                    remove_think=remove_think,
                    reasoning_level=level,
                    invocation_args=lambda limit: budget.invocation_args(hints, output_limit=limit),
                ),
                token_counter=HostContextTokenCounter(self.api, model_id, reasoning_level=level),
                protect_fixed=True,
            )

        primary = model_context(model_ids[0])
        source = ContextAssembler(
            self.api,
            self.ctx,
            budget=primary.budget,
            attachment_references=box.references if box else None,
            defer_injections=True,
        )
        # The disabled-window path retains its original concurrent retrieval. A budgeted run
        # waits until a candidate's required messages and tool schemas can actually be counted.
        allow_optional = CandidateToolPresentation.injection_percent > 0 and source.auto_retrieve_enabled
        defer_retrieval = bool(self.ctx.config.get("knowledge-bases")) and any(b.enabled for b in budgets.values())
        present_tools = CandidateToolPresentation(
            self.ctx,
            tools,
            presentations,
            contexts,
            base_grants,
            tool_executor,
            request_options,
            load_chunks=source.load_optional_chunks if allow_optional and defer_retrieval else None,
        )
        initial_frame = await source.load_frame(retrieve=allow_optional and not defer_retrieval)

        return AgentLoop(
            usage=usage,
            model_ids=model_ids,
            model_adapter=LangBotModelAdapter(
                self.api, remove_think=remove_think, reasoning_levels=levels, request_options=request_options
            ),
            # The model hook budgets the original frame on the first attempt and on fallback.
            messages=[],
            tools=initial_tools,
            tool_executor=tool_executor,
            hooks=LangBotContextHooks(
                primary,
                steering_puller=LangBotSteeringPuller(self.api),
                fallback_context=model_context,
                initial_frame=initial_frame,
                present_tools=present_tools,
                request_view=present_tools.render_request,
                store_checkpoint=source.store_checkpoint,
            ),
            streaming=self._streaming_supported(),
            max_tool_iterations=max_tool_iterations,
            tool_execution_mode=tool_execution_mode,
        )

    def _resolve_model_ids(self) -> list[str]:
        allowed_model_ids = {model.model_id for model in self.api.get_allowed_models()}
        return parse_model_config(self.ctx.config.get("model"), allowed_model_ids)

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


__all__ = ["AgentRunAssembler", "NoAuthorizedModelError"]
