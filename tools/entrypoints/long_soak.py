"""Validate the saved evidence contract for a long real-clock soak run."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path


MIN_DURATION_SECONDS = 65 * 60
REQUIRED_TARGETS = ('core', 'runtime', 'box')
REQUIRED_METRICS = ('rss_bytes', 'open_fds', 'threads')


def _read_json(path: Path, errors: list[str]) -> Mapping:
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        errors.append(f'{path}: cannot read JSON ({exc})')
        return {}
    if not isinstance(value, Mapping):
        errors.append(f'{path}: expected a JSON object')
        return {}
    return value


def validate_long_soak_evidence(run_root: str | Path, *, minimum_duration_seconds=MIN_DURATION_SECONDS):
    """Return blocking evidence errors from a completed regression run."""

    root = Path(run_root)
    errors: list[str] = []
    gate = _read_json(root / 'gate/gate.json', errors)
    suite = _read_json(root / 'gate/suite/summary.json', errors)
    if gate.get('passed') is not True:
        errors.append('gate verdict did not pass')
    if suite.get('passed') is not True:
        errors.append('suite verdict did not pass')

    phases = suite.get('phases')
    if not isinstance(phases, list) or not phases:
        errors.append('suite verdict has no measured phases')
        return errors

    long_soak_phases = []
    for phase in phases:
        if not isinstance(phase, Mapping):
            errors.append('suite verdict contains a non-object phase')
            continue
        name = phase.get('name', '<unnamed>')
        if name == 'long-soak':
            long_soak_phases.append(phase)
        duration = phase.get('duration_requested_seconds')
        if not isinstance(duration, (int, float)) or duration < minimum_duration_seconds:
            errors.append(f'{name}: duration_requested_seconds is below the long-soak minimum')
        if phase.get('health_samples', 0) <= 0 or phase.get('health_failures', 0) != 0:
            errors.append(f'{name}: incomplete health sampling')
        if phase.get('observation_failures', 0) or phase.get('sampling_errors'):
            errors.append(f'{name}: resource sampling failed')
        if phase.get('requests', 0) <= 0 or phase.get('requests') != phase.get('successful_requests'):
            errors.append(f'{name}: request error rate is non-zero or no requests ran')
        if phase.get('group_failures'):
            errors.append(f'{name}: group contract failures present')
        ledger = phase.get('ledger_closeout')
        if not isinstance(ledger, Mapping) or ledger.get('matched') is not True:
            errors.append(f'{name}: ledger closeout did not match')

        resources = phase.get('resources')
        if not isinstance(resources, Mapping):
            errors.append(f'{name}: resource verdict is missing')
            continue
        for field in ('errors', 'incomplete'):
            values = resources.get(field)
            if not isinstance(values, list) or values:
                errors.append(f'{name}: resource verdict contains errors or incomplete evidence')
        targets = resources.get('targets')
        if not isinstance(targets, Mapping):
            errors.append(f'{name}: resource targets are missing')
            continue
        for target in REQUIRED_TARGETS:
            metrics = targets.get(target)
            if not isinstance(metrics, Mapping):
                errors.append(f'{name}: missing {target} resource evidence')
                continue
            for metric in REQUIRED_METRICS:
                if not isinstance(metrics.get(metric), Mapping):
                    errors.append(f'{name}: missing {target}/{metric} resource evidence')

    if not long_soak_phases:
        errors.append('suite verdict has no long-soak phase')
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True, type=Path, help='regression_ci output directory')
    args = parser.parse_args(argv)
    errors = validate_long_soak_evidence(args.run)
    if errors:
        print('\n'.join(errors))
        return 1
    print('Long-soak health, request, ledger, and RSS/FD/thread drift evidence passed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
