"""A batch keeps one bound generation through prepare, cleanup and retries."""

import hashlib
import json
import logging
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box.actions import LangBotToBoxAction
from langbot_plugin.box.client import (
    ActionRPCBoxClient,
    DeleteMatchingFiles,
    DiscardSnapshot,
    EnsureOutbox,
    SnapshotFiles,
    parse_file_request,
)
from langbot_plugin.box.errors import (
    BoxExecutionOutcomeUnknownError,
    BoxValidationError,
)
from langbot_plugin.box.file_batches import guest_spec
from langbot_plugin.box.file_rpc import checked_record, decode_request, encode_request
from langbot_plugin.box.models import BoxHostMountMode, BoxSpec
from langbot_plugin.box.protocol import (
    CAP_FILE_BATCH,
    CAP_FILE_OPERATION,
    CAP_RUN_OUTBOX,
)
from langbot_plugin.entities.io.context import ActionContext

_CTX = ActionContext(
    instance_uuid="test", workspace_uuid="files", placement_generation=1
)
_SPEC = BoxSpec(session_id="s", expected_session_generation="g")
_PATH = "/workspace/outbox/run/report.txt"
_DIGEST = hashlib.sha256(b"ok").hexdigest()
_LIMITS = dict(io_scope="run", max_file_bytes=8, max_total_bytes=12)
_SNAPSHOT = SnapshotFiles(paths=[_PATH], snapshot_id="a" * 32, **_LIMITS)
_DELETE = DeleteMatchingFiles(digests={_PATH: _DIGEST}, **_LIMITS)
_DISCARD = DiscardSnapshot(io_scope="run", snapshot_id=_SNAPSHOT.snapshot_id)
_ENTRY = {"index": 0, "filename": "b" * 32 + ".bin", "size": 2, "sha256": _DIGEST}


@pytest.mark.parametrize(
    "batch", [_SNAPSHOT, _DELETE, _DISCARD, EnsureOutbox(io_scope="run")]
)
def test_file_batches_are_reserved_for_bound_transfer_operations(batch):
    envelope = encode_request(_SPEC, batch)
    assert (
        not {"cmd", "env", "workdir", "recover_from_generation"}
        & envelope["session"].keys()
    )
    spec, request = decode_request(envelope)
    assert request == batch and spec.expected_session_generation == "g"
    with pytest.raises(BoxValidationError):
        parse_file_request(envelope["operation"])
    with pytest.raises(BoxValidationError):
        guest_spec(
            spec.model_copy(update={"host_path_mode": BoxHostMountMode.READ_ONLY}),
            request,
        )
    del envelope["session"]["expected_session_generation"]
    with pytest.raises(BoxValidationError):
        decode_request(envelope)


def test_outbox_uses_the_existing_windows_path_guard(tmp_path, monkeypatch, capsys):
    from langbot_plugin.box.selected_files import ensure_outbox_script

    monkeypatch.setenv("LANGBOT_BOX_WORKSPACE", str(tmp_path))
    script = ensure_outbox_script("run").replace('if os.name == "nt":', "if True:")
    with pytest.raises(SystemExit) as done:
        exec(script, {})
    assert done.value.code == 0 and capsys.readouterr().out.strip() == "[]"
    assert (tmp_path / "outbox" / "run").is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor walk")
def test_outbox_creates_only_the_run_directory_and_refuses_links(tmp_path):
    from langbot_plugin.box.selected_files import ensure_outbox_script

    workspace = tmp_path / "work"
    workspace.mkdir()
    directory = workspace / "outbox" / "run"
    script = ensure_outbox_script("run").replace("/workspace/", str(workspace) + "/")
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, check=True
        )
        assert json.loads(result.stdout) == []
        assert directory.is_dir() and not list(directory.iterdir())
    directory.rmdir()
    directory.symlink_to(tmp_path, target_is_directory=True)
    assert (
        subprocess.run([sys.executable, "-c", script], capture_output=True).returncode
        != 0
    )
    directory.unlink()
    directory.parent.rmdir()
    directory.parent.symlink_to(tmp_path, target_is_directory=True)
    assert (
        subprocess.run([sys.executable, "-c", script], capture_output=True).returncode
        != 0
    )
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize(
    "fields",
    [
        {"paths": []},
        {"paths": [_PATH, _PATH]},
        {"paths": [f"/tmp/{i}" for i in range(21)]},
        {"paths": ["a"]},
        {"paths": ["/workspace/../file"]},
        {"paths": ["/workspace//file"]},
        {"paths": ["/workspace/outbox/other/result"]},
        {"paths": ["/workspace/inbox/run-extra/answer"]},
        {"paths": ["/workspace/.langbot-snapshots/run/anything"]},
        {"paths": ["/opt/langbot-artifacts/other/data"]},
        {"io_scope": "../other"},
        {"snapshot_id": "."},
        {"snapshot_root": "/tmp/"},
        {"cmd": "ignored"},
        {"max_total_bytes": True},
        {"max_total_bytes": 50 * 1024 * 1024 + 1},
        {"max_file_bytes": 10 * 1024 * 1024 + 1},
    ],
)
def test_reject_invalid_selection_before_guest_dispatch(fields):
    data = encode_request(_SPEC, _SNAPSHOT)
    data["operation"].update(fields)
    with pytest.raises(BoxValidationError):
        decode_request(data)


@pytest.mark.parametrize(
    "digests",
    [{}, {_PATH: "not a digest"}, {"/workspace/inbox/other/customer": _DIGEST}],
)
def test_deletion_requires_exact_scoped_receipts(digests):
    data = encode_request(_SPEC, _DELETE)
    data["operation"]["digests"] = digests
    with pytest.raises(BoxValidationError):
        decode_request(data)


def test_batch_receipt_requires_order_count_budget_and_unique_names():
    request = SnapshotFiles(
        paths=[_PATH, "/tmp/b.txt"], snapshot_id="a" * 32, **_LIMITS
    )
    second = dict(_ENTRY, index=1, filename="c" * 32 + ".bin")
    record = {"ok": True, "op": "snapshot", "files": [_ENTRY, second]}
    assert checked_record(request, record) == record
    for invalid in (
        [_ENTRY],
        [second, _ENTRY],
        [_ENTRY, dict(second, filename=_ENTRY["filename"])],
        [_ENTRY, dict(second, filename="../bad")],
        [_ENTRY, dict(second, size=9)],
        [dict(_ENTRY, size=8), dict(second, size=5)],
        [_ENTRY, dict(second, index=True)],
        [_ENTRY, dict(second, sha256="")],
    ):
        assert checked_record(request, dict(record, files=invalid))["ok"] is False
    with pytest.raises(BoxExecutionOutcomeUnknownError):
        checked_record(_DELETE, {"ok": True, "op": "discard_snapshot", "files": []})


@pytest.mark.parametrize("batch", [_DELETE, EnsureOutbox(io_scope="run")])
@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize("outcome", ["success", "lost", "malformed"])
async def test_client_selects_protocol_once_before_dispatch(batch, typed, outcome):
    client = ActionRPCBoxClient(logging.getLogger(__name__))
    call = AsyncMock()
    client.set_handler(SimpleNamespace(call_action=call))
    capabilities = {CAP_FILE_OPERATION}
    if typed or isinstance(batch, EnsureOutbox):
        capabilities.add(CAP_FILE_BATCH)
    if typed and isinstance(batch, EnsureOutbox):
        capabilities.add(CAP_RUN_OUTBOX)
    client.capabilities = frozenset(capabilities)
    call.return_value = {
        "session_id": "s",
        "backend_name": "host",
        "status": "completed",
        "exit_code": 0,
        "duration_ms": 1,
        "stdout": "[]" if outcome == "success" else "bad result",
        "file_result": {"ok": True, "op": batch.op, "files": []}
        if outcome == "success"
        else {},
    }
    if outcome == "lost":
        call.side_effect = TimeoutError("lost reply")
    if outcome == "success":
        result = await client.execute_file_operation(_SPEC, batch, action_context=_CTX)
        assert result.ok and result.file_result == {
            "ok": True,
            "op": batch.op,
            "files": [],
        }
    else:
        with pytest.raises(BoxExecutionOutcomeUnknownError):
            await client.execute_file_operation(_SPEC, batch, action_context=_CTX)
    call.assert_awaited_once()
    action, payload = call.await_args.args
    assert call.await_args.kwargs["action_context"] is _CTX
    if typed:
        assert action == LangBotToBoxAction.FILE_OPERATION
        assert payload == encode_request(_SPEC, batch)
        assert "python3" not in json.dumps(payload)
    else:
        assert action == LangBotToBoxAction.EXEC
        assert (_DIGEST if batch is _DELETE else "outbox/run") in payload["cmd"]
        assert payload["expected_session_generation"] == "g"


@pytest.mark.parametrize(
    "notice,expected",
    [
        (
            "\n... [raw output clipped at 100 bytes, 3 bytes discarded]",
            {"ok": False, "clipped_at": 100, "discarded": 3},
        ),
        (
            "\n... [output clipped at 125 bytes]",
            {"ok": False, "clipped_at": 125, "discarded": None},
        ),
        ("bad JSON", {"ok": False, "error": "Invalid or incomplete Box file result"}),
    ],
)
def test_only_explicit_transport_notices_report_clipping(notice, expected):
    from langbot_plugin.box.file_rpc import operation_result
    from langbot_plugin.box.models import BoxExecutionResult

    result = BoxExecutionResult(
        session_id="s",
        backend_name="docker",
        status="completed",
        exit_code=0,
        duration_ms=0,
        stdout="x" * 1048576 + notice,
    )
    reply = operation_result(_SNAPSHOT, result)
    assert not reply.stdout
    assert checked_record(_SNAPSHOT, reply.file_result) == expected


@pytest.mark.parametrize(
    "fields",
    [
        {"cmd": "true"},
        {"env": {"K": "V"}},
        {"recover_from_generation": "old"},
        {"expected_session_generation": None},
    ],
)
def test_batch_rpc_and_legacy_command_enforce_the_same_session(fields):
    invalid = _SPEC.model_copy(update=fields)
    for encode in (encode_request, guest_spec):
        with pytest.raises(BoxValidationError):
            encode(invalid, _SNAPSHOT)
