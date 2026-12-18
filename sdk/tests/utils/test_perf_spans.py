"""Contracts for the local diagnostic recorder."""

import asyncio
import json
import os
import stat
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from langbot_plugin.utils import perf
from langbot_plugin.utils.log import log_scope


@pytest.fixture
def captured(monkeypatch):
    rows = []
    monkeypatch.setattr(perf, "_directory", "local")
    monkeypatch.setattr(perf, "_every", 1)
    monkeypatch.setattr(perf, "_submit", rows.append)
    return rows


def test_off_by_default_and_no_implicit_worker_path(monkeypatch):
    monkeypatch.setattr(perf, "_directory", "")
    monkeypatch.delenv("LANGBOT_PERF_WORKER_DIR", raising=False)
    assert not perf.enabled() and perf.start() == 0
    assert perf.worker_environment() == {}
    with perf.span("disabled", run_id="run"):
        assert perf._parent.get() is None


async def test_parent_links_are_task_local_and_errors_do_not_leak(captured):
    async def child():
        with perf.span("child"):
            await asyncio.sleep(0)
            with perf.span("db.sql"):
                pass

    with log_scope("secret-trace"), perf.span("parent", run_id="secret-run"):
        await asyncio.gather(child(), child())
        with pytest.raises(asyncio.CancelledError):
            with perf.span("cancel"):
                raise asyncio.CancelledError()
        with pytest.raises(ValueError):
            with perf.span("error"):
                raise ValueError("secret-message")
    assert perf._parent.get() is None
    assert "secret" not in repr(captured)
    assert {x["run_id"] for x in captured} == {perf._digest("secret-run")}
    assert {x["trace_id"] for x in captured} == {perf._digest("secret-trace")}
    assert {x["outcome"] for x in captured} == {"ok", "error", "cancelled"}
    assert len({r["parent_span_id"] for r in captured if r["name"] == "db.sql"}) == 2
    assert {r["parent_span_id"] for r in captured if r["name"] == "child"} == {
        captured[-1]["span_id"]
    }


def test_sampling_and_recorder_failure_do_not_affect_caller(monkeypatch, captured):
    monkeypatch.setattr(perf, "_every", 2**64)
    with log_scope("fixed"), perf.span("skip"):
        perf.record("skip", perf.start())
    assert captured == []
    monkeypatch.setattr(perf, "_every", 1)
    monkeypatch.setattr(perf, "_submit", lambda row: 1 / 0)
    with pytest.raises(KeyError), log_scope("fixed"), perf.span("failed"):
        perf.record("failed", perf.start())
        raise KeyError()


def test_record_stages_shares_one_offset_and_keeps_monotonic_durations(
    captured, monkeypatch
):
    wall = Mock(return_value=1_000_000)
    monkeypatch.setattr(
        perf, "time", SimpleNamespace(perf_counter_ns=lambda: 500, time_ns=wall)
    )
    perf.record_stages(
        (
            ("wait", 100, 100),
            ("validate", 100, 125),
            ("invalid", 250, 200),
            ("future", 400, 501),
        ),
        trace_id="one",
    )
    wall.assert_called_once_with()
    assert [(r["name"], r["start_ns"], r["duration_ns"]) for r in captured] == [
        ("wait", 999_600, 0),
        ("validate", 999_600, 25),
    ]


def test_record_stages_skips_unsampled_clocks_and_isolates_writer_errors(
    captured, monkeypatch
):
    stages = (("wait", 100, 125), ("validate", 125, 150))
    clocks = Mock(return_value=(200, 1000))
    monkeypatch.setattr(perf, "_every", 2**64)
    monkeypatch.setattr(perf, "_clock_pair", clocks)
    perf.record_stages(stages, trace_id="fixed")
    monkeypatch.setattr(perf, "_every", 1)
    monkeypatch.setattr(perf, "_directory", "")
    perf.record_stages(stages, trace_id="fixed")
    clocks.assert_not_called()
    assert not captured

    def submit(row):
        if row["name"] == "wait":
            raise OSError("writer unavailable")
        captured.append(row)

    monkeypatch.setattr(perf, "_directory", "local")
    monkeypatch.setattr(perf, "_submit", submit)
    perf.record_stages(stages, trace_id="fixed")
    assert [r["name"] for r in captured] == ["validate"]
    clocks.assert_called_once_with()


def test_process_intervals_ignore_active_request_and_sampling(captured, monkeypatch):
    monkeypatch.setattr(perf, "_process", "core")
    with log_scope("request"), perf.span("outer", run_id="run"):
        monkeypatch.setattr(perf, "_every", 2**64)
        assert perf.record_process(
            "gc.pause", 1_000_000, duration_ns=123, operation="gen2"
        )
    pause, outer = captured
    assert pause["role"] == "core" and pause["operation"] == "gen2"
    assert pause["trace_id"] != outer["trace_id"]
    assert not {"run_id", "parent_span_id", "rpc_id"}.intersection(pause)
    assert pause["start_ns"] == 1_000_000
    assert pause["duration_ns"] == 123
    monkeypatch.setattr(perf, "_submit", lambda row: 1 / 0)
    assert not perf.record_process("gc.pause", 1_000_000, duration_ns=123)
    monkeypatch.setattr(perf, "_directory", "")
    assert not perf.record_process("gc.pause", 1_000_000, duration_ns=123)
    assert len(captured) == 2


def test_private_bounded_output(tmp_path, monkeypatch):
    monkeypatch.setattr(perf, "_directory", str(tmp_path))
    monkeypatch.setattr(perf, "_limit", 1)
    writer = perf._Writer()
    writer.submit({"name": "one"})
    writer.submit({"name": "two"})
    writer.close()
    (path,) = tmp_path.iterdir()
    assert [json.loads(s) for s in path.read_text().splitlines()] == [
        {"name": "one"},
        {"incomplete": "span_limit"},
    ]
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
