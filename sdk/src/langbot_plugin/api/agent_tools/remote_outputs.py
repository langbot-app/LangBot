"""Return files identified by the configured upstream service for this invocation."""

from __future__ import annotations

import base64
import binascii
from pathlib import PureWindowsPath
from typing import AsyncIterator, NamedTuple

import httpx
import pydantic

from langbot_plugin.api.agent_tools.decorators import agent_tool
from langbot_plugin.api.agent_tools.external_tools import AgentRunExternalTools
from langbot_plugin.api.entities.builtin.runner.input import (
    MAX_INPUT_BATCH_BYTES,
    MAX_INPUT_BATCH_FILES,
)

from langbot_plugin.api.agent_tools.output_delivery import (
    MAX_FILE_BYTES,
    OutputSource,
    RunOutputDelivery,
)


class RemoteInput(NamedTuple):
    ref: str
    name: str
    mime_type: str
    content: bytes


async def _read_remote_inputs(
    ctx, items, remaining, *, fallback_name="attachment", fallback_mime=None
) -> list[RemoteInput]:
    """Read one authorized window, checking returned refs and size before upload."""
    refs = [item.ref for item in items]
    if len(items) > 1:
        data = await ctx.api.read_input_attachments(refs)
    else:
        data = [await ctx.read_input_attachment(items[0])]
    window = []
    for ref, item, raw in zip(refs, items, data, strict=True):
        if raw is None or raw.ref != ref:
            raise ValueError("The Host could not supply the requested input attachment")
        if len(raw.data) > min(MAX_FILE_BYTES, remaining):
            raise ValueError("Remote input exceeds the file or run byte limit")
        name = PureWindowsPath(raw.name or item.name or fallback_name).name
        if (
            not name
            or name in (".", "..")
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
        ):
            raise ValueError("Invalid input attachment filename")
        mime_type = (
            raw.mime_type
            or fallback_mime
            or item.mime_type
            or "application/octet-stream"
        )
        if any(ord(c) < 32 or ord(c) == 127 for c in mime_type):
            raise ValueError("Invalid input attachment media type")
        remaining -= len(raw.data)
        window.append(RemoteInput(ref, name, mime_type, raw.data))
    return window


async def iter_remote_inputs(
    ctx, *, attachments=None, batch: bool = False
) -> AsyncIterator[RemoteInput]:
    """Read Host-authorized refs on demand. Never follow caller-provided URLs or paths.

    Only opt into batch mode when consuming all selected files together. Each
    window is one delivery and is charged even if iteration stops partway.
    Unknown sizes, large files and older Hosts retain single reads.
    """
    caps = getattr(getattr(ctx, "context", None), "available_apis", None)
    if not getattr(caps, "input_attachments", False):
        return
    files = {item.ref: item for item in ctx.input.attachments if item.ref}
    if attachments is not None:
        selected = {item.ref for item in attachments}
        files = {ref: item for ref, item in files.items() if ref in selected}
    if len(files) > MAX_INPUT_BATCH_FILES:
        raise ValueError("Remote input limit reached (20 files)")
    pending = list(files)
    remaining = 50 * 1024 * 1024
    while pending:
        item = files[pending[0]]
        if item.size is not None and item.size > min(MAX_FILE_BYTES, remaining):
            raise ValueError("Remote input exceeds the file or run byte limit")
        refs = []
        if batch and getattr(
            ctx.context.available_apis, "input_attachment_batches", False
        ):
            budget = min(MAX_INPUT_BATCH_BYTES, remaining)
            for ref in pending:
                size = files[ref].size
                if size is None or not 0 < size <= budget:
                    break
                refs.append(ref)
                budget -= size
        refs = refs or pending[:1]
        window = await _read_remote_inputs(ctx, [files[ref] for ref in refs], remaining)
        for entry in window:
            remaining -= len(entry.content)
            yield entry
        del pending[: len(refs)]


async def read_output_bytes(response: httpx.Response) -> bytes:
    """Read an already-open, bounded upstream file response; this helper never follows a URL."""
    if not response.is_success:
        # Signed download URLs may contain credentials; keep them out of error messages.
        raise ValueError(f"Upstream file download returned HTTP {response.status_code}")
    if (
        response.headers.get("content-encoding", "identity").strip().lower()
        != "identity"
    ):
        raise ValueError("Upstream file response must use identity transfer encoding")
    length = response.headers.get("content-length")
    if length is not None and int(length) > MAX_FILE_BYTES:
        raise ValueError("Output file exceeds 10 MiB")
    content = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
        if len(content) + len(chunk) > MAX_FILE_BYTES:
            raise ValueError("Output file exceeds 10 MiB")
        content.extend(chunk)
    return bytes(content)


class RemoteOutputs(OutputSource):
    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.publication_names: frozenset[str] = frozenset()

    @classmethod
    def for_run(cls, ctx, *, enabled=True, publication_names=()):
        """Keep chat delivery unchanged. Private runs require explicitly selected names."""
        if not enabled:
            return None
        if RunOutputDelivery.available(ctx):
            return cls(ctx)
        if not publication_names or not RunOutputDelivery.private_publication(ctx):
            return None
        if isinstance(publication_names, str):
            raise ValueError("Expected a collection of output names")
        names = frozenset(publication_names)
        if not names or not all(
            isinstance(name, str) and name.strip() for name in names
        ):
            raise ValueError("Expected non-empty output names")
        result = cls(ctx)
        result._delivery.publish = True
        result.publication_names = names
        return result

    async def add(
        self, filename: str, content: bytes, *, mime_type: str, source_id: str
    ) -> str:
        """Add bytes from a structured output record, identified by its upstream ID in this run."""
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("A stable upstream output ID is required")
        async with self._delivery.lock:
            if self.publish:
                if filename not in self.publication_names:
                    raise ValueError("Output not selected for publication")
                if any(
                    item.name == filename and key != "remote:" + source_id
                    for key, item in self.registered.items()
                ):
                    raise ValueError("Ambiguous output filename")
            return await self._delivery._register_bytes(
                self.ctx.api,
                self.ctx.run_id,
                "remote:" + source_id,
                filename,
                mime_type,
                content,
            )


# The existing vendor MCP gateways accept at most 1 MiB of JSON per request.
# Reserve space for base64 expansion, the tool envelope and the run token.
MAX_GATEWAY_FILE_BYTES = 512 * 1024


class _OutputBytesArgs(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", hide_input_in_errors=True)
    filename: str = pydantic.Field(min_length=1, max_length=255)
    mime_type: str = pydantic.Field(min_length=1, max_length=255)
    upload_id: str = pydantic.Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$"
    )
    content_base64: str = pydantic.Field(
        max_length=4 * ((MAX_GATEWAY_FILE_BYTES + 2) // 3)
    )


class RemoteOutputTools(AgentRunExternalTools):
    """Allow a connected workflow to submit an explicit file without a provider download endpoint."""

    def __init__(self, api, ctx, outputs):
        self.outputs = outputs
        super().__init__(api, ctx)

    def _available_tool_names(self):
        names = super()._available_tool_names()
        if self.outputs is not None:
            names.add("deliver_output_bytes")
        return names

    @agent_tool(
        name="deliver_output_bytes",
        description="Submit one generated result file (up to 512 KiB) for delivery when this run completes. Pass its bytes in base64 and reuse the upload ID when retrying.",
        args_model=_OutputBytesArgs,
    )
    async def deliver_output_bytes(self, args):
        if self.outputs is None or self.outputs.ctx is not self.ctx:
            raise ValueError("File delivery is unavailable for this run")
        try:
            data = base64.b64decode(args.content_base64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Output content must be valid base64") from exc
        if len(data) > MAX_GATEWAY_FILE_BYTES:
            raise ValueError("Gateway file exceeds 512 KiB")
        await self.outputs.add(
            args.filename,
            data,
            mime_type=args.mime_type,
            source_id="gateway:" + args.upload_id,
        )
        return {"selected": args.filename}
