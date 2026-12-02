"""Scan regression service logs for anomalies and enforce hard-gate exit codes."""

import argparse
from pathlib import Path
from tools.regression.log_scanner import run_command


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', nargs='+', required=True)
    parser.add_argument('--service-map', default='')
    parser.add_argument('--allowlist', type=Path, required=True)
    parser.add_argument('--baseline', nargs='+', type=Path, default=[])
    parser.add_argument('--expected-anomalies', type=Path, action='append', default=[])
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument(
        '--strict',
        action='store_true',
        help='Fail on any unallowlisted anomaly (including warnings, warning growth, and unparsed ratio), not only blocking errors/tracebacks/5xx.',
    )
    args = parser.parse_args(argv)
    return run_command(args, parser.error)


if __name__ == '__main__':
    raise SystemExit(main())
