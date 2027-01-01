"""Deliver explicitly selected files from the current local Runner invocation."""

from __future__ import annotations

import contextlib
import json
import logging
import mimetypes
import ntpath
import os
import stat
import tempfile
from pathlib import Path, PureWindowsPath

import pydantic
from langbot_plugin.api.agent_tools.decorators import agent_tool
from langbot_plugin.api.agent_tools.external_tools import AgentRunExternalTools
from langbot_plugin.api.agent_tools.output_delivery import (
    MAX_FILE_BYTES,
    OutputSource,
    RunOutputDelivery,
)
from langbot_plugin.runtime import bounded_executor

logger = logging.getLogger(__name__)


class DeliverFileArgs(pydantic.BaseModel):
    filename: str = pydantic.Field(
        min_length=1,
        max_length=255,
        description="A file name directly in this run's output directory",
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
    handle = create(
        str(path),
        file_list_directory,
        share_read_write,
        None,
        3,
        0x02000000 | 0x00200000,
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = path.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise OSError(
                "Output directory contains a Windows reparse point or non-directory"
            )
        yield
    finally:
        close(handle)


def _discard_staging(path, identity):
    from langbot_plugin.box.file_io import (
        clear_workspace_directory,
        remove_owned_workspace,
    )

    try:
        clear_workspace_directory(str(path), identity.st_dev, identity.st_ino)
        remove_owned_workspace(
            (str(path), identity.st_dev, identity.st_ino), empty_only=True
        )
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        logger.warning(
            "Could not remove this run's output directory: %s", type(exc).__name__
        )


class LocalOutputs(OutputSource):
    def __init__(self, path, directory_fd):
        super().__init__()
        self.path = path
        self.directory_fd = directory_fd

    @classmethod
    @contextlib.contextmanager
    def open(cls, workspace):
        # One child directly below the workspace, without any shared staging prefix directory.
        workspace = Path(workspace).resolve(strict=True)
        with contextlib.ExitStack() as stack:
            path = Path(tempfile.mkdtemp(prefix=".langbot-output-", dir=workspace))
            identity = path.stat(follow_symlinks=False)
            stack.callback(_discard_staging, path, identity)
            directory_fd = None
            if os.name == "nt":
                # Pin the entire resolved ancestry against rename/reparse substitution.
                for parent in (*reversed(path.parents), path):
                    stack.enter_context(_pin_windows_directory(parent))
                if not os.path.samestat(identity, path.lstat()):
                    raise OSError("Output directory changed during creation")
            else:
                directory_fd = os.open(
                    path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                )
                stack.callback(os.close, directory_fd)
                if not os.path.samestat(identity, os.fstat(directory_fd)):
                    raise OSError("Output directory changed during creation")
            output = cls(path, directory_fd)
            try:
                yield output
            finally:
                output._delivery.closed = True

    @classmethod
    @contextlib.asynccontextmanager
    async def for_run(cls, ctx, workspace, *, enabled=True):
        """Prepare local delivery for one authorized run and drain admitted reads before teardown."""
        publish = RunOutputDelivery.private_publication(ctx)
        if not enabled or not (RunOutputDelivery.available(ctx) or publish):
            yield None
            return
        with contextlib.ExitStack() as cleanup:
            try:
                outputs = cleanup.enter_context(cls.open(workspace))
            except OSError:
                logger.warning(
                    "Local output directory unavailable; continuing without file delivery"
                )
                yield None
                return
            outputs._delivery.publish = publish
            try:
                yield outputs
            finally:
                outputs._delivery.closed = True
                async with outputs._delivery.lock:
                    pass

    def instructions(self):
        if self.publish:
            return (
                "There is no chat reply. To publish a requested file to the authorized caller, "
                "write it directly in the output directory and select its filename with "
                "deliver_output_file. Only selected files are published on successful completion.\n"
                f"LangBot output directory: {json.dumps(str(self.path), ensure_ascii=False)}"
            )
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
            raise ValueError(
                "Select a single regular filename in this run's output directory"
            )
        expected = None
        if self.directory_fd is None:
            path = self.path / filename
            expected = path.lstat()
            if (
                not stat.S_ISREG(expected.st_mode)
                or expected.st_nlink != 1
                or getattr(expected, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError("Only a regular file with one link can be delivered")
            fd = os.open(path, os.O_RDONLY | os.O_BINARY)
        else:
            fd = os.open(
                filename,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=self.directory_fd,
            )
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
        async with self._delivery.lock:
            if self._delivery.closed:
                raise ValueError("File selection has ended")
            content = await bounded_executor.run_blocking_atomic(self._read, filename)
            if self._delivery.closed:
                raise ValueError("File selection has ended")
            # Python 3.12 and Windows can lack an XLSX entry or inherit a different Office association.
            mime_type = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                if filename.lower().endswith(".xlsx")
                else mimetypes.guess_type(filename)[0] or "application/octet-stream"
            )
            return await self._delivery._register_bytes(
                api, run_id, "local:" + filename, filename, mime_type, content
            )


class LocalOutputToolsMixin:
    """Add the per-run file selection tool to a Runner's existing MCP tools."""

    outputs: LocalOutputs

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


class LocalOutputTools(LocalOutputToolsMixin, AgentRunExternalTools):
    def __init__(self, api, ctx, outputs):
        self.outputs = outputs
        super().__init__(api, ctx)
