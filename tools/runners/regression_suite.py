#!/usr/bin/env python3
"""Prepare an lbctl regression from JSON, run load phases, and clean owned resources."""

import argparse
from pathlib import Path
from tools.runners.suite_engine import add_load_arguments, run_command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('validate', 'run', 'cleanup'))
    parser.add_argument('--profile', required=True, type=Path)
    parser.add_argument('--output', type=Path, help='New run directory; existing run directory for cleanup')
    add_load_arguments(parser)
    args = parser.parse_args()
    try:
        run_command(args)
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        parser.exit(1, f'{type(exc).__name__}: {exc}\n')


if __name__ == '__main__':
    main()
