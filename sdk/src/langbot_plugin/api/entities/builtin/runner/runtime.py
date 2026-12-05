"""Agent runtime context as defined in Protocol v1."""

from __future__ import annotations

import typing
import pydantic


class AgentRuntimeContext(pydantic.BaseModel):
    """Runtime context for an agent run.

    Provides host/environment information for the agent.
    """

    langbot_version: str | None = None
    """LangBot host version."""

    trace_id: str | None = None
    """Trace ID for observability."""

    deadline_at: float | None = None
    """Deadline timestamp (epoch seconds) for timeout."""

    idle_timeout: float | None = None
    hard_deadline_at: float | None = None

    def bound_deadline(self, deadline: float) -> float:
        if self.idle_timeout is not None and self.hard_deadline_at is not None:
            return min(deadline, self.hard_deadline_at)
        return deadline

    metadata: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
    """Additional runtime metadata.

    ``recovery`` is present for explicit Host retries/resumes. It contains
    ``mode``, ``source_run_id``, ``from_sequence``, and bounded source ``events``.
    Resume-capable runners must restore committed work/session checkpoints and
    fail if that checkpoint cannot be used; they must not silently start over.
    The Host creates a new run ID and deadline and rebuilds current grants.
    """
