"""Bound a prepared-environment smoke run and record process resource samples."""

import json
import os
import signal
import subprocess
import time
from uuid import uuid4

from tools.base.observations import read_process_snapshot, read_system_snapshot
from tools.capabilities.observability_contract import (
    ObservationWriter,
    reconcile_inflight_actions,
    write_manifest,
    write_trace_index,
)


def supervise(command, output, budget, pids, env=None, *, service_logs=None):
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    started = time.monotonic()
    samples, errors = [], []
    observations = ObservationWriter(output / 'observations.jsonl')
    timed_out = False
    with (output / 'suite.log').open('w') as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        try:
            while process.poll() is None:
                remaining = budget - (time.monotonic() - started)
                if remaining <= 0:
                    timed_out = True
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    break
                sample = {
                    'elapsed_seconds': time.monotonic() - started,
                    'processes': {},
                    'system': read_system_snapshot(),
                }
                sample_errors = []
                for name, pid in pids.items():
                    try:
                        sample['processes'][name] = read_process_snapshot(pid)
                    except (RuntimeError, OSError) as exc:
                        sample_errors.append(f'{name}: {exc}')
                errors.extend(sample_errors)
                samples.append(sample)
                observations.write(
                    'regression_gate',
                    sample,
                    scope='global',
                    missing_reasons=sample_errors,
                )
                remaining = budget - (time.monotonic() - started)
                try:
                    process.wait(timeout=max(0, min(1, remaining)))
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    elapsed = time.monotonic() - started
    (output / 'resources.jsonl').write_text(''.join(json.dumps(sample) + '\n' for sample in samples))
    summary_path = output / 'suite' / 'summary.json'
    # An interrupted suite may leave a partial write. Still reconcile actions and persist the gate evidence.
    summary_error = None
    try:
        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        if not isinstance(summary, dict):
            raise ValueError('expected a JSON object')
    except FileNotFoundError:
        summary = {}
    except (OSError, ValueError) as exc:
        summary = {}
        summary_error = f'Invalid suite/summary.json: {exc}'
    result = {
        'passed': process.returncode == 0
        and summary.get('passed') is True
        and elapsed <= budget
        and not timed_out
        and not errors,
        'budget_seconds': budget,
        'elapsed_seconds': elapsed,
        'timed_out': timed_out,
        'exit_code': process.returncode,
        'resource_errors': errors,
        'requests': summary.get('requests'),
        'status': summary.get('status'),
        'stages': summary.get('stages'),
        'resource_peaks': {
            name: {
                metric: max((s['processes'].get(name, {}).get(metric, 0) for s in samples), default=0)
                for metric in ('rss_bytes', 'threads', 'open_fds')
            }
            for name in pids
        },
    }
    if summary_error:
        result['infrastructure_error'] = summary_error
    (output / 'gate.json').write_text(json.dumps(result, indent=2) + '\n')
    interrupted_reason = None
    if timed_out:
        interrupted_reason = 'timeout'
    elif process.returncode == -signal.SIGKILL:
        interrupted_reason = 'sigkill'
    elif process.returncode in (-signal.SIGTERM, -signal.SIGINT):
        interrupted_reason = 'cancelled'
    elif process.returncode is not None and process.returncode < 0:
        interrupted_reason = f'signal_{-process.returncode}'

    action_paths = []
    seen_action_paths = set()
    for inflight in sorted(output.rglob('*.inflight.jsonl')):
        actions_path = inflight.with_name(inflight.name.removesuffix('.inflight.jsonl') + '.jsonl')
        recovered = reconcile_inflight_actions(
            actions_path,
            inflight_path=inflight,
            reason=interrupted_reason or 'process_exited',
        )
        if (recovered or actions_path.exists()) and actions_path not in seen_action_paths:
            seen_action_paths.add(actions_path)
            action_paths.append(actions_path)
    for actions_path in sorted(output.rglob('actions.jsonl')):
        if actions_path not in seen_action_paths:
            seen_action_paths.add(actions_path)
            action_paths.append(actions_path)

    run_id = uuid4().hex if output.name == 'gate' else output.name
    trace_index = output / 'trace-index.json'
    write_trace_index(
        trace_index,
        [output / 'observations.jsonl', *action_paths],
        run_id=run_id,
        service_logs=service_logs,
        allow_corrupt=True,
    )
    write_manifest(
        output / 'run-manifest.json',
        run_id=run_id,
        expected_sources=['regression_gate'],
        observed_sources=observations.sources,
        artifacts=[
            output / 'resources.jsonl',
            output / 'observations.jsonl',
            output / 'gate.json',
            *action_paths,
            trace_index,
        ],
        trace_index=trace_index,
        service_logs=service_logs,
        interrupted_reason=interrupted_reason,
    )
    return result
