"""CodexAgent delivers message attachments as local workspace files."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1] / "codex-agent"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"codex_{name}", ROOT / "pkg" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


files = _load("input_files")
MIB = 1024 * 1024


def _attachment(ref="att-1", name="clip.mp4", source="message"):
    return SimpleNamespace(ref=ref, name=name, type="file", source=source)


def _ctx(*attachments, chunks=True, whole=True):
    return SimpleNamespace(
        input=SimpleNamespace(attachments=list(attachments)),
        context=SimpleNamespace(
            available_apis=SimpleNamespace(input_attachments=whole, input_attachment_chunks=chunks)
        ),
    )


class _API:
    def __init__(self, data=b"", fail_at=None):
        self.data, self.fail_at, self.calls = data, fail_at, []

    async def read_input_attachment_chunk(self, ref, offset=0):
        self.calls.append((ref, offset))
        if self.fail_at is not None and offset >= self.fail_at:
            raise RuntimeError("cannot be read:\n HTTP 400")
        data = self.data[offset : offset + 4 * MIB]
        return SimpleNamespace(data=data, is_last=offset + len(data) >= len(self.data))

    async def read_input_attachment(self, ref):
        self.calls.append((ref, None))
        return SimpleNamespace(data=self.data)


def _deliver(ctx, api, workspace, location="local"):
    config = {"location": location, "workspace": str(workspace)}
    text = asyncio.run(files.deliver_attachments(ctx, lambda: api, config))
    return json.loads(text.rsplit("\n", 1)[-1]) if text else None


def test_large_file_is_written_in_chunks_with_private_permissions(tmp_path):
    data = os.urandom(9 * MIB + 3)
    api = _API(data)
    (entry,) = _deliver(_ctx(_attachment()), api, tmp_path)
    path = Path(entry["path"])
    assert path.read_bytes() == data and entry["size"] == len(data) and entry["name"] == "clip.mp4"
    assert [offset for _, offset in api.calls] == [0, 4 * MIB, 8 * MIB]
    assert path.is_relative_to(tmp_path / files.ROOT_NAME)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert (tmp_path / files.ROOT_NAME / ".gitignore").read_text() == "*\n"


def test_empty_file_and_older_host_fallback(tmp_path):
    assert _deliver(_ctx(_attachment()), _API(b""), tmp_path)[0]["size"] == 0
    api = _API(b"old")
    assert Path(_deliver(_ctx(_attachment(), chunks=False), api, tmp_path)[0]["path"]).read_bytes() == b"old"
    assert api.calls == [("att-1", None)]
    entry = _deliver(_ctx(_attachment(), chunks=False, whole=False), api, tmp_path)[0]
    assert "cannot transfer" in entry["unavailable"] and "path" not in entry


def test_older_sdk_without_the_chunk_method_falls_back(tmp_path):
    api = SimpleNamespace(read_input_attachment=_API(b"old").read_input_attachment)
    ctx = _ctx(_attachment())
    assert Path(_deliver(ctx, api, tmp_path)[0]["path"]).read_bytes() == b"old"
    del ctx.context.available_apis.input_attachment_chunks
    assert _deliver(ctx, _API(b"x"), tmp_path)[0]["size"] == 1


@pytest.mark.parametrize(
    "name", ["../../etc/passwd", "/abs/x", "..\\..\\x", "..", "", None, "a\x00b\nc", "频" * 300 + ".mp4", ".bashrc"]
)
def test_names_cannot_escape_the_run_directory(tmp_path, name):
    (entry,) = _deliver(_ctx(_attachment(name=name)), _API(b"x"), tmp_path)
    path = Path(entry["path"])
    assert path.resolve().parent.parent == (tmp_path / files.ROOT_NAME).resolve()
    assert path.name.startswith("att-1-") and "\n" not in path.name


def test_same_names_do_not_collide_and_failures_are_isolated(tmp_path):
    ctx = _ctx(_attachment(), _attachment("att-2", source="quote"), _attachment(None))
    first, second, third = _deliver(ctx, _API(b"x"), tmp_path)
    assert first["path"] != second["path"] and second["source"] == "quote"
    assert third["unavailable"] == "the attachment has no reference"


def test_partial_download_is_removed_and_reported(tmp_path):
    (entry,) = _deliver(_ctx(_attachment()), _API(b"x" * 9 * MIB, fail_at=4 * MIB), tmp_path)
    assert entry["unavailable"] == "cannot be read: HTTP 400" and "path" not in entry
    assert not list((tmp_path / files.ROOT_NAME).glob("run-*/*"))


def test_cancellation_removes_the_partial_file(tmp_path):
    class Blocked(_API):
        async def read_input_attachment_chunk(self, ref, offset=0):
            if offset:
                await asyncio.Event().wait()
            return await super().read_input_attachment_chunk(ref, offset)

    async def run():
        config = {"location": "local", "workspace": str(tmp_path)}
        api = Blocked(b"x" * 9 * MIB)
        task = asyncio.create_task(files.deliver_attachments(_ctx(_attachment()), lambda: api, config))
        while not list((tmp_path / files.ROOT_NAME).glob("run-*/*")):
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert not list((tmp_path / files.ROOT_NAME).glob("run-*/*"))


@pytest.mark.parametrize("location", ["remote-ssh", "daemon"])
def test_remote_locations_never_receive_a_local_path(tmp_path, location):
    (entry,) = _deliver(_ctx(_attachment()), None, tmp_path, location)
    assert location in entry["unavailable"] and "path" not in entry
    assert not (tmp_path / files.ROOT_NAME).exists()


@pytest.mark.skipif(os.name == "nt", reason="symlinks")
def test_symlinked_root_is_refused(tmp_path):
    outside = tmp_path / "outside"
    workspace = tmp_path / "workspace"
    outside.mkdir()
    workspace.mkdir()
    (workspace / files.ROOT_NAME).symlink_to(outside)
    (entry,) = _deliver(_ctx(_attachment()), _API(b"x"), workspace)
    assert "symbolic link" in entry["unavailable"] and not list(outside.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="symlinks")
def test_pruning_only_removes_old_run_directories(tmp_path, monkeypatch):
    root = tmp_path / files.ROOT_NAME
    outside = tmp_path / "keep"
    for path in (root, outside):
        path.mkdir()
    (outside / "file").write_text("x")
    old = time.time() - files.RETENTION_SECONDS - 10
    for name in ("run-" + "a" * 16, "mine", "run-notours"):
        (root / name).mkdir()
        (root / name / "f").write_text("x" * 10)
        os.utime(root / name, (old, old))
    (root / ("run-" + "b" * 16)).symlink_to(outside)
    for name, age in (("run-" + "c" * 16, 7200), ("run-" + "d" * 16, 60)):
        (root / name).mkdir()
        (root / name / "f").write_text("x" * 10)
        os.utime(root / name, (time.time() - age,) * 2)
    files._prune(root)
    assert {p.name[:5] for p in root.iterdir()} == {"mine", "run-n", "run-b", "run-c", "run-d"}
    monkeypatch.setattr(files, "MAX_RETAINED_BYTES", 15)
    files._prune(root)
    assert {p.name[:5] for p in root.iterdir()} == {"mine", "run-n", "run-b", "run-d"}
    assert (outside / "file").exists()


def test_message_without_attachments_is_unchanged(tmp_path):
    assert _deliver(_ctx(), None, tmp_path) is None


def test_follow_up_attachments_are_never_confused_with_the_active_run():
    steering = _load("steering")
    item = SimpleNamespace(
        input=SimpleNamespace(to_text=lambda: "see [attachment att-1: file b.mp4]", attachments=[_attachment(None)]),
        delivery_id="d",
    )
    acknowledged = []

    class API:
        ctx = SimpleNamespace(context=SimpleNamespace(available_apis=SimpleNamespace(steering_ack=True)))

        async def steering_pull(self, **kwargs):
            return SimpleNamespace(items=[item])

        async def steering_ack(self, ids):
            acknowledged.extend(ids)

    (prompt,) = asyncio.run(steering._pull_followup_prompts(API(), "all"))
    assert "were not received" in prompt and acknowledged == ["d"]


@pytest.mark.asyncio
async def test_shared_input_reader_can_select_only_protocol_attachments(tmp_path):
    shared = pytest.importorskip("langbot_plugin.api.agent_tools.local_inputs")
    document, image = _attachment("att-1", "sheet.xlsx"), _attachment("att-2", "chart.png")
    ctx, api = _ctx(document, image), _API(b"original")
    config = {"location": "local", "workspace": str(tmp_path)}
    (entry,) = await shared.local_attachment_entries(ctx, lambda: api, config, attachments=[document])
    assert Path(entry["path"]).read_bytes() == b"original" and entry["name"] == "sheet.xlsx"
    assert api.calls == [("att-1", 0)]
    assert ctx.input.attachments == [document, image]


def test_repeated_attachment_keeps_the_first_file_on_older_sdk(tmp_path):
    item = _attachment()
    api = _API(b"original")
    first, duplicate = _deliver(_ctx(item, item), api, tmp_path)
    assert "unavailable" in duplicate and "path" not in duplicate
    assert Path(first["path"]).read_bytes() == b"original"
    assert api.calls == [(item.ref, 0)]
