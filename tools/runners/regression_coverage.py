#!/usr/bin/env python3
"""Report explicitly asserted business contracts, independently of pass rate."""

import argparse
import json
from pathlib import Path
import sys
from tools.capabilities.coverage import CATALOG, PRIORITIES, write_report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, action='append', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--catalog', type=Path, default=CATALOG)
    parser.add_argument('--http-log', type=Path, action='append', default=[])
    parser.add_argument(
        '--require-priority',
        action='append',
        choices=PRIORITIES,
        default=[],
        help='Require 100%% of blackbox contracts at this priority to be executed and passed (repeatable)',
    )
    args = parser.parse_args()
    data = write_report(
        args.run,
        args.output,
        catalog_path=args.catalog,
        http_logs=args.http_log,
        require_priorities=args.require_priority,
    )
    print(json.dumps(data['kinds'], indent=2))
    gate_failed = 'priority_gate' in data and not data['priority_gate']['passed']
    if gate_failed:
        for message in data['priority_gate']['errors']:
            print(f'Priority gate failed: {message}', file=sys.stderr)
    if data['evidence_errors'] or gate_failed:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
