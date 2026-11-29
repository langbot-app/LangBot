import asyncio
import gc
import json
import os
import subprocess
import sys

import pytest

from langbot_plugin.runtime.io.connections.stdio import StdioConnection
from langbot_plugin.entities.io.errors import ConnectionClosedError
from langbot_plugin.runtime.plugin.worker_launcher import (
    PluginWorkerLauncher,
    PluginWorkerProcessController,
)


@pytest.mark.parametrize(
    "noise", ["发起者ID".encode("gbk"), b"{broken}", b"ordinary log", b"[]"]
)
@pytest.mark.parametrize("chunked", [False, True])
async def test_stdio_discards_noise_and_keeps_next_message(noise, chunked, caplog):
    reader = asyncio.StreamReader()
    message = '{"code": 0}'
    if chunked:
        reader.feed_data(
            json.dumps({"type": "chunk_start", "total_size": len(message)}).encode()
            + b"\n"
        )
    reader.feed_data(noise + b"\n")
    if chunked:
        reader.feed_data(
            json.dumps({"type": "chunk_data", "offset": 0, "data": message}).encode()
            + b"\n"
        )
        reader.feed_data(b'{"type": "chunk_end"}\n')
    else:
        reader.feed_data(message.encode() + b"\n")
    reader.feed_eof()
    assert await StdioConnection(reader, None).receive() == message
    assert "Skipping" in caplog.text


@pytest.mark.parametrize(("stopping", "level"), [(True, "INFO"), (False, "ERROR")])
async def test_stdio_eof_during_shutdown(caplog, stopping, level):
    reader = asyncio.StreamReader()
    reader.feed_eof()
    conn = StdioConnection(reader, None)
    conn.expecting_eof = stopping
    with caplog.at_level("INFO"), pytest.raises(ConnectionClosedError):
        await conn.receive()
    assert caplog.records[-1].levelname == level


def test_windows_worker_environment_prints_unicode(monkeypatch):
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.setenv("PYTHONIOENCODING", "gbk")
    env = PluginWorkerLauncher(platform="win32")._windows_worker_environment()
    result = subprocess.run(
        [sys.executable, "-c", "print('\\u2717 \\U0001f60e \\u4e2d\\u6587')"],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode("utf-8").strip() == "✗ 😎 中文"


async def test_websocket_worker_stdout_uses_stderr(capfd, tmp_path):
    controller = PluginWorkerProcessController(
        command=sys.executable,
        args=["-c", "print('worker diagnostic')"],
        env=os.environ.copy(),
        working_dir=str(tmp_path),
    )
    await controller.run(None)
    out, err = capfd.readouterr()
    assert out == ""
    assert "worker diagnostic" in err


async def test_stdio_process_exit_consumes_racing_readline_error():
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))

    class FailingReader:
        async def readline(self) -> bytes:
            raise ValueError("stream corrupted during exit")

    class ExitedProcess:
        async def wait(self) -> int:
            return 0

    conn = StdioConnection(FailingReader(), None, process=ExitedProcess())
    conn.expecting_eof = True
    try:
        with pytest.raises(ConnectionClosedError, match="Connection closed"):
            await conn.receive()
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)

    assert loop_errors == []
