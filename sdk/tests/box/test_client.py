"""Unit tests for ActionRPCBoxClient.

These tests do NOT require a real socket/transport – they mock the underlying
Handler (which owns the connection) so we can verify request construction, the
action sent for each public method, response deserialization into models, the
error-prefix translation logic, and timeout/failure handling.
"""

from __future__ import annotations

import datetime as dt
import logging
from unittest import mock

import pytest

from langbot_plugin.box.actions import LangBotToBoxAction
from langbot_plugin.box.client import (
    ActionRPCBoxClient,
    _translate_action_error,
)
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxArtifactNotPreparedError,
    BoxBackendUnavailableError,
    BoxError,
    BoxManagedProcessConflictError,
    BoxManagedProcessNotFoundError,
    BoxRuntimeUnavailableError,
    BoxReadinessError,
    BoxSessionConflictError,
    BoxSessionNotFoundError,
    BoxValidationError,
)
from langbot_plugin.box.models import (
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxManagedProcessInfo,
    BoxManagedProcessSpec,
    BoxManagedProcessStatus,
    BoxNetworkMode,
    BoxSpec,
    SandboxAdmissionGrant,
    SandboxAdmissionRevocation,
)
from langbot_plugin.box.tenancy import namespace_session_id
from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.entities.io.errors import ActionCallError, ActionCallTimeoutError


@pytest.fixture
def logger():
    return logging.getLogger("test.box.client")


@pytest.fixture
def handler():
    """A mocked Handler whose async call_action / send_file we control per-test."""
    h = mock.MagicMock()
    h.call_action = mock.AsyncMock()
    h.send_file = mock.AsyncMock(return_value="file-key-abc")
    return h


@pytest.fixture
def client(logger, handler):
    c = ActionRPCBoxClient(logger=logger)
    c.set_handler(handler)
    return c


def _managed_process_payload(**overrides) -> dict:
    payload = {
        "session_id": "sess-1",
        "process_id": "default",
        "status": "running",
        "command": "python",
        "args": ["app.py"],
        "cwd": "/workspace",
        "env_keys": ["FOO"],
        "attached": False,
        "started_at": "2024-01-01T00:00:00+00:00",
    }
    payload.update(overrides)
    return payload


# ── handler property / set_handler ────────────────────────────────────


def test_handler_property_raises_when_unset(logger):
    c = ActionRPCBoxClient(logger=logger)
    with pytest.raises(BoxRuntimeUnavailableError):
        _ = c.handler


def test_set_handler_makes_property_accessible(logger, handler):
    c = ActionRPCBoxClient(logger=logger)
    c.set_handler(handler)
    assert c.handler is handler


# ── _translate_action_error ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("BoxValidationError:", BoxValidationError),
        ("BoxSessionNotFoundError:", BoxSessionNotFoundError),
        ("BoxSessionConflictError:", BoxSessionConflictError),
        ("BoxManagedProcessNotFoundError:", BoxManagedProcessNotFoundError),
        ("BoxManagedProcessConflictError:", BoxManagedProcessConflictError),
        ("BoxBackendUnavailableError:", BoxBackendUnavailableError),
        ("BoxAdmissionError:", BoxAdmissionError),
        ("BoxReadinessError:", BoxReadinessError),
    ],
)
def test_translate_action_error_maps_known_prefixes(prefix, expected):
    err = _translate_action_error(Exception(f"{prefix} something went wrong"))
    assert type(err) is expected
    assert "something went wrong" in str(err)


def test_translate_action_error_falls_back_to_base():
    err = _translate_action_error(Exception("totally unknown failure"))
    assert type(err) is BoxError
    assert "totally unknown failure" in str(err)


@pytest.mark.parametrize("prefix", ["ActionCallError: ", "guest stderr: ", "\n"])
def test_embedded_guest_error_does_not_change_type(prefix):
    err = _translate_action_error(
        ActionCallError(f"{prefix}BoxSessionNotFoundError: no such session")
    )
    assert type(err) is BoxError


@pytest.mark.parametrize(
    "error,expected",
    [
        (
            ActionCallError("BoxArtifactNotPreparedError: missing"),
            BoxArtifactNotPreparedError,
        ),
        (
            ActionCallError("BoxError: BoxArtifactNotPreparedError: already executed"),
            BoxError,
        ),
        (BoxError("BoxArtifactNotPreparedError: already executed"), BoxError),
        (ActionCallTimeoutError("BoxArtifactNotPreparedError: timed out"), BoxError),
        (RuntimeError("BoxArtifactNotPreparedError: local error"), BoxError),
    ],
)
def test_preflight_error_requires_the_exact_remote_exception(error, expected):
    assert type(_translate_action_error(error)) is expected


@pytest.mark.anyio
async def test_execute_preserves_the_remote_preflight_error(client, handler):
    handler.call_action.side_effect = ActionCallError(
        "BoxArtifactNotPreparedError: missing"
    )
    with pytest.raises(BoxArtifactNotPreparedError):
        await client.execute(BoxSpec(session_id="cold", cmd="echo once"))
    handler.call_action.assert_awaited_once()


# ── _call error handling ──────────────────────────────────────────────


@pytest.mark.anyio
async def test_call_unavailable_propagates_when_no_handler(logger):
    c = ActionRPCBoxClient(logger=logger)
    # No handler set → handler property raises BoxRuntimeUnavailableError,
    # which _call must re-raise untouched (not translate it).
    with pytest.raises(BoxRuntimeUnavailableError):
        await c.get_status()


@pytest.mark.anyio
async def test_call_translates_arbitrary_exception(client, handler):
    handler.call_action.side_effect = RuntimeError("BoxValidationError: bad spec")
    with pytest.raises(BoxValidationError) as exc_info:
        await client.get_status()
    assert "bad spec" in str(exc_info.value)


@pytest.mark.anyio
async def test_call_translates_unknown_to_base_box_error(client, handler):
    handler.call_action.side_effect = RuntimeError("connection reset")
    with pytest.raises(BoxError) as exc_info:
        await client.get_status()
    assert type(exc_info.value) is BoxError


@pytest.mark.anyio
async def test_call_passes_action_data_and_default_timeout(client, handler):
    handler.call_action.return_value = {"ok": True}
    await client.get_status()
    handler.call_action.assert_awaited_once()
    args, kwargs = handler.call_action.call_args
    assert args[0] is LangBotToBoxAction.STATUS
    assert args[1] == {}
    assert kwargs["timeout"] == 15.0
    assert kwargs["cancel_peer_on_cancel"] is False


# ── initialize ────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_initialize_sends_health(client, handler):
    handler.call_action.return_value = {}
    await client.initialize()
    action = handler.call_action.call_args.args[0]
    assert action is LangBotToBoxAction.HEALTH


@pytest.mark.anyio
async def test_initialize_wraps_failure_in_unavailable(client, handler):
    handler.call_action.side_effect = RuntimeError("boom")
    with pytest.raises(BoxRuntimeUnavailableError) as exc_info:
        await client.initialize()
    assert "box runtime unavailable" in str(exc_info.value)


@pytest.mark.anyio
async def test_upsert_sandbox_admission_grant_uses_host_control_action(client, handler):
    handler.call_action.return_value = {"installed": True}
    grant = SandboxAdmissionGrant(
        instance_uuid="instance-a",
        workspace_uuid="workspace-a",
        execution_generation=2,
        entitlement_revision=7,
        expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=60),
        max_sessions=1,
        max_managed_processes=0,
    )

    result = await client.upsert_sandbox_admission_grant(grant)

    assert result == {"installed": True}
    args, kwargs = handler.call_action.call_args
    assert args[0] is LangBotToBoxAction.UPSERT_SANDBOX_ADMISSION_GRANT
    assert args[1] == grant.model_dump(mode="json")
    assert kwargs["action_context"] is None


@pytest.mark.anyio
async def test_revoke_sandbox_admission_grant_uses_monotonic_tombstone(client, handler):
    handler.call_action.return_value = {"revoked": True}
    revocation = SandboxAdmissionRevocation(
        instance_uuid="instance-a",
        workspace_uuid="workspace-a",
        entitlement_revision=8,
    )

    result = await client.revoke_sandbox_admission_grant(revocation)

    assert result == {"revoked": True}
    args, kwargs = handler.call_action.call_args
    assert args[0] is LangBotToBoxAction.REVOKE_SANDBOX_ADMISSION_GRANT
    assert args[1] == revocation.model_dump(mode="json", exclude_defaults=True)
    assert kwargs["timeout"] == 30.0
    assert kwargs["action_context"] is None


# ── execute ───────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_execute_sends_spec_and_parses_result(client, handler):
    handler.call_action.return_value = {
        "session_id": "sess-9",
        "backend_name": "nsjail",
        "status": "completed",
        "exit_code": 0,
        "stdout": "hi\n",
        "stderr": "",
        "duration_ms": 42,
    }
    spec = BoxSpec(session_id="sess-9", cmd="echo hi")

    result = await client.execute(spec)

    assert isinstance(result, BoxExecutionResult)
    assert result.session_id == "sess-9"
    assert result.backend_name == "nsjail"
    assert result.status is BoxExecutionStatus.COMPLETED
    assert result.exit_code == 0
    assert result.stdout == "hi\n"
    assert result.duration_ms == 42
    assert result.ok is True

    # Verify the EXEC action, json-serialized spec payload, and 300s timeout.
    args, kwargs = handler.call_action.call_args
    assert args[0] is LangBotToBoxAction.EXEC
    assert args[1] == spec.model_dump(
        mode="json", exclude={"artifact_mounts", "local_mounts"}
    )
    assert kwargs["timeout"] == 300.0
    assert kwargs["cancel_peer_on_cancel"] is True


@pytest.mark.anyio
async def test_execute_timed_out_result(client, handler):
    handler.call_action.return_value = {
        "session_id": "sess-t",
        "backend_name": "e2b",
        "status": "timed_out",
        "exit_code": None,
        "stderr": "timed out",
        "duration_ms": 30000,
    }
    spec = BoxSpec(session_id="sess-t", cmd="sleep 100")

    result = await client.execute(spec)

    assert result.status is BoxExecutionStatus.TIMED_OUT
    assert result.exit_code is None
    assert result.stdout == ""  # default applied when key absent
    assert result.ok is False


@pytest.mark.anyio
async def test_execute_propagates_translated_error(client, handler):
    handler.call_action.side_effect = RuntimeError(
        "BoxBackendUnavailableError: no backend"
    )
    spec = BoxSpec(session_id="sess-x", cmd="ls")
    with pytest.raises(BoxBackendUnavailableError):
        await client.execute(spec)


# ── shutdown ──────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_shutdown_sends_action_and_clears_handler(client, handler):
    handler.call_action.return_value = {}
    await client.shutdown()
    assert handler.call_action.call_args.args[0] is LangBotToBoxAction.SHUTDOWN
    # Handler is cleared; subsequent calls now report unavailable.
    with pytest.raises(BoxRuntimeUnavailableError):
        _ = client.handler


@pytest.mark.anyio
async def test_shutdown_swallows_errors(client, handler):
    handler.call_action.side_effect = RuntimeError("already dead")
    # Should not raise even though the underlying call fails.
    await client.shutdown()
    with pytest.raises(BoxRuntimeUnavailableError):
        _ = client.handler


@pytest.mark.anyio
async def test_shutdown_noop_without_handler(logger):
    c = ActionRPCBoxClient(logger=logger)
    # No handler set: shutdown must be a quiet no-op.
    await c.shutdown()


# ── get_status / get_backend_info ─────────────────────────────────────


@pytest.mark.anyio
async def test_get_status_returns_raw_dict(client, handler):
    handler.call_action.return_value = {"healthy": True, "sessions": 3}
    result = await client.get_status()
    assert result == {"healthy": True, "sessions": 3}
    assert handler.call_action.call_args.args[0] is LangBotToBoxAction.STATUS


@pytest.mark.anyio
async def test_get_backend_info_returns_raw_dict(client, handler):
    handler.call_action.return_value = {"name": "nsjail", "available": True}
    result = await client.get_backend_info()
    assert result == {"name": "nsjail", "available": True}
    assert handler.call_action.call_args.args[0] is LangBotToBoxAction.GET_BACKEND_INFO


# ── sessions ──────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_get_sessions_unwraps_list(client, handler):
    handler.call_action.return_value = {
        "sessions": [{"session_id": "a"}, {"session_id": "b"}]
    }
    sessions = await client.get_sessions()
    assert sessions == [{"session_id": "a"}, {"session_id": "b"}]
    assert handler.call_action.call_args.args[0] is LangBotToBoxAction.GET_SESSIONS


@pytest.mark.anyio
async def test_get_session_sends_session_id(client, handler):
    handler.call_action.return_value = {"session_id": "sess-5", "backend_name": "e2b"}
    result = await client.get_session("sess-5")
    assert result == {"session_id": "sess-5", "backend_name": "e2b"}
    args = handler.call_action.call_args.args
    assert args[0] is LangBotToBoxAction.GET_SESSION
    assert args[1] == {"session_id": "sess-5"}


@pytest.mark.anyio
async def test_create_session_sends_spec(client, handler):
    handler.call_action.return_value = {
        "session_id": "new-sess",
        "backend_name": "nsjail",
    }
    spec = BoxSpec(session_id="new-sess", cmd="", network=BoxNetworkMode.ON)
    result = await client.create_session(spec)
    assert result == {"session_id": "new-sess", "backend_name": "nsjail"}
    args = handler.call_action.call_args.args
    assert args[0] is LangBotToBoxAction.CREATE_SESSION
    assert args[1] == spec.model_dump(
        mode="json", exclude={"artifact_mounts", "local_mounts"}
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "action"),
    [
        ("execute", LangBotToBoxAction.EXEC),
        ("create_session", LangBotToBoxAction.CREATE_SESSION),
    ],
)
async def test_nonempty_artifact_mounts_are_preserved(client, handler, method, action):
    handler.call_action.return_value = {
        "session_id": "artifact-session",
        "backend_name": "host",
        "status": "completed",
        "exit_code": 0,
        "duration_ms": 1,
    }
    digest = "sha256:" + "a" * 64
    spec = BoxSpec(
        session_id="artifact-session",
        cmd="true",
        artifact_mounts=[{"content_digest": digest}],
    )

    await getattr(client, method)(spec)

    args = handler.call_action.call_args.args
    assert args[0] is action
    assert args[1]["artifact_mounts"] == [{"content_digest": digest}]


@pytest.mark.anyio
async def test_create_session_allows_queue_and_backend_startup_timeout(client, handler):
    handler.call_action.return_value = {
        "session_id": "new-sess",
        "backend_name": "docker",
    }
    spec = BoxSpec(session_id="new-sess", cmd="", network=BoxNetworkMode.ON)

    await client.create_session(spec)

    assert handler.call_action.call_args.kwargs["timeout"] == 300.0


@pytest.mark.anyio
async def test_delete_session_sends_id_with_timeout(client, handler):
    handler.call_action.return_value = {}
    await client.delete_session("sess-del")
    args, kwargs = handler.call_action.call_args
    assert args[0] is LangBotToBoxAction.DELETE_SESSION
    assert args[1] == {"session_id": "sess-del"}
    assert kwargs["timeout"] == 30.0


@pytest.mark.anyio
async def test_delete_session_translates_not_found(client, handler):
    handler.call_action.side_effect = RuntimeError("BoxSessionNotFoundError: missing")
    with pytest.raises(BoxSessionNotFoundError):
        await client.delete_session("nope")


# ── managed processes ─────────────────────────────────────────────────


@pytest.mark.anyio
async def test_start_managed_process_parses_info(client, handler):
    handler.call_action.return_value = _managed_process_payload()
    spec = BoxManagedProcessSpec(command="python", args=["app.py"])

    info = await client.start_managed_process("sess-1", spec)

    assert isinstance(info, BoxManagedProcessInfo)
    assert info.session_id == "sess-1"
    assert info.process_id == "default"
    assert info.status is BoxManagedProcessStatus.RUNNING
    assert info.command == "python"
    assert info.args == ["app.py"]

    args = handler.call_action.call_args.args
    assert args[0] is LangBotToBoxAction.START_MANAGED_PROCESS
    assert args[1] == {
        "session_id": "sess-1",
        "spec": spec.model_dump(mode="json"),
    }


@pytest.mark.anyio
async def test_start_managed_process_conflict_error(client, handler):
    handler.call_action.side_effect = RuntimeError(
        "BoxManagedProcessConflictError: already running"
    )
    spec = BoxManagedProcessSpec(command="python")
    with pytest.raises(BoxManagedProcessConflictError):
        await client.start_managed_process("sess-1", spec)


@pytest.mark.anyio
async def test_get_managed_process_default_and_explicit_id(client, handler):
    handler.call_action.return_value = _managed_process_payload(
        process_id="worker",
        status="exited",
        exit_code=0,
        exited_at="2024-01-01T00:05:00+00:00",
    )

    info = await client.get_managed_process("sess-1", "worker")

    assert isinstance(info, BoxManagedProcessInfo)
    assert info.process_id == "worker"
    assert info.status is BoxManagedProcessStatus.EXITED
    assert info.exit_code == 0

    args = handler.call_action.call_args.args
    assert args[0] is LangBotToBoxAction.GET_MANAGED_PROCESS
    assert args[1] == {"session_id": "sess-1", "process_id": "worker"}


@pytest.mark.anyio
async def test_get_managed_process_uses_default_process_id(client, handler):
    handler.call_action.return_value = _managed_process_payload()
    await client.get_managed_process("sess-1")
    assert handler.call_action.call_args.args[1]["process_id"] == "default"


@pytest.mark.anyio
async def test_get_managed_process_not_found(client, handler):
    handler.call_action.side_effect = RuntimeError(
        "BoxManagedProcessNotFoundError: gone"
    )
    with pytest.raises(BoxManagedProcessNotFoundError):
        await client.get_managed_process("sess-1", "ghost")


@pytest.mark.anyio
async def test_stop_managed_process_sends_payload_with_timeout(client, handler):
    handler.call_action.return_value = {}
    await client.stop_managed_process("sess-1", "worker")
    args, kwargs = handler.call_action.call_args
    assert args[0] is LangBotToBoxAction.STOP_MANAGED_PROCESS
    assert args[1] == {"session_id": "sess-1", "process_id": "worker"}
    assert kwargs["timeout"] == 30.0


@pytest.mark.anyio
async def test_stop_managed_process_default_id(client, handler):
    handler.call_action.return_value = {}
    await client.stop_managed_process("sess-1")
    assert handler.call_action.call_args.args[1]["process_id"] == "default"


# ── websocket url builder ─────────────────────────────────────────────


def test_ws_url_from_https(client):
    url = client.get_managed_process_websocket_url(
        "sess-1", "https://relay.example.com"
    )
    assert url == (
        "wss://relay.example.com/v1/sessions/sess-1/managed-process/default/ws"
    )


def test_ws_url_from_http(client):
    url = client.get_managed_process_websocket_url(
        "sess-1", "http://relay.example.com", process_id="worker"
    )
    assert url == (
        "ws://relay.example.com/v1/sessions/sess-1/managed-process/worker/ws"
    )


def test_ws_url_from_bare_host(client):
    url = client.get_managed_process_websocket_url("sess-1", "relay:8080")
    assert url == ("ws://relay:8080/v1/sessions/sess-1/managed-process/default/ws")


def test_ws_url_uses_generation_scoped_physical_session(client):
    context = ActionContext(
        instance_uuid="instance-a",
        workspace_uuid="workspace-a",
        placement_generation=3,
    )

    url = client.get_managed_process_websocket_url(
        "sess-1",
        "https://relay.example.com",
        process_id="worker",
        action_context=context,
    )

    assert namespace_session_id(context, "sess-1") in url
    assert "instance-a" not in url
    assert "workspace-a" not in url


# ── init ──────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_init_sends_config(client, handler):
    from langbot_plugin.runtime.io.handler import BOX_FILE_CHUNK_MAX_LENGTH

    handler.call_action.return_value = {
        "initialized": True,
        "network_workspace": True,
        "directory_archive": True,
        "artifact_cache_preflight": True,
    }
    await client.init({"backend": "nsjail", "foo": 1})
    args = handler.call_action.call_args.args
    assert args[0] is LangBotToBoxAction.INIT
    assert args[1] == {
        "backend": "nsjail",
        "foo": 1,
        "protocol_version": 2,
        "file_chunk_256k": True,
        "file_chunk_max_bytes": BOX_FILE_CHUNK_MAX_LENGTH,
    }


@pytest.mark.anyio
async def test_get_backends_preserves_probe_status_and_refresh(client, handler):
    items = [{"name": "e2b", "available": False, "reason": "environment_unavailable"}]
    handler.call_action.return_value = {"backends": items}
    assert await client.get_backends(refresh=True) == items
    assert handler.call_action.call_args.args[0] is LangBotToBoxAction.GET_BACKENDS
    assert handler.call_action.call_args.args[1] == {"refresh": True}


@pytest.mark.anyio
@pytest.mark.parametrize("override,expected", [(None, 720.0), (20.0, 20.0)])
async def test_exec_timeout_budget_and_unknown_outcome(
    client, handler, override, expected
):
    from langbot_plugin.box.errors import BoxExecutionOutcomeUnknownError

    timeout = ActionCallTimeoutError("no reply")
    handler.call_action.side_effect = timeout
    with pytest.raises(BoxExecutionOutcomeUnknownError) as caught:
        await client.execute(
            BoxSpec(session_id="s", cmd="run", timeout_sec=600), timeout=override
        )
    assert caught.value.__cause__ is timeout
    handler.call_action.assert_awaited_once()
    assert handler.call_action.call_args.kwargs["timeout"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "action",
    [
        LangBotToBoxAction.CREATE_SESSION,
        LangBotToBoxAction.START_MANAGED_PROCESS,
    ],
)
async def test_start_timeout_does_not_permit_replay(client, handler, action):
    from langbot_plugin.box.errors import BoxExecutionOutcomeUnknownError

    handler.call_action.side_effect = ActionCallTimeoutError("late")
    with pytest.raises(BoxExecutionOutcomeUnknownError):
        await client._call(action, {})
    handler.call_action.assert_awaited_once()


async def test_process_receipts_are_never_sent_to_an_unaware_peer(client, handler):
    from langbot_plugin.box.errors import BoxRuntimeCompatibilityError

    guard = {
        "expected_session_generation": "g1",
        "expected_process_generation": "1" * 32,
    }
    client.capabilities = frozenset({"managed_process_generation"})
    with pytest.raises(BoxRuntimeCompatibilityError):
        await client.stop_managed_process("s1", **guard)
    with pytest.raises(BoxRuntimeCompatibilityError):
        await client.start_managed_process(
            "s1",
            BoxManagedProcessSpec(command="python"),
            expected_session_generation="g1",
            require_process_absent=True,
        )
    handler.call_action.assert_not_awaited()

    client.capabilities = client.capabilities | {"managed_process_receipt"}
    handler.call_action.return_value = _managed_process_payload(
        process_generation="1" * 32
    )
    await client.start_managed_process(
        "s1",
        BoxManagedProcessSpec(command="python"),
        expected_session_generation="g1",
        require_process_absent=True,
    )
    assert handler.call_action.await_args.args[1]["require_process_absent"] is True
    await client.get_managed_process("s1", **guard)
    assert handler.call_action.await_args.args[1] == {
        "session_id": "s1",
        "process_id": "default",
        **guard,
    }
    await client.stop_managed_process("s1", **guard)
    assert handler.call_action.await_args.args[1] == {
        "session_id": "s1",
        "process_id": "default",
        **guard,
    }


@pytest.mark.parametrize(
    "outcome", ["ok", "truncated", "timeout", "different_session", "no_support"]
)
async def test_file_action_is_typed_and_mutations_are_never_replayed(
    client, handler, outcome
):
    from langbot_plugin.box.errors import (
        BoxExecutionOutcomeUnknownError,
        BoxRuntimeCompatibilityError,
    )
    from langbot_plugin.box.file_operations import parse_request
    from langbot_plugin.box.protocol import CAP_FILE_OPERATION

    ctx = ActionContext(
        instance_uuid="unit", workspace_uuid="workspace", placement_generation=1
    )
    spec = BoxSpec(session_id="files", expected_session_generation="g1")
    request = parse_request(
        {"op": "write", "path": "/workspace/新.txt", "content": "🌲", "mode": "append"}
    )
    if outcome == "no_support":
        with pytest.raises(BoxRuntimeCompatibilityError):
            await client.execute_file_operation(spec, request, action_context=ctx)
        handler.call_action.assert_not_awaited()
        return
    client.capabilities = frozenset({CAP_FILE_OPERATION})
    handler.call_action.return_value = {
        "session_id": "other" if outcome == "different_session" else "files",
        "backend_name": "host",
        "status": "completed",
        "exit_code": 0,
        "duration_ms": 1,
        "file_result": {"ok": True}
        if outcome == "truncated"
        else {"ok": True, "path": request.path},
    }
    if outcome == "timeout":
        handler.call_action.side_effect = TimeoutError("lost response")
    if outcome == "ok":
        result = await client.execute_file_operation(spec, request, action_context=ctx)
        assert result.file_result == {"ok": True, "path": request.path}
    else:
        with pytest.raises(BoxExecutionOutcomeUnknownError):
            await client.execute_file_operation(spec, request, action_context=ctx)
    handler.call_action.assert_awaited_once()
    action, payload = handler.call_action.await_args.args
    assert action == LangBotToBoxAction.FILE_OPERATION
    assert set(payload) == {"session", "operation"}
    assert payload["operation"] == request.model_dump(mode="json")
    assert payload["session"]["expected_session_generation"] == "g1"
    assert not {"cmd", "env", "workdir", "recover_from_generation"}.intersection(
        payload["session"]
    )
    assert handler.call_action.await_args.kwargs["cancel_peer_on_cancel"] is True


@pytest.mark.parametrize("op", ["write", "edit", "read"])
def test_file_result_rejects_ambiguous_or_incomplete_guest_records(op):
    from langbot_plugin.box.client import parse_file_request
    from langbot_plugin.box.errors import BoxExecutionOutcomeUnknownError
    from langbot_plugin.box.file_rpc import operation_result

    options = {
        "write": {"content": "a"},
        "edit": {"old_string": "a", "new_string": "b"},
        "read": {},
    }
    request = parse_file_request({"op": op, "path": "/workspace/f", **options[op]})
    for stdout in (
        '{"ok": true, "path":',
        '{}\n{"ok":true,"path":"/workspace/f"}',
        "x" * 1_048_577,
    ):
        result = BoxExecutionResult(
            session_id="s",
            backend_name="host",
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout=stdout,
            duration_ms=1,
        )
        if op == "read":
            assert not operation_result(request, result).file_result["ok"]
        else:
            with pytest.raises(BoxExecutionOutcomeUnknownError):
                operation_result(request, result)
