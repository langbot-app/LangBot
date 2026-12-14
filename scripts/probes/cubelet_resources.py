"""Read CubeSandbox v0.8 Cubelet resource samples on the node and emit JSON lines."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import time
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException

_MAX_BYTES = 4 * 1024 * 1024
_COUNTERS = {
    'cpu_usage_seconds_total',
    'cpu_throttled_seconds_total',
    'cpu_periods_total',
    'cpu_throttled_periods_total',
    'cpu_limit_cores',
    'memory_current_bytes',
    'memory_limit_bytes',
    'memory_failures_total',
}
_SAMPLE = re.compile(
    r'cubesandbox_(node|host_sandbox|guest_workload)_([a-z_]+)'
    r'(?:\{([^}]*)\})?\s+(\S+)(?:\s+\d+)?'
)
_LABEL = re.compile(r'(sandbox_id|container_id)="([A-Za-z0-9_.-]+)"')


def parse_samples(payload: str) -> list[dict]:
    """Keep only documented single-container series. Missing metrics stay absent."""
    samples = {}
    for line in payload.splitlines():
        match = _SAMPLE.fullmatch(line.strip())
        if not match:
            continue
        scope, metric, labels, value = match.groups()
        try:
            number = float(value)
        except ValueError:
            continue
        if not math.isfinite(number) or number < 0:
            continue
        if scope == 'node':
            if labels or metric not in ('sandbox_count', 'sandbox_available_count'):
                continue
            sample = samples.setdefault((scope, ''), {'scope': scope})
        else:
            if metric not in _COUNTERS or not labels:
                continue
            pairs = [_LABEL.fullmatch(label.strip()) for label in labels.split(',')]
            if any(pair is None for pair in pairs):
                continue
            tags = dict(pair.groups() for pair in pairs if pair)
            sandbox = tags.get('sandbox_id')
            if not sandbox or len(tags) != len(pairs):
                continue
            if scope == 'guest_workload' and tags.get('container_id') != sandbox:
                continue
            if scope == 'host_sandbox' and len(tags) != 1:
                continue
            ref = hashlib.sha256(sandbox.encode()).hexdigest()[:16]
            sample = samples.setdefault((scope, ref), {'scope': scope, 'sandbox_ref': ref})
        sample[metric] = number
    return list(samples.values())


def collect() -> list[dict]:
    client = HTTPConnection('127.0.0.1', 9998, timeout=3)
    try:
        client.request('GET', '/v1/metrics/resource')
        response = client.getresponse()
        if response.status != 200:
            raise HTTPException(f'Cubelet HTTP {response.status}')
        payload = response.read(_MAX_BYTES + 1)
        if len(payload) > _MAX_BYTES:
            raise ValueError('Cubelet response too large')
        samples = parse_samples(payload.decode())
        if not samples:
            raise ValueError('No supported Cubelet samples')
        return samples
    finally:
        client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--interval', type=int, default=0, help='Seconds between scrapes, 0 for one sample')
    args = parser.parse_args()
    if args.interval < 0:
        parser.error('--interval must be non-negative')
    while True:
        timestamp = datetime.now(timezone.utc).isoformat()
        try:
            samples = collect()
        except (OSError, HTTPException, ValueError) as exc:
            print(json.dumps({'timestamp': timestamp, 'scrape_error': type(exc).__name__}), flush=True)
            if not args.interval:
                return 1
        else:
            for sample in samples:
                print(json.dumps({'timestamp': timestamp, **sample}), flush=True)
            if not args.interval:
                return 0
        time.sleep(args.interval)


if __name__ == '__main__':
    raise SystemExit(main())
