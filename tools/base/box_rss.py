"""Independent one-second Box RSS observations for Daily mixed phases."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import time

from tools.base.observations import _read_process_cpu, _read_process_ids, _read_process_status, read_optional_text

_PROC = Path('/proc')
_MAX_SAMPLES = 7200  # Two hours, including setup and cooldown.


def _start_ticks(pid):
    cpu = _read_process_cpu(_PROC / str(pid) / 'stat', int(os.sysconf('SC_CLK_TCK')))
    return cpu[1] if cpu is not None else None


def _sample(pid, start_ticks):
    row = {'time': time.time(), 'pid': pid}
    try:
        if start_ticks is None:
            return dict(row, error='root_unavailable')
        ids = _read_process_ids(_PROC, pid)
        root_rss, _ = _read_process_status(_PROC / str(pid) / 'status')
        if not ids or not root_rss:
            return dict(row, error='root_unavailable')
        total, count = root_rss, 1
        for child in ids[1:]:
            path = _PROC / str(child)
            rss, _ = _read_process_status(path / 'status')
            if not rss:
                # Docker CLI children can exit between enumeration and reading
                # status. A zombie still has a proc directory but no address space.
                stat = read_optional_text(path / 'stat')
                if not path.exists() or (stat and stat.rpartition(') ')[2].startswith(('Z ', 'X '))):
                    continue
                return dict(row, error='child_rss_unavailable')
            total += rss
            count += 1
        # Check after traversal so PID reuse cannot mix two Box instances.
        if _start_ticks(pid) != start_ticks:
            return dict(row, error='root_identity_lost')
        return dict(row, start_ticks=start_ticks, rss_bytes=total, root_rss_bytes=root_rss, processes=count)
    except Exception:
        # Raw procfs and OS exception text can include private paths.
        return dict(row, error='sample_failed')


def _record(pid, start_ticks, destination, stop):
    try:
        # The traffic runner owns mkdir(exist_ok=False). Never pre-create its output.
        while not destination.is_dir() and not stop.wait(0.05):
            pass
        with (destination / 'box-rss.jsonl').open('x', encoding='utf-8') as stream:
            for _ in range(_MAX_SAMPLES):
                started = time.monotonic()
                row = _sample(pid, start_ticks)
                if row.get('error') == 'child_rss_unavailable' and not stop.wait(0.02):
                    # Retry a racing exec once, using a fresh tree and timestamp.
                    row = _sample(pid, start_ticks)
                stream.write(json.dumps(row) + '\n')
                stream.flush()
                if row.get('error') in ('root_unavailable', 'root_identity_lost'):
                    return
                if stop.wait(max(0, started + 1 - time.monotonic())):
                    return
    except OSError:
        # A missing or truncated sidecar is incomplete evidence for the comparison.
        return


@contextmanager
def capture_box_rss(pid: int, destination: Path):
    """Sample only the original Box process tree without changing the traffic runner's outcome."""
    try:
        stop = threading.Event()
        worker = threading.Thread(
            target=_record, args=(pid, _start_ticks(pid), destination, stop), name='box-rss', daemon=True
        )
        worker.start()
    except Exception:
        # Even an unavailable procfs or thread resource must leave the phase runnable.
        yield
        return
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=2)
