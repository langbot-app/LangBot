"""Context pull APIs for Runner components."""

from __future__ import annotations

import base64
from typing import Any

from langbot_plugin.api.entities.builtin.runner.errors import (
    AgentAPIError,
    AgentAPIException,
)
from langbot_plugin.api.entities.builtin.runner.page_results import (
    AgentEventRecord,
    EventPage,
    HistoryPage,
    HistorySearchResult,
)
from langbot_plugin.api.entities.builtin.runner.input import (
    MAX_INPUT_BATCH_BYTES,
    valid_input_batch,
    InputAttachmentChunk,
    InputAttachmentData,
)
from langbot_plugin.api.entities.builtin.runner.steering import (
    SteeringAckResult,
    SteeringPullResult,
)
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction


def _malformed_input(field: str) -> AgentAPIException:
    action = PluginToRuntimeAction.READ_INPUT_ATTACHMENT.value
    return AgentAPIException(
        AgentAPIError(
            code="host.malformed_response",
            message=f"{action} returned an invalid {field}",
            details={"action": action, "field": field},
        )
    )


def _decode_input(
    item: dict, ref: str, *, remaining: int | None = None
) -> InputAttachmentData:
    if not isinstance(item, dict):
        raise _malformed_input("item")
    content = item.get("content")
    size = item.get("size")
    if remaining is not None:
        # Older single reads can omit metadata. Batches must identify every
        # element and fit the raw byte budget before we allocate decoded data.
        if item.get("ref") != ref:
            raise _malformed_input("ref")
        if type(size) is not int or not 0 <= size <= remaining:
            raise _malformed_input("size")
        if not isinstance(content, str) or len(content) != 4 * ((size + 2) // 3):
            raise _malformed_input("content")
    try:
        data = base64.b64decode(content, validate=True)
        if remaining is not None and len(data) != size:
            raise _malformed_input("size")
        return InputAttachmentData(
            ref=str(item.get("ref") or ref),
            name=item.get("name"),
            mime_type=item.get("mime_type"),
            data=data,
        )
    except (TypeError, ValueError) as exc:
        raise _malformed_input("content") from exc


class RunnerContextAPIMixin:
    async def get_prompt(self) -> list[dict[str, Any]]:
        """Get the Host effective prompt for the current run.

        The returned prompt reflects host-side PromptPreProcessing output for
        query-backed runs. Runners should fall back to ctx.config.prompt when
        this API is unavailable or returns an empty list.
        """
        self._require_context_api("prompt_get")
        timeout = self._bounded_timeout(default=15.0)
        resp = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.GET_PROMPT,
            {
                "run_id": self.run_id,
            },
            timeout,
        )
        prompt = self._expect_key(resp, "prompt", PluginToRuntimeAction.GET_PROMPT)
        if not isinstance(prompt, list):
            raise AgentAPIException(
                AgentAPIError(
                    code="host.malformed_response",
                    message=f"{PluginToRuntimeAction.GET_PROMPT.value} response field prompt must be a list",
                    retryable=False,
                    details={
                        "action": PluginToRuntimeAction.GET_PROMPT.value,
                        "field": "prompt",
                    },
                )
            )
        return prompt

    async def history_page(
        self,
        conversation_id: str | None = None,
        before_cursor: str | None = None,
        after_cursor: str | None = None,
        limit: int = 50,
        direction: str = "backward",
        include_attachments: bool = False,
    ) -> dict[str, Any]:
        """Page through transcript history for a conversation.

        Args:
            conversation_id: Conversation ID to query. Must match current run's
                conversation. If None, uses current run's conversation.
            before_cursor: Get items before this cursor (backward direction).
            after_cursor: Get items after this cursor (forward direction).
            limit: Maximum items to return. Has a hard cap on host side.
            direction: 'backward' (older items) or 'forward' (newer items).
            include_attachments: Whether to include attachment refs in items.

        Returns:
            HistoryPage with items, next_cursor, prev_cursor, has_more.

        Raises:
            PermissionDeniedError: If not authorized for this conversation.
        """
        self._require_context_api("history_page")
        timeout = self._bounded_timeout(default=30.0)
        resp = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.HISTORY_PAGE,
            {
                "run_id": self.run_id,
                "conversation_id": conversation_id,
                "before_cursor": before_cursor,
                "after_cursor": after_cursor,
                "limit": limit,
                "direction": direction,
                "include_attachments": include_attachments,
            },
            timeout,
        )
        return HistoryPage.model_validate(resp)

    async def history_search(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
        top_k: int = 10,
    ) -> HistorySearchResult:
        """Search transcript history for matching items.

        This is a basic search capability. Host implementation may use
        simple LIKE filtering initially.

        Args:
            query: Search query string.
            filters: Optional filters (conversation_id, event_types, etc.).
            top_k: Maximum results to return.

        Returns:
            HistorySearchResult with items, total_count, query.

        Note:
            Basic implementation may return unsupported error or limited results.
        """
        self._require_context_api("history_search")
        timeout = self._bounded_timeout(default=30.0)
        resp = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.HISTORY_SEARCH,
            {
                "run_id": self.run_id,
                "query": query,
                "filters": filters or {},
                "top_k": top_k,
            },
            timeout,
        )
        return HistorySearchResult.model_validate(resp)

    # ================= Event APIs (run-scoped) ==========

    async def event_get(self, event_id: str) -> AgentEventRecord:
        """Get a single event record by ID.

        Args:
            event_id: The event ID to retrieve.

        Returns:
            AgentEventRecord.

        Raises:
            PermissionDeniedError: If event not accessible by current run.
        """
        self._require_context_api("event_get")
        timeout = self._bounded_timeout(default=15.0)
        resp = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.EVENT_GET,
            {
                "run_id": self.run_id,
                "event_id": event_id,
            },
            timeout,
        )
        return AgentEventRecord.model_validate(resp)

    async def event_page(
        self,
        conversation_id: str | None = None,
        event_types: list[str] | None = None,
        before_cursor: str | None = None,
        limit: int = 50,
    ) -> EventPage:
        """Page through event records.

        Args:
            conversation_id: Conversation ID to query. Must match current run.
            event_types: Filter by event types if specified.
            before_cursor: Get items before this cursor.
            limit: Maximum items to return. Has a hard cap on host side.

        Returns:
            EventPage with items, next_cursor, prev_cursor, has_more.

        Raises:
            PermissionDeniedError: If not authorized for this conversation.
        """
        self._require_context_api("event_page")
        timeout = self._bounded_timeout(default=30.0)
        resp = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.EVENT_PAGE,
            {
                "run_id": self.run_id,
                "conversation_id": conversation_id,
                "event_types": event_types,
                "before_cursor": before_cursor,
                "limit": limit,
            },
            timeout,
        )
        return EventPage.model_validate(resp)

    # ================= Run Ledger APIs (run-scoped) ==========

    async def steering_pull(
        self,
        mode: str = "all",
        limit: int | None = None,
        claim: bool = False,
    ) -> SteeringPullResult:
        """Pull pending run-scoped steering/follow-up input.

        Args:
            mode: "all" to pull all currently queued items in Host claim order,
                or "one"/"one-at-a-time" to pull one item. Host does not merge
                multiple user messages.
            limit: Optional maximum number of items to pull. Host applies a
                hard cap.
            claim: Opt in to leased delivery. Requires steering_ack after the
                input is accepted. False preserves legacy consume-on-pull.

        Returns:
            SteeringPullResult with items containing event/input/context
            projections for messages claimed by the active run.

        Raises:
            PermissionDeniedError: If steering_pull is not available.
        """
        self._require_context_api("steering_pull")
        timeout = self._bounded_timeout(default=10.0)
        resp = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.STEERING_PULL,
            {
                "run_id": self.run_id,
                "mode": mode,
                "limit": limit,
                "claim": claim,
            },
            timeout,
        )
        return SteeringPullResult.model_validate(resp)

    async def read_input_attachment(self, ref: str) -> InputAttachmentData:
        """Read the bytes of one current-event attachment by its ref.

        Args:
            ref: ``InputAttachment.ref`` of an attachment in ``ctx.input``.

        Returns:
            InputAttachmentData with the bytes, file name and MIME type.

        Raises:
            PermissionDeniedError: If the Host does not offer this API.
            AgentAPIException: If the ref is unknown, the media cannot be
                resolved, or a size limit is exceeded.
        """
        self._require_context_api("input_attachments")
        timeout = self._bounded_timeout(default=120.0)
        resp = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.READ_INPUT_ATTACHMENT,
            {"run_id": self.run_id, "ref": ref},
            timeout,
        )
        return _decode_input(resp, ref)

    async def read_input_attachments(
        self, refs: list[str]
    ) -> list[InputAttachmentData]:
        """Read one explicit selection in order, up to 20 distinct refs and 4 MiB.

        Check input_attachment_batches before sending. A failed batch must not
        be replayed as individual reads because the Host may have charged it.
        """
        self._require_context_api("input_attachments")
        self._require_context_api("input_attachment_batches")
        if not valid_input_batch(refs):
            raise ValueError("Expected 1 to 20 distinct attachment refs")
        expected = tuple(refs)
        response = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.READ_INPUT_ATTACHMENT,
            {"run_id": self.run_id, "refs": list(expected)},
            self._bounded_timeout(default=120.0),
            cancel_peer_on_cancel=True,
        )
        items = response.get("items") if isinstance(response, dict) else None
        if not isinstance(items, list) or len(items) != len(expected):
            raise _malformed_input("items")
        remaining = MAX_INPUT_BATCH_BYTES
        result = []
        for ref, item in zip(expected, items):
            attachment = _decode_input(item, ref, remaining=remaining)
            remaining -= attachment.size
            result.append(attachment)
        return result

    async def read_input_attachment_chunk(
        self, ref: str, offset: int = 0, length: int = 4 * 1024 * 1024
    ) -> InputAttachmentChunk:
        """Read one part of a current-event attachment by its ref.

        Use this for files that may be too large for ``read_input_attachment``.
        The Host may return fewer bytes than requested. Check
        ``available_apis.input_attachment_chunks`` first: older Hosts do not
        offer chunked reads.

        Raises:
            PermissionDeniedError: If the Host does not offer this API.
            AgentAPIException: If the ref is unknown, the file cannot be
                downloaded, or a size limit is exceeded.
        """
        self._require_context_api("input_attachment_chunks")
        action = PluginToRuntimeAction.READ_INPUT_ATTACHMENT
        resp = await self._api.plugin_runtime_handler.call_action(
            action,
            {"run_id": self.run_id, "ref": ref, "offset": offset, "length": length},
            self._bounded_timeout(default=180.0),
        )
        try:
            chunk = InputAttachmentChunk(
                ref=str(resp.get("ref") or ref),
                name=resp.get("name"),
                mime_type=resp.get("mime_type"),
                size=resp["size"],
                offset=resp["offset"],
                data=base64.b64decode(resp["content"], validate=True),
            )
            if (
                chunk.offset != offset
                or chunk.offset + len(chunk.data) > chunk.size
                or (not chunk.data and not chunk.is_last)
            ):
                raise ValueError("inconsistent chunk")
        except (KeyError, TypeError, ValueError) as exc:
            raise _malformed_input("chunk") from exc
        return chunk

    async def read_input_attachment_content(
        self,
        ref: str,
        *,
        mode: str = "auto",
        offset: int = 0,
        max_chars: int = 8192,
        page_start: int = 1,
        page_end: int | None = None,
    ) -> list[dict[str, Any]]:
        """Read bounded model content using the current run's attachment grant."""
        self._require_context_api("input_attachments")
        response = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.READ_INPUT_ATTACHMENT_CONTENT,
            {
                "run_id": self.run_id,
                "ref": ref,
                "mode": mode,
                "offset": offset,
                "max_chars": max_chars,
                "page_start": page_start,
                "page_end": page_end,
            },
            self._bounded_timeout(default=120.0),
            cancel_peer_on_cancel=True,
        )
        return self._expect_key(
            response, "contents", PluginToRuntimeAction.READ_INPUT_ATTACHMENT_CONTENT
        )

    async def steering_ack(self, delivery_ids: list[str]) -> SteeringAckResult:
        """Acknowledge claimed steering inputs after applying them."""
        self._require_context_api("steering_ack")
        timeout = 10.0
        resp = await self._api.plugin_runtime_handler.call_action(
            PluginToRuntimeAction.STEERING_ACK,
            {"run_id": self.run_id, "delivery_ids": delivery_ids},
            timeout,
        )
        return SteeringAckResult.model_validate(resp)
