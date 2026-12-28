"""Opt-in, single-sandbox file smoke via LANGBOT_FILE_TRANSFER_BACKEND."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
import uuid

from aiohttp.test_utils import TestServer
import pytest
import websockets

from langbot_plugin.box.backend import DockerBackend
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.e2b_backend import E2BSandboxBackend
from langbot_plugin.box.errors import BoxError
from langbot_plugin.box.models import BoxSpec, E2BConnectionConfig
from langbot_plugin.box.nsjail_backend import NsjailBackend
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.security import BOX_CONTROL_TOKEN_HEADER, BOX_INSTANCE_HEADER
from langbot_plugin.box.server import create_app
from langbot_plugin.box.tenancy import namespace_session_id
from langbot_plugin.entities.io.actions.enums import CommonAction
from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.runtime.io.connections.ws import WebSocketConnection
from langbot_plugin.runtime.io.handler import Handler
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV


_BACKEND = os.environ.get("LANGBOT_FILE_TRANSFER_BACKEND", "")
_MAX_BYTES = 64 * 1024
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not _BACKEND, reason="select one real file-transfer backend explicitly"
    ),
]


def _event(step, outcome):
    print(
        json.dumps({"backend": _BACKEND, "step": step, "outcome": outcome}), flush=True
    )


async def _step(name, operation):
    _event(name, "started")
    try:
        result = await asyncio.wait_for(operation, timeout=20)
    except BaseException as exc:
        _event(name, type(exc).__name__)
        raise
    _event(name, "passed")
    return result


async def _docker(*args):
    process = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=5)
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    return process.returncode, output.decode().strip()


@pytest.fixture
async def live_network_box(tmp_path, monkeypatch, request):
    if _BACKEND not in {"docker", "nsjail", "e2b", "opensandbox"}:
        pytest.fail(
            "LANGBOT_FILE_TRANSFER_BACKEND must select docker, nsjail, opensandbox or e2b"
        )
    monkeypatch.delenv("LANGBOT_BOX_CONFIG", raising=False)
    monkeypatch.delenv("LANGBOT_BOX_INSTANCE_ID", raising=False)
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / "runtime-transfers"))
    logger = logging.getLogger(__name__)
    instance = "file-transfer-live-" + uuid.uuid4().hex
    context = ActionContext(
        instance_uuid=instance, workspace_uuid="workspace", placement_generation=1
    )
    workspace = tmp_path / "runtime-workspace"
    workspace.mkdir()
    created_e2b = []
    e2b_connection = None
    config = {
        "backend": _BACKEND,
        "limits": {"max_sessions": 1, "max_rpc_file_bytes": _MAX_BYTES},
    }
    if _BACKEND == "docker":
        code, _ = await _step(
            "check_existing_image", _docker("image", "inspect", "python:3.12-alpine")
        )
        assert code == 0, (
            "python:3.12-alpine must already exist; this smoke never pulls images"
        )
        backend = DockerBackend(logger)
    elif _BACKEND == "opensandbox":
        from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend

        backend = OpenSandboxBackend(logger)
        if getattr(request, "param", None) == "durable":
            config["workspace_storage"] = {"provider": "opensandbox"}
    elif _BACKEND == "nsjail":
        if parent := os.environ.get("LANGBOT_NSJAIL_CGROUP_V1_PARENT"):
            config["nsjail"] = {"cgroup_v1_parent": parent}
        backend = NsjailBackend(logger, base_dir=str(tmp_path / "nsjail-sessions"))
        build_args = backend._build_nsjail_args

        def diagnostic_args(*args):
            return [value for value in build_args(*args) if value != "--really_quiet"]

        monkeypatch.setattr(backend, "_build_nsjail_args", diagnostic_args)
    else:
        from e2b import AsyncSandbox

        required = ("E2B_API_KEY", "E2B_API_URL", "E2B_SANDBOX_URL")
        assert all(os.environ.get(name) for name in required), (
            "selected E2B smoke requires E2B_API_KEY, E2B_API_URL and E2B_SANDBOX_URL"
        )
        e2b_connection = E2BConnectionConfig(
            api_url=os.environ["E2B_API_URL"],
            sandbox_url=os.environ["E2B_SANDBOX_URL"],
            api_key=os.environ["E2B_API_KEY"],
            template=os.environ.get("E2B_TEMPLATE") or "base",
        )
        for name in (*required, "E2B_DOMAIN", "E2B_TEMPLATE"):
            monkeypatch.delenv(name, raising=False)
        original_create = AsyncSandbox.create

        async def create_bounded_sandbox(**kwargs):
            assert not created_e2b, "this smoke creates exactly one sandbox"
            kwargs.update(timeout=120, request_timeout=15)
            kwargs["metadata"] = {
                **kwargs.get("metadata", {}),
                "file-transfer-validation": instance,
            }
            sandbox = await original_create(**kwargs)
            created_e2b.append(sandbox)
            (tmp_path / "created-sandbox.json").write_text(
                json.dumps({"sandbox_id": sandbox.sandbox_id})
            )
            return sandbox

        monkeypatch.setattr(AsyncSandbox, "create", create_bounded_sandbox)
        config["backend"] = "docker"
        backend = DockerBackend(logger)
    backends = [backend]
    if _BACKEND == "e2b":
        backends.append(E2BSandboxBackend(logger))
    runtime = BoxRuntime(
        logger,
        backends=backends,
        instance_id=instance,
        data_dir=tmp_path / "identity",
        session_ttl_sec=0,
    )
    runtime.init(config)
    token = "live-file-transfer-control-" + uuid.uuid4().hex
    server = TestServer(
        create_app(runtime, control_token=token, trusted_instance_uuid=instance)
    )
    info = None

    async def require_e2b_state(expected):
        from e2b import AsyncSandbox
        from e2b.sandbox.sandbox_api import SandboxQuery, SandboxState

        pager = AsyncSandbox.list(
            query=SandboxQuery(
                metadata={"file-transfer-validation": instance},
                state=[SandboxState.RUNNING, SandboxState.PAUSED],
            ),
            limit=10,
            request_timeout=5,
            **e2b_connection.model_dump(exclude={"template"}),
        )
        state = None
        for _ in range(3):
            items = await pager.next_items()
            for item in items:
                if item.sandbox_id == created_e2b[0].sandbox_id:
                    state = item.state.value
            if not pager.has_next:
                break
        assert not pager.has_next, "Sandbox listing exceeds the validation query budget"
        assert state == expected, f"Expected E2B state {expected}, observed {state}"

    @asynccontextmanager
    async def connect():
        url = str(server.make_url("/rpc/ws")).replace("http://", "ws://", 1)
        async with websockets.connect(
            url,
            additional_headers={
                BOX_CONTROL_TOKEN_HEADER: token,
                BOX_INSTANCE_HEADER: instance,
            },
            proxy=None,
        ) as websocket:
            handler = Handler(
                WebSocketConnection(websocket),
                file_storage_dir=tmp_path / "core-transfers",
                max_file_bytes=_MAX_BYTES,
            )
            handler_task = asyncio.create_task(handler.run())
            box_client = ActionRPCBoxClient(logger)
            box_client.set_handler(handler)
            try:
                yield box_client, handler
            finally:
                await handler.close()
                await asyncio.gather(handler_task, return_exceptions=True)

    spec = BoxSpec(
        session_id="files",
        backend="e2b" if _BACKEND == "e2b" else None,
        e2b_config=e2b_connection,
        image="python:3.12-alpine"
        if _BACKEND == "docker"
        else "rockchin/langbot-sandbox:latest",
        network="on" if _BACKEND == "opensandbox" else "off",
        read_only_rootfs=_BACKEND != "opensandbox",
        timeout_sec=5,
        cpus=0.25,
        memory_mb=128,
        pids_limit=32,
    )
    if getattr(request, "param", None) == "durable":
        spec = spec.model_copy(
            update={
                "durable_workspace": "assistant",
                "durable_turn_id": uuid.uuid4().hex,
                "idle_ttl_sec": 600,
            }
        )
    try:
        await _step("initialize", runtime.initialize())
        if _BACKEND == "e2b":
            assert runtime._backend is backend and backend.name == "docker"
            _event("default_backend_is_docker", "passed")
        await server.start_server()
        async with connect() as (client, handler):
            try:
                await _step(
                    "create_single_session",
                    client.create_session(spec, action_context=context),
                )
                session = runtime._sessions[namespace_session_id(context, "files")]
                info = session.info
                if _BACKEND == "e2b":
                    assert runtime._backend is backend and info.backend_name == "e2b"
                    assert session.backend.connection_config == e2b_connection
                    assert len(created_e2b) == 1
                    _event("explicit_session_backend_is_e2b", "passed")
                    await _step(
                        "verify_exact_sandbox_exists", require_e2b_state("running")
                    )
                yield SimpleNamespace(
                    client=client,
                    handler=handler,
                    context=context,
                    spec=spec,
                    tmp_path=tmp_path,
                    require_e2b_state=require_e2b_state,
                )
            finally:
                if spec.durable_workspace and (
                    _BACKEND == "opensandbox" or created_e2b
                ):
                    await _step(
                        "delete_exact_durable_workspace",
                        client.delete_durable_workspace(spec, context),
                    )
                elif (
                    info is not None
                    and namespace_session_id(context, "files") in runtime._sessions
                ):
                    await _step(
                        "delete_exact_session",
                        client.delete_session("files", action_context=context),
                    )
    finally:
        try:
            try:
                await server.close()
            finally:
                await _step("shutdown", runtime.shutdown())
        finally:
            if _BACKEND == "e2b" and created_e2b:
                try:
                    await _step("verify_exact_sandbox_removed", require_e2b_state(None))
                except BaseException:
                    # Also clean up the one test-owned VM if the Runtime reset failed.
                    await _step(
                        "cleanup_test_sandbox",
                        AsyncSandbox.kill(
                            sandbox_id=created_e2b[0].sandbox_id,
                            request_timeout=10,
                            **e2b_connection.model_dump(exclude={"template"}),
                        ),
                    )
                    raise
            elif info is not None and _BACKEND == "docker":
                code, remaining = await _step(
                    "verify_exact_container_removed",
                    _docker(
                        "container",
                        "ls",
                        "--all",
                        "--filter",
                        f"name=^/{info.backend_session_id}$",
                        "--format",
                        "{{.ID}}",
                    ),
                )
                assert code == 0, "Cannot verify cleanup against the Docker daemon"
                assert not remaining, "The exact created Docker container still exists"
            elif _BACKEND == "opensandbox" and info is not None:
                from opensandbox import SandboxManager
                from opensandbox.exceptions.sandbox import SandboxApiException

                async with await SandboxManager.create(
                    connection_config=backend._connection()
                ) as manager:
                    with pytest.raises(SandboxApiException) as exc:
                        await manager.get_sandbox_info(info.backend_session_id)
                    assert exc.value.status_code == 404
                _event("verify_exact_session_removed", "passed")
            elif info is not None:
                assert not Path(info.backend_session_id).exists(), (
                    "The exact nsjail session directory still exists"
                )
                _event("verify_exact_session_removed", "passed")


async def test_single_sandbox_file_transfer(live_network_box, monkeypatch):
    box = live_network_box
    client, context = box.client, box.context
    content = bytes(range(256)) * 256
    expected_digest = hashlib.sha256(content).hexdigest()
    receipt = await _step(
        "upload_64k",
        client.upload_file("files", "/workspace/input.bin", content, context),
    )
    assert receipt == {
        "path": "/workspace/input.bin",
        "size": len(content),
        "sha256": expected_digest,
    }
    result = await _step(
        "sandbox_read_and_copy",
        client.execute(
            box.spec.model_copy(
                update={
                    "cmd": "sha256sum /workspace/input.bin && cp /workspace/input.bin /workspace/output.bin"
                }
            ),
            action_context=context,
        ),
    )
    assert result.ok, result.stderr
    assert result.stdout.split()[0] == expected_digest
    assert (
        await _step(
            "download_64k",
            client.download_file("files", "/workspace/output.bin", context),
        )
        == content
    )
    await _step(
        "upload_empty",
        client.upload_file("files", "/workspace/empty.bin", b"", context),
    )
    assert (
        await _step(
            "download_empty",
            client.download_file("files", "/workspace/empty.bin", context),
        )
        == b""
    )

    async def reject_path():
        with pytest.raises(BoxError):
            await client.upload_file(
                "files", "/workspace/../escape.bin", b"invalid", context
            )

    await _step("reject_path", reject_path())
    handler = box.handler
    call_action = handler.call_action
    first_chunk = asyncio.Event()
    pause = asyncio.Event()
    interrupted = False

    async def pause_after_first_ack(action, data, **kwargs):
        nonlocal interrupted
        response = await call_action(action, data, **kwargs)
        if action == CommonAction.FILE_CHUNK and not interrupted:
            interrupted = True
            first_chunk.set()
            await pause.wait()
        return response

    async def cancel_upload():
        monkeypatch.setattr(handler, "call_action", pause_after_first_ack)
        upload = asyncio.create_task(
            client.upload_file(
                "files", "/workspace/cancelled.bin", b"c" * 49152, context
            )
        )
        try:
            await asyncio.wait_for(first_chunk.wait(), timeout=5)
        finally:
            upload.cancel()
            try:
                with pytest.raises(asyncio.CancelledError):
                    await upload
            finally:
                monkeypatch.setattr(handler, "call_action", call_action)
        assert not [
            path
            for path in (box.tmp_path / "runtime-transfers").rglob("*")
            if path.is_file() and not path.name.endswith(".lock")
        ]

    await _step("cancel_upload_after_first_ack", cancel_upload())

    async def reject_oversize():
        with pytest.raises((BoxError, ValueError)):
            await client.upload_file(
                "files", "/workspace/oversize.bin", b"x" * (_MAX_BYTES + 1), context
            )

    await _step("reject_oversize_upload", reject_oversize())

    if _BACKEND == "opensandbox":
        # Check both final chunks on a nonzero exit with no grace period or newline.
        terminal = await client.execute(
            box.spec.model_copy(
                update={
                    "cmd": 'python3 -c \'import sys; sys.stdout.write("o"*16384+"end"); '
                    'sys.stderr.write("e"*16384+"tail"); sys.exit(17)\''
                }
            ),
            action_context=context,
        )
        assert terminal.exit_code == 17
        assert terminal.stdout == "o" * 16384 + "end"
        assert terminal.stderr == "e" * 16384 + "tail"


@pytest.mark.skipif(
    _BACKEND not in {"docker", "e2b", "opensandbox"},
    reason="requires durable workspaces",
)
@pytest.mark.parametrize("live_network_box", ["durable"], indirect=True)
async def test_durable_turn_sleeps_and_reopens_files(live_network_box):
    box = live_network_box
    client, ctx, spec = box.client, box.context, box.spec
    first = await client.create_session(spec, ctx)
    generation = first["session_generation"]
    assert first["durable_turn_tracked"]
    peer = spec.model_copy(update={"durable_turn_id": uuid.uuid4().hex})
    assert (await client.create_session(peer, ctx))["session_generation"] == generation
    content = bytes(range(128))
    await client.upload_file(
        spec.session_id,
        "/workspace/resume.bin",
        content,
        ctx,
        expected_session_generation=generation,
    )
    assert not await client.finish_durable_turn(
        spec.session_id, generation, spec.durable_turn_id, ctx
    )
    assert (await client.get_status(ctx))["capacity"]["used"] == 1

    if _BACKEND == "e2b":
        await _step("provider_running_with_peer", box.require_e2b_state("running"))

    started = time.perf_counter()
    assert await client.finish_durable_turn(
        spec.session_id, generation, peer.durable_turn_id, ctx
    )
    elapsed = time.perf_counter() - started
    assert (await client.get_status(ctx))["capacity"]["used"] == 0
    if _BACKEND == "e2b":
        await _step("provider_paused", box.require_e2b_state("paused"))
    elif _BACKEND == "opensandbox":
        state = await client.get_durable_workspace(spec.durable_workspace, ctx)
        assert state["exists"] and not state["awake"]
    else:
        code, containers = await _docker(
            "ps", "-aq", "--filter", f"name=^/{first['backend_session_id']}$"
        )
        assert code == 0 and not containers

    started = time.perf_counter()
    resumed = await client.create_session(spec, ctx)
    data = await client.download_file(
        spec.session_id,
        "/workspace/resume.bin",
        ctx,
        expected_session_generation=resumed["session_generation"],
    )
    reopen_elapsed = time.perf_counter() - started
    if _BACKEND == "e2b":
        assert first["backend_session_id"] == resumed["backend_session_id"]
        await _step("provider_resumed", box.require_e2b_state("running"))
    if _BACKEND == "opensandbox":
        warm = (
            os.getenv("LANGBOT_OPENSANDBOX_STORAGE") == "snapshot"
            and int(os.getenv("LANGBOT_OPENSANDBOX_PAUSE_SECONDS", "0")) > 0
        )
        assert (first["backend_session_id"] == resumed["backend_session_id"]) == warm
    assert resumed["session_generation"] != generation
    assert data == content
    print(
        f"Durable workspace: idle TTL={spec.idle_ttl_sec}s, release={elapsed:.3f}s, "
        f"reopen and read={reopen_elapsed:.3f}s, bytes={len(data)}, capacity=1,0,1"
    )
    assert (await client.get_status(ctx))["capacity"]["used"] == 1


@pytest.mark.skipif(
    _BACKEND != "opensandbox", reason="requires OpenSandbox named volumes"
)
@pytest.mark.parametrize("live_network_box", ["durable"], indirect=True)
async def test_opensandbox_project_survives_replacement_and_reset(live_network_box):
    """Install an offline wheel inside /workspace and re-import it in a new container."""
    import io
    import zipfile

    box = live_network_box
    client, ctx, spec = box.client, box.context, box.spec
    wheel = io.BytesIO()
    with zipfile.ZipFile(wheel, "w") as archive:
        meta = "box_fixture-1.0.dist-info/"
        archive.writestr("box_fixture.py", "answer = 42\n")
        archive.writestr(
            meta + "METADATA",
            "Metadata-Version: 2.1\nName: box-fixture\nVersion: 1.0\n",
        )
        archive.writestr(
            meta + "WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(
            meta + "RECORD", "".join(f"{name},,\n" for name in archive.namelist())
        )
    first = await client.create_session(spec, ctx)
    await client.upload_file(
        spec.session_id,
        "/workspace/box_fixture-1.0-py3-none-any.whl",
        wheel.getvalue(),
        ctx,
    )

    async def run(info, command):
        result = await client.execute(
            spec.model_copy(
                update={
                    "cmd": command,
                    "timeout_sec": 25,
                    "expected_session_generation": info["session_generation"],
                }
            ),
            action_context=ctx,
        )
        assert result.ok, (
            result.status,
            result.exit_code,
            result.duration_ms,
            result.stderr,
        )
        return result.stdout

    # Provisioning pip under the 0.25 CPU limit can take most of a command's
    # deadline. Keep setup and installation independently observable.
    await run(first, "python3 -m venv .venv")
    await run(
        first,
        ".venv/bin/python -m pip install --no-index --no-cache-dir "
        "./box_fixture-1.0-py3-none-any.whl && rm *.whl && "
        "echo 'import box_fixture; print(box_fixture.answer)' > app.py && echo ephemeral >/tmp/box-ephemeral",
    )
    assert not await client.delete_durable_workspace(spec, ctx, only_if_asleep=True)
    assert await client.finish_durable_turn(
        spec.session_id, first["session_generation"], spec.durable_turn_id, ctx
    )
    resumed = await client.create_session(spec, ctx)
    snapshots = os.getenv("LANGBOT_OPENSANDBOX_STORAGE") == "snapshot"
    warm = snapshots and int(os.getenv("LANGBOT_OPENSANDBOX_PAUSE_SECONDS", "0")) > 0
    assert (first["backend_session_id"] == resumed["backend_session_id"]) == warm
    # A full Docker snapshot also captures files outside /workspace.
    if snapshots:
        assert await run(resumed, "cat /tmp/box-ephemeral") == "ephemeral"
    else:
        await run(resumed, "test ! -e /tmp/box-ephemeral")
    assert await run(resumed, ".venv/bin/python app.py") == "42"
    assert await client.delete_durable_workspace(spec, ctx)
    assert not (await client.get_durable_workspace(spec.durable_workspace, ctx))[
        "exists"
    ]
    fresh = await client.create_session(spec, ctx)
    await run(
        fresh, "test ! -e app.py && test ! -e .venv && test ! -e /tmp/box-ephemeral"
    )


@pytest.mark.skipif(
    _BACKEND != "opensandbox"
    or os.environ.get("LANGBOT_OPENSANDBOX_STORAGE") != "snapshot",
    reason="requires remote snapshot storage",
)
async def test_recover_unclosed_opensandbox_without_replaying_user_command(tmp_path):
    """Abandon the first SDK handle without retiring its live container."""
    from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend
    from langbot_plugin.box.opensandbox_workspace import OpenSandboxWorkspace

    path = tmp_path / hashlib.sha256(uuid.uuid4().bytes).hexdigest()[:40]
    instance = "crash-test-" + uuid.uuid4().hex
    first = OpenSandboxBackend(logging.getLogger(__name__))
    next_worker = OpenSandboxBackend(logging.getLogger(__name__))
    first.instance_id = next_worker.instance_id = instance
    spec = BoxSpec(
        backend="opensandbox",
        session_id="project",
        durable_workspace="assistant",
        cmd="echo written >> marker",
        network="on",
        read_only_rootfs=False,
    )
    previous = OpenSandboxWorkspace(path, 1)
    successor = OpenSandboxWorkspace(path, 2)
    active = None
    try:
        initial = await first.start_volume_session(spec, previous, 1000)
        try:
            assert (await first.exec(initial, spec)).ok
        finally:
            await first._clients.pop(initial.backend_session_id).sandbox.close()
        active = await next_worker.start_volume_session(spec, successor, 1000)
        assert active.backend_session_id != initial.backend_session_id
        result = await next_worker.exec(
            active, spec.model_copy(update={"cmd": "cat marker"})
        )
        assert result.ok and result.stdout == "written"
    finally:
        try:
            if active is not None:
                await next_worker.stop_session(active)
        finally:
            await next_worker.delete_remote_workspace(successor.snapshots)
    assert not successor.receipt.exists()
