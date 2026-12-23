"""Optional local performance spans. Never export payloads, SQL or exception text."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import hashlib
import json
import os
import secrets
import threading
import time
from contextvars import ContextVar
from collections import deque
from pathlib import Path

from .log import trace_id as log_trace_id


def _positive(value, default):
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


_directory = os.getenv("LANGBOT_PERF_DIR", "")
_every = _positive(os.getenv("LANGBOT_PERF_SAMPLE_EVERY"), 1)
_limit = _positive(os.getenv("LANGBOT_PERF_MAX_SPANS"), 500_000)
_process = os.getenv("LANGBOT_PERF_ROLE", "")
_parent = ContextVar("perf_parent", default=None)
_writer_lock = threading.Lock()
_writer = None


def enabled() -> bool:
    return bool(_directory)


def worker_environment() -> dict[str, str]:
    """Only opt-in, directly launched development workers get a separate output path."""
    root = os.getenv("LANGBOT_PERF_WORKER_DIR")
    if not root:
        return {}
    return {
        "LANGBOT_PERF_DIR": root,
        "LANGBOT_PERF_ROLE": "plugin",
        "LANGBOT_PERF_SAMPLE_EVERY": str(_every),
        "LANGBOT_PERF_MAX_SPANS": str(_limit),
    }


def start() -> int:
    return time.perf_counter_ns() if _directory else 0


def _digest(value, size=16):
    return hashlib.blake2s(str(value).encode(), digest_size=size).hexdigest()


class _Writer:
    """Bounded, nonblocking producer with one private file per process."""

    def __init__(self):
        self.pid = os.getpid()
        self.items = deque(maxlen=8192)
        self.done = threading.Event()
        self.lost = 0
        self.thread = threading.Thread(
            target=self._write, daemon=True, name="perf-spans"
        )
        self.thread.start()
        atexit.register(self.close)

    def close(self):
        if self.pid == os.getpid():
            self.done.set()
            self.thread.join(timeout=1)

    def submit(self, row):
        if self.done.is_set():
            return
        if len(self.items) >= self.items.maxlen:
            self.lost += 1
            return
        self.items.append(row)

    def _write(self):
        try:
            directory = Path(_directory)
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            path = directory / f"spans-{self.pid}-{secrets.token_hex(4)}.jsonl"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                count = 0
                # Wake once per batch, not once per SQL statement.
                encode = json.JSONEncoder(separators=(",", ":")).encode
                while not self.done.is_set() or self.items:
                    self.done.wait(0.1)
                    if self.lost:
                        stream.write(
                            json.dumps({"incomplete": "queue_full", "lost": self.lost})
                            + "\n"
                        )
                        self.lost = 0
                    for _ in range(len(self.items)):
                        if count >= _limit:
                            stream.write('{"incomplete":"span_limit"}\n')
                            return
                        stream.write(encode(self.items.popleft()) + "\n")
                        count += 1
                    stream.flush()
        except Exception:
            # Local diagnostics must not bring down a worker on a full disk.
            pass
        finally:
            self.done.set()


def _submit(row):
    global _writer
    if _writer is None or _writer.pid != os.getpid():
        with _writer_lock:
            if _writer is None or _writer.pid != os.getpid():
                _writer = _Writer()
    _writer.submit(row)


def _context(trace_id, run_id):
    parent = _parent.get()
    raw = trace_id or log_trace_id.get()
    trace = _digest(raw) if raw and raw != "-" else (parent[0] if parent else None)
    if not trace and run_id:
        trace = _digest(run_id)
    if not trace or (_every > 1 and int(trace[:16], 16) % _every):
        return None
    if parent and parent[0] != trace:
        parent = None
    run = _digest(run_id) if run_id else (parent[2] if parent else None)
    return trace, secrets.token_hex(8), run, parent[1] if parent else None


def _clock_pair() -> tuple[int, int]:
    return time.perf_counter_ns(), time.time_ns()


def _emit(
    ctx, name, started_ns, rpc_id, operation, outcome, finished_ns=None, *, clocks=None
):
    now, wall = clocks if clocks is not None else _clock_pair()
    end = now if finished_ns is None else finished_ns
    if not started_ns <= end <= now:
        return
    _write_interval(
        ctx,
        name,
        wall - (now - started_ns),
        end - started_ns,
        rpc_id,
        operation,
        outcome,
    )


def _write_interval(ctx, name, start_ns, duration_ns, rpc_id, operation, outcome):
    row = {
        "name": name,
        "trace_id": ctx[0],
        "span_id": ctx[1],
        "pid": os.getpid(),
        "start_ns": start_ns,
        "duration_ns": duration_ns,
        "outcome": outcome,
    }
    if _process in ("core", "runtime", "box", "plugin"):
        row["role"] = _process
    if ctx[2]:
        row["run_id"] = ctx[2]
    if ctx[3]:
        row["parent_span_id"] = ctx[3]
    if rpc_id is not None:
        row["rpc_id"] = _digest(rpc_id, 8)
    if operation:
        row["operation"] = operation
    _submit(row)


def record_process(
    name, start_wall_ns, *, duration_ns, operation=None, outcome="ok"
) -> bool:
    """Emit an absolute process interval independent of request context and sampling."""
    if _directory and start_wall_ns and duration_ns >= 0:
        with contextlib.suppress(Exception):
            ctx = (secrets.token_hex(16), secrets.token_hex(8), None, None)
            _write_interval(
                ctx, name, start_wall_ns, duration_ns, None, operation, outcome
            )
            return True
    return False


def record(
    name,
    started_ns,
    *,
    finished_ns=None,
    trace_id=None,
    run_id=None,
    rpc_id=None,
    operation=None,
    outcome="ok",
):
    """Record a completed interval. Names and operations must be fixed labels."""
    if _directory and started_ns:
        try:
            ctx = _context(trace_id, run_id)
            if ctx:
                _emit(ctx, name, started_ns, rpc_id, operation, outcome, finished_ns)
        except Exception:
            pass


def record_stages(stages, *, trace_id=None, run_id=None, rpc_id=None):
    """Project completed (name, start, end) intervals using one clock pair."""
    if not _directory:
        return
    clocks = None
    for stage in stages:
        try:
            name, begin, end = stage
            if not begin:
                continue
            ctx = _context(trace_id, run_id)
            if not ctx:
                continue
            # A scheduling delay between clock reads can otherwise map
            # one shared boundary to two different wall-clock timestamps.
            if clocks is None:
                clocks = _clock_pair()
            _emit(ctx, name, begin, rpc_id, None, "ok", end, clocks=clocks)
        except Exception:
            pass


def span(name, *, trace_id=None, run_id=None, rpc_id=None, operation=None):
    """Scope one call in the current task. Do not hold across generator yields."""
    if _directory:
        try:
            ctx = _context(trace_id, run_id)
            if ctx:
                return _span(ctx, name, rpc_id, operation)
        except Exception:
            pass
    return contextlib.nullcontext()


@contextlib.contextmanager
def _span(ctx, name, rpc_id, operation):
    token = _parent.set(ctx)
    outcome = "ok"
    began = time.perf_counter_ns()
    try:
        yield
    except StopAsyncIteration:
        raise
    except BaseException as exc:
        outcome = (
            "cancelled"
            if isinstance(exc, (asyncio.CancelledError, GeneratorExit))
            else "error"
        )
        raise
    finally:
        _parent.reset(token)
        with contextlib.suppress(Exception):
            _emit(ctx, name, began, rpc_id, operation, outcome)
