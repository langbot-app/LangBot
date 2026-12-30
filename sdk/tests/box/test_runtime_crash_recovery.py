"""Kill a real lbp box after a side effect, keeping the caller and provider alive."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing, suppress
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import sys
from tempfile import TemporaryDirectory

import pytest
import websockets

from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.errors import BoxExecutionOutcomeUnknownError
from langbot_plugin.box.models import BoxSpec, E2BConnectionConfig
from langbot_plugin.box.security import BOX_CONTROL_TOKEN_HEADER, BOX_INSTANCE_HEADER
from langbot_plugin.runtime.io.connections.ws import WebSocketConnection
from langbot_plugin.runtime.io.handler import Handler

from ..helpers.fake_e2b import FakeE2B
from .test_admission import _context, _grant

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux SIGKILL and /proc"),
]
_CTX = _context()
# The journal encryption key derives from this token across both boots.
_TOKEN = secrets.token_hex(32)


@pytest.fixture
def root(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as directory:
        yield Path(directory)


async def _until(predicate):
    while not predicate():
        await asyncio.sleep(0.05)


async def _connect(proc, port, token):
    while proc.returncode is None:
        try:
            return await websockets.connect(
                f"ws://127.0.0.1:{port}/rpc/ws",
                additional_headers={
                    BOX_INSTANCE_HEADER: _CTX.instance_uuid,
                    BOX_CONTROL_TOKEN_HEADER: token,
                },
                proxy=None,
                close_timeout=2,
            )
        except ConnectionRefusedError:
            await asyncio.sleep(0.05)
    pytest.fail(f"lbp box exited during startup ({proc.returncode})")


@asynccontextmanager
async def _runtime(root, port, backend):
    import fcntl

    config = {
        "backend": "opensandbox" if backend == "e2b" else backend,
        "limits": {"max_sessions": 2},
    }
    if backend == "e2b":
        config["admission"] = {
            "required": True,
            "required_backend": "opensandbox",
            "workspace_backends": ["e2b"],
            "workspace_e2b_allowed_hosts": ["*.e2b.app"],
        }
        config["managed_turn_idle_sec"] = -1
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("E2B_", "LANGBOT_BOX_"))
    }
    env.update(
        LANGBOT_BOX_CONFIG=json.dumps(config),
        LANGBOT_BOX_CONTROL_TOKEN=_TOKEN,
        LANGBOT_BOX_DATA_DIR=str(root),
        LANGBOT_BOX_INSTANCE_ID="crash-test",
        PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
        TMPDIR=str(root),
        NO_PROXY="127.0.0.1,localhost",
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        (
            "from langbot_plugin.box.runtime import BoxRuntime; "
            "from langbot_plugin.box.provider_registry import ProviderRegistry; "
            "ProviderRegistry.allows_workspace_connection = lambda self, _profile, _cfg: True; "
            "from unittest.mock import AsyncMock; "
            "BoxRuntime.get_readiness = AsyncMock(return_value={'mode': 'grant_enforced', 'ready': True}); "
            "from langbot_plugin.cli import main; main()"
        )
        if backend == "e2b"
        else "from langbot_plugin.cli import main; main()",
        "box",
        "--host",
        "127.0.0.1",
        "--ws-control-port",
        str(port),
        cwd=root,
        env=env,
    )
    try:
        ws = await asyncio.wait_for(_connect(proc, port, _TOKEN), 20)
        try:
            handler = Handler(WebSocketConnection(ws), file_storage_dir=root / "client")
            reader = asyncio.create_task(handler.run())
            client = ActionRPCBoxClient(logging.getLogger(__name__))
            client.set_handler(handler)
            try:
                await client.init(config)
                with (root / "crash-test.lock").open("rb") as lock:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if backend == "e2b":
                    await client.upsert_sandbox_admission_grant(_grant(_CTX))
                yield proc, client
            finally:
                await handler.close()
                await asyncio.gather(reader, return_exceptions=True)
        finally:
            await ws.close()
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()
                await asyncio.wait_for(proc.wait(), 5)


async def _crash(proc):
    proc.kill()
    assert await asyncio.wait_for(proc.wait(), 5) == -signal.SIGKILL


async def _kill_during(proc, operation, ready):
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(_until(lambda: task.done() or ready()), 10)
        if task.done():
            pytest.fail(f"RPC completed before SIGKILL: {task.result()!r}")
        await _crash(proc)
        with pytest.raises(BoxExecutionOutcomeUnknownError):
            await asyncio.wait_for(task, 10)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _running(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] != "Z"
    except FileNotFoundError:
        return False


async def test_host_sigkill_mid_exec(root, unused_tcp_port_factory):
    marker = root / "started"
    spec = BoxSpec(session_id="lost", backend="host")
    async with _runtime(root, unused_tcp_port_factory(), "host") as (proc, client):
        session = await client.create_session(spec, _CTX)
        cmd = spec.model_copy(
            update={
                "expected_session_generation": session["session_generation"],
                "env": {"MARKER": str(marker)},
                "cmd": 'echo $$ > "$MARKER" && exec sleep 30',
            }
        )

        def sleeping():
            if not marker.exists() or not marker.read_text().strip():
                return False
            return (
                Path(f"/proc/{int(marker.read_text())}/comm").read_text().strip()
                == "sleep"
            )

        try:
            await _kill_during(proc, client.execute(cmd, _CTX), sleeping)
        finally:
            # Host starts a separate process group. SIGKILL cannot run its finalizers.
            if marker.exists() and marker.read_text().strip():
                pid = int(marker.read_text())
                if _running(pid):
                    with suppress(ProcessLookupError):
                        assert os.getpgid(pid) == pid
                        os.killpg(pid, signal.SIGKILL)
                await asyncio.wait_for(_until(lambda: not _running(pid)), 5)

    async with _runtime(root, unused_tcp_port_factory(), "host") as (_, client):
        assert await client.get_sessions(_CTX) == []
        assert (await client.get_status(_CTX))["capacity"] == {
            "limit": 2,
            "used": 0,
            "remaining": 2,
        }
        for sid in ("first", "second"):
            fresh = BoxSpec(session_id=sid, backend="host", cmd="echo recovered")
            await client.create_session(fresh, _CTX)
            result = await client.execute(fresh, _CTX)
            assert (result.exit_code, result.stdout) == (0, "recovered")
        assert (await client.get_status(_CTX))["capacity"]["remaining"] == 0
        for sid in ("first", "second"):
            await client.delete_session(sid, _CTX)


@pytest.mark.parametrize("before_ack", [False, True], ids=["post-create", "mid-create"])
async def test_managed_e2b_sigkill(root, unused_tcp_port_factory, before_ack):
    release = asyncio.Event()
    allow_delete = asyncio.Event()

    class Provider(FakeE2B):
        async def handle(self, request):
            if request.method == "DELETE":
                await asyncio.wait_for(allow_delete.wait(), 10)
            response = await super().handle(request)
            if (
                before_ack
                and request.method == "POST"
                and request.path.endswith("/sandboxes")
            ):
                await release.wait()
            return response

    def owners():
        db = root / "e2b-recovery" / "crash-test" / "sessions.sqlite3"
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            return conn.execute("SELECT owner FROM sessions").fetchall()

    provider = Provider()
    async with provider.serve() as options:
        try:
            async with _runtime(root, unused_tcp_port_factory(), "e2b") as (
                proc,
                client,
            ):
                spec = BoxSpec(
                    session_id="global",
                    backend="e2b",
                    credential_source="workspace",
                    e2b_config=E2BConnectionConfig(**options),
                )
                create = client.create_session(spec, _CTX)
                if before_ack:
                    await _kill_during(proc, create, lambda: bool(provider.rows))
                else:
                    await create
                    await _crash(proc)
        finally:
            release.set()

        (row,) = provider.rows.values()
        assert row.state == "running"
        assert owners() == [(row.metadata["langbot-managed-owner"],)]
        provider.calls.clear()
        async with _runtime(root, unused_tcp_port_factory(), "e2b") as (_, client):
            # A restored receipt alone must reserve the sole Workspace slot.
            try:
                assert await client.get_sessions(_CTX) == []
                assert (await client.get_status(_CTX))["capacity"] == {
                    "limit": 1,
                    "used": 1,
                    "remaining": 0,
                }
            finally:
                allow_delete.set()
            await asyncio.wait_for(_until(lambda: not owners()), 15)
            assert row.state == "stopped"
            delete = provider.calls.index(("DELETE", f"/sandboxes/{row.sandbox_id}"))
            assert ("GET", "/sandboxes") in provider.calls[delete + 1 :]
            assert await client.get_sessions(_CTX) == []
            assert (await client.get_status(_CTX))["capacity"] == {
                "limit": 1,
                "used": 0,
                "remaining": 1,
            }
