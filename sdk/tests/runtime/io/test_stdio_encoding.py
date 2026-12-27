import asyncio
import gc
import json
import os
from pathlib import Path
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


@pytest.mark.parametrize(("stopping", "level"), [(True, "INFO"), (False, "ERROR")])
async def test_stdio_reader_failure_during_shutdown_preserves_log_contract(
    caplog,
    stopping,
    level,
):
    class FailingReader:
        async def readline(self) -> bytes:
            raise ConnectionError("pipe closed")

    conn = StdioConnection(FailingReader(), None)
    conn.expecting_eof = stopping
    with caplog.at_level("INFO"), pytest.raises(ConnectionClosedError):
        await conn.receive()

    assert caplog.records[-1].levelname == level


@pytest.mark.skipif(os.name == "nt", reason="asyncio stdio pipes are unsupported")
async def test_real_stdio_shutdown_marks_plugin_reader_before_host_close():
    source_root = Path(__file__).parents[3] / "src"
    plugin_code = """
import asyncio
import logging

from langbot_plugin.cli.run.handler import PluginRuntimeHandler
from langbot_plugin.runtime.io.controllers.stdio.server import StdioServerController


async def main():
    logging.basicConfig(level=logging.INFO)

    async def initialize(_settings):
        return None

    async def serve(connection):
        await PluginRuntimeHandler(connection, initialize).run()

    await StdioServerController().run(serve)


asyncio.run(main())
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(source_root)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        plugin_code,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    connection = StdioConnection(
        process.stdout,
        process.stdin,
        process=process,
        reserve_first_message_decode=True,
        reserve_first_message_send=True,
    )

    await connection.send(
        json.dumps(
            {
                "seq_id": 1,
                "action": "shutdown",
                "data": {},
            }
        )
    )
    response = json.loads(await connection.receive())
    assert response["code"] == 0

    await connection.close()
    stderr = await asyncio.wait_for(process.stderr.read(), timeout=5)
    await asyncio.wait_for(process.wait(), timeout=5)

    assert b"Stdio peer closed during shutdown" in stderr
    assert b"ERROR" not in stderr


@pytest.mark.skipif(os.name == "nt", reason="asyncio stdio pipes are unsupported")
async def test_real_stdio_unexpected_process_exit_remains_error(caplog):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "raise SystemExit(7)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    connection = StdioConnection(process.stdout, process.stdin, process=process)

    with caplog.at_level("INFO"):
        with pytest.raises(ConnectionClosedError):
            await connection.receive()

    await asyncio.wait_for(process.wait(), timeout=5)
    assert process.returncode == 7
    assert any(record.levelname == "ERROR" for record in caplog.records)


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


def test_windows_worker_environment_keeps_the_user_folders(monkeypatch):
    user_folders = {
        "APPDATA": r"C:\Users\alice\AppData\Roaming",
        "HOMEDRIVE": "C:",
        "HOMEPATH": r"\Users\alice",
        "LOCALAPPDATA": r"C:\Users\alice\AppData\Local",
        "TEMP": r"C:\Users\alice\AppData\Local\Temp",
        "TMP": r"C:\Users\alice\AppData\Local\Temp",
        "USERPROFILE": r"C:\Users\alice",
    }
    for name, value in user_folders.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LANGBOT_TEST_SECRET", "must not leak")
    env = PluginWorkerLauncher(platform="win32")._windows_worker_environment()
    assert user_folders.items() <= env.items()
    assert "LANGBOT_TEST_SECRET" not in env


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
