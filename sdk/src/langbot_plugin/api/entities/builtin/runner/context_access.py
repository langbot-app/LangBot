"""ContextAccess and related entities as defined in Protocol v1.

ContextAccess tells the runner what context Host has inlined and
what APIs are available for pulling more context.
"""

from __future__ import annotations

import typing
import pydantic

from .turn_input import ScheduledTurn


class InlineContextPolicy(pydantic.BaseModel):
    """Describes what context Host has inlined."""

    mode: typing.Literal["none", "current_event", "recent_tail", "summary_tail"] = (
        "current_event"
    )
    """Inline mode used."""

    delivered_count: int = 0
    """Number of items delivered."""

    source_total_count: int | None = None
    """Total items available from source."""

    messages_complete: bool = False
    """Whether all relevant messages are included."""

    reason: str | None = None
    """Reason for the policy (e.g., 'current_event_only')."""


class ContextAPICapabilities(pydantic.BaseModel):
    """Available context APIs for the runner."""

    box: bool = False
    """Whether sandbox binding and transfers between the run and Box are available."""

    run_outputs: bool = False
    """Whether the live run can register selected output bytes without a Box."""

    output_read: bool = False
    """Whether registered handles are readable even in a read-only run."""

    output_reply: bool | None = None
    """Whether the Host grants file replies to this conversation."""

    output_commit: bool = False
    """Can explicitly publish selected file IDs to the Host-selected recipient."""

    input_attachments: bool = False
    """Whether input attachment bytes can be read by ref with read_input_attachment."""

    input_attachment_batches: bool = False
    """Whether a single read can request several authorized input refs in order."""

    input_attachment_chunks: bool = False
    """Whether attachments can be read in chunks, including files too large for one read."""

    reply_stream: bool = False
    """Whether explicit streaming replies are available (independent of model streaming)."""

    prompt_get: bool = False
    """Whether the effective prompt API is available."""

    history_page: bool = False
    """Whether history.page API is available."""

    history_search: bool = False
    """Whether history.search API is available."""

    event_get: bool = False
    """Whether events.get API is available."""

    event_page: bool = False
    """Whether events.page API is available."""

    state: bool = False
    """Whether state API is available."""

    storage: bool = False
    """Whether storage API is available."""

    interactions: bool = False
    """Whether the binding permits interaction requests. Delivery depends on the target."""

    steering_pull: bool = False
    """Whether run-scoped steering/follow-up pull API is available."""

    steering_ack: bool = False
    """Whether claimed steering inputs can be acknowledged."""

    run_get: bool = False
    """Whether run.get API is available."""

    run_list: bool = False
    """Whether run.list API is available."""

    run_events_page: bool = False
    """Whether run.events.page API is available."""

    run_cancel: bool = False
    """Whether run.cancel API is available."""

    run_cancel_ack: bool = False
    """Whether cancellation completion can be acknowledged."""

    run_retry: bool = False
    """Whether a terminal run can be re-queued for retry."""

    run_resume: bool = False
    """Whether a terminal run can be re-queued with a resume cursor."""

    run_append_result: bool = False
    """Whether run.append_result API is available."""

    run_finalize: bool = False
    """Whether run.finalize API is available."""


class ContextAccess(pydantic.BaseModel):
    """Context access descriptor for the runner.

    Tells the runner:
    - Where the current event is in conversation/thread
    - What cursor to use for pulling more history
    - What Host has inlined vs not inlined
    - What context APIs are available
    """

    conversation_id: str | None = None
    """Current conversation ID."""

    query_text: str | None = None
    """Host-selected retrieval text. Empty disables lookup. None means an older Host."""

    selected_knowledge_base_ids: list[str] | None = None
    """Configured retrieval grants before automatic filtering. None keeps the original config."""

    turn_references: list[str] = pydantic.Field(default_factory=list)
    """Transient reference data for text Runners. Already included in get_prompt()."""

    scheduled_task: ScheduledTurn | None = None
    """Host projection. Explicit null disables legacy event interpretation."""

    thread_id: str | None = None
    """Current thread ID."""

    latest_cursor: str | None = None
    """Cursor for the latest event (use for history.page before_cursor)."""

    event_seq: int | None = None
    """Current event sequence number."""

    transcript_seq: int | None = None
    """Current transcript sequence number."""

    has_history_before: bool = False
    """Whether there's history before the inlined content."""

    inline_policy: InlineContextPolicy = pydantic.Field(
        default_factory=InlineContextPolicy
    )
    """What Host has inlined."""

    available_apis: ContextAPICapabilities = pydantic.Field(
        default_factory=ContextAPICapabilities
    )
    """What context APIs are available."""

    @pydantic.model_serializer(mode="wrap")
    def _serialize(self, handler):
        # Keep an older Host distinct from an explicit denial on the wire.
        payload = handler(self)
        if "scheduled_task" not in self.model_fields_set:
            payload.pop("scheduled_task", None)
        elif self.scheduled_task is None:
            payload["scheduled_task"] = None
        return payload
