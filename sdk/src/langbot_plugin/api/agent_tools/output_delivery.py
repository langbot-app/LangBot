"""Register current-run files and deliver their handles on successful completion."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from typing import NamedTuple

from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.runner import AgentAPIException, RunnerResult


MAX_FILE_BYTES = 10 * 1024 * 1024


class _RegisteredFile(NamedTuple):
    name: str
    mime_type: str
    digest: str
    size: int
    file_id: str


class RunOutputDelivery:
    def __init__(self):
        self.registered: dict[str, _RegisteredFile] = {}
        self.failed_names: set[str] = set()
        self.closed = False
        # Publication requires a Runner-specific opt-in and explicit file selection.
        self.publish = False
        self.lock = asyncio.Lock()
        self.error_prefix: str | None = None

    @staticmethod
    def private_publication(ctx):
        capabilities = getattr(getattr(ctx, "context", None), "available_apis", None)
        return (
            getattr(capabilities, "run_outputs", False)
            and getattr(capabilities, "output_reply", None) is False
            and getattr(capabilities, "output_commit", False) is True
        )

    @staticmethod
    def available(ctx):
        capabilities = getattr(getattr(ctx, "context", None), "available_apis", None)
        if (
            not getattr(capabilities, "run_outputs", False)
            or getattr(capabilities, "output_reply", None) is False
        ):
            return False
        return ctx.delivery.automatic_reply or bool(
            ctx.delivery.reply_target
            and any(
                tool.tool_name == "event_reply"
                and (not tool.operations or "call" in tool.operations)
                for tool in ctx.resources.tools
            )
        )

    async def _register_bytes(self, api, run_id, source, filename, mime_type, content):
        """The caller holds the run lock for the read and registration."""
        if self.closed:
            raise ValueError("File selection has ended")
        if not isinstance(content, bytes) or len(content) > MAX_FILE_BYTES:
            raise ValueError("Output files must be bytes within 10 MiB")
        digest = hashlib.sha256(content).hexdigest()
        previous = self.registered.get(source)
        if previous:
            if (previous.name, previous.mime_type, previous.digest) != (
                filename,
                mime_type,
                digest,
            ):
                raise ValueError("The selected file changed after registration")
            self.failed_names.discard(source)
            return previous.file_id
        if (
            len(self.registered) >= 100
            or sum(item.size for item in self.registered.values()) + len(content)
            > 50 * 1024 * 1024
        ):
            raise ValueError("Run output limit reached (100 files or 50 MiB)")
        upload_id = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"langbot:output:{run_id}:{source}")
        )
        # A callback can be cancelled without cancelling the provider run.
        # Keep the selection incomplete until this exact source has a receipt.
        self.failed_names.add(source)
        file = await api.register_run_output(
            filename, content, mime_type=mime_type, upload_id=upload_id
        )
        self.registered[source] = _RegisteredFile(
            filename, mime_type, digest, len(content), file.id
        )
        self.failed_names.discard(source)
        return file.id

    async def seal(self):
        """Finish an admitted registration and prevent further file selection."""
        async with self.lock:
            self.closed = True

    @property
    def file_ids(self):
        return [item.file_id for item in self.registered.values()]

    async def finish(self, ctx, events, *, error_prefix=None):
        pending = []
        stream_text: list[str] = []
        async for event in events:
            kind = event.type
            # Several Runners record their upstream session immediately after the final message.
            # Keep those frames ordered while waiting for successful completion to attach the handles.
            if pending and kind == "state.updated":
                pending.append(event)
                continue
            if pending and kind != "run.completed":
                # An unsuccessful run must not release an already buffered
                # success message. State frames retain their previous order.
                start = 1 if kind in ("run.failed", "run.cancelled") else 0
                for frame in pending[start:]:
                    yield frame
                pending.clear()
            if kind == "message.completed":
                stream_text.clear()
            if kind == "message.delta" and ctx.delivery.automatic_reply:
                chunk = event.data.get("chunk") or {}
                content = chunk.get("content")
                if chunk.get("all_content"):
                    stream_text = [chunk["all_content"]]
                elif isinstance(content, str):
                    stream_text.append(content)
                elif isinstance(content, list):
                    stream_text.extend(
                        item["text"]
                        for item in content
                        if item.get("type") == "text" and item.get("text")
                    )
            if (
                kind == "message.completed"
                and (self.registered or self.failed_names)
                and not self.publish
                and ctx.delivery.automatic_reply
            ):
                if event.data.get("file_ids"):
                    raise ValueError("Do not mix automatic and explicit file delivery")
                pending.append(event)
                continue
            if kind == "run.completed":
                # A provider can attach after the first streamed delta.
                error_prefix = error_prefix or self.error_prefix or "runner"
                await self.seal()
                if self.failed_names:
                    for frame in pending[1:]:
                        yield frame
                    yield RunnerResult.run_failed(
                        ctx.run_id,
                        error="A selected output file could not be registered.",
                        code=f"{error_prefix}.output_registration_failed",
                        retryable=False,
                        usage=event.usage,
                    )
                    return
                ids = self.file_ids
                if ids and self.publish:
                    # A lost acknowledgement must never cause a second publication
                    # or an unintended reply to a different destination.
                    try:
                        if not self.private_publication(ctx):
                            raise PermissionError("Output publication unavailable")
                        committed = await ctx.commit_run_files(ids)
                        if len(committed) != len(ids) or {
                            f.id for f in committed
                        } != set(ids):
                            raise ValueError("Incomplete publication receipt")
                    except Exception:
                        yield RunnerResult.run_failed(
                            ctx.run_id,
                            error="Output publication was not confirmed. Check the run receipt.",
                            code=f"{error_prefix}.output_publication_unconfirmed",
                            retryable=False,
                            usage=event.usage,
                        )
                        return
                elif ids and ctx.delivery.automatic_reply:
                    if pending:
                        pending[0] = pending[0].model_copy(
                            update={"data": {**pending[0].data, "file_ids": ids}}
                        )
                        for frame in pending:
                            yield frame
                        pending.clear()
                    else:
                        # Simple Runners can put their entire message on run.completed.
                        # Move it to the attachment frame so the Host receives it once.
                        terminal = dict(event.data)
                        message = terminal.pop("message", None)
                        event = event.model_copy(update={"data": terminal})
                        yield RunnerResult.message_completed(
                            ctx.run_id,
                            Message.model_validate(message)
                            if message is not None
                            else Message(
                                role="assistant", content="".join(stream_text)
                            ),
                            file_ids=ids,
                            sequence=event.sequence,
                        )
                        if event.sequence is not None:
                            event = event.model_copy(
                                update={"sequence": event.sequence + 1}
                            )
                elif ids:
                    # The reply may already have reached the platform if the acknowledgement is lost.
                    try:
                        await ctx.reply_files(ids)
                    except Exception as exc:
                        denied = (
                            isinstance(exc, AgentAPIException)
                            and exc.error.code == "file_delivery_denied"
                        )
                        yield RunnerResult.run_failed(
                            ctx.run_id,
                            error=(
                                "The Host denied file delivery."
                                if denied
                                else "Output registered, but file reply was not confirmed."
                            ),
                            code=(
                                f"{error_prefix}.output_delivery_denied"
                                if denied
                                else f"{error_prefix}.output_delivery_unconfirmed"
                            ),
                            retryable=False,
                            usage=event.usage,
                        )
                        return
            if kind in ("run.failed", "run.cancelled"):
                await self.seal()
            yield event
            if kind in ("run.completed", "run.failed", "run.cancelled"):
                return


class OutputSource:
    """Adapt a producer to the invocation's selection. Standalone SDK callers can still finish manually."""

    available = staticmethod(RunOutputDelivery.available)
    private_publication = staticmethod(RunOutputDelivery.private_publication)

    def __init__(self):
        self._delivery = RunOutputDelivery()

    @property
    def registered(self):
        return self._delivery.registered

    @property
    def file_ids(self):
        return self._delivery.file_ids

    @property
    def publish(self):
        return self._delivery.publish

    async def seal(self) -> bool:
        """Wait for callbacks already registering bytes before reporting a file-only result."""
        await self._delivery.seal()
        return bool(self.registered)

    def finish(self, ctx, events, *, error_prefix="runner"):
        if self._delivery.error_prefix is not None:
            raise RuntimeError("Runner.invoke owns delivery for this file selection")
        return self._delivery.finish(ctx, events, error_prefix=error_prefix)
