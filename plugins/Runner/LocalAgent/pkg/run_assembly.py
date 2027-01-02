"""Run-scoped capability assembly for the local-agent runner."""

from __future__ import annotations

import json
from typing import Any

from langbot_plugin.api.agent_tools.external_tools import AgentRunExternalTools
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool
from langbot_plugin.api.entities.builtin.runner import RunnerContext

from pkg.agent_core import AgentLoop, LangBotContextHooks, LangBotModelAdapter, LangBotToolExecutor
from pkg.agent_core.langbot import LangBotSteeringPuller
from pkg.agent_core.loop import RunUsage
from pkg.agent_core.types import NonRetryableToolError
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
from pkg.messages import render_attachment_references
from pkg.model_calling import build_llm_tools
from pkg.workspace_tools import WorkspaceToolsManager

NO_AUTHORIZED_MODEL_MESSAGE = (
    "No available model for local-agent: the configured model is missing, deleted or temporarily "
    "unavailable. Check the model selection in this pipeline's Agent settings."
)


class NoAuthorizedModelError(Exception):
    """Raised when no configured model is available for this run."""


def _attachment_pages(ctx: RunnerContext, box_files) -> tuple[str | None, LLMTool | None]:
    """Page current-turn metadata locally. A file plan only adds optional destinations."""
    attachments = ctx.input.attachments
    if not attachments or (box_files is None and not ctx.context.available_apis.input_attachments):
        return None, None
    first = render_attachment_references(attachments, box_files, paged=True)
    if "next_offset" not in json.loads(first):
        return first, None

    async def list_input_attachments(next_offset):
        if type(next_offset) is not int or not 0 <= next_offset < len(attachments):
            raise ValueError("Invalid input attachment offset")
        return json.loads(render_attachment_references(attachments, box_files, offset=next_offset, paged=True))

    description = "List the next page of current input references without reading file contents or opening a Box."
    return first, LLMTool(
        name="list_input_attachments",
        human_desc=description,
        description=description,
        parameters={
            "type": "object",
            "properties": {"next_offset": {"type": "integer", "minimum": 0}},
            "required": ["next_offset"],
            "additionalProperties": False,
        },
        func=list_input_attachments,
    )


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
        references, pager = _attachment_pages(self.ctx, box.files if box else None)
        if pager:
            allowed_tools.discard(pager.name)
        input_tools = AgentRunExternalTools(self.api, self.ctx)
        # A sandbox installation grants the SDK read access for possible exports.
        # Without a selected sandbox tool it cannot produce a handle in this loop.
        caps = self.ctx.context.available_apis
        sandbox_only = caps.box and not caps.run_outputs
        file_tools = [
            tool
            for tool in input_tools.mcp_tools()
            if tool["name"] in {"langbot_read_input_attachment", "langbot_commit_run_files"}
            or (tool["name"] == "langbot_read_run_file" and (box is not None or not sandbox_only))
            or (tool["name"] == "langbot_reply_files" and not self.ctx.delivery.automatic_reply)
        ]
        allowed_tools.difference_update(tool["name"] for tool in file_tools)

        max_tool_iterations = get_max_tool_iterations(self.ctx.config)
        max_tool_result_chars = get_max_tool_result_chars(self.ctx.config)
        tool_execution_mode = get_tool_execution_mode(self.ctx.config)
        remove_think = get_remove_think(self.ctx.config)
        workspace_manager = await WorkspaceToolsManager.discover(self.api, self.ctx)
        workspace_manager.resolve_conflicts(allowed_tools | box_tools)

        tools = await self._build_tools(allowed_tools)
        tools.extend(workspace_manager.tools)
        all_allowed_tools = allowed_tools | workspace_manager._tool_names
        local_tools = {}
        if pager:
            tools.append(pager)
            all_allowed_tools.add(pager.name)
            local_tools[pager.name] = pager.func

        def file_handler(name):
            async def invoke(**arguments):
                try:
                    return await input_tools.call_tool(name, arguments)
                except Exception as exc:
                    if name in {"langbot_reply_files", "langbot_commit_run_files"}:
                        raise NonRetryableToolError(
                            "File delivery or publication was not confirmed. Check the run receipt before retrying."
                        ) from exc
                    raise

            return invoke

        for spec in file_tools:
            invoke = file_handler(spec["name"])
            tools.append(
                LLMTool(
                    name=spec["name"],
                    human_desc=spec["description"],
                    description=spec["description"],
                    parameters=spec["inputSchema"],
                    func=invoke,
                )
            )
            all_allowed_tools.add(spec["name"])
            local_tools[spec["name"]] = invoke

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
        contexts = self.ctx.runtime.metadata.get("model_contexts") or {}
        usage = RunUsage()

        def model_context(model_id: str) -> ContextCompactor:
            hints = contexts.get(model_id, {})
            level = levels.get(model_id, "provider_default")
            return ContextCompactor(
                ContextBudget.from_context(self.ctx, hints),
                summarizer=LLMContextSummarizer(
                    self.api, model_id, record_usage=usage.record, remove_think=remove_think, reasoning_level=level
                ),
                token_counter=HostContextTokenCounter(self.api, model_id, tools, reasoning_level=level),
            )

        primary = model_context(model_ids[0])
        source = ContextAssembler(
            self.api,
            self.ctx,
            budget=primary.budget,
            workspace_manager=workspace_manager,
            attachment_references=references,
        )
        initial_frame = await source.load_frame()

        return AgentLoop(
            usage=usage,
            model_ids=model_ids,
            model_adapter=LangBotModelAdapter(self.api, remove_think=remove_think, reasoning_levels=levels),
            # The model hook budgets the original frame on the first attempt and on fallback.
            messages=[],
            tools=tools,
            tool_executor=tool_executor,
            hooks=LangBotContextHooks(
                primary,
                steering_puller=LangBotSteeringPuller(self.api),
                fallback_context=model_context,
                initial_frame=initial_frame,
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
