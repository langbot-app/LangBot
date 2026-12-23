"""Coding relay v1 over loopback, including independent worker processes."""

import asyncio
import contextlib
import json
import sys
from pathlib import Path

import pytest
import websockets
from langbot_plugin.api.agent_tools import coding_relay as relay
from langbot_plugin.api.agent_tools.mcp_protocol import DEFAULT_LANGBOT_MCP_INSTRUCTIONS
from langbot_plugin.api.agent_tools.runtime_support import terminate_process_group

TOKEN = "test-only-installation-token-8f69c142049db2bc"


async def connect(hub, name, *, token=TOKEN, protocol="coding-relay-v1"):
    ws = await websockets.connect(hub.endpoint)
    await ws.send(
        json.dumps(
            dict(type="daemon.hello", daemon_id=name, token=token, protocol=protocol)
        )
    )
    try:
        reply = json.loads(await asyncio.wait_for(ws.recv(), 2))
        assert reply["type"] == "daemon.ready"
        return ws
    except BaseException:
        await ws.close()
        raise


async def collect(stream):
    return [item async for item in stream]


@pytest.mark.asyncio
async def test_serialized_start_and_conflicts(monkeypatch):
    hub = relay.AgentRuntimeDaemonHub()
    servers = []
    original = relay.websockets.serve

    async def counted(*args, **kwargs):
        server = await original(*args, **kwargs)
        servers.append(server)
        return server

    monkeypatch.setattr(relay.websockets, "serve", counted)
    try:
        await asyncio.gather(
            *(hub.start(host="127.0.0.1", port=0, token=TOKEN) for _ in range(8))
        )
        with pytest.raises(relay.AgentRuntimeDaemonError, match="config|started"):
            await hub.start(host="127.0.0.1", port=0, token=TOKEN + "changed")
        assert len(servers) == 1, "concurrent startup leaked extra listeners"
    finally:
        await hub.stop()
        for server in servers:
            server.close()
            await server.wait_closed()


@pytest.mark.asyncio
async def test_shared_auth_and_old_client_denied(monkeypatch):
    monkeypatch.setenv("LANGBOT_PLUGIN_RUNTIME_PROFILE", "shared")
    for token in ("", "short", "a" * 40):
        hub = relay.AgentRuntimeDaemonHub()
        try:
            with pytest.raises(relay.AgentRuntimeDaemonError, match="token"):
                await hub.start(host="127.0.0.1", port=0, token=token)
        finally:
            await hub.stop()
    hub = relay.AgentRuntimeDaemonHub()
    await hub.start(host="127.0.0.1", port=0, token=TOKEN)
    try:
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await connect(hub, "old", protocol="")
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await connect(hub, "wrong", token="wrong")
    finally:
        await hub.stop()


@pytest.mark.asyncio
async def test_sender_ownership_events_finish_mcp_and_replacement():
    hub = relay.AgentRuntimeDaemonHub()
    await hub.start(host="127.0.0.1", port=0, token=TOKEN)
    owner = await connect(hub, "owner")
    attacker = await connect(hub, "attacker")
    calls = []

    async def mcp(tools, payload):
        calls.append(payload)
        return {"ok": True}

    old = relay.handle_agent_runtime_mcp_payload
    relay.handle_agent_runtime_mcp_payload = mcp
    task = asyncio.create_task(
        collect(hub.run_job(daemon_id="owner", payload={}, tools=object(), timeout=10))
    )
    try:
        frame = json.loads(await owner.recv())
        job = frame["job_id"]
        for msg in [
            dict(type="run.event", event={"type": "injected"}),
            dict(type="run.finished"),
            dict(type="mcp.request", request_id="bad", payload={}),
        ]:
            await attacker.send(json.dumps(dict(job_id=job, **msg)))
        await attacker.send(json.dumps({"type": "daemon.ping"}))
        while json.loads(await attacker.recv())["type"] != "daemon.pong":
            pass
        assert not task.done(), "foreign finished frame ended the run"
        assert not calls, "foreign MCP sender acquired run tools"
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await connect(hub, "owner")
        await owner.send(
            json.dumps(dict(type="run.event", job_id=job, event={"type": "legitimate"}))
        )
        await owner.send(json.dumps(dict(type="run.finished", job_id=job)))
        assert await task == [{"type": "legitimate"}]
    finally:
        relay.handle_agent_runtime_mcp_payload = old
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        await owner.close()
        await attacker.close()
        await hub.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "disconnect", "timeout", "slow_consumer"])
async def test_real_standard_client_cancels_and_reaps_child(action, tmp_path):
    child_started = asyncio.Event()
    processing = asyncio.Event()
    cleaned = asyncio.Event()
    processes = []

    class Client(relay.AgentRuntimeDaemonClient):
        async def run_job(self, job_id, payload):
            p = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import time; time.sleep(60)",
                start_new_session=True,
            )
            processes.append(p)
            child_started.set()
            try:
                if action == "slow_consumer":
                    await self.emit_event(job_id, {"type": "fixture.started"})
                await p.wait()
            finally:
                await terminate_process_group(p)
                cleaned.set()

    hub = relay.AgentRuntimeDaemonHub()
    await hub.start(host="127.0.0.1", port=0, token=TOKEN)
    client = Client(
        url=hub.endpoint, daemon_id="worker", token=TOKEN, reconnect_delay=60
    )
    serving = asyncio.create_task(client.run_forever())
    await hub.wait_for_daemon("worker", 3)

    async def consume():
        stream = hub.run_job(
            daemon_id="worker",
            payload={},
            tools=None,
            timeout=0.5 if action in ("timeout", "slow_consumer") else 30,
        )
        async with contextlib.aclosing(stream):
            async for event in stream:
                if action == "slow_consumer":
                    assert event["type"] == "fixture.started"
                    processing.set()
                    # Processing a yielded frame is part of the same job deadline.
                    await asyncio.Event().wait()

    run = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(child_started.wait(), 3)
        if action == "cancel":
            run.cancel()
        elif action == "disconnect":
            await client.websocket.close()
        elif action == "slow_consumer":
            await asyncio.wait_for(processing.wait(), 3)
        done, _ = await asyncio.wait({run}, timeout=4)
        assert run in done, "the job deadline did not cover frame processing"
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await run
        if action == "disconnect":
            assert "worker" in hub._fenced  # No socket remains to acknowledge cleanup.
            await asyncio.wait_for(cleaned.wait(), 2)
        assert cleaned.is_set(), "run returned without remote child cleanup"
        assert processes[0].returncode is not None
        if action == "cancel":
            assert not hub._jobs
    finally:
        serving.cancel()
        run.cancel()
        await asyncio.gather(serving, run, return_exceptions=True)
        for p in processes:
            if p.returncode is None:
                p.kill()
                await p.wait()
        await hub.stop()


@pytest.mark.asyncio
async def test_unacknowledged_cancel_fences_target_and_revokes_tools():
    hub = relay.AgentRuntimeDaemonHub()
    hub.cancel_timeout = 0.1
    await hub.start(host="127.0.0.1", port=0, token=TOKEN)
    ws = await connect(hub, "uncooperative")
    run = asyncio.create_task(
        collect(
            hub.run_job(
                daemon_id="uncooperative", payload={}, tools=object(), timeout=30
            )
        )
    )
    try:
        await ws.recv()
        run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run
        with pytest.raises(relay.AgentRuntimeDaemonError, match="fenced"):
            await collect(
                hub.run_job(
                    daemon_id="uncooperative", payload={}, tools=None, timeout=1
                )
            )
        assert not hub._jobs
    finally:
        await ws.close()
        await hub.stop()


@pytest.mark.asyncio
async def test_unresolved_fence_survives_hub_recreation(tmp_path):
    hub = relay.AgentRuntimeDaemonHub(state_dir=tmp_path)
    hub.cancel_timeout = 0.05
    await hub.start(host="127.0.0.1", port=0, token=TOKEN)
    ws = await connect(hub, "lost")
    run = asyncio.create_task(
        collect(hub.run_job(daemon_id="lost", payload={}, tools=None, timeout=30))
    )
    await ws.recv()
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run
    await ws.close()
    await hub.stop()
    replacement = relay.AgentRuntimeDaemonHub(state_dir=tmp_path)
    await replacement.start(host="127.0.0.1", port=0, token=TOKEN)
    try:
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await connect(replacement, "lost")
    finally:
        await replacement.stop()


@pytest.mark.asyncio
async def test_client_cleanup_failure_refuses_reconnect():
    class Unconfirmed(BaseException):
        pass

    class Client(relay.AgentRuntimeDaemonClient):
        async def run_job(self, job_id, payload):
            raise Unconfirmed("fixture cleanup failed")

    hub = relay.AgentRuntimeDaemonHub()
    hub.cancel_timeout = 0.05
    await hub.start(host="127.0.0.1", port=0, token=TOKEN)
    c = Client(
        url=hub.endpoint, daemon_id="bad-cleanup", token=TOKEN, reconnect_delay=0.01
    )
    serving = asyncio.create_task(c.run_forever())
    await hub.wait_for_daemon("bad-cleanup", 2)
    run = asyncio.create_task(
        collect(
            hub.run_job(daemon_id="bad-cleanup", payload={}, tools=None, timeout=0.2)
        )
    )
    try:
        with contextlib.suppress(TimeoutError):
            await run
        await asyncio.sleep(0.1)
        assert serving.done(), "failed cleanup left the client available for more jobs"
        assert isinstance(serving.exception(), RuntimeError)
        assert "bad-cleanup" in hub._fenced
    finally:
        serving.cancel()
        await asyncio.gather(serving, run, return_exceptions=True)
        await hub.stop()


@pytest.mark.asyncio
async def test_two_separate_installation_processes_shared_network(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FOREIGN_HOST_SECRET", "synthetic-not-a-real-host-secret")
    workers = []
    infos = []
    tokens = [TOKEN + "A", TOKEN + "B"]

    async def command(worker, cmd):
        worker.stdin.write((json.dumps(dict(command=cmd)) + "\n").encode())
        await worker.stdin.drain()
        return json.loads(await asyncio.wait_for(worker.stdout.readline(), 4))

    try:
        for index in range(2):
            state = tmp_path / str(index)
            for child in ("home", "tmp", "data"):
                (state / child).mkdir(parents=True)
            # Match real worker construction's empty inherited environment. This
            # verifies separate processes and network, not kernel mount isolation.
            env = dict(
                HOME=str(state / "home"),
                TMPDIR=str(state / "tmp"),
                PYTHONUNBUFFERED="1",
                PYTHONDONTWRITEBYTECODE="1",
                LANGBOT_PLUGIN_RUNTIME_PROFILE="shared",
            )
            worker = await asyncio.create_subprocess_exec(
                sys.executable,
                str(Path(__file__).with_name("coding_process_worker.py")),
                str(state / "data"),
                tokens[index],
                env=env,
                cwd=str(state / "data"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            workers.append(worker)
            infos.append(
                json.loads(await asyncio.wait_for(worker.stdout.readline(), 5))
            )
        assert infos[0]["pid"] != infos[1]["pid"]
        assert (
            infos[0]["home"] != infos[1]["home"] and infos[0]["tmp"] != infos[1]["tmp"]
        )
        assert all(i["foreign_env"] is None for i in infos)
        # Opposite installation tokens fail on the actual other listener.
        for index in range(2):
            ws = await websockets.connect(infos[index]["endpoint"])
            await ws.send(
                json.dumps(
                    dict(
                        type="daemon.hello",
                        daemon_id="attacker",
                        token=tokens[1 - index],
                        protocol="coding-relay-v1",
                    )
                )
            )
            with pytest.raises(websockets.exceptions.ConnectionClosed):
                await ws.recv()
        starts = await asyncio.gather(*(command(w, "run") for w in workers))
        assert starts[0]["child_pid"] != starts[1]["child_pid"]
        assert await command(workers[0], "cancel") == dict(cleaned=True, fenced=False)
        assert await command(workers[1], "status") == dict(running=True)
        assert await command(workers[1], "cancel") == dict(cleaned=True, fenced=False)
    finally:
        for worker in workers:
            if worker.returncode is None:
                worker.stdin.write(b'{"command":"stop"}\n')
                await worker.stdin.drain()
                await asyncio.wait_for(worker.wait(), 5)
            assert worker.returncode == 0, (await worker.stderr.read()).decode()


@pytest.mark.asyncio
async def test_bind_conflict_is_actionable():
    first = relay.AgentRuntimeDaemonHub()
    second = relay.AgentRuntimeDaemonHub()
    await first.start(host="127.0.0.1", port=0, token=TOKEN)
    try:
        port = int(first.endpoint.rsplit(":", 1)[1])
        with pytest.raises(relay.AgentRuntimeDaemonError, match="unique daemon-port"):
            await second.start(host="127.0.0.1", port=port, token=TOKEN)
    finally:
        await first.stop()
        await second.stop()


@pytest.mark.asyncio
async def test_cancel_pending_refuses_target_reuse():
    hub = relay.AgentRuntimeDaemonHub()
    hub.cancel_timeout = 0.1
    await hub.start(host="127.0.0.1", port=0, token=TOKEN)
    ws = await connect(hub, "busy")
    task = asyncio.create_task(
        collect(hub.run_job(daemon_id="busy", payload={}, tools=None, timeout=10))
    )
    second = None
    try:
        await ws.recv()
        task.cancel()
        cancel = json.loads(await ws.recv())
        assert cancel["type"] == "run.cancel"
        second = asyncio.create_task(
            collect(hub.run_job(daemon_id="busy", payload={}, tools=None, timeout=0.01))
        )
        with pytest.raises(relay.AgentRuntimeDaemonError, match="cancelling|fenced"):
            await second
    finally:
        task.cancel()
        if second is not None:
            second.cancel()
        await asyncio.gather(
            task, *([second] if second is not None else []), return_exceptions=True
        )
        await ws.close()
        await hub.stop()


@pytest.mark.asyncio
async def test_relay_local_proxy_auth_bounds_and_pending_cleanup():
    import http.client

    class DummyClient(relay.AgentRuntimeDaemonClient):
        async def _send(self, message):
            return None

    client = DummyClient(url="ws://127.0.0.1:1", daemon_id="d1")
    client.loop = asyncio.get_running_loop()
    proxy = client.create_mcp_proxy("job-1", request_timeout=0.1)
    proxy.start()
    try:
        port = proxy._server.server_address[1]
        auth = {"Authorization": f"Bearer {proxy.token}"}

        def raw_post(headers, body=b""):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                conn.putrequest("POST", "/mcp")
                for key, value in headers.items():
                    conn.putheader(key, value)
                conn.endheaders()
                if body:
                    conn.send(body)
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
        status, raw = await asyncio.to_thread(
            raw_post,
            {"Content-Type": "application/json", "Content-Length": str(len(ping))},
            ping,
        )
        assert status == 401
        assert json.loads(raw.decode("utf-8"))["error"]["code"] == -32000

        status, _ = await asyncio.to_thread(
            raw_post,
            {**auth, "Content-Length": str(1024 * 1024 + 1)},
        )
        assert status == 413

        status, raw = await asyncio.to_thread(
            raw_post,
            {**auth, "Content-Length": "-1"},
        )
        assert status == 400
        assert isinstance(json.loads(raw.decode("utf-8"))["error"], dict)

        status, _ = await asyncio.to_thread(
            raw_post,
            {**auth, "Transfer-Encoding": "chunked"},
            b"0\r\n\r\n",
        )
        assert status == 400

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.to_thread(
                client.request_mcp,
                "job-1",
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                0.05,
            )
        await asyncio.sleep(0.05)
        assert client._pending_mcp == {}
    finally:
        proxy.stop()


@pytest.mark.asyncio
async def test_relay_initialize_includes_instructions_and_tenant_free_listener(
    monkeypatch,
):
    import contextvars

    marker = contextvars.ContextVar("relay_cert_marker", default=None)
    observed = []

    async def fake_serve(_handler, _host, _port):
        observed.append(marker.get())
        return object()

    monkeypatch.setattr(relay.websockets, "serve", fake_serve)
    token = marker.set("tenant-a")
    try:
        await relay._create_tenant_free_daemon_server(object(), "127.0.0.1", 0)
    finally:
        marker.reset(token)
    assert observed == [None]

    resp = await relay.handle_agent_runtime_mcp_payload(
        object(),
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
    )
    assert resp["result"]["instructions"] == DEFAULT_LANGBOT_MCP_INSTRUCTIONS


@pytest.mark.asyncio
async def test_daemon_job_failure_is_reported_and_next_job_can_finish(monkeypatch):
    # With the v1 handshake, the generic MCP client helpers still share one
    # connection with jobs, even after an ordinary vendor failure.
    monkeypatch.setattr(relay, "_global_hubs", {})
    hub = relay.get_agent_runtime_daemon_hub("coding")
    assert not hub.endpoint
    assert relay.get_agent_runtime_daemon_hub("coding") is hub
    with pytest.raises(relay.AgentRuntimeDaemonError, match="not started"):
        await collect(hub.run_job(daemon_id="a", payload={}, tools=None, timeout=3))
    await hub.ensure_started_from_config(
        {"daemon-host": "127.0.0.1", "daemon-port": "0", "daemon-token": TOKEN}
    )

    class Client(relay.AgentRuntimeDaemonClient):
        async def run_job(self, job_id, payload):
            if payload["fail"]:
                raise ValueError("fixture error")
            result = await asyncio.to_thread(
                self.request_mcp,
                job_id,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                2,
            )
            await self.emit_event(
                job_id, {"type": "fixture.done", "tools": result["result"]["tools"]}
            )

    class Tools:
        def mcp_tools(self, *, include_run_token):
            return [{"name": "fixture"}]

    client = Client(url=hub.endpoint, daemon_id="a", token=TOKEN)
    serving = asyncio.create_task(client.run_forever())
    try:
        await hub.wait_for_daemon("a", 3)
        assert [d["daemon_id"] for d in await hub.list_daemons()] == ["a"]
        failed = await collect(
            hub.run_job(daemon_id="a", payload={"fail": True}, tools=None, timeout=3)
        )
        assert failed[0]["type"] == "run.failed"
        assert failed[0]["data"]["error"] == "fixture error"
        assert await collect(
            hub.run_job(
                daemon_id="a", payload={"fail": False}, tools=Tools(), timeout=3
            )
        ) == [{"type": "fixture.done", "tools": [{"name": "fixture"}]}]
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)
        await hub.stop()
