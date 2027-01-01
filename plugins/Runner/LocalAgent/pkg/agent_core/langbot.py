"""LangBot Host adapters used by the local-agent loop."""

from __future__ import annotations

import inspect
import json
import logging
import re
import typing
import uuid
from dataclasses import replace

from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message, MessageChunk
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool
from langbot_plugin.api.entities.builtin.runner.result import RunnerResult
from langbot_plugin.api.proxies.runner import PermissionDeniedError, RunnerAPIProxy

from pkg.config import DEFAULT_MAX_TOOL_RESULT_CHARS
from pkg.context_pipeline import (
    ContextAssembly,
    ContextBudget,
    ContextCompactor,
    ContextFrame,
    ContextTokenCounterRequiredError,
    ContextUsageAnchor,
    usage_total_tokens,
)
from pkg.messages import MAX_ATTACHMENT_REFERENCE_CHARS, build_user_message
from pkg.model_calling import (
    ModelCallError,
    ModelSetupError,
    StreamingModelCaller,
    build_tool_call_message,
    build_tool_reference_message,
    extract_tool_result_references,
    invoke_with_fallback_result,
    is_deadline_exceeded_error,
    serialize_tool_result_content,
    split_tool_content,
)

from .types import (
    AgentLoopHooks,
    ModelTurnEvent,
    ModelTurnResult,
    NonRetryableToolError,
    PreparedToolCall,
    ToolCallRequest,
    ToolExecutionOutcome,
)

THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
logger = logging.getLogger(__name__)


def _strip_thinking_blocks(content: str) -> str:
    return THINK_BLOCK_RE.sub("", content).lstrip()


def build_assistant_message(content: str, tool_calls: list[ToolCallRequest]) -> Message:
    """Build an assistant message that preserves provider tool call IDs."""
    return Message(
        role="assistant",
        content=_strip_thinking_blocks(content) if tool_calls else content,
        tool_calls=[tool_call.to_tool_call() for tool_call in tool_calls] if tool_calls else None,
    )


def _context_message_for_tool_follow_up(message: Message, tool_calls: list[ToolCallRequest]) -> Message:
    if not tool_calls:
        return message

    copied = message.model_copy(deep=True)
    if isinstance(message.content, str):
        copied.content = _strip_thinking_blocks(message.content)
    # The next model request must use the same IDs as the tool results.
    for call, request in zip(copied.tool_calls, tool_calls, strict=True):
        call.id = request.id
    return copied


def _prefix_chunk_content(chunk: MessageChunk, prefix: str) -> MessageChunk:
    if not prefix:
        return chunk

    copied = chunk.model_copy(deep=True)
    if isinstance(copied.content, str):
        copied.content = prefix + copied.content
    elif isinstance(copied.content, list):
        for content in copied.content:
            if content.type == "text" and isinstance(content.text, str):
                content.text = prefix + content.text
                break
    return copied


class LangBotModelAdapter:
    """Model invocation adapter that keeps all model access behind Host APIs."""

    def __init__(
        self,
        api: RunnerAPIProxy,
        *,
        remove_think: bool = False,
        reasoning_levels: dict[str, str] | None = None,
        request_options: dict[str, dict] | None = None,
    ):
        self.api = api
        self.remove_think = remove_think
        self.reasoning_levels = dict(reasoning_levels or {})
        self.request_options = request_options or {}

    async def stream_turn(
        self,
        *,
        model_ids: list[str],
        messages: list[Message],
        tools: list[LLMTool],
        visible_prefix: str = "",
    ) -> typing.AsyncGenerator[ModelTurnEvent, None]:
        caller = StreamingModelCaller(
            api=self.api,
            model_ids=model_ids,
            messages=messages,
            tools=tools,
            remove_think=self.remove_think,
            reasoning_levels=self.reasoning_levels,
            request_options=self.request_options,
        )

        from contextlib import aclosing

        last_display = None
        async with aclosing(caller.stream()) as stream:
            async for chunk, _is_delta in stream:
                display = (chunk.content, (chunk.provider_specific_fields or {}).get("reasoning_content"))
                # A whitespace-only stop remains eligible for fallback. Do not
                # publish a delta from a candidate that has no visible answer.
                if (
                    last_display is None
                    and isinstance(chunk.content, str)
                    and not chunk.content.strip()
                    and not display[1]
                ):
                    continue
                if display != last_display and (chunk.content or display[1]):
                    last_display = display
                    yield ModelTurnEvent.message_delta(_prefix_chunk_content(chunk, visible_prefix))

        tool_calls = [ToolCallRequest.from_raw(tool_call) for tool_call in caller.get_tool_calls()]
        content = caller.get_accumulated_content()
        message = build_assistant_message(content, tool_calls)
        message.provider_specific_fields = caller.get_provider_specific_fields()
        yield ModelTurnEvent.message_end(
            ModelTurnResult(
                message=message,
                tool_calls=tool_calls,
                committed_model_id=caller.get_committed_model_id(),
                visible_content=content,
                usage=caller.get_usage(),
            )
        )

    async def invoke_turn(
        self,
        *,
        model_ids: list[str],
        messages: list[Message],
        tools: list[LLMTool],
    ) -> ModelTurnResult:
        call_result, committed_model_id = await invoke_with_fallback_result(
            api=self.api,
            model_ids=model_ids,
            messages=messages,
            tools=tools,
            remove_think=self.remove_think,
            reasoning_levels=self.reasoning_levels,
            request_options=self.request_options,
        )
        response = call_result.message
        tool_calls = ToolCallRequest.from_batch(response.tool_calls or [])
        return ModelTurnResult(
            message=_context_message_for_tool_follow_up(response, tool_calls),
            tool_calls=tool_calls,
            committed_model_id=committed_model_id,
            visible_content=response.content if isinstance(response.content, str) else "",
            usage=call_result.usage,
        )

    async def invoke_committed_turn(
        self,
        *,
        committed_model_id: str,
        messages: list[Message],
        tools: list[LLMTool],
    ) -> ModelTurnResult:
        # A singleton keeps the committed model pinned while reusing role normalization.
        return await self.invoke_turn(model_ids=[committed_model_id], messages=messages, tools=tools)


class LangBotToolExecutor:
    """Tool preflight, execution, and model-result adaptation."""

    def __init__(
        self,
        api: RunnerAPIProxy,
        allowed_tools: set[str],
        max_result_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS,
        workspace_manager: typing.Any = None,
        call_tool: typing.Callable | None = None,
    ):
        self.api = api
        self.allowed_tools = allowed_tools
        self.max_result_chars = max_result_chars
        self.workspace_manager = workspace_manager
        self._call_tool = call_tool
        self.local_tools = {}

    def prepare(self, request: ToolCallRequest) -> PreparedToolCall:
        parameters: dict[str, typing.Any] = {}
        if request.arguments:
            try:
                parsed = json.loads(request.arguments)
                if isinstance(parsed, dict):
                    parameters = parsed
                else:
                    return PreparedToolCall(
                        request=request,
                        parameters={},
                        error=f"Invalid JSON arguments for tool '{request.name}': expected object",
                    )
            except json.JSONDecodeError as e:
                return PreparedToolCall(
                    request=request,
                    parameters={},
                    error=f"Invalid JSON arguments for tool '{request.name}': {e}",
                )

        if request.name not in self.allowed_tools:
            return PreparedToolCall(
                request=request,
                parameters=parameters,
                error=f"Tool '{request.name}' is not authorized. Allowed tools: {list(self.allowed_tools)}",
            )

        return PreparedToolCall(request=request, parameters=parameters)

    async def execute(self, prepared: PreparedToolCall) -> ToolExecutionOutcome:
        if prepared.error is not None:
            return self.finalize(prepared, result=None, error=prepared.error)

        results_queue = getattr(self.api, "_results", None)
        raw_run_id = getattr(self.api, "_run_id", None)
        run_id = raw_run_id if isinstance(raw_run_id, str) and raw_run_id else "local-run"
        call_id = prepared.request.id or str(uuid.uuid4())
        is_traced_queue = (
            results_queue is not None
            and hasattr(results_queue, "put")
            and hasattr(results_queue, "get")
            and type(results_queue).__name__ not in ("Mock", "AsyncMock", "MagicMock")
        )

        if self.workspace_manager is not None and self.workspace_manager.is_workspace_tool(prepared.request.name):
            if is_traced_queue:
                await results_queue.put(
                    RunnerResult.tool_call_started(
                        run_id,
                        call_id,
                        prepared.request.name,
                        prepared.parameters,
                    )
                )
            try:
                result = await self.workspace_manager.execute(
                    api=self.api,
                    tool_name=prepared.request.name,
                    parameters=prepared.parameters,
                    max_result_chars=self.max_result_chars,
                )
                if is_traced_queue:
                    await results_queue.put(
                        RunnerResult.tool_call_completed(
                            run_id,
                            call_id,
                            prepared.request.name,
                            result=result if isinstance(result, dict) else {"value": result},
                        )
                    )
                return self.finalize(prepared, result=result, error=None)
            except Exception as e:
                if is_deadline_exceeded_error(e):
                    raise
                error_msg = f"Workspace tool execution failed: {e}"
                if is_traced_queue:
                    await results_queue.put(
                        RunnerResult.tool_call_completed(
                            run_id,
                            call_id,
                            prepared.request.name,
                            error=error_msg,
                        )
                    )
                return self.finalize(prepared, result=None, error=error_msg)

        try:
            if prepared.request.name in self.local_tools:
                if is_traced_queue:
                    await results_queue.put(
                        RunnerResult.tool_call_started(
                            run_id,
                            call_id,
                            prepared.request.name,
                            prepared.parameters,
                        )
                    )
                try:
                    result = await self.local_tools[prepared.request.name](**prepared.parameters)
                    outcome = self.finalize(prepared, result=result, error=None)
                    if is_traced_queue:
                        await results_queue.put(
                            RunnerResult.tool_call_completed(
                                run_id,
                                call_id,
                                prepared.request.name,
                                result=outcome.event_result
                                if outcome.event_result is not None
                                else (result if isinstance(result, dict) else {"value": result}),
                            )
                        )
                    return outcome
                except Exception as exc:
                    if is_traced_queue:
                        await results_queue.put(
                            RunnerResult.tool_call_completed(
                                run_id,
                                call_id,
                                prepared.request.name,
                                error=str(exc),
                            )
                        )
                    raise
            call_tool = self._call_tool or self.api.call_tool
            result = await call_tool(
                tool_name=prepared.request.name,
                parameters=prepared.parameters,
            )
            return self.finalize(prepared, result=result, error=None)
        except NonRetryableToolError:
            raise
        except PermissionDeniedError as e:
            return self.finalize(prepared, result=None, error=str(e))
        except Exception as e:
            if is_deadline_exceeded_error(e):
                raise
            return self.finalize(prepared, result=None, error=f"Tool execution failed: {e}")

    def finalize(
        self,
        prepared: PreparedToolCall,
        *,
        result: typing.Any,
        error: str | None,
    ) -> ToolExecutionOutcome:
        event_result: typing.Any = None
        terminate = error is None and _tool_result_terminates(result)
        model_result = _strip_tool_runtime_hints(result) if error is None else result
        if error is None:
            if prepared.request.name == "list_input_attachments" and prepared.request.name in self.local_tools:
                # The local renderer already bounds whole references. A text preview would lose the cursor.
                return ToolExecutionOutcome(
                    request=prepared.request,
                    parameters=prepared.parameters,
                    result=result,
                    event_result={"count": len(result["attachments"]), "next_offset": result.get("next_offset")},
                    message=build_tool_call_message(
                        prepared.request.id,
                        prepared.request.name,
                        result,
                        max_result_chars=MAX_ATTACHMENT_REFERENCE_CHARS,
                    ),
                )
            if isinstance(model_result, str):
                # Tool strings can contain lone surrogates that UTF-8 transports cannot serialize.
                text = re.sub(r"[\ud800-\udfff]", "\ufffd", model_result)
                if text != model_result:
                    model_result = event_result = text
            structured = split_tool_content(model_result)
            if structured is not None:
                text, media = structured
                message = build_tool_call_message(
                    prepared.request.id,
                    prepared.request.name,
                    text,
                    max_result_chars=self.max_result_chars,
                )
                return ToolExecutionOutcome(
                    request=prepared.request,
                    parameters=prepared.parameters,
                    result=result,
                    event_result={"type": "langbot_tool_content", "summary": message.content},
                    message=message,
                    model_only_messages=[Message(role="user", content=media)],
                    terminate=terminate,
                )
            references = extract_tool_result_references(model_result)
            if references["file_refs"]:
                message, event_result = build_tool_reference_message(
                    prepared.request.id,
                    result=model_result,
                    references=references,
                    max_result_chars=self.max_result_chars,
                )
                return ToolExecutionOutcome(
                    request=prepared.request,
                    parameters=prepared.parameters,
                    result=result,
                    event_result=event_result,
                    error=None,
                    message=message,
                    terminate=terminate,
                )

            content = serialize_tool_result_content(model_result, is_error=False)
            if len(content) > self.max_result_chars:
                preview = content[: self.max_result_chars]
                message = build_tool_call_message(
                    prepared.request.id,
                    prepared.request.name,
                    model_result,
                    is_error=False,
                    max_result_chars=self.max_result_chars,
                )
                event_result = {
                    "type": "langbot_tool_result_preview",
                    "truncated": True,
                    "reason": "tool_result_truncated",
                    "original_chars": len(content),
                    "original_bytes": len(content.encode("utf-8")),
                    "kept_preview_chars": len(preview),
                    "preview": preview,
                }
                return ToolExecutionOutcome(
                    request=prepared.request,
                    parameters=prepared.parameters,
                    result=result,
                    event_result=event_result,
                    error=None,
                    message=message,
                    terminate=terminate,
                )

        message = build_tool_call_message(
            prepared.request.id,
            prepared.request.name,
            error if error is not None else model_result,
            is_error=error is not None,
            max_result_chars=self.max_result_chars,
        )
        return ToolExecutionOutcome(
            request=prepared.request,
            parameters=prepared.parameters,
            result=result,
            event_result=event_result,
            error=error,
            message=message,
            terminate=terminate,
        )


class LangBotContextHooks(AgentLoopHooks):
    """LangBot-specific loop hooks for Pi-style per-turn context management."""

    def __init__(
        self,
        compactor: ContextCompactor,
        steering_puller: "LangBotSteeringPuller | None" = None,
        fallback_context: typing.Callable[[str], ContextCompactor] | None = None,
        initial_frame: ContextFrame | None = None,
        present_tools: typing.Callable[[ContextCompactor, ContextFrame], typing.Awaitable[ContextFrame]] | None = None,
        request_view: typing.Callable[..., typing.Awaitable[list[Message]]] | None = None,
        store_checkpoint: typing.Callable[[ContextAssembly], typing.Awaitable[None]] | None = None,
    ):
        self.compactor = compactor
        self.initial_frame = initial_frame
        self.present_tools = present_tools
        self.request_view = request_view
        self._usage_matches_transcript = True
        self._host_injection_offered = False
        self._suppress_optional_injections = False
        self.store_checkpoint = store_checkpoint
        self._initial: ContextAssembly | None = None
        self.steering_puller = steering_puller
        self.fallback_context = fallback_context
        self._usage_anchor: ContextUsageAnchor | None = None
        self._has_tool_media = False
        self._tool_chain_ids: list[tuple[str, ...]] = []
        self._protected_tool_batches = 0
        self._content_policy_retries = 0

    async def render_request(self, messages: list[Message]) -> list[Message]:
        if self.request_view is None:
            return messages
        # Rendering and compaction have different boundaries: old text receipts
        # can expire after steering under pressure, but retrieved evidence must
        # not start a new user turn between any surviving batches of this run.
        retained_batches = self._retained_tool_batches(messages)
        try:
            if self._suppress_optional_injections:
                if _accepts_suppress_optional(self.request_view):
                    view = await self.request_view(self.compactor, messages, retained_batches, suppress_optional=True)
                else:
                    view = messages
            else:
                view = await self.request_view(self.compactor, messages, retained_batches)
            self._usage_matches_transcript = view is messages or view == messages
            owner = getattr(self.request_view, "__self__", None)
            has_host_budget = getattr(owner, "has_host_injection_budget", None)
            model_id = getattr(self.compactor.token_counter, "model_id", None)
            self._host_injection_offered = bool(
                model_id is not None and callable(has_host_budget) and has_host_budget(model_id)
            )
            return view
        except ContextTokenCounterRequiredError as exc:
            raise ModelSetupError(str(exc)) from exc

    def model_tools(self, default: list[LLMTool]) -> list[LLMTool]:
        if self.present_tools is None:
            return default
        return self.compactor.token_counter.tools

    def on_fallback(self, model_id: str) -> None:
        self._usage_anchor = None
        self._host_injection_offered = False
        self._suppress_optional_injections = False
        if self.fallback_context is not None:
            self.compactor = self.fallback_context(model_id)
        self._initial = None

    async def prepare_model_turn(self, messages: list[Message]) -> list[Message]:
        if self.initial_frame is not None and self._initial is None:
            try:
                frame = (
                    await self.present_tools(self.compactor, self.initial_frame)
                    if self.present_tools
                    else self.initial_frame
                )
                self._initial = await self.compactor.compact_frame_async(frame, retain_frame=False)
            except ContextTokenCounterRequiredError as exc:
                raise ModelSetupError(str(exc)) from exc
            return self._initial.messages

        usage_anchor = self._usage_anchor
        self._usage_anchor = None
        if usage_anchor and any(
            isinstance(message.content, list)
            and any(item.type.startswith(("image", "file")) for item in message.content)
            for message in messages
        ):
            usage_anchor = None
        self.compactor.usage_anchor = usage_anchor
        assembly = await self.compactor.compact_messages_async(
            messages,
            retain_frame=False,
            protected_tool_batches=self._protected_tool_batches,
            task_tool_batches=self._retained_tool_batches(messages) if self.compactor.protect_fixed else 0,
        )
        return assembly.messages

    async def after_model_turn(self, result: ModelTurnResult, messages: list[Message]) -> list[Message]:
        if self._initial is not None:
            if self.store_checkpoint:
                await self.store_checkpoint(self._initial)
            self._initial = None
            self.initial_frame = None
            self.store_checkpoint = None
            self.fallback_context = None
        if self.steering_puller is not None:
            await self.steering_puller.acknowledge()
        if result.tool_calls:
            return messages
        return await self._with_steering(messages, result, 0)

    async def after_tool_call(self, outcome: ToolExecutionOutcome) -> ToolExecutionOutcome:
        if outcome.model_only_messages:
            self._has_tool_media = True
        return outcome

    async def prepare_next_turn(
        self,
        messages: list[Message],
        result: ModelTurnResult,
        tool_results: list[Message],
    ) -> list[Message]:
        return await self._with_steering(messages, result, len(tool_results))

    async def _with_steering(self, messages: list[Message], result: ModelTurnResult, tool_count: int) -> list[Message]:
        follow_up = await self.steering_puller.pull_messages() if self.steering_puller else []
        # A text-only batch can separate steering from the first media result.
        # Keep counting the chain even while its earlier text may be compacted.
        if tool_count:
            self._tool_chain_ids.append(tuple(call.id for call in result.tool_calls))
        elif not self._has_tool_media:
            self._tool_chain_ids.clear()
        if self._has_tool_media:
            # History compaction keeps a suffix. Protect the surviving batches
            # of this chain, never tools from an earlier request.
            self._protected_tool_batches = self._retained_tool_batches(messages)
        else:
            # Steering alone expires once consumed.
            self._protected_tool_batches = 1 if tool_count and follow_up else 0
        self._usage_anchor = (
            self._usage_anchor_from_result(result, len(messages) - tool_count)
            if self._usage_matches_transcript
            else None
        )
        return messages + follow_up if follow_up else messages

    def _retained_tool_batches(self, messages: list[Message]) -> int:
        retained = 0
        for message in reversed(messages):
            if retained == len(self._tool_chain_ids):
                break
            if message.role != "assistant":
                continue
            ids = tuple(call.id for call in (message.tool_calls or []))
            if not ids or ids != self._tool_chain_ids[-retained - 1]:
                break
            retained += 1
        return retained

    async def recover_context_overflow(self, messages: list[Message], error: Exception) -> list[Message] | None:
        is_overflow = error.is_context_overflow if isinstance(error, ModelCallError) else False
        if not is_overflow or not self.compactor.budget.enabled:
            return None

        can_drop_optional = not self._suppress_optional_injections and (
            not self._usage_matches_transcript or self._host_injection_offered
        )
        if can_drop_optional:
            self._suppress_optional_injections = True

        compactor = ContextCompactor(
            self._overflow_retry_budget(),
            summarizer=self.compactor.summarizer,
            token_counter=self.compactor.token_counter,
            protect_fixed=self.compactor.protect_fixed,
        )
        try:
            assembly = await compactor.compact_messages_async(
                messages,
                retain_frame=False,
                protected_tool_batches=self._protected_tool_batches,
                task_tool_batches=self._retained_tool_batches(messages) if self.compactor.protect_fixed else 0,
            )
        except ContextTokenCounterRequiredError:
            # If history could not be compacted further, dropping optional injections alone can still recover.
            return messages if can_drop_optional else None
        # History is not the only reclaimable section. Consumed receipt text
        # can shrink a real retry without producing a persistent checkpoint.
        if assembly.messages == messages or assembly.tokens_after >= assembly.tokens_before:
            return messages if can_drop_optional else None
        return assembly.messages

    async def recover_content_policy(self, error: Exception) -> bool:
        """Narrow the first turn's history after a provider content-review refusal.

        A refused run leaves its user message in the transcript without an
        assistant reply, so every later request repeats it and is refused too.
        The first retry drops those unanswered trailing user messages. Some
        providers review the whole conversation, so the second retry keeps only
        the prompt and the current input. The current input is never dropped.
        """
        frame = self.initial_frame
        if frame is None or not frame.history:
            return False
        history = list(frame.history)
        cut = len(history)
        while cut > 0 and history[cut - 1].role == "user":
            cut -= 1
        if self._content_policy_retries == 0 and cut < len(history):
            kept = history[:cut]
        else:
            kept = []
        self._content_policy_retries += 1
        logger.warning(
            "Content review refused the request; retrying without %d history message(s)",
            len(history) - len(kept),
        )
        self.initial_frame = replace(frame, history=kept)
        self._initial = None
        self._usage_anchor = None
        return True

    def _overflow_retry_budget(self) -> ContextBudget:
        budget = self.compactor.budget
        retry_input_tokens = max(1, (budget.input_tokens * 3) // 4)
        return ContextBudget(
            window_tokens=retry_input_tokens,
            reserve_tokens=0,
            keep_recent_tokens=min(budget.keep_recent_tokens, max(1, retry_input_tokens // 2)),
            summary_tokens=min(budget.summary_tokens, max(0, retry_input_tokens // 4)),
            history_fetch_limit=budget.history_fetch_limit,
        )

    def _usage_anchor_from_result(self, result: ModelTurnResult, message_count: int) -> ContextUsageAnchor | None:
        total_tokens = usage_total_tokens(result.usage)
        if total_tokens is None:
            return None
        return ContextUsageAnchor(
            message_count=message_count,
            total_tokens=total_tokens,
            model_id=result.committed_model_id,
        )


class LangBotSteeringPuller:
    """Pull and adapt Host-claimed steering inputs into user messages."""

    def __init__(self, api: RunnerAPIProxy):
        self.api = api
        self._pending: list[str] = []

    async def acknowledge(self) -> None:
        """Only acknowledge a lease once its model turn succeeded, before dispatching tools."""
        if not self._pending:
            return
        receipt = await self.api.steering_ack(list(self._pending))
        if set(receipt.acknowledged) != set(self._pending):
            raise RuntimeError("Host did not acknowledge all steering inputs")
        self._pending.clear()

    async def pull_messages(self, *, mode: str = "all") -> list[Message]:
        capabilities = self.api.ctx.context.available_apis
        if not capabilities.steering_pull:
            return []
        claim = capabilities.steering_ack
        try:
            response = await self.api.steering_pull(mode=mode, claim=claim)
        except PermissionDeniedError:
            return []
        except Exception:
            logger.debug("Failed to pull steering inputs", exc_info=True)
            return []

        items = _model_or_mapping_get(response, "items", [])
        if not isinstance(items, list):
            return []

        messages: list[Message] = []
        for item in items:
            message = self._message_from_item(item)
            if message is not None:
                messages.append(message)
                delivery_id = _model_or_mapping_get(item, "delivery_id")
                if claim:
                    if not delivery_id:
                        raise RuntimeError("Host returned a steering claim without a delivery ID")
                    self._pending.append(delivery_id)
        return messages

    def _message_from_item(self, item: typing.Any) -> Message | None:
        if not isinstance(item, dict) and not hasattr(item, "input"):
            return None

        input_data = _model_or_mapping_get(item, "input")
        if not isinstance(input_data, dict) and not hasattr(input_data, "text"):
            return None

        text = _model_or_mapping_get(input_data, "text")
        contents = self._content_elements(_model_or_mapping_get(input_data, "contents"))
        attachments = _model_or_mapping_get(input_data, "attachments")
        return build_user_message(
            user_text=text if isinstance(text, str) else "",
            input_contents=contents,
            input_attachments=attachments if isinstance(attachments, list) else [],
        )

    def _content_elements(self, raw_contents: typing.Any) -> list[ContentElement]:
        if not isinstance(raw_contents, list):
            return []

        contents: list[ContentElement] = []
        for raw_content in raw_contents:
            try:
                if isinstance(raw_content, ContentElement):
                    contents.append(raw_content.model_copy(deep=True))
                elif isinstance(raw_content, dict):
                    contents.append(ContentElement.model_validate(raw_content))
            except Exception:
                logger.debug("Ignoring invalid steering content element", exc_info=True)
        return contents


def _accepts_suppress_optional(request_view: typing.Callable | None) -> bool:
    if request_view is None:
        return False
    try:
        params = inspect.signature(request_view).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        or (param.name == "suppress_optional" and param.kind != inspect.Parameter.POSITIONAL_ONLY)
        for param in params
    )


def _model_or_mapping_get(value: typing.Any, key: str, default: typing.Any = None) -> typing.Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _tool_result_terminates(result: typing.Any) -> bool:
    return isinstance(result, dict) and result.get("terminate") is True


def _strip_tool_runtime_hints(result: typing.Any) -> typing.Any:
    if not isinstance(result, dict) or "terminate" not in result:
        return result
    stripped = dict(result)
    stripped.pop("terminate", None)
    return stripped
