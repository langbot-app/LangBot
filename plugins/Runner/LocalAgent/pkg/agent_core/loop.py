"""Pi-style agent loop implemented with LangBot-native adapters."""

from __future__ import annotations

import asyncio
import logging
import typing
from contextlib import aclosing

from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool
from langbot_plugin.utils import perf

from pkg.messages import copy_message
from pkg.model_calling import ModelCallError, ModelSetupError, ModelStreamError, is_deadline_exceeded_error

from .langbot import LangBotModelAdapter, LangBotToolExecutor
from .types import (
    AgentLoopEvent,
    AgentLoopEventType,
    AgentLoopHooks,
    ModelTurnEvent,
    ModelTurnEventType,
    ModelTurnResult,
    PreparedToolCall,
    ToolExecutionMode,
    ToolExecutionOutcome,
)

logger = logging.getLogger(__name__)

EMPTY_RESPONSE_ERROR = "Model returned an empty response (no text and no tool calls)"
EMPTY_RESPONSE_CODE = "runner.empty_response"

TOOL_LOOP_LIMIT_MESSAGE = "Tool call iteration limit reached. I stopped before calling more tools."
TOOL_LOOP_LIMIT_TOOL_RESULT = "Tool call was not executed because the runner tool iteration limit was reached."


class RunUsage:
    """Collect provider reports in call order across model turns and compaction."""

    def __init__(self) -> None:
        self._usage: dict[str, typing.Any] | None = None

    def record(self, usage: dict[str, typing.Any] | None) -> None:
        if usage:
            self._usage = _merge_usage(self._usage, usage)

    def snapshot(self) -> dict[str, typing.Any] | None:
        return dict(self._usage) if self._usage else None


class AgentLoop:
    """Turn/message/tool lifecycle loop for local-agent.

    The loop is deliberately independent from RunnerResult so the runner can
    keep LangBot protocol adaptation at the boundary.
    """

    def __init__(
        self,
        *,
        model_adapter: LangBotModelAdapter,
        tool_executor: LangBotToolExecutor,
        model_ids: list[str],
        messages: list[Message],
        tools: list[LLMTool],
        streaming: bool,
        max_tool_iterations: int,
        tool_execution_mode: ToolExecutionMode | str = ToolExecutionMode.PARALLEL,
        hooks: AgentLoopHooks | None = None,
        usage: RunUsage | None = None,
    ):
        self.model_adapter = model_adapter
        self.tool_executor = tool_executor
        self.model_ids = list(model_ids)
        self.messages = [copy_message(message) for message in messages]
        self._model_only_messages: list[Message] = []
        self._native_pdfs: dict[int, tuple[str, str]] = {}
        self._pdf_retry_used = False
        self._follow_up: list[Message] = []
        self._prepared_model_messages = list(self.messages)
        self.tools = list(tools)
        self.streaming = streaming
        self.max_tool_iterations = max_tool_iterations
        self.tool_execution_mode = self._normalize_tool_execution_mode(tool_execution_mode)
        self.hooks = hooks or AgentLoopHooks()
        self._usage = usage or RunUsage()

    @staticmethod
    def _normalize_tool_execution_mode(mode: ToolExecutionMode | str) -> ToolExecutionMode:
        if isinstance(mode, ToolExecutionMode):
            return mode
        try:
            return ToolExecutionMode(str(mode))
        except ValueError:
            return ToolExecutionMode.PARALLEL

    async def _execute_prepared_tool_call(
        self,
        index: int,
        prepared: PreparedToolCall,
    ) -> tuple[int, ToolExecutionOutcome]:
        with perf.span("agent.tool"):
            outcome = await self.tool_executor.execute(prepared)
        outcome = await self.hooks.after_tool_call(outcome)
        return index, outcome

    async def _prepare_model_turn(self) -> None:
        messages = await self.hooks.prepare_model_turn(self.messages + self._model_only_messages)
        self._accept_prepared_messages(messages)

    def _accept_hook_messages(self, messages: list[Message]) -> None:
        # Both turn hooks append new input before the next request is budgeted.
        self._follow_up = messages[len(self.messages) :]
        self.messages = messages

    def _accept_prepared_messages(self, messages: list[Message]) -> None:
        # The model-only tail is positional. An equal message in history must
        # never substitute for media or follow-up input lost during compaction.
        end = len(messages) - len(self._model_only_messages)
        if end < 0 or messages[end:] != self._model_only_messages:
            raise ModelCallError(
                "Attachment content was removed by context budgeting. Use a smaller attachment or text/page range."
            )
        if self._follow_up and messages[end - len(self._follow_up) : end] != self._follow_up:
            raise ModelCallError("Context budget cannot fit pending steering input")
        self._prepared_model_messages = messages
        self.messages = [copy_message(message) for message in messages[:end]]

    async def _recover_native_pdf(self) -> bool:
        """Only a unique, live local read may be retried. Never infer a ref from history."""
        if self._pdf_retry_used:
            return False
        sources = [
            message
            for message in self.messages + self._model_only_messages
            if isinstance(message.content, list)
            for part in message.content
            if part.type in ("file_base64", "file_url")
            and str(getattr(part, part.type)).startswith("data:application/pdf;base64,")
        ]
        if len(sources) != 1 or len(sources[0].content) != 1:
            return False
        source = self._native_pdfs.get(id(sources[0]))
        if not source:
            return False
        call_id, ref = source
        indices = [i for i, msg in enumerate(self.messages) if msg.role == "tool" and msg.tool_call_id == call_id]
        if len(indices) != 1:
            return False
        self._pdf_retry_used = True
        replacement = await self.tool_executor.read_pdf_text(call_id, ref)
        if replacement is None:
            return False
        self.messages[indices[0]] = replacement
        self._model_only_messages = [msg for msg in self._model_only_messages if msg is not sources[0]]
        self._native_pdfs.clear()
        return True

    async def _recover_context_overflow(self, error: ModelCallError) -> bool:
        messages = await self.hooks.recover_context_overflow(self._prepared_model_messages, error)
        if messages is None:
            return False
        try:
            self._accept_prepared_messages(messages)
        except ModelCallError:
            return False
        return True

    def current_usage(self) -> dict[str, typing.Any] | None:
        """Return the usage observed so far, including on interrupted turns."""
        return self._usage.snapshot()

    async def _execute_prepared_tool_calls_parallel(
        self,
        prepared_calls: list[PreparedToolCall],
    ) -> typing.AsyncGenerator[tuple[int, ToolExecutionOutcome], None]:
        tasks = [
            asyncio.create_task(self._execute_prepared_tool_call(index, prepared))
            for index, prepared in enumerate(prepared_calls)
        ]

        try:
            for completed in asyncio.as_completed(tasks):
                yield await completed
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _execute_tool_batch(
        self,
        turn: ModelTurnResult,
    ) -> typing.AsyncGenerator[AgentLoopEvent, None]:
        prepared_calls: list[PreparedToolCall] = []
        for tool_call in turn.tool_calls:
            prepared = self.tool_executor.prepare(tool_call)
            prepared = await self.hooks.before_tool_call(prepared)
            prepared_calls.append(prepared)

        outcomes_by_source_order: list[ToolExecutionOutcome | None] = [None] * len(prepared_calls)
        if self.tool_execution_mode == ToolExecutionMode.SERIAL:
            for index, prepared in enumerate(prepared_calls):
                yield AgentLoopEvent.tool_execution_start(prepared.request, prepared.parameters)
                _, outcome = await self._execute_prepared_tool_call(index, prepared)
                outcomes_by_source_order[index] = outcome
                yield AgentLoopEvent.tool_execution_end(outcome)
        else:
            for prepared in prepared_calls:
                yield AgentLoopEvent.tool_execution_start(prepared.request, prepared.parameters)
            async with aclosing(self._execute_prepared_tool_calls_parallel(prepared_calls)) as owned_batch:
                async for index, outcome in owned_batch:
                    outcomes_by_source_order[index] = outcome
                    yield AgentLoopEvent.tool_execution_end(outcome)

        tool_results: list[Message] = []
        for outcome in outcomes_by_source_order:
            if outcome is None or outcome.message is None:
                continue
            self.messages.append(outcome.message)
            if (
                outcome.request.name == "langbot_read_input_attachment"
                and outcome.parameters.get("mode") == "native"
                and isinstance(outcome.parameters.get("ref"), str)
                and outcome.request.id
                and len(outcome.model_only_messages) == 1
            ):
                self._native_pdfs[id(outcome.model_only_messages[0])] = (outcome.request.id, outcome.parameters["ref"])
            self._model_only_messages.extend(outcome.model_only_messages)
            tool_results.append(outcome.message)
            yield AgentLoopEvent.message_start(outcome.message)
            yield AgentLoopEvent.message_end(outcome.message)

        yield AgentLoopEvent.turn_end(turn.message, tool_results, usage=self.current_usage())
        self._accept_hook_messages(await self.hooks.prepare_next_turn(self.messages, turn, tool_results))
        # A terminating batch suppresses the automatic tool follow-up only.
        # New user input still needs a model turn.
        if not self._follow_up and all(outcome and outcome.terminate for outcome in outcomes_by_source_order):
            yield AgentLoopEvent.agent_end(self.messages, usage=self.current_usage())

    async def _complete_tool_loop_limit(self, turn: ModelTurnResult) -> typing.AsyncGenerator[AgentLoopEvent, None]:
        tool_results: list[Message] = []
        for request in turn.tool_calls:
            tool_result = Message(
                role="tool",
                tool_call_id=request.id,
                content=TOOL_LOOP_LIMIT_TOOL_RESULT,
            )
            self.messages.append(tool_result)
            tool_results.append(tool_result)
            yield AgentLoopEvent.message_start(tool_result)
            yield AgentLoopEvent.message_end(tool_result)

        yield AgentLoopEvent.turn_end(turn.message, tool_results, usage=self.current_usage())

        final_message = Message(role="assistant", content=TOOL_LOOP_LIMIT_MESSAGE)
        self.messages.append(final_message)
        yield AgentLoopEvent.turn_start()
        yield AgentLoopEvent.message_start(final_message)
        if self.streaming:
            yield AgentLoopEvent.message_update(
                MessageChunk(role="assistant", content=TOOL_LOOP_LIMIT_MESSAGE, is_final=True)
            )
        yield AgentLoopEvent.message_end(final_message)
        yield AgentLoopEvent.turn_end(final_message, [], usage=self.current_usage())
        yield AgentLoopEvent.agent_end(self.messages, usage=self.current_usage())

    async def _model_events(
        self, model_ids: list[str], committed_model_id: str | None, visible_prefix: str
    ) -> typing.AsyncGenerator[ModelTurnEvent, None]:
        """Only transport differs. Both paths end with one complete model turn."""
        messages = self._prepared_model_messages
        if self.streaming:
            async with aclosing(
                self.model_adapter.stream_turn(
                    model_ids=model_ids, messages=messages, tools=self.tools, visible_prefix=visible_prefix
                )
            ) as stream:
                async for event in stream:
                    yield event
            return

        if committed_model_id is None:
            result = await self.model_adapter.invoke_turn(model_ids=model_ids, messages=messages, tools=self.tools)
        else:
            result = await self.model_adapter.invoke_committed_turn(
                committed_model_id=committed_model_id, messages=messages, tools=self.tools
            )
        yield ModelTurnEvent.message_end(result)

    async def run(self) -> typing.AsyncGenerator[AgentLoopEvent, None]:
        yield AgentLoopEvent.agent_start()
        committed_model_id = None
        model_ids = self.model_ids
        visible_prefix = ""
        tool_iterations = 0

        while True:
            yield AgentLoopEvent.turn_start()
            yield AgentLoopEvent.message_start(Message(role="assistant", content=""))

            context_retry_used = False
            while True:
                stream_started = False
                turn = None
                try:
                    with perf.span("agent.model_prepare"):
                        await self._prepare_model_turn()
                    model_started = perf.start()
                    # Each candidate needs its own tokenizer, tool set and input budget.
                    async with aclosing(
                        self._model_events(model_ids[:1], committed_model_id, visible_prefix)
                    ) as stream:
                        async for event in stream:
                            if event.type == ModelTurnEventType.MESSAGE_DELTA and event.chunk is not None:
                                if not stream_started:
                                    perf.record("agent.first_delta", model_started)
                                stream_started = True
                                yield AgentLoopEvent.message_update(event.chunk)
                            elif event.type == ModelTurnEventType.MESSAGE_END:
                                turn = event.result
                                perf.record("agent.model_turn", model_started)
                    if turn is None:
                        raise ModelCallError("Model stream ended without a final message")
                    self._usage.record(turn.usage)
                    if (not tool_iterations or self._follow_up) and is_empty_model_turn(turn):
                        if len(model_ids) > 1 and not stream_started:
                            raise ModelSetupError("Model returned an empty response")
                        yield self._empty_response_failed_event(turn)
                        return
                    if (
                        turn.tool_calls
                        and (turn.message.provider_specific_fields or {}).get("finish_reason") == "length"
                    ):
                        # Even a valid JSON prefix can belong to a truncated batch.
                        raise ModelCallError("Model output limit reached before tool calls finished")
                    break
                except ModelCallError as e:
                    # Hidden reasoning and tool-only chunks can commit a model without a display delta.
                    stream_started = stream_started or isinstance(e, ModelStreamError)
                    if e.code == "unsupported_pdf_input":
                        if not stream_started and await self._recover_native_pdf():
                            continue
                        yield self._failure_event(e, "runner.unsupported_pdf_input", retryable=False)
                        return
                    if isinstance(e, ModelSetupError) and not stream_started and len(model_ids) > 1:
                        logger.warning(
                            "Model %s failed before output, trying %s", model_ids[0], model_ids[1], exc_info=True
                        )
                        model_ids = model_ids[1:]
                        self.hooks.on_fallback(model_ids[0])
                        context_retry_used = False
                        continue
                    if not stream_started and not context_retry_used and await self._recover_context_overflow(e):
                        context_retry_used = True
                        continue
                    # The hook narrows the context on each call and returns False once nothing is left to drop.
                    if not stream_started and e.code == "content_policy" and await self.hooks.recover_content_policy(e):
                        continue
                    code = (
                        f"runner.{e.code}"
                        if e.code in ("content_policy", "unsupported_tools", "timeout")
                        else "runner.llm_error"
                    )
                    yield self._failure_event(e, code, retryable=e.retryable)
                    return
                except Exception as e:
                    yield self._failure_event(e)
                    return

            if turn.committed_model_id is not None:
                committed_model_id = turn.committed_model_id
                model_ids = [committed_model_id]
            self.messages.append(turn.message)
            yield AgentLoopEvent(type=AgentLoopEventType.MESSAGE_END, message=turn.message, usage=self.current_usage())

            try:
                if await self.hooks.should_stop_after_turn(turn, self.messages):
                    yield AgentLoopEvent.turn_end(turn.message, [], usage=self.current_usage())
                    break
                self._accept_hook_messages(await self.hooks.after_model_turn(turn, self.messages))
            except Exception as e:
                yield self._failure_event(e)
                return

            if not turn.tool_calls:
                yield AgentLoopEvent.turn_end(turn.message, [], usage=self.current_usage())
                if self._follow_up:
                    continue
                break

            if tool_iterations >= self.max_tool_iterations:
                async for event in self._complete_tool_loop_limit(turn):
                    yield event
                return
            tool_iterations += 1
            if self.streaming:
                visible_prefix += turn.visible_content
            try:
                async with aclosing(self._execute_tool_batch(turn)) as batch:
                    async for event in batch:
                        yield event
                        if event.type == AgentLoopEventType.AGENT_END:
                            return
            except Exception as e:
                yield self._failure_event(e, "runner.tool_error")
                return

        yield AgentLoopEvent.agent_end(self.messages, usage=self.current_usage())

    def _empty_response_failed_event(self, model_turn: ModelTurnResult) -> AgentLoopEvent:
        model_label = model_turn.committed_model_id or "unknown"
        logger.warning("Model %s returned an empty response; failing the run", model_label)
        return AgentLoopEvent.run_failed(
            f"{EMPTY_RESPONSE_ERROR}: model {model_label}",
            code=EMPTY_RESPONSE_CODE,
            retryable=True,
            usage=self.current_usage(),
        )

    def _failure_event(
        self, error: Exception, code: str = "runner.error", *, retryable: bool = False
    ) -> AgentLoopEvent:
        timed_out = is_deadline_exceeded_error(error)
        return AgentLoopEvent.run_failed(
            str(error),
            code="runner.timeout" if timed_out else code,
            retryable=timed_out or retryable,
            usage=self.current_usage(),
        )


def is_empty_model_turn(model_turn: ModelTurnResult) -> bool:
    """Return True when a model turn carries nothing a user could receive.

    A tool may already have answered the original request. Its reply cannot
    cover new steering input received after the tool batch.
    """
    if model_turn.tool_calls or model_turn.message.tool_calls:
        return False
    content = model_turn.message.content
    if content is None:
        return True
    if isinstance(content, str):
        return not content.strip()
    for element in content:
        if getattr(element, "type", None) != "text":
            return False
        if (getattr(element, "text", None) or "").strip():
            return False
    return True


def _merge_usage(
    current: dict[str, typing.Any] | None,
    usage: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    merged = dict(current or {})
    calls = int(merged.get("model_calls") or 0) + 1
    merged["model_calls"] = calls

    # Earlier turn events own their usage snapshot.
    merged["turns"] = [*merged.get("turns", []), dict(usage)]

    for key, value in usage.items():
        if key in {"model_calls", "turns"}:
            continue
        if not _is_number(value):
            if key not in merged:
                merged[key] = value
            continue
        existing = merged.get(key)
        merged[key] = (existing if _is_number(existing) else 0) + value

    return merged


def _is_number(value: typing.Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))
