"""OpenSandbox provider contracts, with no external service in CI."""

import asyncio
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from opensandbox import Sandbox, SandboxManager
from opensandbox.exceptions.sandbox import (
    SandboxApiException,
    SandboxError,
    SandboxInternalException,
)

from langbot_plugin.box.errors import (
    BoxBackendUnavailableError,
    BoxError,
    BoxExecutionInterruptedError,
    BoxSessionNotFoundError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxExecutionStatus, BoxSpec
from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id
from langbot_plugin.entities.io.context import ActionContext

from .test_runtime import _wait_until


_CONTEXT = ActionContext(
    instance_uuid="ci-instance", workspace_uuid="ci-workspace", placement_generation=1
)
_LOG = logging.getLogger(__name__)


def spec(**kwargs):
    return BoxSpec(
        **{
            "backend": "opensandbox",
            "network": "on",
            "read_only_rootfs": False,
            "session_id": "ci-box",
            "cmd": "echo ok",
            "persistent": True,
            **kwargs,
        }
    )


@pytest.fixture
def provider(tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.write_text("private-service-key\n")
    monkeypatch.setenv("LANGBOT_OPENSANDBOX_URL", "http://127.0.0.1:18089")
    monkeypatch.setenv("LANGBOT_OPENSANDBOX_API_KEY_FILE", str(key))
    monkeypatch.setenv("LANGBOT_OPENSANDBOX_IMAGE", "ci-python:1")
    monkeypatch.delenv("LANGBOT_BOX_CONFIG", raising=False)
    remote = AsyncMock()
    remote.id = "remote-id"
    remote.commands.run.return_value = SimpleNamespace(
        exit_code=0, logs=SimpleNamespace(stdout=[])
    )
    remote.get_info.return_value = SimpleNamespace(
        status=SimpleNamespace(state="Running")
    )
    monkeypatch.setattr(Sandbox, "create", AsyncMock(return_value=remote))
    manager = AsyncMock()
    manager.__aenter__.return_value = manager
    monkeypatch.setattr(SandboxManager, "create", AsyncMock(return_value=manager))
    return OpenSandboxBackend(_LOG), remote, manager


async def test_sdk_config_reuses_tls_setup_but_not_transports_or_old_keys(
    provider, tmp_path
):
    from opensandbox.transport import RetryPolicy

    backend, _, _ = provider
    control = backend._connection()
    stream = backend._connection(streaming=True)
    assert control is not stream
    assert backend._connection(streaming=True) is stream
    assert control.retry_policy == RetryPolicy()
    assert stream.retry_policy.initial_backoff.total_seconds() == 0.05
    assert not stream.retry_policy.retryable_status_codes_non_idempotent
    first = stream.with_transport_if_missing()
    second = stream.with_transport_if_missing()
    try:
        assert first.transport is not second.transport
        assert stream.transport is None
    finally:
        await first.close_transport_if_owned()
        await second.close_transport_if_owned()

    key = tmp_path / "key"
    key.write_text("replacement")
    assert backend._connection().api_key == "replacement"
    assert backend._connection(streaming=True) is not stream
    key.unlink()
    with pytest.raises(BoxBackendUnavailableError):
        backend._connection()
    assert not backend._connections


async def test_explicit_only_and_readonly_probe(provider):
    backend, _, manager = provider
    runtime = BoxRuntime(_LOG, backends=[backend])
    assert await runtime._select_backend() is None
    runtime.init({"backend": "local"})
    assert await runtime._select_backend() is None
    rows = await runtime.get_backends()
    row = next(row for row in rows if row["name"] == "opensandbox")
    assert row["available"] and row["limit_capabilities"]["cpus"]
    assert not row["limit_capabilities"]["pids_limit"] and not row["managed_processes"]
    assert "private-service-key" not in str(rows)
    manager.list_sandbox_infos.assert_awaited_once()
    Sandbox.create.assert_not_called()
    manager.list_sandbox_infos.side_effect = SandboxApiException(
        status_code=401, message="private-service-key"
    )
    runtime.init({"backend": "opensandbox"})
    assert await runtime._select_backend() is None
    assert backend.unavailable_reason() == "opensandbox_authentication_failed"


async def test_unconfigured_is_absent_and_cannot_fall_back(monkeypatch):
    monkeypatch.delenv("LANGBOT_OPENSANDBOX_URL", raising=False)
    monkeypatch.delenv("LANGBOT_BOX_CONFIG", raising=False)
    runtime = BoxRuntime(_LOG)
    assert not any(b for b in runtime.backends if b and b.name == "opensandbox")
    runtime.init({"backend": "opensandbox"})
    assert await runtime._select_backend() is None
    with pytest.raises(BoxBackendUnavailableError):
        await runtime.create_session(spec(), action_context=_CONTEXT)


@pytest.mark.parametrize(
    "override",
    [
        {"network": "off"},
        {"read_only_rootfs": True},
        {"host_path_mode": "ro"},
        {"image": "other-image"},
        {"durable_workspace": "durable"},
    ],
)
async def test_unsupported_constraints_fail_before_create(provider, override):
    backend, _, _ = provider
    with pytest.raises(BoxValidationError):
        await backend.start_session(spec(**override))
    Sandbox.create.assert_not_called()


async def test_runtime_reuses_private_session_and_bounds_output(provider):
    backend, remote, _ = provider
    runtime = BoxRuntime(_LOG, backends=[backend])
    runtime.init({"backend": "opensandbox"})
    try:
        info = await runtime.create_session(spec(), action_context=_CONTEXT)
        assert info["image"] == "ci-python:1"
        assert info.get("host_path") is None and "private-service-key" not in str(info)
        assert Sandbox.create.call_args.kwargs["env"] == {
            "EXECD_API_GRACE_SHUTDOWN": "0s"
        }
        launch = Sandbox.create.call_args.kwargs
        assert launch["health_check_polling_interval"].total_seconds() == 0.1
        assert not launch.get("skip_health_check")
        assert Sandbox.create.call_args.kwargs["resource"] == {
            "cpu": "1.0",
            "memory": "512Mi",
        }

        async def run(command, *, handlers, opts):
            assert (
                opts.uid == opts.gid == 65534 and opts.working_directory == "/workspace"
            )
            assert opts.envs["X"] == "exec" and "private-service-key" not in str(
                opts.envs
            )
            assert handlers.skip_accumulation
            await handlers.on_stdout(SimpleNamespace(text="x" * (1024 * 1024 + 7)))
            await handlers.on_stderr(SimpleNamespace(text="error\n"))
            return SimpleNamespace(exit_code=7)

        remote.commands.run.side_effect = run
        for _ in range(2):
            result = await runtime.execute(
                spec(env={"X": "exec"}), action_context=_CONTEXT
            )
            assert result.exit_code == 7 and result.stderr == "error"
            assert "7 bytes discarded" in result.stdout
        Sandbox.create.assert_awaited_once()
        remote.renew.assert_not_called()
    finally:
        await runtime.shutdown()
    remote.kill.assert_awaited_once()
    remote.close.assert_awaited_once()


@pytest.mark.parametrize("failure", ["timeout", "cancel", "disconnect"])
async def test_interrupted_execution_retires_remote_session(provider, failure):
    backend, remote, _ = provider
    runtime = BoxRuntime(_LOG, backends=[backend])
    await runtime.create_session(spec(), action_context=_CONTEXT)
    started = asyncio.Event()

    async def delayed(*args, **kwargs):
        started.set()
        if failure == "disconnect":
            raise ConnectionError("private-service-key")
        if failure == "timeout":
            raise asyncio.TimeoutError
        await asyncio.Event().wait()

    remote.commands.run.side_effect = delayed
    try:
        task = asyncio.create_task(runtime.execute(spec(), action_context=_CONTEXT))
        await asyncio.wait_for(started.wait(), timeout=2)
        if failure == "timeout":
            assert (await task).status == BoxExecutionStatus.TIMED_OUT
        elif failure == "disconnect":
            with pytest.raises(BoxExecutionInterruptedError) as exc:
                await task
            assert "private-service-key" not in str(exc.value)
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert runtime.get_sessions() == []
        remote.kill.assert_awaited_once()
    finally:
        await runtime.shutdown()


@pytest.mark.parametrize("failure", ["incomplete", "timeout", "cancel"])
async def test_interrupted_run_cleanup_fences_existing_generation(
    provider, failure, caplog
):
    backend, remote, _ = provider
    runtime = BoxRuntime(_LOG, backends=[backend])
    sid = namespace_session_id(_CONTEXT, "cleanup")
    info = await runtime.create_session(spec(session_id=sid), _CONTEXT)
    bound = spec(session_id=sid, expected_session_generation=info["session_generation"])
    started, release = asyncio.Event(), asyncio.Event()

    async def interrupted(command, **kwargs):
        if "outbox" not in command:
            return SimpleNamespace(exit_code=0)
        started.set()
        await release.wait()
        if failure == "timeout":
            raise asyncio.TimeoutError
        raise SandboxInternalException(
            "private-service-key",
            error=SandboxError(
                SandboxError.COMMAND_STREAM_INCOMPLETE, "private-detail"
            ),
        )

    try:
        assert (await runtime.execute(bound, _CONTEXT)).ok
        remote.commands.run.reset_mock()
        remote.commands.run.side_effect = interrupted
        caplog.set_level(logging.INFO)
        cleanup = asyncio.create_task(
            runtime.cleanup_run_files(sid, "current", _CONTEXT)
        )
        await asyncio.wait_for(started.wait(), 2)
        queued = asyncio.create_task(runtime.execute(bound, _CONTEXT))
        await _wait_until(lambda: runtime._active_exec_counts[sid] == 1)
        if failure == "cancel":
            cleanup.cancel()
        else:
            release.set()
        error, followup = await asyncio.wait_for(
            asyncio.gather(cleanup, queued, return_exceptions=True), 3
        )
        if failure == "cancel":
            assert isinstance(error, asyncio.CancelledError)
        elif failure == "timeout":
            assert isinstance(error, BoxError) and "cleanup failed" in str(error)
        else:
            assert isinstance(error, BoxExecutionInterruptedError)
            assert "COMMAND_STREAM_INCOMPLETE" in caplog.text
            assert "private-service-key" not in caplog.text + str(error)
            assert "private-detail" not in caplog.text + str(error)
        assert isinstance(followup, BoxSessionNotFoundError)
        remote.commands.run.assert_awaited_once()
        assert not runtime.get_sessions()
    finally:
        release.set()
        await runtime.shutdown()
    remote.kill.assert_awaited_once()


async def test_cleanup_stop_failure_preserves_fence_and_releases_lease(
    provider, caplog
):
    backend, remote, _ = provider
    runtime = BoxRuntime(_LOG, backends=[backend])
    sid = namespace_session_id(_CONTEXT, "cleanup")
    info = await runtime.create_session(spec(session_id=sid), _CONTEXT)
    bound = spec(session_id=sid, expected_session_generation=info["session_generation"])
    started, release = asyncio.Event(), asyncio.Event()

    async def interrupted(*args, **kwargs):
        started.set()
        await release.wait()
        raise SandboxInternalException(
            "private-message", error=SandboxError("private-code")
        )

    remote.commands.run.side_effect = interrupted
    remote.kill.side_effect = [ConnectionError(), None]
    caplog.set_level(logging.INFO)
    try:
        first = asyncio.create_task(runtime.cleanup_run_files(sid, "current", _CONTEXT))
        await asyncio.wait_for(started.wait(), 2)
        pending = asyncio.create_task(
            runtime.cleanup_run_files(sid, "pending", _CONTEXT)
        )
        queued = asyncio.create_task(runtime.execute(bound, _CONTEXT))
        await _wait_until(
            lambda: runtime._session_leases[sid] == 2
            and runtime._active_exec_counts[sid] == 1
        )
        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(first, pending, queued, return_exceptions=True), 3
        )
        assert isinstance(results[0], BoxExecutionInterruptedError)
        assert all(isinstance(e, BoxSessionNotFoundError) for e in results[1:])
        await _wait_until(lambda: not runtime._closing_session_tasks)
        assert runtime.get_session(sid)["status"] == "closing"
        assert (runtime._session_leases, runtime._active_exec_counts) == ({}, {})
        assert (
            "private-message" not in caplog.text and "private-code" not in caplog.text
        )
        await runtime.delete_session(sid)
        assert remote.kill.await_count == 2
        assert not runtime.get_sessions()
    finally:
        release.set()
        await runtime.shutdown()


async def test_queued_or_completed_cleanup_does_not_retire_session(provider):
    backend, remote, _ = provider
    runtime = BoxRuntime(_LOG, backends=[backend])
    sid = namespace_session_id(_CONTEXT, "cleanup")
    await runtime.create_session(spec(session_id=sid), _CONTEXT)
    try:
        async with runtime._sessions[sid].lock:
            cleanup = asyncio.create_task(
                runtime.cleanup_run_files(sid, "current", _CONTEXT)
            )
            await _wait_until(lambda: runtime._session_leases[sid] == 1)
            cleanup.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cleanup
        remote.commands.run.return_value = SimpleNamespace(exit_code=1)
        with pytest.raises(BoxError, match="cleanup failed"):
            await runtime.cleanup_run_files(sid, "current", _CONTEXT)
        remote.commands.run.return_value = SimpleNamespace(exit_code=0)
        await runtime.cleanup_run_files(sid, "current", _CONTEXT)
        assert len(runtime.get_sessions()) == 1
        remote.kill.assert_not_called()
    finally:
        await runtime.shutdown()


async def test_command_drains_output_after_terminal_event(provider):
    from opensandbox.models.execd import ExecutionHandlers

    backend, remote, _ = provider
    info = await backend.start_session(spec())

    async def run(command, *, handlers: ExecutionHandlers, opts):
        await handlers.on_stdout(SimpleNamespace(text="first"))
        if handlers.on_execution_complete:
            await handlers.on_execution_complete(
                SimpleNamespace(execution_time_in_millis=1)
            )
        await asyncio.sleep(0)
        await handlers.on_stdout(SimpleNamespace(text="last"))
        await handlers.on_stderr(SimpleNamespace(text="tail"))
        return SimpleNamespace(exit_code=0)

    remote.commands.run.side_effect = run
    try:
        result = await backend.exec(info, spec())
        assert (result.stdout, result.stderr, result.exit_code) == (
            "firstlast",
            "tail",
            0,
        )
    finally:
        await backend.stop_session(info)


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative helpers")
def test_standalone_file_helpers_preserve_limits_and_link_checks(tmp_path):
    from langbot_plugin.box.opensandbox_backend import _file_helper_source

    ns = {}
    exec(_file_helper_source(True), ns)
    root = str(tmp_path)
    name = "subdir/with 'quotes'.bin"
    ns["write_workspace_file"](root, name, b"test", 4)
    ns = {}
    exec(_file_helper_source(False), ns)
    read = ns["read_workspace_file"]
    assert read(root, name, 4) == b"test"
    with pytest.raises(ValueError, match="size limit"):
        read(root, name, 3)
    (tmp_path / "alias").symlink_to(tmp_path / name)
    with pytest.raises(OSError):
        read(root, "alias", 4)


async def test_removal_waits_for_peer_streams_and_releases_cancelled_waiters(provider):
    backend, remote, _ = provider
    info = await backend.start_session(spec())
    async with backend._streams.enter(backend._removals, 1):
        # Data calls do not block each other.
        assert (await backend.exec(info, spec())).ok
        stopping = asyncio.create_task(backend.stop_session(info))
        await asyncio.sleep(0)
        remote.kill.assert_not_called()
    await stopping
    remote.kill.assert_awaited_once()
    assert backend._removals.idle.is_set()

    info = await backend.start_session(spec())
    async with backend._removals.enter(backend._streams, 1):
        remote.commands.run.reset_mock()
        pending = asyncio.create_task(backend.exec(info, spec()))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        remote.commands.run.assert_not_called()
    assert backend._streams.idle.is_set()
    assert (await backend.exec(info, spec())).ok
    await backend.stop_session(info)


async def test_interrupted_session_does_not_wait_for_peer_data(provider):
    backend, remote, _ = provider
    info = await backend.start_session(spec())
    backend._clients[info.backend_session_id].interrupted = True
    async with backend._streams.enter(backend._removals, 1):
        await asyncio.wait_for(backend.stop_session(info), 0.25)
    remote.kill.assert_awaited_once()


async def test_transfer_bounds_lease_and_stop_retry(provider):
    backend, remote, _ = provider
    info = await backend.start_session(spec())
    with pytest.raises(ValueError):
        await backend.upload_file(info, "/workspace/file", b"ab", 1)
    with pytest.raises(ValueError):
        await backend.download_file(info, "/workspace/../other", 4)
    remote.files.write_file.assert_not_called()
    remote.files.read_bytes_stream.assert_not_called()
    backend._clients[remote.id].expires_at = 0
    await backend.exec(info, spec())
    remote.renew.assert_awaited_once()
    remote.kill.side_effect = [
        SandboxApiException(status_code=503),
        SandboxApiException(status_code=404),
    ]
    with pytest.raises(BoxError):
        await backend.stop_session(info)
    remote.close.assert_not_called()
    await backend.stop_session(info)
    await backend.stop_session(info)
    assert remote.kill.await_count == 2
    remote.close.assert_awaited_once()


async def test_bootstrap_failure_destroys_created_sandbox(provider):
    backend, remote, _ = provider
    remote.commands.run.side_effect = RuntimeError("private-service-key")
    with pytest.raises(BoxError) as exc:
        await backend.start_session(spec())
    assert "private-service-key" not in str(exc.value)
    remote.destroy.assert_awaited_once()


async def test_workspace_routes_are_operator_bound_and_probe_cache_is_isolated(
    provider, tmp_path, monkeypatch
):
    import json

    _, remote, manager = provider
    other_key = tmp_path / "other-key"
    other_key.write_text("other-private-service-key")
    routes = tmp_path / "routes.json"
    routes.write_text(
        json.dumps(
            {
                _CONTEXT.workspace_uuid: {
                    "url": "https://worker.example",
                    "api_key_file": str(other_key),
                    "image": "worker-image:1",
                    "egress_mode": "dns+nft",
                },
                "peer": {
                    "url": "https://worker.example/",
                    "api_key_file": str(other_key),
                    "image": "other:1",
                },
            }
        )
    )
    monkeypatch.setenv("LANGBOT_OPENSANDBOX_WORKSPACES_FILE", str(routes))
    backend = OpenSandboxBackend(_LOG)
    tenant = backend.for_workspace(_CONTEXT.workspace_uuid)
    assert backend._streams is not tenant._streams
    assert backend.for_workspace("peer")._removals is tenant._removals
    runtime = BoxRuntime(_LOG, backends=[backend])
    runtime.init({"backend": "opensandbox"})
    try:
        for workspace, expected in (
            (_CONTEXT.workspace_uuid, True),
            ("default", False),
        ):
            items = await runtime.get_backends(workspace_uuid=workspace)
            row = next(row for row in items if row["name"] == "opensandbox")
            assert row["capabilities"]["network_off"] == expected
            assert "private-service-key" not in str(
                row
            ) and "worker.example" not in str(row)
        info = await runtime.create_session(spec(), action_context=_CONTEXT)
        assert info["image"] == "worker-image:1" and backend.image == "ci-python:1"
        config = Sandbox.create.call_args.kwargs["connection_config"]
        assert (
            config.domain == "worker.example"
            and config.api_key == "other-private-service-key"
        )
        assert not backend._clients
        with pytest.raises(BoxValidationError):
            backend.for_workspace("default").resolve_image(spec(image="worker-image:1"))
    finally:
        await runtime.shutdown()
    remote.kill.assert_awaited_once()


async def test_network_policy_is_sent_and_verified_before_bootstrap(provider):
    backend, remote, _ = provider
    backend.egress_enforced = True
    remote.get_egress_policy.return_value = SimpleNamespace(
        default_action="allow", egress=[]
    )
    with pytest.raises(BoxValidationError, match="network policy"):
        await backend.start_session(spec(network="off"))
    policy = Sandbox.create.call_args.kwargs["network_policy"]
    assert policy.default_action == "deny" and policy.egress == []
    remote.commands.run.assert_not_called()
    remote.destroy.assert_awaited_once()


async def test_command_metrics_do_not_delay_cleanup_or_leak_arguments(provider, caplog):
    backend, remote, _ = provider
    backend._metrics = True
    started = asyncio.Event()

    async def sample():
        started.set()
        await asyncio.Event().wait()

    remote.get_metrics.side_effect = sample
    with caplog.at_level(logging.INFO):
        info = await backend.start_session(spec())
        await asyncio.wait_for(started.wait(), 2)
        await backend.exec(info, spec(cmd="printf hidden-argument"))
        await asyncio.wait_for(backend.stop_session(info), 1)
    assert "action=exec" in caplog.text and "action=stop" in caplog.text
    assert (
        "private-service-key" not in caplog.text
        and "hidden-argument" not in caplog.text
    )


def test_invalid_profile_never_falls_back_to_the_default_account(
    provider, tmp_path, monkeypatch
):
    path = tmp_path / "invalid"
    path.write_text('{"workspace": {"api_key":"must-not-appear"}}')
    monkeypatch.setenv("LANGBOT_OPENSANDBOX_WORKSPACES_FILE", str(path))
    with pytest.raises(BoxValidationError) as exc:
        OpenSandboxBackend(_LOG)
    assert "must-not-appear" not in str(exc.value)
