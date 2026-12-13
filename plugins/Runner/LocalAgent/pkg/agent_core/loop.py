"""Pi-style agent loop implemented with LangBot-native adapters."""

from __future__ import annotations

import asyncio
import logging
import typing
from contextlib import aclosing

from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool

from pkg.model_calling import ModelCallError, is_deadline_exceeded_error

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
    ):
        self.model_adapter = model_adapter
        self.tool_executor = tool_executor
        self.model_ids = list(model_ids)
        self.messages = [message.model_copy(deep=True) for message in messages]
        self._model_only_messages: list[Message] = []
        self._follow_up: list[Message] = []
        self._prepared_model_messages = list(self.messages)
        self.tools = list(tools)
        self.streaming = streaming
        self.max_tool_iterations = max_tool_iterations
        self.tool_execution_mode = self._normalize_tool_execution_mode(tool_execution_mode)
        self.hooks = hooks or AgentLoopHooks()
        self._usage: dict[str, typing.Any] | None = None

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
        self.messages = [message.model_copy(deep=True) for message in messages[:end]]

    async def _recover_context_overflow(self, error: ModelCallError) -> bool:
        messages = await self.hooks.recover_context_overflow(self._prepared_model_messages, error)
        if messages is None:
            return False
        try:
            self._accept_prepared_messages(messages)
        except ModelCallError:
            return False
        return True

    def _should_execute_serially(self) -> bool:
        return self.tool_execution_mode == ToolExecutionMode.SERIAL

    def _record_usage(self, usage: dict[str, typing.Any] | None) -> None:
        if not usage:
            return
        self._usage = _merge_usage(self._usage, usage)

    def _current_usage(self) -> dict[str, typing.Any] | None:
        return dict(self._usage) if self._usage else None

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
        if self._should_execute_serially():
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
            self._model_only_messages.extend(outcome.model_only_messages)
            tool_results.append(outcome.message)
            yield AgentLoopEvent.message_start(outcome.message)
            yield AgentLoopEvent.message_end(outcome.message)

        yield AgentLoopEvent.turn_end(turn.message, tool_results, usage=self._current_usage())
        self._accept_hook_messages(await self.hooks.prepare_next_turn(self.messages, turn, tool_results))
        # A terminating batch suppresses the automatic tool follow-up only.
        # New user input still needs a model turn.
        if not self._follow_up and all(outcome and outcome.terminate for outcome in outcomes_by_source_order):
            yield AgentLoopEvent.agent_end(self.messages, usage=self._current_usage())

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

        yield AgentLoopEvent.turn_end(turn.message, tool_results, usage=self._current_usage())

        final_message = Message(role="assistant", content=TOOL_LOOP_LIMIT_MESSAGE)
        self.messages.append(final_message)
        yield AgentLoopEvent.turn_start()
        yield AgentLoopEvent.message_start(final_message)
        if self.streaming:
            yield AgentLoopEvent.message_update(
                MessageChunk(role="assistant", content=TOOL_LOOP_LIMIT_MESSAGE, is_final=True)
            )
        yield AgentLoopEvent.message_end(final_message)
        yield AgentLoopEvent.turn_end(final_message, [], usage=self._current_usage())
        yield AgentLoopEvent.agent_end(self.messages, usage=self._current_usage())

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
                    await self._prepare_model_turn()
                    async with aclosing(self._model_events(model_ids, committed_model_id, visible_prefix)) as stream:
                        async for event in stream:
                            if event.type == ModelTurnEventType.MESSAGE_DELTA and event.chunk is not None:
                                stream_started = True
                                yield AgentLoopEvent.message_update(event.chunk)
                            elif event.type == ModelTurnEventType.MESSAGE_END:
                                turn = event.result
                    if turn is None:
                        raise ModelCallError("Model stream ended without a final message")
                except ModelCallError as e:
                    if not stream_started and not context_retry_used and await self._recover_context_overflow(e):
                        context_retry_used = True
                        continue
                    yield AgentLoopEvent.run_failed(
                        str(e),
                        code="runner.timeout" if e.is_deadline_exceeded else "runner.llm_error",
                        retryable=e.is_deadline_exceeded or e.retryable,
                        usage=self._current_usage(),
                    )
                    return
                except Exception as e:
                    yield AgentLoopEvent.run_failed(str(e), code="runner.error", usage=self._current_usage())
                    return

                self._record_usage(turn.usage)
                if turn.tool_calls and (turn.message.provider_specific_fields or {}).get("finish_reason") == "length":
                    # Even a valid JSON prefix can belong to a truncated batch.
                    yield AgentLoopEvent.run_failed(
                        "Model output limit reached before tool calls finished",
                        code="runner.llm_error",
                        usage=self._current_usage(),
                    )
                    return
                if tool_iterations or not is_empty_model_turn(turn):
                    break
                remaining = _models_after(model_ids, turn.committed_model_id)
                if committed_model_id is not None or not remaining:
                    yield self._empty_response_failed_event(turn)
                    return
                logger.warning(
                    "Model %s returned an empty response; falling back to next configured model",
                    turn.committed_model_id,
                )
                model_ids = remaining
                context_retry_used = False

            if turn.committed_model_id is not None:
                committed_model_id = turn.committed_model_id
                model_ids = [committed_model_id]
            self.messages.append(turn.message)
            yield AgentLoopEvent(type=AgentLoopEventType.MESSAGE_END, message=turn.message, usage=self._current_usage())

            try:
                if await self.hooks.should_stop_after_turn(turn, self.messages):
                    yield AgentLoopEvent.turn_end(turn.message, [], usage=self._current_usage())
                    break
                self._accept_hook_messages(await self.hooks.after_model_turn(turn, self.messages))
            except Exception as e:
                yield AgentLoopEvent.run_failed(str(e), code="runner.error", usage=self._current_usage())
                return

            if not turn.tool_calls:
                yield AgentLoopEvent.turn_end(turn.message, [], usage=self._current_usage())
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
                yield self._tool_batch_failed_event(e)
                return

        yield AgentLoopEvent.agent_end(self.messages, usage=self._current_usage())

    def _empty_response_failed_event(self, model_turn: ModelTurnResult) -> AgentLoopEvent:
        model_label = model_turn.committed_model_id or "unknown"
        logger.warning("Model %s returned an empty response; failing the run", model_label)
        return AgentLoopEvent.run_failed(
            f"{EMPTY_RESPONSE_ERROR}: model {model_label}",
            code=EMPTY_RESPONSE_CODE,
            retryable=True,
            usage=self._current_usage(),
        )

    def _tool_batch_failed_event(self, error: BaseException) -> AgentLoopEvent:
        code = "runner.timeout" if is_deadline_exceeded_error(error) else "runner.tool_error"
        return AgentLoopEvent.run_failed(
            str(error),
            code=code,
            retryable=code == "runner.timeout",
            usage=self._current_usage(),
        )


def is_empty_model_turn(model_turn: ModelTurnResult) -> bool:
    """Return True when a model turn carries nothing a user could receive.

    Only applied to the first answer of a run: an empty normal stop after tools
    ran stays a valid way to finish (the tools may have replied already).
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


def _models_after(model_ids: list[str], model_id: str | None) -> list[str]:
    if model_id is None or model_id not in model_ids:
        return []
    return list(model_ids[model_ids.index(model_id) + 1 :])


def _merge_usage(
    current: dict[str, typing.Any] | None,
    usage: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    merged = dict(current or {})
    calls = int(merged.get("model_calls") or 0) + 1
    merged["model_calls"] = calls

    turns = merged.get("turns")
    if not isinstance(turns, list):
        turns = []
    turns.append(dict(usage))
    merged["turns"] = turns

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
