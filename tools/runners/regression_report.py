"""Summarize a completed Core regression run from its saved evidence."""

import argparse
from pathlib import Path
import sys
from tools.capabilities.report import summarize


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, epilog='Prints Markdown to stdout. Failed or incomplete runs exit with status 1.'
    )
    parser.add_argument('mode', choices=('api-fixed', 'api-daily', 'daily', 'core-smoke'), help='Expected kind of run')
    parser.add_argument('run_dir', type=Path, help='Run directory containing gate/ and plugins/')
    parser.add_argument('--sha', help='Core revision to show in the heading')
    parser.add_argument(
        '--step-outcome',
        choices=('success', 'failure', 'cancelled', 'skipped'),
        help='CI runner step outcome, when available',
    )
    args = parser.parse_args()
    try:
        passed = summarize(args.mode, args.run_dir, args.sha, args.step_outcome)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f'Regression report: FAIL / incomplete\n\n- Could not read run evidence: {exc}')
        passed = False
    sys.exit(0 if passed else 1)


if __name__ == '__main__':
    main()
