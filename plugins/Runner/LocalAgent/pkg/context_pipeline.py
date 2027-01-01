"""Context assembly, budgeting, and deterministic compaction for local-agent."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import typing
import unicodedata
from dataclasses import dataclass, field, replace

from langbot_plugin.api.entities.builtin.provider.message import ContentElement, FunctionCall, Message, ToolCall
from langbot_plugin.api.entities.builtin.runner import RunnerContext
from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIException
from langbot_plugin.api.proxies.runner.common import PermissionDeniedError
from langbot_plugin.utils import perf

from pkg.config import get_knowledge_base_ids, get_rerank_config, get_retrieval_top_k
from pkg.messages import (
    REMINDER_RULE,
    build_date_guidance,
    build_event_messages,
    build_platform_tools_system_message,
    build_prompt_messages,
    build_rag_context_message,
    build_skills_system_message,
    build_user_message,
    copy_message,
    get_effective_prompt_config,
    normalize_provider_message_roles,
)
from pkg.rag import RagChunk, format_rag_chunks, prune_redundant_memory_records, retrieve_rag_chunks

DEFAULT_HISTORY_FETCH_LIMIT = 50
DEFAULT_CONTEXT_WINDOW_TOKENS = 200_000
UNKNOWN_MODEL_WINDOW_TOKENS = 8_192
DEFAULT_CONTEXT_RESERVE_TOKENS = 16_384
DEFAULT_CONTEXT_KEEP_RECENT_TOKENS = 20_000
DEFAULT_CONTEXT_SUMMARY_TOKENS = 8_000
RAG_CONTEXT_MAX_INPUT_FRACTION = 4
HOST_TOKEN_COUNT_TIMEOUT = 5.0

ESTIMATED_CHARS_PER_TOKEN = 4
SUMMARY_REFERENCE_LIMIT = 40
SUMMARY_OPEN_TAG = "<conversation_summary>"
SUMMARY_CLOSE_TAG = "</conversation_summary>"
SUMMARY_SCHEMA_VERSION = "langbot.conversation_summary.v1"
CHECKPOINT_STATE_KEY = "runner.compaction.checkpoint"
CHECKPOINT_SCHEMA_VERSION = "langbot.local_agent.compaction_checkpoint.v1"
SUMMARY_ENTRY_RE = re.compile(r"^\s*\d+\.\s+([A-Za-z_][A-Za-z0-9_-]*):\s?(.*)$", re.DOTALL)
SUMMARY_COUNT_RE = re.compile(r"\bcount=(\d+)\b")
CRITICAL_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])"
    r"(?:[A-Za-z][A-Za-z0-9]*[_.:/-]){2,}[A-Za-z0-9][A-Za-z0-9_.:/-]*"
)
CRITICAL_REF_GUIDANCE = "Copy matching IDs verbatim."
RECEIPT_EXCERPT = "[Tool output excerpt]\n"
RECEIPT_REFS = "Refs: "
# Schema-defined semantics that can't be recovered by pattern matching free-form
# text (e.g. False, "p2", an arbitrary single-separator resource identifier).
MAX_RECEIPT_FIELD_CHARS = 4096
RECEIPT_FIELDS = frozenset(
    {
        "ok",
        "success",
        "status",
        "state",
        "error",
        "errors",
        "id",
        "ref",
        "ticket",
        "cursor",
        "has_more",
        "continuation_token",
        "next_page_token",
        "resource_uri",
    }
)
SUMMARIZATION_SYSTEM_PROMPT = """You are a context summarization assistant. Your task is to read a conversation between a user and an AI assistant, then produce a structured summary following the exact format specified.

Do NOT continue the conversation. Do NOT respond to any questions in the conversation. ONLY output the structured summary."""
SUMMARIZATION_PROMPT = """The messages above are a conversation to summarize. Create a structured context checkpoint summary that another LLM will use to continue the work.

Use this EXACT format:

## Goal
[What is the user trying to accomplish? Can be multiple items if the session covers different tasks.]

## Constraints & Preferences
- [Any constraints, preferences, or requirements mentioned by user]
- [Or "(none)" if none were mentioned]

## Progress
### Done
- [x] [Completed tasks/changes]

### In Progress
- [ ] [Current work]

### Blocked
- [Issues preventing progress, if any]

## Key Decisions
- **[Decision]**: [Brief rationale]

## Next Steps
1. [Ordered list of what should happen next]

## Critical Context
- [Any data, examples, or references needed to continue]
- [Or "(none)" if not applicable]

Keep each section concise. Preserve exact file paths, function names, and error messages."""
UPDATE_SUMMARIZATION_PROMPT = """The messages above are NEW conversation messages to incorporate into the existing summary provided in <previous-summary> tags.

Update the existing structured summary with new information. RULES:
- PRESERVE all existing information from the previous summary
- ADD new progress, decisions, and context from the new messages
- UPDATE the Progress section: move items from "In Progress" to "Done" when completed
- UPDATE "Next Steps" based on what was accomplished
- PRESERVE exact file paths, function names, and error messages
- If something is no longer relevant, you may remove it

Use this EXACT format:

## Goal
[Preserve existing goals, add new ones if the task expanded]

## Constraints & Preferences
- [Preserve existing, add new ones discovered]

## Progress
### Done
- [x] [Include previously done items AND newly completed items]

### In Progress
- [ ] [Current work - update based on progress]

### Blocked
- [Current blockers - remove if resolved]

## Key Decisions
- **[Decision]**: [Brief rationale] (preserve all previous, add new)

## Next Steps
1. [Update based on current state]

## Critical Context
- [Preserve important context, add new if needed]

Keep each section concise. Preserve exact file paths, function names, and error messages."""

logger = logging.getLogger(__name__)


def candidate_budget_hints(hints: dict, reasoning_level: str) -> dict:
    """Negotiate a provider floor for this exact Runner-selected reasoning policy."""
    if "min_output_tokens_by_reasoning_level" not in hints:
        return hints
    floors = hints["min_output_tokens_by_reasoning_level"]
    selected = floors.get(reasoning_level) if isinstance(floors, dict) else None
    if type(selected) is int and selected > 0:
        return {**hints, "min_output_tokens": selected}
    # No verified mapping for this option. Retain the provider's own output
    # policy rather than forcing another level or disabling reasoning.
    return {**hints, "min_output_tokens": None, "request_budget_supported": False}


@dataclass(frozen=True)
class ContextBudget:
    """Token-style context budget resolved from runner config and Host metadata."""

    window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    reserve_tokens: int = DEFAULT_CONTEXT_RESERVE_TOKENS
    keep_recent_tokens: int = DEFAULT_CONTEXT_KEEP_RECENT_TOKENS
    summary_tokens: int = DEFAULT_CONTEXT_SUMMARY_TOKENS
    history_fetch_limit: int = DEFAULT_HISTORY_FETCH_LIMIT
    min_output_tokens: int = 0

    @classmethod
    def from_context(cls, ctx: RunnerContext, model: dict | None = None) -> "ContextBudget":
        config = ctx.config if isinstance(ctx.config, dict) else {}
        runtime = getattr(ctx, "runtime", None)
        metadata = getattr(runtime, "metadata", {}) if runtime is not None else {}
        if not isinstance(metadata, dict):
            metadata = {}

        # Only legacy primary metadata can live at the top level. A fallback
        # with missing metadata must never inherit the primary model's limits.
        hints = model if model is not None else metadata
        host_window_tokens = _runtime_context_window_tokens(hints)
        host_max_output_tokens = _runtime_max_output_tokens(hints)
        cap = _config_token_value(config, "context-window-tokens", -1, minimum=-1)
        window = host_window_tokens or UNKNOWN_MODEL_WINDOW_TOKENS
        if cap >= 0:
            window = min(window, cap)

        result = cls.from_config(config, window_tokens=window, max_output_tokens=host_max_output_tokens)
        floor = hints.get("min_output_tokens")
        if hints.get("request_budget_supported") is True and not (type(floor) is int and floor > 0):
            # A negotiated call must leave room for at least one output token, even
            # when the provider specifies no separate reasoning minimum. This is
            # an input-admission floor, not the dynamically negotiated output cap.
            floor = 1
        if result.enabled and type(floor) is int and floor > 0:
            # Zero is an automatic reserve, not a target of zero to round up.
            # Reserve the provider minimum against input in both modes, without
            # turning (say) Anthropic's one-token floor into the output cap.
            reserve = max(result.reserve_tokens, floor) if result.reserve_tokens else 0
            return replace(result, reserve_tokens=reserve, min_output_tokens=floor)
        return result

    def invocation_args(self, hints: dict, *, output_limit: int | None = None) -> dict:
        """Never send private protocol arguments to an older or unsupported Host."""
        if not self.enabled or hints.get("request_budget_supported") is not True:
            return {}
        limit = min(self.reserve_tokens or self.window_tokens, _runtime_max_output_tokens(hints) or self.window_tokens)
        directive = {"window_tokens": self.window_tokens, "max_output_tokens": limit}
        if output_limit is not None:
            # The retained summary is capped separately. Its native generation
            # budget must also fit any required reasoning allowance.
            if self.min_output_tokens > limit:
                raise ContextTokenCounterRequiredError("Summary budget cannot preserve the provider's minimum output")
            output_limit = max(output_limit, self.min_output_tokens)
            directive.update(max_output_tokens=min(limit, output_limit), max_injection_tokens=0)
        return {"extra_args": {"_langbot_request_budget": directive}}

    @classmethod
    def from_config(
        cls,
        config: dict[str, typing.Any],
        *,
        window_tokens: int | None = None,
        max_output_tokens: int | None = None,
    ) -> "ContextBudget":
        resolved_window_tokens = (
            window_tokens
            if window_tokens is not None
            else _config_token_value(
                config,
                "context-window-tokens",
                DEFAULT_CONTEXT_WINDOW_TOKENS,
                minimum=0,
            )
        )
        reserve_tokens = _clamp_reserve_tokens(
            resolved_window_tokens,
            _config_token_value(
                config,
                "context-reserve-tokens",
                DEFAULT_CONTEXT_RESERVE_TOKENS,
                minimum=0,
            ),
        )
        summary_tokens = _config_token_value(
            config,
            "context-summary-tokens",
            DEFAULT_CONTEXT_SUMMARY_TOKENS,
            minimum=0,
        )
        if max_output_tokens is not None and max_output_tokens > 0:
            summary_tokens = min(summary_tokens, max_output_tokens)
            if reserve_tokens:
                summary_tokens = min(summary_tokens, max(1, (reserve_tokens * 4) // 5))
            reserve_tokens = min(reserve_tokens, max_output_tokens)

        return cls(
            window_tokens=resolved_window_tokens,
            reserve_tokens=reserve_tokens,
            keep_recent_tokens=_config_token_value(
                config,
                "context-keep-recent-tokens",
                DEFAULT_CONTEXT_KEEP_RECENT_TOKENS,
                minimum=0,
            ),
            summary_tokens=summary_tokens,
            history_fetch_limit=_config_int(
                config,
                "context-history-fetch-limit",
                DEFAULT_HISTORY_FETCH_LIMIT,
                minimum=1,
            ),
        )

    @property
    def enabled(self) -> bool:
        return self.window_tokens > 0

    @property
    def input_tokens(self) -> int:
        if not self.enabled:
            return 0
        return max(self.window_tokens - max(self.reserve_tokens, self.min_output_tokens), 1)


@dataclass(frozen=True)
class ContextAssembly:
    """Final model context plus compaction diagnostics."""

    messages: list[Message]
    compacted: bool
    tokens_before: int
    tokens_after: int
    summary_message: Message | None = None
    frame: "ContextFrame | None" = None
    diagnostics: "ContextDiagnostics | None" = None

    async def count_token_breakdown(self, counter: ContextTokenCounter) -> ContextDiagnostics:
        """Use the run's counter for optional section counts, keeping the full-input budget intact."""
        if self.frame is None or self.diagnostics is None:
            raise ValueError("Section counts require an assembled context frame and diagnostics")
        count = getattr(counter, "count_slice", counter.count)
        return replace(
            self.diagnostics,
            prompt_tokens=await count(self.frame.prompt),
            summary_tokens=await count(self.frame.summaries),
            history_tokens=await count(self.frame.history),
            rag_tokens=await count(self.frame.rag),
            current_tokens=await count(self.frame.current),
        )


@dataclass(frozen=True)
class ContextFrame:
    """Structured model context before provider rendering."""

    prompt: list[Message] = field(default_factory=list)
    summaries: list[Message] = field(default_factory=list)
    history: list[Message] = field(default_factory=list)
    rag: list[Message] = field(default_factory=list)
    current: list[Message] = field(default_factory=list)
    rag_chunks: list[RagChunk] = field(default_factory=list)

    # Position in current, not in provider messages. Only consumed text receipts
    # before this boundary can be shortened; the user task stays in place.
    consumed_before: int = 0

    @classmethod
    def from_turn(cls, messages: list[Message], *, protected_tool_batches: int = 0) -> "ContextFrame":
        return _runtime_frame(messages, protected_tool_batches=protected_tool_batches)

    def to_messages(self) -> list[Message]:
        return self.prompt + self.summaries + self.history + self.rag + self.current


@dataclass(frozen=True)
class ContextDiagnostics:
    """Section counts stay unset during runtime assembly until explicitly requested."""

    tokens_before: int
    tokens_after: int
    prompt_tokens: int | None = None
    summary_tokens: int | None = None
    history_tokens: int | None = None
    rag_tokens: int | None = None
    current_tokens: int | None = None
    compacted_message_count: int = 0


@dataclass(frozen=True)
class ContextUsageAnchor:
    """Provider-reported token usage for an already-rendered message prefix."""

    message_count: int
    total_tokens: int
    model_id: str | None = None


class ContextTokenCounter(typing.Protocol):
    async def count(self, messages: list[Message]) -> int:
        """Return provider/tokenizer token count for this model request."""


class ContextTokenCounterRequiredError(RuntimeError):
    """Raised when runtime compaction cannot access Host token counting."""


@dataclass(frozen=True)
class ConversationSummaryEntry:
    index: int
    role: str
    text: str


@dataclass(frozen=True)
class ConversationSummary:
    schema_version: str
    message_count: int
    entries: list[ConversationSummaryEntry]

    def render(self, max_tokens: int) -> str:
        if max_tokens <= 0:
            return ""

        metadata = f"v={self.schema_version.rsplit('.', 1)[-1]} count={self.message_count}"
        # Retry with an explicit marker only when necessary. The bounded
        # fallback may excerpt an entry or omit later entries; neither case
        # can replace the original transcript behind a durable cursor.
        for suffix in ("", " partial=1"):
            lines = [SUMMARY_OPEN_TAG, metadata + suffix]
            complete = True
            for entry in self.entries:
                prefix = f"{entry.index}. {entry.role}: "
                prefix_tokens = estimate_text_tokens(_close_summary_lines(lines + [prefix]))
                if prefix_tokens > max_tokens:
                    complete = False
                    break
                text = _truncate_text_to_tokens(entry.text, max_tokens - prefix_tokens)
                candidate = lines + [prefix + text]
                if estimate_text_tokens(_close_summary_lines(candidate)) > max_tokens:
                    complete = False
                    break
                lines = candidate
                complete &= text == entry.text
            if complete or suffix:
                rendered = _close_summary_lines(lines)
                return rendered if estimate_text_tokens(rendered) <= max_tokens else ""
        return ""


@dataclass(frozen=True)
class CompactionCheckpoint:
    summary: str
    covers_until: str | None
    tokens_before: int | None = None
    created_at: int | None = None


class ContextSummarizer(typing.Protocol):
    async def summarize(self, messages: list[Message], max_tokens: int) -> str | None:
        """Return a model-facing summary message body or None to use deterministic fallback."""


class LLMContextSummarizer:
    """Generate Pi-style structured summaries through LangBot Host model APIs."""

    def __init__(
        self,
        api: typing.Any,
        model_id: str,
        *,
        record_usage: typing.Callable[[dict[str, typing.Any]], None],
        remove_think: bool = False,
        reasoning_level: str = "provider_default",
        invocation_args: typing.Callable[[int], dict] | None = None,
    ):
        self.invocation_args = invocation_args
        self.api = api
        self.model_id = model_id
        self.record_usage = record_usage
        self.remove_think = remove_think
        self.reasoning_level = reasoning_level

    async def summarize(self, messages: list[Message], max_tokens: int) -> str | None:
        if not messages or max_tokens <= 0:
            return None

        previous_summary = _extract_previous_summary_text(messages)
        current_messages = [message for message in messages if not _is_conversation_summary_message(message)]
        if not current_messages:
            return None

        prompt = _build_llm_summary_prompt(current_messages, previous_summary=previous_summary)
        try:
            response = await self.api.invoke_llm_with_usage(
                llm_model_uuid=self.model_id,
                messages=[
                    Message(role="system", content=SUMMARIZATION_SYSTEM_PROMPT),
                    Message(role="user", content=prompt),
                ],
                funcs=[],
                remove_think=self.remove_think,
                reasoning_level=self.reasoning_level,
                **(self.invocation_args(max_tokens) if self.invocation_args else {}),
            )
        except Exception:
            logger.warning("LLM context summarization failed; using deterministic fallback", exc_info=True)
            return None

        # An empty summary can still have consumed tokens before the deterministic fallback.
        if response.usage is not None:
            self.record_usage(response.usage.model_dump(exclude_none=True))
        summary_text = _message_content_text(response.message).strip()
        if not summary_text:
            logger.warning("LLM context summarization returned empty content; using deterministic fallback")
            return None
        return _wrap_llm_summary(summary_text, max_tokens, message_count=len(messages))


class HostContextTokenCounter:
    """Count model input tokens through the run-scoped Host API."""

    def __init__(
        self,
        api: typing.Any,
        model_id: str,
        tools: list[typing.Any] | None = None,
        *,
        reasoning_level: str = "provider_default",
    ):
        self.api = api
        self.model_id = model_id
        self.bind_tools(tools or [])
        self.reasoning_level = reasoning_level
        self._counts: dict[tuple[str, str, bytes, bytes], int] = {}
        self.using_estimate = False

    def bind_tools(self, tools: list) -> None:
        self.tools = list(tools)
        schemas = [tool.model_dump(mode="json") if hasattr(tool, "model_dump") else tool for tool in tools]
        self._schema_key = hashlib.sha256(json.dumps(schemas, ensure_ascii=False).encode()).digest() if tools else b""

    def _estimate(self, messages: list[Message], funcs: list) -> int:
        # URLs and base64 lengths do not bound image, audio, or document tokens.
        if any(
            isinstance(message.content, list) and any(part.type != "text" for part in message.content)
            for message in messages
        ):
            raise ContextTokenCounterRequiredError(
                "Cannot safely estimate media tokens while Host counting is unavailable"
            )
        tools = [tool.model_dump(mode="json") if hasattr(tool, "model_dump") else tool for tool in funcs]
        payload = {"messages": [message.model_dump(mode="json") for message in messages], "tools": tools}
        # A byte per token overestimates byte-based text tokenizers; include the
        # serialized tool schemas and generous message/tool framing allowances.
        return len(json.dumps(payload, ensure_ascii=True).encode("utf-8")) + 64 * (len(messages) + 1) + 256 * len(tools)

    async def count(self, messages: list[Message]) -> int:
        """Count a complete request with this model's fixed set of tools."""
        return await self._count(normalize_provider_message_roles(messages), self.tools)

    async def count_slice(self, messages: list[Message]) -> int:
        """A section or usage suffix does not own another set of tool schemas."""
        return await self._count(messages, [])

    def _key(self, messages: list[Message], funcs: list) -> tuple[str, str, bytes, bytes]:
        payload = json.dumps([message.model_dump(mode="json") for message in messages], sort_keys=True)
        return (
            self.model_id,
            self.reasoning_level,
            self._schema_key if funcs else b"",
            hashlib.sha256(payload.encode()).digest(),
        )

    def _remember(self, key: tuple[str, str, bytes, bytes], tokens: int) -> int:
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            raise ContextTokenCounterRequiredError("Host count_tokens returned an invalid token count")
        if len(self._counts) >= 32:
            self._counts.pop(next(iter(self._counts)))
        self._counts[key] = tokens
        return tokens

    def _use_estimates(self, exc: Exception) -> None:
        if isinstance(exc, AgentAPIException):
            # Some Hosts send only a code, so the SDK preserves it under response_data.
            response = exc.error.details.get("response_data")
            remote = response.get("code") if isinstance(response, dict) else None
            terminal = ("permission_denied", "invalid_authentication", "deadline_exceeded")
            if exc.error.code in terminal or remote in terminal:
                raise exc
        self.using_estimate = True
        self._counts.clear()
        logger.warning(
            "Host token counting failed (%s); using conservative local estimates for this run", type(exc).__name__
        )

    async def find_history_suffix(self, history: list[Message], budget: int) -> int | None:
        """The SDK returns None for local search when the Host lacks history budgeting."""
        if self.using_estimate:
            return None
        timeout = HOST_TOKEN_COUNT_TIMEOUT * len(history).bit_length()
        try:
            result = await asyncio.wait_for(
                self.api.find_history_suffix(
                    llm_model_uuid=self.model_id,
                    messages=history,
                    max_tokens=budget,
                    reasoning_level=self.reasoning_level,
                    timeout=timeout,
                ),
                timeout=timeout,
            )
            if result is None:
                return None
            start, tokens = result
            if tokens is not None:
                self._remember(self._key(history[start:], []), tokens)
            return start
        except PermissionDeniedError:
            raise
        except Exception as exc:
            self._use_estimates(exc)
            return None

    async def count_suffix(self, messages: list[Message], start: int, remaining: int) -> int:
        """Prefetch the full check only when the usage suffix fits the remaining budget."""
        suffix = messages[start:]
        if self.using_estimate or remaining < 0 or (start == 0 and not self.tools):
            return await self.count_slice(suffix)
        key = self._key(suffix, [])
        if key in self._counts:
            return self._counts[key]
        normalized = normalize_provider_message_roles(messages)
        # The Host suffix API uses positions in the original list. If folding
        # roles changes the shape, count the slice only and leave the final
        # check to count() on the normalized request.
        if len(normalized) != len(messages) or any(a.role != b.role for a, b in zip(messages, normalized)):
            return await self.count_slice(suffix)
        full_key = self._key(normalized, self.tools)
        if full_key in self._counts:
            return await self.count_slice(suffix)
        try:
            tokens, full = await asyncio.wait_for(
                self.api.count_tokens_with_suffix(
                    llm_model_uuid=self.model_id,
                    messages=messages,
                    funcs=self.tools,
                    reasoning_level=self.reasoning_level,
                    suffix_start=start,
                    max_suffix_tokens=remaining,
                ),
                # Both tokenizations run serially, including on a legacy Host.
                timeout=2 * HOST_TOKEN_COUNT_TIMEOUT,
            )
            if full is not None:
                self._remember(full_key, full)
            return self._remember(key, tokens)
        except PermissionDeniedError:
            raise
        except Exception as exc:
            self._use_estimates(exc)
            return self._estimate(suffix, [])

    async def _count(self, messages: list[Message], funcs: list) -> int:
        if self.using_estimate:
            return self._estimate(messages, funcs)
        key = self._key(messages, funcs)
        if key in self._counts:
            return self._counts[key]
        try:
            tokens = await asyncio.wait_for(
                self.api.count_tokens(
                    llm_model_uuid=self.model_id,
                    messages=messages,
                    funcs=funcs,
                    reasoning_level=self.reasoning_level,
                ),
                timeout=HOST_TOKEN_COUNT_TIMEOUT,
            )
            return self._remember(key, tokens)
        except PermissionDeniedError:
            raise
        except Exception as exc:
            self._use_estimates(exc)
            return self._estimate(messages, funcs)


class InvalidScheduledTaskError(ValueError):
    """A scheduled event must have an authorized task before any context reads."""


class ContextAssembler:
    """Build the model-facing context for one Runner run."""

    def __init__(
        self,
        api: typing.Any,
        ctx: RunnerContext,
        budget: ContextBudget | None = None,
        summarizer: ContextSummarizer | None = None,
        token_counter: ContextTokenCounter | None = None,
        workspace_manager: typing.Any = None,
        attachment_references: str | None = None,
        defer_injections: bool = False,
    ):
        self.api = api
        self.ctx = ctx
        self.budget = budget or ContextBudget.from_context(ctx)
        self.summarizer = summarizer
        self.token_counter = token_counter
        self.workspace_manager = workspace_manager
        self.attachment_references = attachment_references
        self.defer_injections = defer_injections

    async def assemble(self) -> ContextAssembly:
        frame = await self.load_frame()
        compactor = ContextCompactor(self.budget, self.summarizer, token_counter=self.token_counter)
        assembly = await compactor.compact_frame_async(frame)
        await self.store_checkpoint(assembly)
        return assembly

    async def _load_history(self):
        with perf.span("agent.history"):
            checkpoint = await self._load_compaction_checkpoint()
            messages, cursors = await self._get_history_messages(checkpoint)
            return checkpoint, messages, cursors

    @property
    def auto_retrieve_enabled(self) -> bool:
        return self.ctx.config.get("knowledge-auto-retrieve") is not False

    async def load_optional_chunks(self) -> list[RagChunk]:
        # Only the Host can identify an eligible schedule and isolate its query
        # from the assignment protocol. Never turn it into a second user message.
        query = self.ctx.context.query_text
        if query is None:
            query = "" if self.ctx.is_scheduled else self.ctx.input.to_text()
        return await self._retrieve_rag_chunks(query.strip())

    async def load_frame(self, *, retrieve: bool = True) -> ContextFrame:
        """Fetch once per run. Every model candidate budgets this same input."""
        schedule_instruction, event_message = build_event_messages(self.ctx)
        scheduled = self.ctx.is_scheduled
        if scheduled and schedule_instruction is None:
            raise InvalidScheduledTaskError("Missing or invalid Host scheduled task.")
        user_text = self.ctx.input.to_text()
        # Unless budgeting defers optional retrieval, keep independent reads concurrent.
        reads = [asyncio.create_task(self._load_history()), asyncio.create_task(self._get_prompt_config())]
        if retrieve:
            reads.append(asyncio.create_task(self.load_optional_chunks()))
        try:
            history, prompt, *optional = await asyncio.gather(*reads)
            rag_chunks = optional[0] if optional else []
        except BaseException:
            for task in reads:
                task.cancel()
            await asyncio.gather(*reads, return_exceptions=True)
            raise

        checkpoint, history_messages, history_cursors = history
        rag_message = build_rag_context_message(format_rag_chunks(rag_chunks))
        prompt_messages = build_prompt_messages(prompt)
        if not self.defer_injections:
            prompt_messages = prune_redundant_memory_records(prompt_messages, rag_chunks)
        system_instructions = []
        if self.ctx.config.get("date-grounding", True) is not False:
            # Runtime clock, not the event timestamp: replayed events may be old.
            # The Workspace time zone comes from the Host; UTC without it.
            system_instructions.append(build_date_guidance(self.ctx) + "\n" + REMINDER_RULE)
        if schedule_instruction is not None:
            system_instructions.append(schedule_instruction)
        skills_message = None if self.defer_injections else build_skills_system_message(self.ctx)
        if skills_message is not None:
            system_instructions.append(skills_message.content)
        platform_tools_message = build_platform_tools_system_message(self.ctx)
        if platform_tools_message is not None:
            system_instructions.append(platform_tools_message.content)
        if self.workspace_manager is not None:
            workspace_message = self.workspace_manager.build_system_message()
            if workspace_message is not None:
                system_instructions.append(workspace_message.content)
        if system_instructions:
            # Strict chat templates only accept a system message at position zero.
            guidance = "\n\n".join(system_instructions)
            if prompt_messages and prompt_messages[0].role == "system":
                head = prompt_messages[0]
                if isinstance(head.content, str):
                    head.content += "\n\n" + guidance
                else:
                    head.content.append(ContentElement.from_text(guidance))
            else:
                prompt_messages.insert(0, Message(role="system", content=guidance))
        checkpoint_messages = self._checkpoint_messages(checkpoint)
        checkpoint_cursors = [checkpoint.covers_until for _ in checkpoint_messages] if checkpoint else []
        rag_messages = [rag_message] if rag_message is not None else []
        current_messages = []
        if event_message is not None:
            current_messages.append(event_message)
        user_message = build_user_message(
            user_text=user_text,
            input_contents=self.ctx.input.contents,
            input_attachments=self.ctx.input.attachments,
            attachment_references=self.attachment_references,
        )
        if user_message is not None:
            current_messages.append(user_message)
        recovery = self.ctx.runtime.metadata.get("recovery", {})
        if recovery.get("mode") == "resume":
            started = {}
            for event in recovery.get("events", []):
                data = event.get("data", {})
                call_id = data.get("tool_call_id")
                if event.get("type") == "tool.call.started":
                    started[call_id] = data
                elif event.get("type") == "tool.call.completed" and call_id in started:
                    call = started.pop(call_id)
                    current_messages.append(
                        Message(
                            role="assistant",
                            tool_calls=[
                                ToolCall(
                                    id=call_id,
                                    type="function",
                                    function=FunctionCall(
                                        name=call["tool_name"], arguments=json.dumps(call.get("parameters", {}))
                                    ),
                                )
                            ],
                        )
                    )
                    current_messages.append(
                        Message(
                            role="tool",
                            tool_call_id=call_id,
                            content=json.dumps(
                                data.get("result") if not data.get("error") else {"error": data["error"]}
                            ),
                        )
                    )
                elif event.get("type") == "message.completed":
                    current_messages.append(Message.model_validate(data["message"]))
            if started:
                raise ValueError("Resume checkpoint contains an unfinished tool call")

        self._checkpoint = checkpoint
        frame = _base_frame(prompt_messages, current_messages, rag_messages, rag_chunks)
        # Compaction counts sanitized history. Prompt summaries have no transcript cursor.
        self._checkpoint_history = frame.history
        self._cursors = [None] * len(frame.history)
        cursors = checkpoint_cursors + history_cursors
        for index, message in _sanitized_messages(checkpoint_messages + history_messages):
            frame.history.append(message)
            self._cursors.append(cursors[index])
        return frame

    async def _get_prompt_config(self) -> list[dict[str, typing.Any]]:
        with perf.span("agent.prompt"):
            if self.ctx.context.available_apis.prompt_get:
                try:
                    prompt = await self.api.get_prompt()
                    if isinstance(prompt, list):
                        # An empty effective prompt is an intentional Host override.
                        return prompt
                except Exception:
                    logger.debug("Host prompt_get failed; falling back to static prompt", exc_info=True)
            return get_effective_prompt_config(self.ctx)

    async def _retrieve_rag_chunks(self, query_text: str) -> list[RagChunk]:
        with perf.span("agent.retrieval"):
            if not query_text or not self.auto_retrieve_enabled:
                return []
            allowed_kb_ids = {kb.kb_id for kb in self.api.get_allowed_knowledge_bases() if "retrieve" in kb.operations}
            kb_ids = get_knowledge_base_ids(self.ctx.config, allowed_kb_ids)
            if not kb_ids:
                return []

            rerank_model_id, rerank_top_k = get_rerank_config(self.ctx.config)
            return await retrieve_rag_chunks(
                api=self.api,
                kb_ids=kb_ids,
                query_text=query_text,
                top_k=get_retrieval_top_k(self.ctx.config),
                rerank_model_id=rerank_model_id,
                rerank_top_k=rerank_top_k,
            )

    async def _get_history_messages(
        self,
        checkpoint: CompactionCheckpoint | None = None,
    ) -> tuple[list[Message], list[str | None]]:
        context = self.ctx.context
        if not context.available_apis.history_page or not context.conversation_id:
            return [], []

        direction = "forward" if checkpoint and checkpoint.covers_until else "backward"
        messages: list[Message] = []
        cursors: list[str | None] = []

        after_cursor = checkpoint.covers_until if direction == "forward" and checkpoint else None
        seen_page_cursors = {after_cursor} if after_cursor is not None else set()
        while True:
            kwargs: dict[str, typing.Any] = {
                "conversation_id": context.conversation_id,
                "limit": self.budget.history_fetch_limit,
                "direction": direction,
            }
            if direction == "forward":
                kwargs["after_cursor"] = after_cursor

            try:
                page = await self.api.history_page(**kwargs)
            except Exception:
                if checkpoint is not None:
                    logger.warning(
                        "Compaction checkpoint history cursor failed; falling back to recent tail", exc_info=True
                    )
                    return await self._get_history_messages(None)
                raise

            raw_items = list(_model_or_mapping_get(page, "items", []))
            iterable = raw_items if direction == "forward" else list(reversed(raw_items))
            for raw_item in iterable:
                item = _as_mapping(raw_item)
                if item is None:
                    continue
                message = _message_from_transcript_item(item, self.ctx.event.event_id)
                if message is not None:
                    messages.append(message)
                    cursor = item.get("cursor") or item.get("seq")
                    cursors.append(str(cursor) if cursor is not None else None)

            if direction != "forward" or not bool(_model_or_mapping_get(page, "has_more", False)):
                break

            raw_next_cursor = _model_or_mapping_get(page, "next_cursor")
            next_cursor = str(raw_next_cursor) if raw_next_cursor is not None else None
            if not next_cursor or next_cursor in seen_page_cursors:
                logger.warning("Compaction checkpoint history pagination stopped due to invalid next_cursor")
                break
            seen_page_cursors.add(next_cursor)
            after_cursor = next_cursor

        return messages, cursors

    async def _load_compaction_checkpoint(self) -> CompactionCheckpoint | None:
        if not self.ctx.context.available_apis.state:
            return None

        try:
            response = await self.api.state_get("conversation", CHECKPOINT_STATE_KEY)
        except Exception:
            logger.debug("Failed to read compaction checkpoint state", exc_info=True)
            return None

        value = response.get("value") if isinstance(response, dict) else None
        if not isinstance(value, dict):
            return None
        if value.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
            return None

        conversation_id = getattr(getattr(self.ctx, "context", None), "conversation_id", None)
        stored_conversation_id = value.get("conversation_id")
        if stored_conversation_id and conversation_id and stored_conversation_id != conversation_id:
            return None

        summary = value.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            return None

        covers_until = value.get("covers_until")
        return CompactionCheckpoint(
            summary=summary,
            covers_until=str(covers_until) if covers_until is not None else None,
            tokens_before=value.get("tokens_before") if isinstance(value.get("tokens_before"), int) else None,
            created_at=value.get("created_at") if isinstance(value.get("created_at"), int) else None,
        )

    def _checkpoint_messages(self, checkpoint: CompactionCheckpoint | None) -> list[Message]:
        if checkpoint is None or not checkpoint.summary:
            return []
        return [Message(role="system", content=checkpoint.summary)]

    async def store_checkpoint(self, assembly: ContextAssembly) -> None:
        if not self.ctx.context.available_apis.state or not assembly.compacted or assembly.summary_message is None:
            return

        compacted_count = assembly.diagnostics.compacted_message_count if assembly.diagnostics else 0
        covered_cursor = _last_non_empty(self._cursors[:compacted_count])
        if covered_cursor is None and self._checkpoint is not None:
            covered_cursor = self._checkpoint.covers_until
        if covered_cursor is None:
            return

        summary = _message_content_text(assembly.summary_message).strip()
        if not summary:
            return
        # A checkpoint cursor skips the original transcript on the next run.
        # A lossy model-facing summary is useful, but not a safe replacement
        # for a page containing an exact identifier it could not fit.
        covered = self._checkpoint_history[:compacted_count]
        if not _covers_summary_references(assembly.summary_message, covered):
            return

        payload = {
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            "summary": summary,
            "covers_until": covered_cursor,
            "tokens_before": assembly.tokens_before,
            "created_at": int(time.time()),
            "conversation_id": getattr(getattr(self.ctx, "context", None), "conversation_id", None),
        }

        try:
            await self.api.state_set("conversation", CHECKPOINT_STATE_KEY, payload)
        except Exception:
            logger.debug("Failed to write compaction checkpoint state", exc_info=True)


class ContextCompactor:
    """Compact old history into a summary message while keeping recent context."""

    def __init__(
        self,
        budget: ContextBudget,
        summarizer: ContextSummarizer | None = None,
        usage_anchor: ContextUsageAnchor | None = None,
        token_counter: ContextTokenCounter | None = None,
        protect_fixed: bool = False,
    ):
        self.budget = budget
        self.summarizer = summarizer
        self.usage_anchor = usage_anchor
        self.protect_fixed = protect_fixed
        self.token_counter = token_counter

    async def compact_messages_async(
        self,
        messages: list[Message],
        *,
        retain_frame: bool = True,
        protected_tool_batches: int = 0,
        task_tool_batches: int = 0,
    ) -> ContextAssembly:
        frame = _runtime_frame(
            messages, protected_tool_batches=protected_tool_batches, task_tool_batches=task_tool_batches
        )
        assembly = await self.compact_frame_async(frame, retain_frame=retain_frame)
        protected = frame.current[frame.consumed_before :]
        if protected_tool_batches and assembly.messages[-len(protected) :] != protected:
            raise ContextTokenCounterRequiredError("Context budget cannot fit the complete tool follow-up")
        return assembly

    async def compact_async(
        self,
        *,
        prompt_messages: list[Message],
        history_messages: list[Message],
        current_messages: list[Message],
        rag_messages: list[Message] | None = None,
        rag_chunks: list[RagChunk] | None = None,
    ) -> ContextAssembly:
        frame = _base_frame(prompt_messages, current_messages, rag_messages, rag_chunks)
        frame.history.extend(sanitize_provider_messages(history_messages))
        return await self.compact_frame_async(frame)

    async def compact_frame_async(self, frame: ContextFrame, *, retain_frame: bool = True) -> ContextAssembly:
        messages = frame.to_messages()
        tokens_before = await self._count_request_async(messages, allow_usage_anchor=True)
        omitted_count = 0
        predicted_fit = not self.budget.enabled or tokens_before <= self.budget.input_tokens
        # Previous paid usage may include temporary model-only context, including
        # late Host images. An anchor miss must not discard canonical history.
        verify_miss = self.protect_fixed and self.usage_anchor is not None and not predicted_fit
        if predicted_fit or verify_miss:
            # An anchored estimate still needs the full provider count before accepting the frame.
            tokens_after = await self._count_request_async(messages) if self.usage_anchor is not None else tokens_before
            if not self.budget.enabled or tokens_after <= self.budget.input_tokens:
                return ContextAssembly(
                    messages=_copy_messages(messages) if retain_frame else messages,
                    compacted=False,
                    tokens_before=tokens_before,
                    tokens_after=tokens_after,
                    frame=frame if retain_frame else None,
                    diagnostics=ContextDiagnostics(tokens_before=tokens_before, tokens_after=tokens_after),
                )
        if not predicted_fit:
            frame, omitted_count = await self._summarize_frame_async(frame)

        return await self._build_assembly_async(frame, tokens_before, omitted_count, retain_frame)

    async def _summarize_frame_async(self, frame: ContextFrame) -> tuple[ContextFrame, int]:
        prompt, history, current = frame.prompt, frame.history, frame.current
        rag = await self._fit_rag_before_history_budget_async(
            prompt=prompt, history=history, rag=frame.rag, current=current
        )
        if not history:
            return replace(frame, rag=rag), 0
        if len(history) == 1 and _is_conversation_summary_message(history[0]):
            # New tool receipts are part of the active task. If no earlier
            # transcript changed, summarizing the same checkpoint again loses
            # information and spends another model turn for no new evidence.
            return replace(frame, rag=rag, history=[], summaries=history), 0

        history_budget = self.budget.input_tokens - await self._count_request_async(prompt + rag + current)
        if history_budget <= 0:
            summary_budget = self.budget.summary_tokens
            first_kept_index = len(history)
        else:
            summary_budget = self._summary_budget(history_budget)
            first_kept_index = await self._select_first_kept_index_async(history, history_budget - summary_budget)

        summary = await self._build_summary_message_async(history[:first_kept_index], summary_budget)
        trimmed = replace(frame, rag=rag, history=history[first_kept_index:], summaries=[summary] if summary else [])
        return trimmed, first_kept_index

    async def _build_assembly_async(
        self,
        frame: ContextFrame,
        tokens_before: int,
        compacted_message_count: int,
        retain_frame: bool,
    ) -> ContextAssembly:
        # The checkpoint stores the complete summary even when rendering requires truncation.
        summary_message = frame.summaries[0] if frame.summaries else None
        fitted = await self._fit_frame_to_budget_async(frame)
        current = fitted.current
        # Text can be shortened. Silently dropping an attachment or an executed
        # tool's receipt would change the task or invite a repeated side effect.
        if _media_parts(frame.current) != _media_parts(current):
            raise ContextTokenCounterRequiredError(
                "Attachment content was removed by context budgeting. Use a smaller attachment or text/page range."
            )
        if [m.tool_call_id for m in frame.current if m.role == "tool"] != [
            m.tool_call_id for m in current if m.role == "tool"
        ]:
            raise ContextTokenCounterRequiredError("Context budget cannot fit all current tool results")
        if frame.current and not current:
            raise ContextTokenCounterRequiredError("Model input exceeds the budget for the current turn")
        frame = replace(fitted, summaries=_copy_messages(fitted.summaries))
        messages = sanitize_provider_messages(frame.to_messages())
        tokens_after = await self._count_request_async(messages)
        if self.budget.enabled and tokens_after > self.budget.input_tokens:
            raise ContextTokenCounterRequiredError("Model input exceeds the available context budget")
        diagnostics = ContextDiagnostics(
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            compacted_message_count=compacted_message_count,
        )

        return ContextAssembly(
            messages=messages,
            compacted=bool(compacted_message_count),
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            summary_message=summary_message,
            frame=frame if retain_frame else None,
            diagnostics=diagnostics,
        )

    async def _fit_rag_before_history_budget_async(
        self,
        *,
        prompt: list[Message],
        history: list[Message],
        rag: list[Message],
        current: list[Message],
    ) -> list[Message]:
        if not self.budget.enabled or not rag:
            return rag

        available_after_fixed = self.budget.input_tokens - await self._count_request_async(prompt + current)
        if available_after_fixed <= 0:
            return []

        if not history:
            return await self._fit_messages_to_budget_async(rag, available_after_fixed, keep_tail=False)

        history_reserve = min(self.budget.keep_recent_tokens, max(1, available_after_fixed // 2))
        rag_budget = max(available_after_fixed - history_reserve, 0)
        rag_budget = min(rag_budget, max(1, self.budget.input_tokens // RAG_CONTEXT_MAX_INPUT_FRACTION))
        return await self._fit_messages_to_budget_async(rag, rag_budget, keep_tail=False)

    async def _fit_frame_to_budget_async(self, frame: ContextFrame) -> ContextFrame:
        budget = self.budget.input_tokens
        if not self.budget.enabled or await self._count_request_async(frame.to_messages()) <= budget:
            return frame

        # Trim lower-priority sections first. Recount the assembled request because
        # provider framing and tool schemas are not additive across sections.
        sections = [("rag", False), ("summaries", False), ("history", True)]
        if not self.protect_fixed:
            sections.append(("prompt", True))
        for name, keep_tail in sections:
            section = getattr(frame, name)
            if not section:
                continue
            without = replace(frame, **{name: []})
            remaining = budget - await self._count_request_async(without.to_messages())
            fitted = await self._fit_messages_to_budget_async(section, remaining, keep_tail=keep_tail)
            frame = replace(frame, **{name: fitted})
            if await self._count_request_async(frame.to_messages()) <= budget:
                return frame

        if self.protect_fixed and frame.consumed_before:
            frame = await self._fit_consumed_receipts(frame, budget)
            if await self._count_request_async(frame.to_messages()) <= budget:
                return frame
        if self.protect_fixed:
            raise ContextTokenCounterRequiredError(
                "The complete system instructions and current input exceed the model budget"
            )
        frame = await self._preserve_current_with_async_budget(frame, budget)
        if await self._count_request_async(frame.to_messages()) <= budget:
            return frame

        fixed = await self._count_request_async(replace(frame, current=[]).to_messages())
        current = await self._fit_messages_to_budget_async(frame.current, budget - fixed, keep_tail=True)
        return replace(frame, current=current)

    async def _fit_consumed_receipts(self, frame: ContextFrame, budget: int) -> ContextFrame:
        """Shorten old result text in place without splitting calls from their receipts."""
        gap = "\n[...]\n"
        old: dict[int, tuple[str, str]] = {}
        has_refs = False
        for i, m in enumerate(frame.current[: frame.consumed_before]):
            if m.role != "tool" or not isinstance(m.content, str) or len(m.content) <= len(RECEIPT_EXCERPT) + len(gap):
                continue
            refs, paths, complete = _summary_references([m], limit=SUMMARY_REFERENCE_LIMIT + 1)
            has_refs |= bool(refs or paths) or not complete
            # More records than we examined: do not shorten this result.
            if not complete or len(refs) + len(paths) > SUMMARY_REFERENCE_LIMIT:
                continue
            header = RECEIPT_EXCERPT
            if refs or paths:
                # A path need not match the opaque-ID regex. Retain its type
                # so the next compaction can recover the same records.
                records = [json.loads(r[2:]) if r.startswith("- {") else r[2:] for r in refs]
                records.extend({"path": p.removeprefix("- path=")} for p in paths)
                header += RECEIPT_REFS + json.dumps(records, ensure_ascii=False, separators=(",", ":")) + "\n"
            if len(header) + len(gap) < len(m.content):
                # Crop the evidence, not a copy of its previous header. A later
                # turn can tighten the cap again without duplicating metadata.
                source = m.content.removeprefix(RECEIPT_EXCERPT)
                if m.content.startswith(RECEIPT_EXCERPT + RECEIPT_REFS):
                    _, _, source = source.partition("\n")
                old[i] = source, header

        def project(chars: int) -> ContextFrame:
            current = frame.current.copy()
            for i, (text, header) in old.items():
                if len(current[i].content) <= chars + len(header) + len(gap) or chars >= len(text):
                    continue
                head = (chars + 1) // 2
                tail = chars - head
                excerpt = header + text[:head] + gap + text[-tail:] if tail else header + text[:head]
                current[i] = current[i].model_copy(update={"content": excerpt})
            return replace(frame, current=current)

        # Count complete provider requests, not independent slices: tools and
        # framing share the same input ceiling. Never alter the latest receipt.
        lo, hi = 0, max((len(text) for text, _ in old.values()), default=0)
        best = project(0)
        if await self._count_request_async(best.to_messages()) > budget:
            if has_refs:
                raise ContextTokenCounterRequiredError(
                    "Context budget cannot fit the current task, latest tool result and exact references from earlier tools"
                )
            return frame
        while lo < hi:
            mid = (lo + hi + 1) // 2
            attempt = project(mid)
            if await self._count_request_async(attempt.to_messages()) <= budget:
                best, lo = attempt, mid
            else:
                hi = mid - 1
        return best

    async def fit_replayed_summaries(self, frame: ContextFrame) -> ContextFrame:
        """Make room for a previously presented reference without editing real turns."""
        budget = self.budget.input_tokens
        if await self._count_request_async(frame.to_messages()) <= budget:
            return frame
        # Only pure generated summary envelopes at the head of history are
        # reclaimable. A previous assistant reply or user system text is not.
        groups = []
        for m in frame.history:
            if not _is_conversation_summary_message(m):
                break
            groups.append(_summary_records(m))
        if not groups:
            return frame

        def project(limit):
            fitted = [
                m.model_copy(update={"content": _with_summary_records(body, refs, paths, limit)})
                for m, (body, refs, paths) in zip(frame.history, groups)
            ]
            return replace(frame, history=fitted + frame.history[len(groups) :])

        # Keep at least one exact reference from every checkpoint that has
        # any. If one cannot fit alongside its narrative, give up the RAG
        # replay, not the checkpoint. The durable checkpoint is never edited.
        lo = int(
            any(
                (refs or paths) and not _contains_checkpoint_reference(body, refs, paths)
                for body, refs, paths in groups
            )
        )
        # This is optional RAG, not a true request overflow: don't pay for
        # replay by removing a typed receipt field or an exact file path.
        # Preserve the existing prefix (and order) through the last such fact.
        for _, refs, paths in groups:
            if paths:
                lo = max(lo, len(refs) + len(paths))
            else:
                lo = max(lo, max((i for i, line in enumerate(refs, 1) if line.startswith("- {")), default=0))
        hi = max((len(refs) + len(paths) for _, refs, paths in groups), default=0)
        if not hi or await self._count_request_async(project(lo).to_messages()) > budget:
            return frame
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if await self._count_request_async(project(mid).to_messages()) <= budget:
                lo = mid
            else:
                hi = mid - 1
        return project(lo)

    async def _preserve_current_with_async_budget(self, frame: ContextFrame, budget: int) -> ContextFrame:
        if not frame.current or budget <= 0:
            return frame
        current = await self._fit_messages_to_budget_async(frame.current, budget, keep_tail=True)
        fitted = ContextFrame(current=current, rag_chunks=frame.rag_chunks)
        if not current:
            return fitted

        remaining = budget - await self._count_request_async(current)
        if remaining <= 0:
            return fitted

        prompt = await self._fit_messages_to_budget_async(frame.prompt, remaining, keep_tail=True)
        remaining = max(remaining - await self._count_slice(prompt), 0)
        summaries = await self._fit_messages_to_budget_async(frame.summaries, remaining, keep_tail=False)
        remaining = max(remaining - await self._count_slice(summaries), 0)
        history = await self._fit_messages_to_budget_async(frame.history, remaining, keep_tail=True)
        remaining = max(remaining - await self._count_slice(history), 0)
        rag = await self._fit_messages_to_budget_async(frame.rag, remaining, keep_tail=False)
        return replace(fitted, prompt=prompt, summaries=summaries, history=history, rag=rag)

    def _summary_budget(self, history_budget: int) -> int:
        if self.budget.summary_tokens <= 0:
            return 0
        if history_budget > self.budget.keep_recent_tokens:
            return min(self.budget.summary_tokens, history_budget - self.budget.keep_recent_tokens)
        if history_budget >= 30:
            return min(self.budget.summary_tokens, max(20, history_budget // 3))
        return 0

    async def _select_first_kept_index_async(self, history: list[Message], recent_budget: int) -> int:
        if recent_budget <= 0:
            return len(history)

        # Count whole suffixes, so provider framing is paid once and a cut
        # never leaves an orphaned tool result. The final request is checked again.
        starts = [i for i, message in enumerate(history) if message.role != "tool"]
        search = getattr(self.token_counter, "find_history_suffix", None)
        if len(starts) > 1 and callable(search):
            start = await search(history, recent_budget)
            if start is not None:
                return start
        lo, hi = 0, len(starts)
        while lo < hi:
            mid = (lo + hi) // 2
            if await self._count_slice(history[starts[mid] :]) <= recent_budget:
                hi = mid
            else:
                lo = mid + 1
        return starts[lo] if lo < len(starts) else len(history)

    def _require_token_counter(self) -> None:
        if self.token_counter is None:
            raise ContextTokenCounterRequiredError(
                "Host count_tokens API is required for local-agent context budgeting"
            )

    async def _count_request_async(self, messages: list[Message], *, allow_usage_anchor: bool = False) -> int:
        self._require_token_counter()
        if allow_usage_anchor and self.usage_anchor is not None:
            anchor = self.usage_anchor
            if 0 <= anchor.message_count <= len(messages) and anchor.total_tokens > 0:
                count_suffix = getattr(self.token_counter, "count_suffix", None)
                if callable(count_suffix) and self.budget.enabled:
                    remaining = self.budget.input_tokens - anchor.total_tokens
                    return anchor.total_tokens + await count_suffix(messages, anchor.message_count, remaining)
                return anchor.total_tokens + await self._count_slice(messages[anchor.message_count :])
        return await self.token_counter.count(messages)

    async def _count_slice(self, messages: list[Message]) -> int:
        count = getattr(self.token_counter, "count_slice", self.token_counter.count)
        return await count(messages)

    async def _fit_messages_to_budget_async(
        self,
        messages: list[Message],
        max_tokens: int,
        *,
        keep_tail: bool,
    ) -> list[Message]:
        if max_tokens <= 0 or not messages:
            return []

        if await self._count_slice(messages) <= max_tokens:
            return _copy_messages(messages)

        if not keep_tail:
            return await self._fit_prefix(messages, max_tokens)

        # Advance the boundary first, then copy the retained suffix once.
        remaining = max_tokens
        end = len(messages)
        while end > 0 and remaining > 0:
            start = _tail_unit_start(messages, end)
            unit = messages[start:end]
            tokens = await self._count_slice(unit)
            if tokens > remaining:
                if end < len(messages):
                    break
                # Only the newest unit can be shortened. A multi-message unit
                # starts with an assistant tool call, which must stay intact.
                if len(unit) == 1:
                    message = await self._truncate_message_to_tokens_async(unit[0], remaining)
                    return [message] if message is not None else []
                call_tokens = await self._count_slice(unit[:1])
                if call_tokens > remaining:
                    return []
                results = await self._fit_prefix(unit[1:], remaining - call_tokens)
                return [copy_message(unit[0]), *results]
            remaining -= tokens
            end = start
        return _copy_messages(messages[end:])

    async def _fit_prefix(self, messages: list[Message], remaining: int) -> list[Message]:
        selected: list[Message] = []
        for message in messages:
            if remaining <= 0:
                break
            tokens = await self._count_slice([message])
            if tokens > remaining:
                truncated = await self._truncate_message_to_tokens_async(message, remaining)
                if truncated is not None:
                    selected.append(truncated)
                break
            selected.append(copy_message(message))
            remaining -= tokens
        return selected

    async def _truncate_message_to_tokens_async(self, message: Message, max_tokens: int) -> Message | None:
        if max_tokens <= 0:
            return None
        if await self._count_slice([message]) <= max_tokens:
            return copy_message(message)

        copied = copy_message(message)
        content = copied.content
        copied.content = ""
        fixed_tokens = await self._count_slice([copied])
        available_tokens = max_tokens - fixed_tokens
        if available_tokens <= 0:
            return None

        if isinstance(content, str):
            if _is_conversation_summary_message(message):
                # Keep the checkpoint parseable: partially cutting a tag turns
                # an optional summary into an untrimmable system instruction.
                narrative, refs, paths = _summary_records(message)
                n, high = 0, len(refs) + len(paths)
                while n < high:
                    mid = (n + high + 1) // 2
                    copied.content = _with_summary_records(narrative, refs, paths, mid)
                    if await self._count_slice([copied]) <= max_tokens:
                        n = mid
                    else:
                        high = mid - 1
                if n:
                    copied.content = _with_summary_records(narrative, refs, paths, n)
                    return copied
                # Hard input pressure: retain full narrative lines rather than
                # inventing partial identifiers. The full checkpoint survives.
                lines = narrative.splitlines()
                lo, hi = 0, len(lines)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    copied.content = _close_summary_lines([SUMMARY_OPEN_TAG, *lines[:mid]])
                    if await self._count_slice([copied]) <= max_tokens:
                        lo = mid
                    else:
                        hi = mid - 1
                if not lo or (lo == 1 and lines[0].startswith("v=")):
                    return None
                copied.content = _close_summary_lines([SUMMARY_OPEN_TAG, *lines[:lo]])
                return copied
            copied.content = await self._truncate_text_to_tokens_async(copied, content, max_tokens)
            return copied if _message_has_model_content(copied) or copied.role == "tool" else None

        if isinstance(content, list):
            fitted_content = []
            used_tokens = 0
            for item in content:
                remaining = available_tokens - used_tokens
                if remaining <= 0:
                    break
                item_type = getattr(item, "type", "")
                if item_type == "text" and getattr(item, "text", None):
                    fitted_item = item.model_copy(deep=True)
                    probe = copied.model_copy(deep=True)
                    probe.content = [fitted_item]
                    item_tokens = await self._count_slice([probe]) - fixed_tokens
                    if item_tokens > remaining:
                        fitted_item.text = await self._truncate_text_to_tokens_async(
                            copied, item.text, fixed_tokens + remaining, item=item
                        )
                        if not fitted_item.text:
                            break
                        fitted_content.append(fitted_item)
                        break
                    fitted_content.append(fitted_item)
                    used_tokens += item_tokens
                elif isinstance(item_type, str) and item_type.startswith(("image", "file")):
                    probe = copied.model_copy(deep=True)
                    probe.content = [item]
                    item_tokens = await self._count_slice([probe]) - fixed_tokens
                    if item_tokens > remaining:
                        continue
                    fitted_content.append(item.model_copy(deep=True))
                    used_tokens += item_tokens
            copied.content = fitted_content
            return copied if _message_has_model_content(copied) or copied.role == "tool" else None

        return None

    async def _truncate_text_to_tokens_async(
        self, message: Message, text: str, max_tokens: int, *, item: ContentElement | None = None
    ) -> str:
        # The caller already measured the full text and found it too large.
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            prefix = text[:mid]
            content = prefix if item is None else [item.model_copy(update={"text": prefix})]
            probe = message.model_copy(update={"content": content})
            if await self._count_slice([probe]) <= max_tokens:
                low = mid
            else:
                high = mid - 1
        return text[:low]

    async def _build_summary_message_async(self, omitted: list[Message], summary_budget: int) -> Message | None:
        if not omitted or summary_budget <= 0:
            return None

        summary = None
        if self.summarizer is not None:
            summary = await self.summarizer.summarize(omitted, summary_budget)
        if summary is None:
            summary = summarize_messages(omitted, summary_budget)
        summary = _attach_summary_references(summary, omitted, summary_budget)
        if not summary:
            return None
        return Message(role="system", content=summary)


def sanitize_provider_messages(messages: list[Message]) -> list[Message]:
    """Return model messages with provider-unsafe tool/thinking blocks removed.

    Anthropic-style providers require every tool result to be adjacent to the
    assistant tool use that produced it. Host transcript history can contain
    partial old turns, so normalize that shape before every model call.
    """
    return [message for _, message in _sanitized_messages(messages)]


def _sanitized_messages(messages: list[Message]) -> typing.Iterator[tuple[int, Message]]:
    """Yield retained messages with their original positions, including paired tool results."""
    cleaned = [(i, clean) for i, message in enumerate(messages) if (clean := _sanitize_message(message)) is not None]
    index = 0
    while index < len(cleaned):
        source_index, message = cleaned[index]
        if message.role == "tool":
            index += 1
            continue

        if message.role == "assistant" and message.tool_calls:
            next_index = index + 1
            tool_result_messages: list[tuple[int, Message]] = []
            seen_result_ids: set[str] = set()
            valid_tool_call_ids = {
                tool_call.id
                for tool_call in message.tool_calls
                if isinstance(getattr(tool_call, "id", None), str) and tool_call.id
            }

            while next_index < len(cleaned) and cleaned[next_index][1].role == "tool":
                tool_index, tool_message = cleaned[next_index]
                tool_call_id = tool_message.tool_call_id
                if (
                    isinstance(tool_call_id, str)
                    and tool_call_id in valid_tool_call_ids
                    and tool_call_id not in seen_result_ids
                ):
                    tool_result_messages.append((tool_index, tool_message))
                    seen_result_ids.add(tool_call_id)
                next_index += 1

            if tool_result_messages:
                message.tool_calls = [tool_call for tool_call in message.tool_calls if tool_call.id in seen_result_ids]
                yield source_index, message
                yield from tool_result_messages
            else:
                message.tool_calls = None
                if _message_has_model_content(message):
                    yield source_index, message
            index = next_index
            continue

        yield source_index, message
        index += 1


def summarize_messages(messages: list[Message], max_tokens: int) -> str:
    """Build the deterministic fallback when model summarization is unavailable."""
    if max_tokens <= 0:
        return ""

    entries: list[ConversationSummaryEntry] = []
    message_count = 0
    for index, message in enumerate(messages, start=1):
        parsed_summary = _parse_conversation_summary_message(message)
        if parsed_summary is not None:
            count, summary_entries = parsed_summary
            message_count += count
            for summary_entry in summary_entries:
                entries.append(
                    ConversationSummaryEntry(
                        index=len(entries) + 1,
                        role=summary_entry.role,
                        text=summary_entry.text,
                    )
                )
            continue

        message_count += 1
        text = message_to_text(message)
        if not text and message.tool_calls:
            text = "; ".join(tool_call.function.name for tool_call in message.tool_calls if tool_call.function)
        entries.append(ConversationSummaryEntry(index=len(entries) + 1, role=message.role, text=text))

    summary = ConversationSummary(
        schema_version=SUMMARY_SCHEMA_VERSION,
        message_count=message_count,
        entries=entries,
    )
    return summary.render(max_tokens)


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0

    tokens = 0
    non_cjk_chars = 0
    for char in text:
        if _is_cjk_token_char(char) or _is_symbol_token_char(char):
            tokens += _chars_to_tokens(non_cjk_chars)
            non_cjk_chars = 0
            tokens += 1
        else:
            non_cjk_chars += 1

    tokens += _chars_to_tokens(non_cjk_chars)
    return tokens


def message_to_text(message: Message) -> str:
    parts: list[str] = []
    content = message.content
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if item.type == "text" and item.text:
                parts.append(item.text)
            elif item.type.startswith("image"):
                parts.append("[image]")
            elif item.type.startswith("file"):
                parts.append(f"[file:{item.file_name or 'unnamed'}]")

    if message.tool_calls:
        for tool_call in message.tool_calls:
            if tool_call.function:
                parts.append(f"[tool_call:{tool_call.function.name} {tool_call.function.arguments}]")

    return "\n".join(parts)


def _message_from_transcript_item(item: dict[str, typing.Any], current_event_id: str) -> Message | None:
    if item.get("event_id") == current_event_id:
        return None

    content_json = item.get("content_json")
    if isinstance(content_json, dict):
        try:
            return Message.model_validate(content_json)
        except Exception:
            logger.debug("Failed to parse transcript content_json as Message", exc_info=True)

    role = item.get("role")
    content = item.get("content")
    if isinstance(role, str) and isinstance(content, str) and content:
        return Message(role=role, content=content)

    return None


def _as_mapping(value: typing.Any) -> dict[str, typing.Any] | None:
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        dumped = value.model_dump()
        if isinstance(dumped, dict):
            return dumped
    return None


def _model_or_mapping_get(value: typing.Any, key: str, default: typing.Any = None) -> typing.Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _last_non_empty(values: list[str | None]) -> str | None:
    for value in reversed(values):
        if value:
            return value
    return None


def _copy_messages(messages: list[Message]) -> list[Message]:
    return [copy_message(message) for message in messages]


def _sanitize_message(message: Message) -> Message | None:
    copied = copy_message(message)
    copied.content = _sanitize_content(copied.content)
    if copied.tool_calls:
        copied.tool_calls = [
            tool_call
            for tool_call in copied.tool_calls
            if isinstance(getattr(tool_call, "id", None), str)
            and tool_call.id
            and getattr(tool_call, "function", None) is not None
            and isinstance(getattr(tool_call.function, "name", None), str)
            and tool_call.function.name
        ]
        if not copied.tool_calls:
            copied.tool_calls = None

    if copied.role == "tool" and not copied.tool_call_id:
        return None

    if copied.role not in {"system", "developer", "user", "assistant", "tool"}:
        return None

    if not _message_has_model_content(copied) and copied.role != "tool":
        return None

    return copied


def _sanitize_content(content: typing.Any) -> typing.Any:
    if not isinstance(content, list):
        return content

    safe_content = []
    for item in content:
        item_type = getattr(item, "type", "")
        if item_type == "text":
            if getattr(item, "text", None):
                safe_content.append(item)
        elif isinstance(item_type, str) and item_type.startswith(("image", "file")):
            safe_content.append(item)

    return safe_content if safe_content else ""


def _message_has_model_content(message: Message) -> bool:
    if message.tool_calls:
        return True
    if isinstance(message.content, str):
        return bool(message.content)
    if isinstance(message.content, list):
        return bool(message.content)
    return False


def _media_parts(messages: list[Message]) -> list[ContentElement]:
    return [
        part
        for message in messages
        if isinstance(message.content, list)
        for part in message.content
        if part.type.startswith(("image", "file"))
    ]


def _base_frame(
    prompt_messages: list[Message],
    current_messages: list[Message],
    rag_messages: list[Message] | None,
    rag_chunks: list[RagChunk] | None,
) -> ContextFrame:
    prompt, summaries = _partition_summary_messages(sanitize_provider_messages(prompt_messages))
    return ContextFrame(
        prompt=prompt,
        history=summaries,
        current=sanitize_provider_messages(current_messages),
        rag=sanitize_provider_messages(rag_messages or []),
        rag_chunks=list(rag_chunks or []),
    )


def _runtime_frame(messages: list[Message], *, protected_tool_batches: int, task_tool_batches: int = 0) -> ContextFrame:
    # Sanitize once before slicing. This owns the messages and keeps tool calls paired with their results.
    messages = sanitize_provider_messages(messages)
    start = 0
    while start < len(messages) and messages[start].role in {"system", "developer"}:
        start += 1
    prompt, summaries = _partition_summary_messages(messages[:start])
    runtime = messages[start:]
    current_start = _current_turn_tail_start(
        runtime, protected_tool_batches=max(task_tool_batches, protected_tool_batches)
    )
    current = runtime[current_start:]
    # The request anchor is not the protection boundary. Text-only results
    # already consumed by a later model turn can shrink while staying paired.
    consumed_before = 0
    if task_tool_batches > protected_tool_batches > 0:
        consumed_before = _pending_batch_start(current, protected_tool_batches)
    elif not protected_tool_batches and current and current[-1].role == "tool":
        consumed_before = _tail_unit_start(current, len(current))
    return ContextFrame(
        prompt=prompt, history=summaries + runtime[:current_start], current=current, consumed_before=consumed_before
    )


def _pending_batch_start(messages: list[Message], count: int) -> int:
    for start in range(len(messages) - 1, -1, -1):
        if messages[start].role == "assistant" and messages[start].tool_calls:
            count -= 1
            if not count:
                return start
    raise ContextTokenCounterRequiredError("Context is missing a pending tool batch")


def _current_turn_tail_start(messages: list[Message], *, protected_tool_batches: int) -> int:
    if protected_tool_batches:
        # Count assistant calls after sanitization. Steering looks like a new
        # user request, and an empty assistant reply may have been filtered out.
        start = _pending_batch_start(messages, protected_tool_batches)
    elif messages and messages[-1].role == "tool":
        start = _tail_unit_start(messages, len(messages))
    elif messages and (messages[-1].role == "user" or (messages[-1].role == "assistant" and messages[-1].tool_calls)):
        return len(messages) - 1
    else:
        return len(messages)

    # A tool-only continuation belongs to the same user task. Keep earlier
    # adjacent batches in that turn for both compaction and request rendering.
    while start and messages[start - 1].role == "tool":
        start = _tail_unit_start(messages, start)
    while start and messages[start - 1].role == "user":
        start -= 1
    return start


def _partition_summary_messages(messages: list[Message]) -> tuple[list[Message], list[Message]]:
    prompts: list[Message] = []
    summaries: list[Message] = []
    for message in messages:
        if _is_conversation_summary_message(message):
            summaries.append(message)
        else:
            prompts.append(message)
    return prompts, summaries


def _is_conversation_summary_message(message: Message) -> bool:
    return (
        message.role == "system"
        and isinstance(message.content, str)
        and message.content.startswith(SUMMARY_OPEN_TAG)
        and message.content.rstrip().endswith(SUMMARY_CLOSE_TAG)
    )


def _conversation_summary_body(message: Message) -> str:
    if not _is_conversation_summary_message(message):
        return ""
    assert isinstance(message.content, str)
    return message.content.split(SUMMARY_OPEN_TAG, 1)[1].split(SUMMARY_CLOSE_TAG, 1)[0].strip()


def _summary_records(message: Message, *, limit: int | None = None) -> tuple[str, list[str], list[str]]:
    body = _conversation_summary_body(message)
    main = re.split(r"\n<(?:critical_refs|refs|files)>", body, maxsplit=1)[0].rstrip()
    refs: list[str] = []
    paths: list[str] = []
    _copy_existing_reference_lines(body, refs, paths, limit=limit)
    return main, refs, paths


def _contains_checkpoint_reference(body: str, refs: list[str], paths: list[str]) -> bool:
    # A shorter ID that happens to be a prefix of a different one is not a
    # surviving identifier. This test is only for an exact, already-available reference.
    values = set(CRITICAL_REF_RE.findall(body))
    return any(line.removeprefix("- ") in values for line in refs) or any(
        line.removeprefix("- path=") in body.split() for line in paths
    )


def _with_summary_records(body: str, refs: list[str], paths: list[str], n: int) -> str:
    lines = [SUMMARY_OPEN_TAG, body]
    if chosen := refs[:n]:
        lines.extend(["", "<critical_refs>", CRITICAL_REF_GUIDANCE, *chosen, "</critical_refs>"])
    if chosen := paths[: max(0, n - len(refs))]:
        lines.extend(["", "<files>", *chosen, "</files>"])
    return _close_summary_lines(lines)


def _parse_conversation_summary_message(message: Message) -> tuple[int, list[ConversationSummaryEntry]] | None:
    if not _is_conversation_summary_message(message):
        return None

    body = _conversation_summary_body(message)
    lines = [line for line in body.splitlines() if line.strip()]
    count = 0
    entries: list[ConversationSummaryEntry] = []
    for line in lines:
        count_match = SUMMARY_COUNT_RE.search(line)
        if count_match:
            count = int(count_match.group(1))
            continue

        entry_match = SUMMARY_ENTRY_RE.match(line)
        if entry_match:
            entries.append(
                ConversationSummaryEntry(
                    index=len(entries) + 1,
                    role=entry_match.group(1),
                    text=entry_match.group(2),
                )
            )

    if not entries and body:
        entries.append(ConversationSummaryEntry(index=1, role="summary", text=body))

    return max(count, len(entries), 1), entries


def _extract_previous_summary_text(messages: list[Message]) -> str:
    summaries = [
        _conversation_summary_body(message) for message in messages if _is_conversation_summary_message(message)
    ]
    summaries = [summary for summary in summaries if summary]
    return "\n\n---\n\n".join(summaries)


def _build_llm_summary_prompt(messages: list[Message], *, previous_summary: str) -> str:
    conversation_text = _serialize_messages_for_summary(messages)
    prompt_parts = [f"<conversation>\n{conversation_text}\n</conversation>"]
    if previous_summary:
        prompt_parts.append(f"<previous-summary>\n{previous_summary}\n</previous-summary>")
        prompt_parts.append(UPDATE_SUMMARIZATION_PROMPT)
    else:
        prompt_parts.append(SUMMARIZATION_PROMPT)
    return "\n\n".join(prompt_parts)


def _serialize_messages_for_summary(messages: list[Message]) -> str:
    parts: list[str] = []
    for index, message in enumerate(messages, start=1):
        text = message_to_text(message)
        if not text:
            text = "(empty)"
        parts.append(f'<message index="{index}" role="{message.role}">\n{text}\n</message>')
    return "\n\n".join(parts)


def _message_content_text(message: typing.Any) -> str:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts = []
        for item in content:
            if getattr(item, "type", None) == "text" and isinstance(getattr(item, "text", None), str):
                text_parts.append(item.text)
            elif isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                text_parts.append(item["text"])
        return "\n".join(text_parts)
    return ""


def _wrap_llm_summary(summary: str, max_tokens: int, *, message_count: int) -> str | None:
    summary = summary.strip()
    if not summary or max_tokens <= 0:
        return None

    prefix = f"{SUMMARY_OPEN_TAG}\nv=1 source=llm count={max(message_count, 1)}\n"
    suffix = f"\n{SUMMARY_CLOSE_TAG}"
    fixed_tokens = estimate_text_tokens(prefix + suffix)
    available_tokens = max_tokens - fixed_tokens
    if available_tokens <= 0:
        return None
    body = _truncate_text_to_tokens(summary, available_tokens).strip()
    if body != summary:
        prefix = prefix.rstrip() + " partial=1\n"
        body = _truncate_text_to_tokens(summary, max_tokens - estimate_text_tokens(prefix + suffix)).strip()
    if not body:
        return None
    return f"{prefix}{body}{suffix}"


def _attach_summary_references(summary: str | None, messages: list[Message], max_tokens: int) -> str:
    if not summary or max_tokens <= 0:
        return ""

    critical_refs, files, _ = _summary_references(messages)
    items = len(critical_refs) + len(files)
    if not items or SUMMARY_CLOSE_TAG not in summary:
        return summary

    body = _conversation_summary_body(Message(role="system", content=summary))
    if not body:
        return summary

    complete = _with_summary_records(body, critical_refs, files, items)
    if estimate_text_tokens(complete) <= max_tokens:
        return complete
    header, sep, prose = body.partition("\n")
    if not sep or not header.startswith("v="):
        header, prose = "", body

    # Before cutting any prose, drop only optional formatting. This compact
    # form still uses the same parseable reference blocks on reload.
    if "partial=1" not in header:
        for ref_tag in ("critical_refs", "refs"):
            lines = [SUMMARY_OPEN_TAG, prose]
            for tag, records in ((ref_tag, critical_refs), ("files", files)):
                if records:
                    lines.extend([f"<{tag}>", *records, f"</{tag}>"])
            compact = _close_summary_lines(lines)
            if estimate_text_tokens(compact) <= max_tokens:
                return compact

    # Prefer word boundaries in space-delimited text. Han/kana/Hangul do
    # not require whitespace; don't split a combining mark from its base.
    ends = [
        i + 1
        for word in re.finditer(r"\S+", prose)
        for i in range(word.start(), word.end())
        if i + 1 == word.end()
        or (_is_cjk_token_char(prose[i]) and not unicodedata.category(prose[i + 1]).startswith("M"))
    ]

    def packet(nwords, nrefs):
        snippet = prose[: ends[nwords - 1]] if nwords else ""
        metadata = header
        if nwords < len(ends) and "partial=1" not in header:
            metadata = (header or "v=1") + " partial=1"
        return _with_summary_records((metadata + "\n" + snippet).strip(), critical_refs, files, nrefs)

    # Reserve all complete records when they fit alongside real prose. If
    # there are too many, keep the narrative useful and a bounded record list.
    minimum = min(1, len(ends))
    if estimate_text_tokens(packet(minimum, items)) <= max_tokens:
        keep = items
    else:
        lo, hi = 0, items
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if estimate_text_tokens(packet(len(ends), mid)) <= max_tokens:
                lo = mid
            else:
                hi = mid - 1
        if lo:
            return packet(len(ends), lo)
        keep = 1
        if estimate_text_tokens(packet(minimum, keep)) > max_tokens:
            return summary
    lo, hi = minimum, len(ends)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_text_tokens(packet(mid, keep)) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    return packet(lo, keep)


def _covers_summary_references(summary: Message, messages: list[Message]) -> bool:
    refs, paths, complete = _summary_references(messages, limit=SUMMARY_REFERENCE_LIMIT + 1)
    if not complete or len(refs) + len(paths) > SUMMARY_REFERENCE_LIMIT:
        return False
    narrative, records, files = _summary_records(summary)
    metadata, _, prose = narrative.partition("\n")
    if not narrative or (metadata.startswith("v=") and ("partial=1" in metadata.split() or not prose.strip())):
        # Fine for this bounded request, not a durable replacement for the
        # skipped transcript: cutting one negation can reverse a constraint.
        return False
    exact = {value.rstrip(".,;:)") for value in CRITICAL_REF_RE.findall(narrative)}
    return all(ref in records or ref[2:] in exact for ref in refs) and all(
        path in files or path.removeprefix("- path=") in narrative.split() for path in paths
    )


def _summary_references(
    messages: list[Message], *, limit: int = SUMMARY_REFERENCE_LIMIT
) -> tuple[list[str], list[str], bool]:
    complete = True
    critical_refs: list[str] = []
    files: list[str] = []
    seen_critical_refs: set[str] = set()
    seen_files: set[str] = set()

    def full() -> bool:
        return len(critical_refs) + len(files) >= limit

    def add_ref(ref: str) -> None:
        if ref and ref not in seen_critical_refs and not full():
            seen_critical_refs.add(ref)
            critical_refs.append(f"- {ref}")

    def add_text(text: str) -> None:
        for match in CRITICAL_REF_RE.finditer(text):
            if full():
                break
            add_ref(match.group().strip(".,;:)"))

    def add_field(key: str, value: typing.Any) -> None:
        # One complete, typed JSON record per line. Escape markup even when an
        # untrusted error string contains a summary closing tag or a line break.
        nonlocal complete
        if (
            len(key) > MAX_RECEIPT_FIELD_CHARS
            or isinstance(value, (str, list, dict))
            and len(value) > MAX_RECEIPT_FIELD_CHARS
        ):
            complete = False
            return
        encoder = json.JSONEncoder(separators=(",", ":"))
        parts = []
        size = 0
        try:
            for part in encoder.iterencode({key: value}):
                part = part.replace("<", r"\u003c").replace(">", r"\u003e")
                size += len(part)
                if size > MAX_RECEIPT_FIELD_CHARS:
                    complete = False
                    return
                parts.append(part)
        except RecursionError:
            complete = False
            return
        add_ref("".join(parts))

    def walk(value: typing.Any, *, receipt: bool) -> None:
        # Only materialize a JSON pointer for a retained field. Preserve nested
        # result identity (including array index) without copying a large tree.
        parents: list[str | int] = []
        stack = [iter(((None, value),))]
        while stack and not full():
            try:
                key, node = next(stack[-1])
            except StopIteration:
                stack.pop()
                if parents:
                    parents.pop()
                continue
            if receipt and isinstance(key, str):
                name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).lower()
                if name in RECEIPT_FIELDS or name.endswith(("_id", "_ids", "_cursor", "_ref")):
                    location = [*parents, key]
                    field = (
                        key
                        if not parents
                        else "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in location)
                    )
                    add_field(field, node)
                    continue
            if isinstance(node, dict):
                path = node.get("path")
                if isinstance(path, str) and path and path not in seen_files:
                    seen_files.add(path)
                    files.append(f"- path={path}")
                children = iter(node.items())
            elif isinstance(node, (list, tuple)):
                children = enumerate(node)
            else:
                if isinstance(node, str):
                    add_text(node)
                continue
            if key is not None:
                parents.append(key)
            stack.append(children)

    def add_content(text: str, *, receipt: bool = False) -> None:
        prefix = RECEIPT_EXCERPT + RECEIPT_REFS
        if receipt and text.startswith(prefix):
            records, _, text = text[len(prefix) :].partition("\n")
            try:
                header = json.loads(records)
            except (ValueError, RecursionError):
                add_text(records)
            else:
                for item in header if isinstance(header, list) else ():
                    if full():
                        break
                    if isinstance(item, str):
                        add_text(item)
                    elif isinstance(item, dict) and len(item) == 1:
                        key, value = next(iter(item.items()))
                        if key == "path":
                            walk(item, receipt=False)
                        else:
                            add_field(key, value)
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            add_text(text)
        else:
            walk(value, receipt=receipt)

    for message in messages:
        if full():
            break
        content = message.content
        if _is_conversation_summary_message(message):
            content, existing_refs, existing_files = _summary_records(message, limit=limit)
            for lines, target in ((existing_refs, critical_refs), (existing_files, files)):
                for line in lines:
                    if full():
                        break
                    if line not in target:
                        target.append(line)
            seen_critical_refs.update(line[2:] for line in critical_refs)
            seen_files.update(line.removeprefix("- path=") for line in files)
        if isinstance(content, str):
            add_content(content, receipt=message.role == "tool")
        elif isinstance(content, list):
            for item in content:
                if full():
                    break
                if item.type == "text" and item.text:
                    add_content(item.text, receipt=message.role == "tool")
                elif item.type.startswith(("image", "file")) and item.file_name:
                    add_text(item.file_name)
        # Tool outputs need not echo their input. Preserve business references
        # in the arguments, not framework-generated call/correlation IDs.
        for call in message.tool_calls or ():
            if full():
                break
            if call.function:
                add_content(call.function.arguments)
    return critical_refs, files, complete


def _copy_existing_reference_lines(
    summary: str,
    critical_refs: list[str],
    files: list[str],
    *,
    limit: int | None = None,
) -> None:
    for tag, target in (("critical_refs", critical_refs), ("refs", critical_refs), ("files", files)):
        open_tag = f"<{tag}>"
        close_tag = f"</{tag}>"
        if open_tag not in summary or close_tag not in summary:
            continue
        block = summary.split(open_tag, 1)[1].split(close_tag, 1)[0]
        for line in block.splitlines():
            if limit is not None and len(critical_refs) + len(files) >= limit:
                return
            line = line.strip()
            if line.startswith("- ") and line not in target:
                target.append(line)


def _close_summary_lines(lines: list[str]) -> str:
    return "\n".join(lines + [SUMMARY_CLOSE_TAG])


def _truncate_text_to_tokens(text: str, max_tokens: int) -> str:
    if max_tokens <= 0:
        return ""
    if estimate_text_tokens(text) <= max_tokens:
        return text

    low = 0
    high = len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_text_tokens(text[:mid]) <= max_tokens:
            low = mid
        else:
            high = mid - 1
    return text[:low]


def _tail_unit_start(messages: list[Message], end: int) -> int:
    index = end - 1
    while index > 0 and messages[index].role == "tool":
        index -= 1
    if index >= 0 and messages[index].role == "assistant" and messages[index].tool_calls:
        return index
    return end - 1


def _runtime_context_window_tokens(metadata: dict[str, typing.Any]) -> int | None:
    for key in (
        "model_context_window_tokens",
        "context_window_tokens",
        "model_context_tokens",
        "contextWindowTokens",
        "context_window",
    ):
        value = metadata.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return value

    model = metadata.get("model")
    if isinstance(model, dict):
        for key in ("context_window_tokens", "contextWindowTokens", "context_window"):
            value = model.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int) and value > 0:
                return value

    return None


def _runtime_max_output_tokens(metadata: dict[str, typing.Any]) -> int | None:
    for key in (
        "model_max_output_tokens",
        "max_output_tokens",
        "model_output_tokens",
        "maxOutputTokens",
    ):
        value = metadata.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return value

    model = metadata.get("model")
    if isinstance(model, dict):
        for key in ("max_output_tokens", "maxOutputTokens", "output_tokens"):
            value = model.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int) and value > 0:
                return value

    return None


def _clamp_reserve_tokens(window_tokens: int, reserve_tokens: int) -> int:
    if window_tokens <= 0 or reserve_tokens <= 0:
        return 0
    return min(reserve_tokens, max(1, window_tokens // 4))


def _config_token_value(
    config: dict[str, typing.Any],
    key: str,
    default: int | None,
    *,
    minimum: int,
) -> int | None:
    if key in config:
        return _config_int(config, key, default, minimum=minimum)
    return default


def _chars_to_tokens(chars: int) -> int:
    if chars <= 0:
        return 0
    return max(1, (chars + ESTIMATED_CHARS_PER_TOKEN - 1) // ESTIMATED_CHARS_PER_TOKEN)


def _is_cjk_token_char(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x1100 <= codepoint <= 0x11FF
        or 0x2E80 <= codepoint <= 0x2EFF
        or 0x2F00 <= codepoint <= 0x2FDF
        or 0x3000 <= codepoint <= 0x303F
        or 0x3040 <= codepoint <= 0x309F
        or 0x30A0 <= codepoint <= 0x30FF
        or 0x3100 <= codepoint <= 0x312F
        or 0x3130 <= codepoint <= 0x318F
        or 0x31A0 <= codepoint <= 0x31BF
        or 0x31F0 <= codepoint <= 0x31FF
        or 0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xAC00 <= codepoint <= 0xD7AF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0xFF00 <= codepoint <= 0xFFEF
    )


def _is_symbol_token_char(char: str) -> bool:
    codepoint = ord(char)
    if 0x1F000 <= codepoint <= 0x1FAFF or 0x2600 <= codepoint <= 0x27BF or 0xFE00 <= codepoint <= 0xFE0F:
        return True
    return unicodedata.category(char) == "So"


def _config_int(
    config: dict[str, typing.Any],
    key: str,
    default: int | None,
    *,
    minimum: int,
) -> int | None:
    value = config.get(key, default)
    if isinstance(value, bool):
        return default
    if not isinstance(value, int):
        return default
    if value < minimum:
        return default
    return value


def usage_total_tokens(usage: typing.Any) -> int | None:
    usage_map = _as_mapping(usage)
    if usage_map is None:
        return None

    total_tokens = _positive_usage_int(usage_map.get("total_tokens"))
    if total_tokens is not None:
        return total_tokens

    prompt_tokens = _positive_usage_int(usage_map.get("prompt_tokens")) or 0
    completion_tokens = _positive_usage_int(usage_map.get("completion_tokens")) or 0
    if prompt_tokens or completion_tokens:
        return prompt_tokens + completion_tokens

    return None


def _positive_usage_int(value: typing.Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value
