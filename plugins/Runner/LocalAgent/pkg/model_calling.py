"""Model calling utilities with fallback support."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
import typing
import uuid
from contextlib import aclosing
from dataclasses import dataclass

from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message, MessageChunk
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool
from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIException
from langbot_plugin.api.proxies.runner import RunnerAPIProxy
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction
from langbot_plugin.entities.io.errors import ActionCallTimeoutError

from pkg.config import DEFAULT_MAX_TOOL_RESULT_CHARS
from pkg.messages import normalize_provider_message_roles

TOOL_RESULT_TRUNCATION_MARKER = "tool result truncated"
TOOL_RESULT_REFERENCE_MARKER = "tool result references"
REFERENCE_RESULT_MAX_REFS = 20
CONTEXT_OVERFLOW_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"prompt is too long", re.IGNORECASE),
    re.compile(r"request_too_large", re.IGNORECASE),
    re.compile(r"input is too long for requested model", re.IGNORECASE),
    re.compile(r"exceeds the context window", re.IGNORECASE),
    re.compile(
        r"exceeds (?:the )?(?:model'?s )?maximum context length(?: of [\d,]+ tokens?|\s*\([\d,]+\))?",
        re.IGNORECASE,
    ),
    re.compile(r"input token count.*exceeds the maximum", re.IGNORECASE),
    re.compile(r"maximum prompt length is [\d,]+", re.IGNORECASE),
    re.compile(r"reduce the length of the messages", re.IGNORECASE),
    re.compile(r"maximum context length is [\d,]+ tokens", re.IGNORECASE),
    re.compile(r"exceeds (?:the )?maximum allowed input length of [\d,]+ tokens?", re.IGNORECASE),
    re.compile(r"input \([\d,]+ tokens\) is longer than the model'?s context length \([\d,]+ tokens\)", re.IGNORECASE),
    re.compile(r"exceeds the limit of [\d,]+", re.IGNORECASE),
    re.compile(r"exceeds the available context size", re.IGNORECASE),
    re.compile(r"greater than the context length", re.IGNORECASE),
    re.compile(r"context window exceeds limit", re.IGNORECASE),
    re.compile(r"exceeded model token limit", re.IGNORECASE),
    re.compile(r"too large for model with [\d,]+ maximum context length", re.IGNORECASE),
    re.compile(r"model_context_window_exceeded", re.IGNORECASE),
    re.compile(r"prompt too long; exceeded (?:max )?context length", re.IGNORECASE),
    re.compile(r"context[_ ]length[_ ]exceeded", re.IGNORECASE),
    re.compile(r"context (?:length|window|size).*(?:exceeded|too long|overflow)", re.IGNORECASE),
    re.compile(r"(?:max|maximum) context (?:length|window|size)", re.IGNORECASE),
    re.compile(r"too many tokens", re.IGNORECASE),
    re.compile(r"token limit exceeded", re.IGNORECASE),
    re.compile(r"tokens? exceed(?:s|ed)?", re.IGNORECASE),
    re.compile(r"^4(?:00|13)\s*(?:status code)?\s*\(no body\)", re.IGNORECASE),
)
CONTEXT_NON_OVERFLOW_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:throttling error|service unavailable):", re.IGNORECASE),
    re.compile(r"rate limit", re.IGNORECASE),
    re.compile(r"too many requests", re.IGNORECASE),
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMCallResult:
    message: Message
    usage: dict[str, typing.Any] | None = None


class ModelCallError(Exception):
    """Error during model invocation."""

    def __init__(self, message: str, retryable: bool = False, code: str | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.code = code

    @property
    def is_context_overflow(self) -> bool:
        if self.code == "context_overflow":
            return True
        return is_context_overflow_error(self)


class ModelSetupError(ModelCallError):
    """No provider output was committed. Another configured model may be attempted."""


class ModelStreamError(ModelCallError):
    """The provider has started output. No fallback or context recovery is safe."""


def is_context_overflow_error(error: Exception) -> bool:
    """Best-effort provider-neutral context overflow detection."""
    text = str(error)
    if any(pattern.search(text) for pattern in CONTEXT_NON_OVERFLOW_PATTERNS):
        return False
    return any(pattern.search(text) for pattern in CONTEXT_OVERFLOW_PATTERNS)


def is_deadline_exceeded_error(error: BaseException) -> bool:
    """Return True for SDK/Host deadline_exceeded errors."""
    sdk_error = getattr(error, "error", None)
    details = _model_or_mapping_get(sdk_error, "details")
    response = _model_or_mapping_get(details, "response_data")
    return any(_model_or_mapping_get(item, "code") == "deadline_exceeded" for item in (error, sdk_error, response))


def is_content_policy_error(error: BaseException | None) -> bool:
    """Return True when the Host reported a provider content-review refusal."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if getattr(error, "code", None) == "content_policy":
            return True
        if _model_or_mapping_get(getattr(error, "error", None), "code") == "content_policy":
            return True
        error = error.__cause__ or error.__context__
    return False


def model_call_error_from_exception(error: BaseException, *, prefix: str | None = None) -> ModelCallError:
    message = str(error)
    if prefix:
        message = f"{prefix}: {message}"
    if is_deadline_exceeded_error(error):
        return ModelCallError(message or "Agent run deadline exceeded", retryable=True, code="deadline_exceeded")
    return ModelCallError(message, retryable=True)


async def build_llm_tools(
    api: RunnerAPIProxy,
    allowed_tools: set[str],
    tool_resources: list | None = None,
) -> list[LLMTool]:
    """Use granted inline schemas directly and fetch only the missing ones."""
    tools: dict[str, LLMTool] = {}

    async def placeholder(**kwargs):
        return kwargs

    def build(name: str, description: str, parameters: dict) -> LLMTool:
        return LLMTool(
            name=name, human_desc=description, description=description, parameters=parameters, func=placeholder
        )

    for resource in tool_resources or []:
        name = getattr(resource, "tool_name", None)
        parameters = getattr(resource, "parameters", None)
        if name in allowed_tools and parameters is not None:
            tools[name] = build(name, getattr(resource, "description", None) or "", parameters)

    async def fetch(name: str) -> None:
        try:
            detail = await api.get_tool_detail(name)
            tools[name] = build(detail.get("name", name), detail.get("description", ""), detail.get("parameters", {}))
        except Exception:
            logger.warning("Tool detail fetch failed; skipping tool: %s", name, exc_info=True)

    missing = allowed_tools.difference(tools)
    if missing:
        await asyncio.gather(*(fetch(name) for name in sorted(missing)))
    return [tools[name] for name in sorted(tools)]


_Response = typing.TypeVar("_Response")


async def _first_response(
    api: RunnerAPIProxy,
    action: PluginToRuntimeAction,
    model_ids: list[str],
    attempt: typing.Callable[[str], typing.Awaitable[_Response]],
) -> tuple[_Response, str]:
    """Try only the supplied candidates, and only until the first provider output."""
    if not model_ids:
        raise ModelCallError("No model configured")
    for index, model_id in enumerate(model_ids):
        try:
            return await attempt(model_id), model_id
        except Exception as exc:
            if isinstance(exc, AgentAPIException) and exc.error.details.get("stream_started"):
                code = "timeout" if is_deadline_exceeded_error(exc) else exc.error.code
                raise ModelStreamError(str(exc), code=code) from exc
            if isinstance(exc, AgentAPIException) and exc.error.code == "unsupported_pdf_input":
                raise ModelCallError(str(exc), code=exc.error.code) from exc
            if isinstance(exc, AgentAPIException) and exc.error.code == "unsupported_tools":
                if index == len(model_ids) - 1:
                    # Let the loop prepare the next candidate, but never retry an exhausted list.
                    raise ModelSetupError(str(exc), code=exc.error.code) from exc
            if is_deadline_exceeded_error(exc):
                # A model RPC can time out before the run deadline. Only the
                # transport timeout of this exact action permits another model.
                if not (
                    isinstance(exc, AgentAPIException)
                    and exc.error.code == "deadline_exceeded"
                    and isinstance(exc.__cause__, ActionCallTimeoutError)
                    and exc.error.details.get("action") == action.value
                ):
                    raise model_call_error_from_exception(exc) from exc
                deadline = api.ctx.runtime.deadline_at
                if deadline is not None and time.time() >= deadline:
                    raise model_call_error_from_exception(exc) from exc
                if index == len(model_ids) - 1:
                    # AgentLoop prepares a separate context for each candidate.
                    raise ModelSetupError(str(exc), retryable=True, code=exc.error.code) from exc
            elif index == len(model_ids) - 1:
                if is_content_policy_error(exc):
                    raise ModelSetupError(
                        f"All models failed. Last error: {exc}", retryable=False, code="content_policy"
                    ) from exc
                raise ModelSetupError(f"All models failed. Last error: {exc}", retryable=True) from exc
            logger.warning("LLM model failed; falling back to next configured model: %s", model_id, exc_info=True)


async def invoke_with_fallback(
    api: RunnerAPIProxy,
    model_ids: list[str],
    messages: list[Message],
    tools: list[LLMTool] | None = None,
    remove_think: bool = False,
    reasoning_levels: dict[str, str] | None = None,
) -> tuple[Message, str]:
    """Invoke via the message-only API, retaining the ID of the successful model."""
    return await _invoke(api, api.invoke_llm, model_ids, messages, tools, remove_think, reasoning_levels)


async def invoke_with_fallback_result(
    api: RunnerAPIProxy,
    model_ids: list[str],
    messages: list[Message],
    tools: list[LLMTool] | None = None,
    remove_think: bool = False,
    reasoning_levels: dict[str, str] | None = None,
) -> tuple[LLMCallResult, str]:
    return await _invoke(
        api,
        api.invoke_llm_with_usage,
        model_ids,
        messages,
        tools,
        remove_think,
        reasoning_levels,
        normalize_llm_call_result,
    )


async def _invoke(api, invoke, model_ids, messages, tools, remove_think, reasoning_levels, normalize=None):
    async def attempt(model_id):
        response = await invoke(
            llm_model_uuid=model_id,
            messages=normalize_provider_message_roles(messages),
            funcs=tools or [],
            remove_think=remove_think,
            reasoning_level=(reasoning_levels or {}).get(model_id, "provider_default"),
        )
        return normalize(response) if normalize else response

    return await _first_response(api, PluginToRuntimeAction.INVOKE_LLM, model_ids, attempt)


class StreamingModelCaller:
    """Handles streaming LLM calls with fallback and accumulation.

    Fallback is only possible before the first chunk is yielded.
    Once streaming starts, the model is committed.
    """

    def __init__(
        self,
        api: RunnerAPIProxy,
        model_ids: list[str],
        messages: list[Message],
        tools: list[LLMTool] | None = None,
        remove_think: bool = False,
        reasoning_levels: dict[str, str] | None = None,
    ):
        self.api = api
        self.model_ids = model_ids
        self.messages = messages
        self.tools = tools or []
        self.remove_think = remove_think
        self.reasoning_levels = dict(reasoning_levels or {})

        self._committed_model_id: str | None = None
        self._accumulated_content = ""
        self._provider_specific_fields: dict[str, typing.Any] = {}
        self._tool_calls_map: dict[str, dict[str, typing.Any]] = {}
        self._tool_call_id_keys: dict[str, str] = {}
        self._tool_call_position_keys: dict[str, str] = {}
        self._msg_sequence = 0
        self._last_emit_at = 0.0
        self._active_stream = None
        self._usage: dict[str, typing.Any] | None = None

    async def _next_model_chunk(self, stream: typing.AsyncIterator[typing.Any]) -> MessageChunk:
        leading_text: list[str] = []
        while True:
            raw_chunk = await stream.__anext__()
            chunk, usage = _normalize_stream_chunk(raw_chunk)
            if usage is not None:
                self._usage = usage
            if chunk is not None and (
                _stream_chunk_has_model_output(chunk)
                or (chunk.is_final and (chunk.provider_specific_fields or {}).get("finish_reason") == "stop")
            ):
                # A normal provider stop is a valid turn with no further tool calls.
                # Empty transport sentinels still do not commit the model. Preserve
                # leading whitespace only for the candidate that actually commits.
                self._accumulated_content += "".join(leading_text)
                return chunk
            if chunk is not None:
                if chunk.content:
                    leading_text.append(_stream_chunk_text(chunk))
                self._accumulate_provider_fields(chunk)

    async def stream(
        self,
    ) -> typing.AsyncGenerator[tuple[MessageChunk, bool], None]:
        try:
            async with aclosing(self._stream()) as output:
                async for item in output:
                    yield item
        finally:
            await self._close_stream()

    async def _close_stream(self) -> None:
        stream, self._active_stream = self._active_stream, None
        close = getattr(stream, "aclose", None)
        if close is not None:
            await close()

    async def _open_stream(self, model_id: str) -> MessageChunk:
        await self._close_stream()
        self._provider_specific_fields = {}
        self._usage = None
        self._active_stream = self.api.invoke_llm_stream_events(
            llm_model_uuid=model_id,
            messages=normalize_provider_message_roles(self.messages),
            funcs=self.tools,
            remove_think=self.remove_think,
            reasoning_level=self.reasoning_levels.get(model_id, "provider_default"),
        )
        try:
            return await self._next_model_chunk(self._active_stream)
        except StopAsyncIteration as exc:
            raise ModelCallError(f"Model {model_id} stream ended before first chunk", retryable=True) from exc

    async def _stream(self) -> typing.AsyncGenerator[tuple[MessageChunk, bool], None]:
        first_chunk, model_id = await _first_response(
            self.api, PluginToRuntimeAction.INVOKE_LLM_STREAM, self.model_ids, self._open_stream
        )
        self._committed_model_id = model_id
        # No retry or fallback once a provider produced a usable chunk.
        try:
            stream_finished = first_chunk.is_final
            chunk = self._process_chunk(first_chunk)
            if chunk is not None:
                yield chunk, not chunk.is_final
            async for raw_stream_item in self._active_stream:
                raw_chunk, usage = _normalize_stream_chunk(raw_stream_item)
                if usage is not None:
                    self._usage = usage
                if raw_chunk is None:
                    continue
                stream_finished = stream_finished or raw_chunk.is_final
                chunk = self._process_chunk(raw_chunk)
                if chunk is not None:
                    yield chunk, not chunk.is_final
            if not stream_finished:
                raise ModelStreamError(
                    f"Model {model_id} stream ended without a final chunk after first chunk (no fallback possible)",
                    retryable=False,
                )
        except Exception as e:
            # Post-commit failure - no fallback, raise terminal error
            if is_deadline_exceeded_error(e):
                raise ModelStreamError(
                    f"Model {model_id} exceeded run deadline after first chunk: {e}", code="timeout"
                ) from e
            if isinstance(e, ModelStreamError):
                raise
            if isinstance(e, AgentAPIException):
                raise ModelStreamError(str(e), code=e.error.code) from e
            raise ModelStreamError(
                f"Model {model_id} failed after first chunk (no fallback possible): {e}",
                code=getattr(e, "code", None),
            ) from e

    def _process_chunk(self, raw_chunk: MessageChunk) -> MessageChunk | None:
        """Accumulate every chunk and emit only display snapshots."""
        self._accumulated_content += _stream_chunk_text(raw_chunk)
        self._accumulate_provider_fields(raw_chunk)

        # Accumulate tool calls
        if raw_chunk.tool_calls:
            for position, tc in enumerate(raw_chunk.tool_calls):
                key = self._tool_call_accumulation_key(tc, position)
                tc_id = _normalized_tool_call_id(tc.id)
                if key not in self._tool_calls_map:
                    self._tool_calls_map[key] = {
                        "id": tc_id or _new_tool_call_id(),
                        "type": tc.type or "function",
                        "function_name": "",
                        "function_arguments": "",
                    }
                elif tc_id:
                    self._tool_calls_map[key]["id"] = tc_id
                if tc.provider_specific_fields:
                    fields = self._tool_calls_map[key].setdefault("provider_specific_fields", {})
                    fields.update(copy.deepcopy(tc.provider_specific_fields))
                if tc.function:
                    if tc.function.name:
                        self._tool_calls_map[key]["function_name"] = tc.function.name
                    if tc.function.arguments:
                        self._tool_calls_map[key]["function_arguments"] += tc.function.arguments

        # Coalesce cumulative display snapshots independently of token granularity.
        # First and final snapshots always flush, including reasoning/tool state.
        now = time.monotonic()
        if self._msg_sequence == 0 or now - self._last_emit_at >= 0.05 or raw_chunk.is_final:
            self._last_emit_at = now
            self._msg_sequence += 1

            # Build accumulated chunk
            tool_calls = None
            if self._tool_calls_map and raw_chunk.is_final:
                from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, ToolCall

                tool_calls = [
                    ToolCall(
                        id=tc["id"],
                        type=tc["type"],
                        provider_specific_fields=copy.deepcopy(tc.get("provider_specific_fields")),
                        function=FunctionCall(
                            name=tc["function_name"],
                            arguments=tc["function_arguments"],
                        ),
                    )
                    for tc in self._tool_calls_map.values()
                ]

            return MessageChunk(
                role=raw_chunk.role or "assistant",
                content=self._accumulated_content,
                provider_specific_fields=copy.deepcopy(self._provider_specific_fields) or None,
                tool_calls=tool_calls,
                is_final=raw_chunk.is_final,
                msg_sequence=self._msg_sequence,
            )
        return None

    def get_accumulated_content(self) -> str:
        """Get accumulated content so far."""
        return self._accumulated_content

    def _accumulate_provider_fields(self, raw_chunk: MessageChunk) -> None:
        for key, value in (raw_chunk.provider_specific_fields or {}).items():
            if key == "reasoning_content" and isinstance(value, str):
                self._provider_specific_fields[key] = self._provider_specific_fields.get(key, "") + value
            else:
                self._provider_specific_fields[key] = copy.deepcopy(value)

    def get_provider_specific_fields(self) -> dict[str, typing.Any] | None:
        """Return opaque model state required on subsequent provider requests."""
        return copy.deepcopy(self._provider_specific_fields) or None

    def get_tool_calls(self) -> list[dict[str, typing.Any]]:
        """Get accumulated tool calls as raw dicts."""
        return list(self._tool_calls_map.values())

    def get_committed_model_id(self) -> str | None:
        """Get the model ID that was committed for this stream."""
        return self._committed_model_id

    def get_usage(self) -> dict[str, typing.Any] | None:
        """Get provider usage reported by the committed stream, if available."""
        return dict(self._usage) if self._usage is not None else None

    def _tool_call_accumulation_key(self, tool_call: typing.Any, position: int) -> str:
        tc_id = _normalized_tool_call_id(getattr(tool_call, "id", None))
        position_key = _tool_call_position_key(tool_call, position)
        if tc_id:
            key = self._tool_call_id_keys.get(tc_id)
            if key is None:
                position_candidate = self._tool_call_position_keys.get(position_key)
                candidate_has_provider_id = position_candidate in self._tool_call_id_keys.values()
                # Reuse a position-only call when its real id arrives in a later
                # delta. A different real id at the same list position starts a
                # new call; some providers emit parallel calls in separate
                # one-item deltas, so their position is always zero.
                key = (
                    position_candidate
                    if position_candidate is not None and not candidate_has_provider_id
                    else f"id:{tc_id}"
                )
            self._tool_call_id_keys[tc_id] = key
            self._tool_call_position_keys[position_key] = key
            return key

        key = self._tool_call_position_keys.get(position_key)
        if key is None:
            key = position_key
            self._tool_call_position_keys[position_key] = key
        return key


def build_tool_call_message(
    tool_call_id: str,
    tool_name: str,
    result: typing.Any,
    is_error: bool = False,
    max_result_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS,
) -> Message:
    """Build a tool result message.

    Args:
        tool_call_id: Tool call ID from LLM
        tool_name: Name of the tool that was called
        result: Tool execution result
        is_error: Whether the result is an error
        max_result_chars: Maximum result content characters before fallback truncation

    Returns:
        Message with role="tool" containing the result
    """
    content = bound_tool_result_content(
        result,
        is_error=is_error,
        max_result_chars=max_result_chars,
    )

    return Message(
        role="tool",
        content=content,
        tool_call_id=tool_call_id,
    )


def build_tool_reference_message(
    tool_call_id: str,
    *,
    result: typing.Any,
    references: dict[str, list[dict[str, typing.Any]]],
    max_result_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS,
) -> tuple[Message, dict[str, typing.Any]]:
    """Build a model-facing tool message for sandbox/file refs."""
    content = serialize_tool_result_content(result, is_error=False)
    if isinstance(max_result_chars, bool) or not isinstance(max_result_chars, int) or max_result_chars < 1:
        max_result_chars = DEFAULT_MAX_TOOL_RESULT_CHARS

    payload: dict[str, typing.Any] = {
        "type": TOOL_RESULT_REFERENCE_MARKER,
        "file_refs": references["file_refs"],
        "original_chars": len(content),
        "next_step": ("For sandbox files, call the sandbox-provided file tools with the returned file reference."),
    }
    if len(content) <= max_result_chars:
        payload["result"] = result
        payload["truncated"] = False
    else:
        preview = content[:max_result_chars]
        payload.update(
            {
                "truncated": True,
                "kept_preview_chars": len(preview),
                "preview": preview,
            }
        )

    return (
        Message(
            role="tool",
            content=json.dumps(payload, ensure_ascii=False, default=str),
            tool_call_id=tool_call_id,
        ),
        payload,
    )


def extract_tool_result_references(result: typing.Any) -> dict[str, list[dict[str, typing.Any]]]:
    """Extract explicit sandbox path references from a tool result."""
    file_refs: list[dict[str, typing.Any]] = []
    seen_files: set[str] = set()

    def add_file_ref(value: dict[str, typing.Any]) -> None:
        path = value.get("path")
        if not isinstance(path, str) or not path or path in seen_files:
            return
        ref = _copy_reference_fields(
            value,
            (
                "path",
                "ref",
                "file_name",
                "name",
                "mime_type",
                "size",
                "size_bytes",
                "source",
                "summary",
                "metadata",
            ),
        )
        seen_files.add(path)
        file_refs.append(ref)

    def walk(value: typing.Any, depth: int = 0) -> None:
        if depth > 6 or len(file_refs) >= REFERENCE_RESULT_MAX_REFS:
            return
        if isinstance(value, dict):
            add_file_ref(value)
            for key in ("sandbox_attachments", "file_refs", "files", "attachments", "items", "result"):
                nested = value.get(key)
                if isinstance(nested, (dict, list, tuple)):
                    walk(nested, depth + 1)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                walk(item, depth + 1)

    walk(result)
    return {"file_refs": file_refs}


def _normalized_tool_call_id(value: typing.Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.lower() == "none":
        return ""
    return text


def _tool_call_position_key(tool_call: typing.Any, position: int) -> str:
    index = getattr(tool_call, "index", None)
    if index is None:
        extra = getattr(tool_call, "__pydantic_extra__", None)
        if isinstance(extra, dict):
            index = extra.get("index")
    if index is not None:
        return f"index:{index}"
    return f"position:{position}"


def _new_tool_call_id() -> str:
    return f"call_{uuid.uuid4().hex}"


def normalize_llm_call_result(response: typing.Any) -> LLMCallResult:
    if isinstance(response, Message):
        return LLMCallResult(message=response, usage=_normalize_usage(_model_or_mapping_get(response, "usage")))

    message = _model_or_mapping_get(response, "message")
    if message is None:
        data = _model_or_mapping_get(response, "data")
        if isinstance(data, dict):
            message = data.get("message")
    if isinstance(message, Message):
        normalized_message = message
    elif isinstance(message, dict):
        normalized_message = Message.model_validate(message)
    else:
        normalized_message = Message.model_validate(response)

    usage = _normalize_usage(_model_or_mapping_get(response, "usage"))
    if usage is None and isinstance(response, dict):
        usage = _normalize_usage(response.get("token_usage") or response.get("model_usage"))
    return LLMCallResult(message=normalized_message, usage=usage)


def _normalize_stream_chunk(raw_chunk: typing.Any) -> tuple[MessageChunk | None, dict[str, typing.Any] | None]:
    if raw_chunk is None:
        return None, None
    if isinstance(raw_chunk, MessageChunk):
        return raw_chunk, _normalize_usage(_model_or_mapping_get(raw_chunk, "usage"))

    usage = _normalize_usage(_model_or_mapping_get(raw_chunk, "usage"))
    missing = object()
    chunk = _model_or_mapping_get(raw_chunk, "chunk", missing)
    if chunk is missing:
        chunk = _model_or_mapping_get(raw_chunk, "message", missing)
    if chunk is None:
        return None, usage
    if chunk is missing:
        chunk = None
    if isinstance(chunk, MessageChunk):
        return chunk, usage
    if isinstance(chunk, dict):
        return MessageChunk.model_validate(chunk), usage
    if isinstance(raw_chunk, dict):
        chunk_payload = raw_chunk.get("chunk") or raw_chunk.get("message")
        if isinstance(chunk_payload, MessageChunk):
            return chunk_payload, usage
        if isinstance(chunk_payload, dict):
            return MessageChunk.model_validate(chunk_payload), usage
        if usage is not None:
            return None, usage
    return MessageChunk.model_validate(raw_chunk), usage


def _stream_chunk_text(chunk: MessageChunk) -> str:
    if isinstance(chunk.content, str):
        return chunk.content
    return "".join(part.text for part in chunk.content or [] if part.type == "text" and part.text)


def _stream_chunk_has_model_output(chunk: MessageChunk) -> bool:
    """Only text with visible content, media or tool calls commit the candidate."""
    if chunk.tool_calls:
        return True
    if isinstance(chunk.content, str):
        return bool(chunk.content.strip())
    return any(part.type != "text" or (part.text or "").strip() for part in chunk.content or [])


def _normalize_usage(usage: typing.Any) -> dict[str, typing.Any] | None:
    if usage is None:
        return None
    if isinstance(usage, dict):
        return dict(usage)
    if hasattr(usage, "model_dump"):
        dumped = usage.model_dump()
        if isinstance(dumped, dict):
            return dumped
    return None


def _model_or_mapping_get(value: typing.Any, key: str, default: typing.Any = None) -> typing.Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _copy_reference_fields(
    value: dict[str, typing.Any],
    allowed_fields: tuple[str, ...],
) -> dict[str, typing.Any]:
    ref: dict[str, typing.Any] = {}
    for key in allowed_fields:
        if key in value and value[key] is not None:
            ref[key] = value[key]
    return ref


def bound_tool_result_content(
    result: typing.Any,
    *,
    is_error: bool = False,
    max_result_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS,
) -> str:
    """Serialize and bound a tool result for model-facing tool messages."""
    content = serialize_tool_result_content(result, is_error=is_error)
    if isinstance(max_result_chars, bool) or not isinstance(max_result_chars, int) or max_result_chars < 1:
        max_result_chars = DEFAULT_MAX_TOOL_RESULT_CHARS

    original_chars = len(content)
    if original_chars <= max_result_chars:
        return content

    kept_content = content[:max_result_chars]
    marker = (
        "\n\n"
        f"[{TOOL_RESULT_TRUNCATION_MARKER}: original_chars={original_chars}, "
        f"kept_chars={len(kept_content)}. "
        "Only the leading content is included. "
        "For large outputs, tools should return sandbox file references instead of inline content.]"
    )
    return kept_content + marker


def serialize_tool_result_content(result: typing.Any, *, is_error: bool = False) -> str:
    """Serialize a raw tool result into provider tool-message content."""
    if is_error:
        return f"Error: {result}"
    if isinstance(result, str):
        return result
    text_content = _serialize_text_content_elements(result)
    if text_content is not None:
        return text_content
    return json.dumps(result, ensure_ascii=False, default=str)


def split_tool_content(result: typing.Any) -> tuple[list[ContentElement], list[ContentElement]] | None:
    """Keep explicit multimodal tool output out of ordinary tool text and events."""
    if not isinstance(result, (list, tuple)) or not result:
        return None
    media_types = {"image_url", "image_base64", "file_url", "file_base64"}
    if not any(_model_or_mapping_get(item, "type") in media_types for item in result):
        return None
    text, media = [], []
    for raw in result:
        element = raw.model_copy(deep=True) if isinstance(raw, ContentElement) else ContentElement.model_validate(raw)
        if element.type == "text":
            text.append(element)
        elif element.type in media_types:
            payload = getattr(element, element.type)
            if not payload or (element.type == "image_url" and not payload.url):
                raise ValueError("Tool content is missing its media payload")
            media.append(element)
            text.append(
                ContentElement.from_text(
                    f"[{element.type}: {element.file_name or 'content'} attached for model inspection]"
                )
            )
        else:
            raise ValueError(f"Unsupported tool content type: {element.type}")
    return text, media


def _serialize_text_content_elements(result: typing.Any) -> str | None:
    """Flatten MCP-style text-only ContentElement lists for model tool messages."""
    if not isinstance(result, (list, tuple)) or not result:
        return None

    texts: list[str] = []
    for item in result:
        if _model_or_mapping_get(item, "type") != "text":
            return None
        text = _model_or_mapping_get(item, "text")
        if not isinstance(text, str):
            return None
        texts.append(text)
    return "\n".join(texts)
