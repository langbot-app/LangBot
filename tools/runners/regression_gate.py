#!/usr/bin/env python3
"""Bound a prepared-environment smoke run and record process resource samples."""

import argparse
import json
from pathlib import Path
import sys
from tools.runners.suite_engine import Suite, validate
from tools.capabilities.gate import supervise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    profile = json.loads(args.profile.read_text())
    validate(profile)
    if 'smoke' not in profile:
        parser.error('a smoke profile is required')
    suite = Suite(profile, args.profile.resolve(), args.output / 'suite')
    pids = dict(profile.get('observe', {}).get('pids', {}))
    for name, path in profile.get('observe', {}).get('pid_files', {}).items():
        pids[name] = int(Path(suite.path(path)).read_text().strip())
    service_logs = {
        name: Path(suite.path(path)) for name, path in profile.get('observe', {}).get('service_logs', {}).items()
    }
    result = supervise(
        [
            sys.executable,
            '-m',
            'tools.runners.regression_suite',
            'run',
            '--profile',
            str(args.profile.resolve()),
            '--output',
            str(args.output.resolve() / 'suite'),
        ],
        args.output,
        60,
        pids,
        service_logs=service_logs or None,
    )
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result['passed'] else 1)


if __name__ == '__main__':
    main()
