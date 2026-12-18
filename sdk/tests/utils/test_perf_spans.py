"""Contracts for the local diagnostic recorder."""

import asyncio
import json
import os
import stat
import types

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


@pytest.mark.parametrize("dispatch_wait_ns", [250_000, 0])
def test_shared_stage_boundary_stays_equal_across_a_wall_clock_gap(
    monkeypatch, captured, dispatch_wait_ns
):
    """#3760: a deschedule while sampling the wall clock must not shift one stage."""
    perf_ns = [5_000_000_000]
    wall_ns = [1_700_000_000_000_000_000]
    wall_reads = [0]
    pending_gap = [0]

    def fake_time_ns():
        wall_reads[0] += 1
        gap = pending_gap[0]
        if gap:
            pending_gap[0] = 0
            # The thread was descheduled between reading the monotonic counter
            # and reading the wall clock, so both clocks moved on.
            perf_ns[0] += gap
            wall_ns[0] += gap
        return wall_ns[0]

    monkeypatch.setattr(perf, "_clock_anchor", None)
    monkeypatch.setattr(
        perf,
        "time",
        types.SimpleNamespace(perf_counter_ns=lambda: perf_ns[0], time_ns=fake_time_ns),
    )

    dispatched_at = perf_ns[0]
    started = dispatched_at + dispatch_wait_ns
    validated = started + 125_000
    perf_ns[0] = validated + 10_000

    # Both stages are emitted from the same handler, which reads them back to
    # back; the first emission is the one interrupted while reading the wall clock.
    pending_gap[0] = 1_000_000
    perf.record(
        "rpc.dispatch_wait",
        dispatched_at,
        finished_ns=started,
        trace_id="trace",
        rpc_id="seq",
    )
    perf.record(
        "rpc.request_validate",
        started,
        finished_ns=validated,
        trace_id="trace",
        rpc_id="seq",
    )

    assert [row["name"] for row in captured] == [
        "rpc.dispatch_wait",
        "rpc.request_validate",
    ]
    dispatch_wait, request_validate = captured
    assert (
        dispatch_wait["start_ns"] + dispatch_wait["duration_ns"]
        == request_validate["start_ns"]
    )
    assert dispatch_wait["start_ns"] <= request_validate["start_ns"]
    # The wall clock is sampled once per process, not once per row.
    assert wall_reads[0] == 1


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
