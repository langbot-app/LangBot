"""Deliver explicitly selected files from the current local Codex run."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import mimetypes
import ntpath
import os
import shutil
import stat
import tempfile
import uuid
from pathlib import Path, PureWindowsPath

import pydantic
from langbot_plugin.api.agent_tools.decorators import agent_tool
from langbot_plugin.api.agent_tools.external_tools import AgentRunExternalTools
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.runner import RunnerResult
from langbot_plugin.runtime import bounded_executor

logger = logging.getLogger(__name__)
MAX_FILE_BYTES = 10 * 1024 * 1024


class DeliverFileArgs(pydantic.BaseModel):
    filename: str = pydantic.Field(
        min_length=1, max_length=255, description="A file name directly in this run's output directory"
    )
    model_config = pydantic.ConfigDict(extra="forbid")


@contextlib.contextmanager
def _pin_windows_directory(path):
    # No FILE_SHARE_DELETE: keep this directory at its name while the SDK reads.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    # FILE_LIST_DIRECTORY opts into share-access checks. Reading attributes alone
    # does not prevent a later rename, even when FILE_SHARE_DELETE is omitted.
    file_list_directory = 0x0001
    share_read_write = 0x0003
    handle = create(str(path), file_list_directory, share_read_write, None, 3, 0x02000000 | 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("Output directory contains a Windows reparse point or non-directory")
        yield
    finally:
        close(handle)


def _clear_staging(path, identity, directory_fd):
    """Empty only the directory we opened, even if its public path was replaced."""
    try:
        if not os.path.samestat(identity, os.stat(path, follow_symlinks=False)):
            return
        with os.scandir(directory_fd if directory_fd is not None else path) as entries:
            for entry in entries:
                name = entry.name if directory_fd is not None else entry.path
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(name, dir_fd=directory_fd)
                else:
                    os.unlink(name, dir_fd=directory_fd)
    except (OSError, ValueError) as exc:
        logger.warning("Could not empty this run's output directory: %s", type(exc).__name__)


def _remove_empty_staging(path, identity):
    try:
        if os.path.samestat(identity, os.stat(path, follow_symlinks=False)):
            path.rmdir()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not remove this run's output directory: %s", type(exc).__name__)


class LocalOutputs:
    def __init__(self, path, directory_fd):
        self.path = path
        self.directory_fd = directory_fd
        self.registered = {}
        self.failed_names = set()
        self.closed = False
        self.lock = asyncio.Lock()

    @staticmethod
    def available(ctx):
        capabilities = getattr(getattr(ctx, "context", None), "available_apis", None)
        if not getattr(capabilities, "run_outputs", False):
            return False
        return ctx.delivery.automatic_reply or bool(
            ctx.delivery.reply_target
            and any(
                tool.tool_name == "event_reply" and (not tool.operations or "call" in tool.operations)
                for tool in ctx.resources.tools
            )
        )

    @classmethod
    @contextlib.contextmanager
    def open(cls, workspace):
        # One child directly below the workspace, without any shared staging prefix directory.
        workspace = Path(workspace).resolve(strict=True)
        with contextlib.ExitStack() as stack:
            path = Path(tempfile.mkdtemp(prefix=".langbot-output-", dir=workspace))
            identity = path.stat(follow_symlinks=False)
            stack.callback(_remove_empty_staging, path, identity)
            directory_fd = None
            if os.name == "nt":
                # Pin the entire resolved ancestry against rename/reparse substitution.
                for parent in (*reversed(path.parents), path):
                    stack.enter_context(_pin_windows_directory(parent))
                if not os.path.samestat(identity, path.lstat()):
                    raise OSError("Output directory changed during creation")
            else:
                directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, directory_fd)
                if not os.path.samestat(identity, os.fstat(directory_fd)):
                    raise OSError("Output directory changed during creation")
            stack.callback(_clear_staging, path, identity, directory_fd)
            output = cls(path, directory_fd)
            try:
                yield output
            finally:
                output.closed = True

    def instructions(self):
        return (
            "To send a file back to this conversation, write it directly in the output directory below "
            "and call the LangBot deliver_output_file tool with the filename. Select only requested files. "
            "Registration is temporary; delivery happens after successful completion.\n"
            f"LangBot output directory: {json.dumps(str(self.path), ensure_ascii=False)}"
        )

    def _read(self, filename):
        if (
            not filename
            or len(filename) > 255
            or filename in {".", ".."}
            or filename.endswith((".", " "))
            or any(c in filename for c in '/\\:<>"|?*')
            or any(ord(c) < 32 or ord(c) == 127 for c in filename)
            or (
                ntpath.isreserved(filename)
                if hasattr(ntpath, "isreserved")
                else PureWindowsPath(filename).is_reserved()
            )
        ):
            raise ValueError("Select a single regular filename in this run's output directory")
        expected = None
        if self.directory_fd is None:
            path = self.path / filename
            expected = path.lstat()
            if (
                not stat.S_ISREG(expected.st_mode)
                or expected.st_nlink != 1
                or getattr(expected, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError("Only a regular file with one link can be delivered")
            fd = os.open(path, os.O_RDONLY | os.O_BINARY)
        else:
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory_fd)
        try:
            before = os.fstat(fd)
            if expected is not None and not os.path.samestat(expected, before):
                raise ValueError("Output file changed while it was being opened")
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ValueError("Only a regular file with one link can be delivered")
            if before.st_size > MAX_FILE_BYTES:
                raise ValueError("Output files cannot exceed 10 MiB")
            with os.fdopen(fd, "rb", closefd=False) as source:
                data = source.read(MAX_FILE_BYTES + 1)
            after = os.fstat(fd)
            if (
                len(data) != before.st_size
                or after.st_size != before.st_size
                or after.st_ctime_ns != before.st_ctime_ns
                or after.st_mtime_ns != before.st_mtime_ns
                or after.st_nlink != 1
            ):
                raise ValueError("Output file changed while it was being read")
            return data
        finally:
            os.close(fd)

    async def register(self, api, run_id, filename):
        async with self.lock:
            if self.closed:
                raise ValueError("File selection has ended")
            content = await bounded_executor.run_blocking_atomic(self._read, filename)
            if self.closed:
                raise ValueError("File selection has ended")
            digest = hashlib.sha256(content).hexdigest()
            previous = self.registered.get(filename)
            if previous:
                if previous[0] != digest:
                    raise ValueError("The selected file changed after registration; use a new filename")
                return previous[1]
            if (
                len(self.registered) >= 100
                or sum(item[2] for item in self.registered.values()) + len(content) > 50 * 1024 * 1024
            ):
                raise ValueError("Run output limit reached (100 files or 50 MiB)")
            # The same explicit selection retains its idempotency key if the RPC reply is lost.
            upload_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"langbot:codex:{run_id}:{digest}:{filename}"))
            # Python 3.12 and Windows can lack an XLSX entry or inherit a different Office association.
            mime_type = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                if filename.lower().endswith(".xlsx")
                else mimetypes.guess_type(filename)[0] or "application/octet-stream"
            )
            try:
                handle = await api.register_run_output(
                    filename,
                    content,
                    mime_type=mime_type,
                    upload_id=upload_id,
                )
            except Exception:
                self.failed_names.add(filename)
                raise
            self.registered[filename] = (digest, handle.id, len(content))
            self.failed_names.discard(filename)
            return handle.id

    @property
    def file_ids(self):
        return [item[1] for item in self.registered.values()]

    async def finish(self, ctx, events):
        pending_message = None
        stream_text = ""
        async for event in events:
            kind = event.type
            if pending_message is not None and kind != "run.completed":
                yield pending_message
                pending_message = None
            if kind == "message.delta":
                chunk = event.data.get("chunk") or {}
                stream_text = chunk.get("all_content") or stream_text + (chunk.get("content") or "")
            if kind == "message.completed" and self.registered and ctx.delivery.automatic_reply:
                pending_message = event
                continue
            if kind == "run.completed":
                async with self.lock:
                    self.closed = True
                if self.failed_names:
                    yield RunnerResult.run_failed(
                        ctx.run_id,
                        error="A selected output file could not be registered.",
                        code="codex.output_registration_failed",
                        retryable=False,
                    )
                    return
                ids = self.file_ids
                if ids and ctx.delivery.automatic_reply:
                    if pending_message is not None:
                        pending_message.data["file_ids"] = ids
                        yield pending_message
                    else:
                        yield RunnerResult.message_completed(
                            ctx.run_id,
                            Message(role="assistant", content=stream_text),
                            file_ids=ids,
                            sequence=event.sequence,
                        )
                        if event.sequence is not None:
                            event = event.model_copy(update={"sequence": event.sequence + 1})
                elif ids:
                    # The reply may already have reached the platform if the acknowledgement is lost.
                    try:
                        await ctx.reply_files(ids)
                    except Exception:
                        yield RunnerResult.run_failed(
                            ctx.run_id,
                            error="Output registered, but file reply was not confirmed.",
                            code="codex.output_delivery_unconfirmed",
                            retryable=False,
                        )
                        return
            yield event


class CodexLocalTools(AgentRunExternalTools):
    def __init__(self, api, ctx, outputs):
        self.outputs = outputs
        super().__init__(api, ctx)

    def _available_tool_names(self):
        return super()._available_tool_names() | {"deliver_output_file"}

    @agent_tool(
        name="deliver_output_file",
        description="Select a completed local file in the current run's output directory for delivery at completion.",
        args_model=DeliverFileArgs,
    )
    async def deliver_output_file(self, args):
        await self.outputs.register(self.api, self.ctx.run_id, args.filename)
        return {"selected": args.filename}
