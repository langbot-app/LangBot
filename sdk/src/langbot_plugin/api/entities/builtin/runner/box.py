"""Box resource and invocation contracts. No runtime credentials or host paths."""

import asyncio
import json
import re
from typing import Any

import pydantic

from .errors import AgentAPIError, AgentAPIException


EXPORT_ERROR_PREFIX = "LANGBOT_EXPORT_V1:"
_EXPORT_FRAME = re.compile(
    r"(?:(?:ActionCallError|BoxExportError|BoxValidationError): )*"
    + re.escape(EXPORT_ERROR_PREFIX)
    + r"(\{.*\})",
    re.DOTALL,
)


def invalid_box_selection() -> AgentAPIError:
    return AgentAPIError(
        code="box.export.invalid_response",
        message="Box export returned an invalid selection. Do not repeat delivery.",
    )


def box_export_error(exc: Exception) -> AgentAPIError | None:
    """Read structured Host diagnostics or one bounded, text-only relay frame."""
    if isinstance(exc, AgentAPIException) and exc.error.code.startswith("box.export."):
        return exc.error
    text = str(exc)
    if len(text) > 16384 or not (frame := _EXPORT_FRAME.fullmatch(text)):
        return None
    try:
        data = json.loads(frame[1])
    except (ValueError, RecursionError):
        return None
    try:
        error = AgentAPIError.model_validate(data)
    except ValueError:
        # An explicit invalid receipt still forbids replay if its details were lost.
        return (
            invalid_box_selection()
            if data.get("code") == "box.export.invalid_response"
            else None
        )
    return error if error.code.startswith("box.export.") else None


def box_export_frame(error: AgentAPIError) -> str:
    """Keep limits and retained-file details across text-only tool boundaries."""
    return EXPORT_ERROR_PREFIX + error.model_dump_json()


class BoxStatus(pydantic.BaseModel):
    available: bool
    enabled: bool
    limit: int | None = None
    used: int | None = None
    remaining: int | None = None
    required_reuse_key: str | None = None
    reason: str | None = None


class BoxSession(pydantic.BaseModel):
    id: str
    status: str


class BoxBinding(pydantic.BaseModel):
    box_id: str
    outbox: str


class RunBoxFiles(pydantic.BaseModel):
    """Host-issued destinations for a single turn, not evidence of file existence."""

    run_id: str
    outbox: str
    inputs: dict[str, str]
    _binding: BoxBinding | None = pydantic.PrivateAttr(default=None)
    _lock: asyncio.Lock = pydantic.PrivateAttr(default_factory=asyncio.Lock)

    async def open(self, ctx, reuse_key) -> BoxBinding:
        """Share a verified binding. The Runner still owns its reuse-key policy."""
        if self.run_id != ctx.run_id or not ctx.context.available_apis.box:
            raise PermissionError("Box files are not available to this run")
        async with self._lock:
            if self._binding is None:
                status = await ctx.api.get_box_status()
                if not status.available:
                    raise RuntimeError(status.reason or "Box is unavailable")
                binding = await ctx.open_box(
                    status.required_reuse_key or reuse_key(), {"run_files": True}
                )
                if binding.outbox != self.outbox or not binding.box_id:
                    raise ValueError("The Box binding does not match the run file plan")
                self._binding = binding
            return self._binding


class BoxFile(pydantic.BaseModel):
    id: str
    name: str
    type: str
    size: int
    path: str | None = None
    warning: str | None = None
    artifact_id: str | None = None
    mime_type: str | None = None
    digest: str | None = None
    lifecycle: str | None = None
    expires_at: str | None = None


class BoxAcquireRequest(pydantic.BaseModel):
    reuse_key: str = pydantic.Field(min_length=1, max_length=1024)
    options: dict[str, Any] = pydantic.Field(default_factory=dict)
    model_config = pydantic.ConfigDict(extra="forbid")
