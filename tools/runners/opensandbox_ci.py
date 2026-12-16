"""Check a disposable OpenSandbox Docker runner after the mixed workload."""

import argparse
import asyncio
from collections import Counter, defaultdict
import json
import logging
from pathlib import Path
import re
import subprocess

from tools.base.common import percentile, require


TIMING = re.compile(
    r'box_provider backend=opensandbox action=(create|exec|stop) sandbox_ref=(\S+) result=(\S+) duration_ms=([\d.]+)'
)


def provider_timings(lines, expected_commands):
    """Cover warmup as well as measured traffic. Every created sandbox must stop once."""
    actions = defaultdict(list)
    created = Counter()
    stopped = Counter()
    executed = set()
    for line in lines:
        if not (match := TIMING.search(line)):
            continue
        action, ref, outcome, duration = match.groups()
        expected = 'completed' if action == 'exec' else 'ok'
        require(ref != '-' and outcome == expected, f'OpenSandbox {action} failed: {outcome}')
        actions[action].append(float(duration))
        if action == 'create':
            created[ref] += 1
        elif action == 'stop':
            stopped[ref] += 1
        else:
            executed.add(ref)

    require(created and created == stopped and max(created.values()) == 1, 'Unbalanced OpenSandbox lifecycle')
    require(executed <= created.keys(), 'Unrecognized OpenSandbox exec')
    require(expected_commands > 0 and len(actions['exec']) >= expected_commands, 'Missing OpenSandbox commands')
    return {
        action: {'count': len(values), 'p50_ms': percentile(values, 0.50), 'p95_ms': percentile(values, 0.95)}
        for action, values in actions.items()
    }


async def check_cleanup():
    """Read-only check on a fresh hosted runner. Never prune a shared Docker daemon."""
    from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend
    from opensandbox import SandboxManager
    from opensandbox.models.sandboxes import SandboxFilter, SnapshotFilter

    backend = OpenSandboxBackend(logging.getLogger('qa'))
    async with await SandboxManager.create(connection_config=backend._connection()) as manager:
        require(not (await manager.list_sandbox_infos(SandboxFilter())).sandbox_infos, 'Sandbox left behind')
        require(not (await manager.list_snapshots(SnapshotFilter())).snapshot_infos, 'Snapshot left behind')
    for label in ('opensandbox.io/id', 'opensandbox.io/egress-sidecar-for'):
        ids = subprocess.check_output(['docker', 'ps', '-aq', '--filter', f'label={label}'], timeout=10)
        require(not ids.strip(), f'OpenSandbox container left behind: {label}')


def report(root, database):
    gate = json.loads((root / 'gate/gate.json').read_text())
    require(gate['database_backend'] == database and gate['box_backend'] == 'opensandbox', 'Unexpected backend')
    suite = json.loads((root / 'gate/suite/summary.json').read_text())
    phases = suite['phases']
    commands = sum(p['cases'].get('box', {}).get('requests', 0) for p in phases) * 2
    with (root / 'box.log').open() as log:
        timings = provider_timings(log, commands)
    peak = 0
    for phase in phases:
        samples = root / 'gate/suite' / phase['name'] / 'resources.jsonl'
        with samples.open() as stream:
            for line in stream:
                row = json.loads(line)
                require('containers' in row and not row.get('container_error'), 'Missing container observation')
                peak = max(peak, len(row['containers']))
    require(peak > 0, 'No OpenSandbox workload containers observed')
    evidence = {'database': database, 'actions': timings, 'peak_sampled_sandboxes': peak}
    (root / 'opensandbox.json').write_text(json.dumps(evidence, indent=2) + '\n')
    print(f'### OpenSandbox · {database} · sampled peak {peak} workload containers\n')
    print('Provider timings include warmup and the configured command delay.\n')
    print('| Action | Count | P50 ms | P95 ms |\n|---|---:|---:|---:|')
    for name, data in timings.items():
        print(f'| {name} | {data["count"]} | {data["p50_ms"]:.2f} | {data["p95_ms"]:.2f} |')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--database', choices=('sqlite', 'postgresql'), required=True)
    args = parser.parse_args()
    asyncio.run(asyncio.wait_for(check_cleanup(), timeout=30))
    report(args.root, args.database)


if __name__ == '__main__':
    main()
