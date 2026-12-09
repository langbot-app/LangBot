"""Measure one-shot stateless executions in the real Docker and nsjail backends.

Run from the checkout with PYTHONPATH=sdk/src. The precreated Docker case
prepares a fresh, unowned sandbox with its own empty workspace, then runs
exactly one job and destroys it. No credentials, existing tenant volumes,
runner bindings or Cloud policy are loaded. This is a backend experiment;
it does not install a pool or change production routing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
from pathlib import Path
import shlex
import statistics
import subprocess
import tempfile
import time
import uuid

from langbot_plugin.box.backend import DockerBackend
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.nsjail_backend import NsjailBackend


WORKLOAD = """
import json, sys
from pathlib import Path
workspace = Path.cwd()
if str(workspace) != "/workspace" or any(workspace.iterdir()):
    raise RuntimeError("expected a fresh, empty /workspace")
data = json.loads(sys.argv[1])
result = sum(item["qty"] * item["price"] for item in data["items"])
# Claim data is delivered only after creation. A recycled workspace fails above.
(workspace / "receipt").write_text(data["request_id"])
print(json.dumps({"request_id": data["request_id"], "total": result}))
"""


def elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


def idle_memory(container: str) -> str:
    return subprocess.check_output(
        ['docker', 'stats', '--no-stream', '--format', '{{.MemUsage}}', container],
        timeout=20,
        text=True,
    ).strip()


async def sample(backend, strategy, sequence, root, image, measure_idle):
    ready = strategy == 'docker-precreated'
    with tempfile.TemporaryDirectory(prefix='empty-', dir=root) as workspace:
        # A random installation-local name: no tenant, command or request yet.
        template = BoxSpec(
            session_id='short-task-' + uuid.uuid4().hex,
            image=image,
            host_path=workspace,
            cpus=0.5,
            memory_mb=128,
            pids_limit=32,
        )
        start = time.perf_counter()
        session = await backend.start_session(template)
        start_ms = elapsed_ms(start)
        try:
            memory = idle_memory(session.backend_session_id) if measure_idle else None
            claim = time.perf_counter()
            order = {
                'request_id': f'order-{sequence}',
                'items': [{'qty': sequence + 1, 'price': 13}, {'qty': 2, 'price': 7}],
            }
            command = shlex.join(['python3', '-c', WORKLOAD, json.dumps(order)])
            result = await backend.exec(session, template.model_copy(update={'cmd': command}))
            exec_ms = elapsed_ms(claim)
            expected = {'request_id': f'order-{sequence}', 'total': 13 * sequence + 27}
            if not result.ok:
                raise RuntimeError(f'{strategy} failed: {result.stderr}')
            if (
                json.loads(result.stdout) != expected
                or (Path(workspace) / 'receipt').read_text() != expected['request_id']
            ):
                raise RuntimeError(f'{strategy} returned incorrect output for {sequence}')
        finally:
            cleanup = time.perf_counter()
            await backend.stop_session(session)
            stop_ms = elapsed_ms(cleanup)
    # Workflow ephemeral execution waits for cleanup before returning the result.
    first_result_ms = exec_ms if ready else start_ms + exec_ms
    return {
        'strategy': strategy,
        'sequence': sequence,
        'id': Path(session.backend_session_id).name,
        'start_ms': start_ms,
        'exec_ms': exec_ms,
        'stop_ms': stop_ms,
        'first_result_ms': round(first_result_ms, 3),
        'through_cleanup_ms': round(first_result_ms + stop_ms, 3),
        'idle_memory': memory,
    }


def summarize(rows):
    result = {}
    for strategy in sorted({row['strategy'] for row in rows}):
        values = [row for row in rows if row['strategy'] == strategy]
        timings = {}
        for key in ('start_ms', 'exec_ms', 'stop_ms', 'first_result_ms', 'through_cleanup_ms'):
            ordered = sorted(row[key] for row in values)
            timings[key] = {'p50': statistics.median(ordered), 'p95': ordered[math.ceil(0.95 * len(ordered)) - 1]}
        result[strategy] = {'samples': len(values), **timings}
    return result


async def run(args):
    logger = logging.getLogger('short-task-probe')
    docker = DockerBackend(logger)
    if not await docker.is_available():
        raise RuntimeError('Docker is unavailable')
    image_id = subprocess.check_output(['docker', 'image', 'inspect', '-f', '{{.Id}}', args.image], text=True).strip()
    with tempfile.TemporaryDirectory(prefix='box-short-task-') as tmp:
        root = Path(tmp)
        docker.instance_id = 'short-task-' + uuid.uuid4().hex[:12]
        docker.artifact_cache_parent = str(root / 'docker-artifacts')
        nsjail = NsjailBackend(logger, base_dir=str(root / 'jails'))
        nsjail.instance_id = docker.instance_id
        nsjail.configure({'cgroup_v1_parent': args.cgroup_v1_parent})
        if not (await nsjail.probe_available()):
            raise RuntimeError('nsjail failed its namespace, mount or network readiness probe')
        limits = await nsjail.get_readiness()
        if not limits['cgroup_v2'] and not args.cgroup_v1_parent:
            raise RuntimeError('Configure an existing delegated cgroup parent or use cgroup v2')
        strategies = [('docker-new', docker), ('docker-precreated', docker), ('nsjail-new', nsjail)]
        rows = []
        for cycle in range(args.samples):
            # Rotate order; each trio executes the same business input.
            offset = cycle % len(strategies)
            for name, backend in strategies[offset:] + strategies[:offset]:
                row = await sample(backend, name, cycle, root, args.image, cycle == 0 and name == 'docker-precreated')
                rows.append(row)
        if len({row['id'] for row in rows}) != len(rows):
            raise RuntimeError('a backend instance served more than one job')
        if any((root / 'jails').iterdir()) or any((root / 'docker-artifacts').iterdir()):
            raise RuntimeError('backend scratch directories still exist after cleanup')
        containers = subprocess.check_output(
            ['docker', 'ps', '-aq', '--filter', f'label=langbot.box.instance_id={docker.instance_id}'], text=True
        ).strip()
        if containers:
            raise RuntimeError('probe containers still exist after cleanup')
        return {
            'image_id': image_id,
            'samples_per_strategy': args.samples,
            'host_load_average': os.getloadavg(),
            'cpu_count': os.cpu_count(),
            'summary': summarize(rows),
            'raw': rows,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples', default=20, type=int)
    parser.add_argument('--image', default='python:3.12-alpine', help='An already cached Docker image with Python')
    parser.add_argument('--cgroup-v1-parent', default='', help='An existing delegated nsjail cgroup v1 parent')
    args = parser.parse_args()
    if args.samples < 1:
        parser.error('--samples must be positive')
    print(json.dumps(asyncio.run(run(args)), indent=2))


if __name__ == '__main__':
    main()
