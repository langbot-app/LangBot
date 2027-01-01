"""Invocation-scoped file exchange for Runner authors."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langbot_plugin.api.agent_tools.output_delivery import (
    OutputSource,
    RunOutputDelivery,
)
from langbot_plugin.api.agent_tools.remote_outputs import (
    RemoteInput,
    RemoteOutputs,
    iter_remote_inputs,
)
from langbot_plugin.api.entities.builtin.runner.context import RunnerContext


class RunnerFiles:
    """Only explicitly added files are returned. The Host determines the destination."""

    def __init__(self, ctx: RunnerContext):
        self._ctx = ctx
        self._outputs = RunOutputDelivery()
        self._outputs.publish = self._outputs.private_publication(ctx)

    def _bind(self, source: OutputSource, error_prefix: str) -> None:
        """One receipt registry, even if execution has already started streaming."""
        self._require_active()
        if (
            not source.publish
            and self._ctx.context.available_apis.output_reply is not True
        ):
            raise PermissionError("File replies are not available for this run")
        if source.publish != self._outputs.publish:
            raise PermissionError("Output destination changed during the invocation")
        source._delivery = self._outputs
        self._outputs.error_prefix = error_prefix

    def _close(self) -> None:
        # An upstream exception or early consumer exit can bypass the terminal
        # event. A retained adapter must never use the next invocation's API.
        self._outputs.closed = True

    def _require_active(self) -> None:
        if self._ctx._files is not self or self._outputs.closed:
            raise RuntimeError("File access for this invocation has ended")

    async def inputs(self) -> AsyncIterator[RemoteInput]:
        """Yield authorized attachments in order. Stop and report any failed read."""
        self._require_active()
        ctx = self._ctx
        if ctx.input.attachments and not ctx.context.available_apis.input_attachments:
            raise PermissionError("Attachment reading is not available for this run")
        if any(not item.ref for item in ctx.input.attachments):
            raise ValueError("Missing input attachment reference")
        async for item in iter_remote_inputs(ctx):
            self._require_active()
            yield item
            self._require_active()

    async def add(
        self,
        filename: str,
        content: bytes,
        *,
        mime_type: str = "application/octet-stream",
        source_id: str | None = None,
    ) -> None:
        """Select a final result by name, or by a stable producer ID for same-name files.

        The invocation delivers the selection once on success. Private runs only
        publish to the authorized caller. Do not also send these files manually.
        """
        self._require_active()
        ctx = self._ctx
        outputs = self._outputs
        if outputs.publish:
            if not outputs.private_publication(ctx):
                raise PermissionError("File publication is not available for this run")
        elif (
            ctx.context.available_apis.output_reply is not True
            or not outputs.available(ctx)
        ):
            raise PermissionError("File replies are not available for this run")
        if source_id is not None and (
            not isinstance(source_id, str) or not source_id.strip()
        ):
            raise ValueError("Expected a non-empty source ID")
        source = "name:" + filename if source_id is None else "id:" + source_id
        async with outputs.lock:
            self._require_active()
            # Explicit selections include local validation failures. Provider
            # adapters may reject a conflicting record and keep the original.
            outputs.failed_names.add(source)
            await outputs._register_bytes(
                ctx.api, ctx.run_id, source, filename, mime_type, content
            )

    async def _finish(self, first, rest):
        """Take over the result stream once a Runner uses the file API."""

        async def events():
            yield first
            async for event in rest:
                yield event

        async for frame in self._outputs.finish(self._ctx, events()):
            yield frame


def remote_outputs(
    ctx: RunnerContext, *, enabled=True, publication_names=(), error_prefix="runner"
) -> RemoteOutputs | None:
    """Select authenticated provider results. Private runs require an explicit filename allowlist."""
    source = RemoteOutputs.for_run(
        ctx, enabled=enabled, publication_names=publication_names
    )
    if source is not None:
        ctx.files._bind(source, error_prefix)
    return source


@asynccontextmanager
async def local_outputs(
    ctx: RunnerContext, workspace, *, enabled=True, error_prefix="runner"
):
    """Stage only selected local files. Close the directory before Runner.invoke delivers their handles."""
    from langbot_plugin.api.agent_tools.local_outputs import LocalOutputs

    async with LocalOutputs.for_run(ctx, workspace, enabled=enabled) as source:
        if source is not None:
            ctx.files._bind(source, error_prefix)
        yield source
