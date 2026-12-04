"""Validate the saved evidence contract for a long real-clock soak run."""

from __future__ import annotations
import argparse
from pathlib import Path
from tools.runners.long_soak_engine import validate_long_soak_evidence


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
