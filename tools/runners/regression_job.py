#!/usr/bin/env python3
"""Own one complete lbctl deployment, mock backend, regression, and teardown."""

import argparse
from pathlib import Path
import subprocess
from tools.runners.suite_engine import add_load_arguments
from tools.runners.job_engine import run_command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('validate', 'run', 'cleanup'))
    parser.add_argument('--profile', type=Path)
    parser.add_argument('--output', type=Path)
    add_load_arguments(parser)
    args = parser.parse_args()
    try:
        run_command(args)
    except (RuntimeError, ValueError, OSError, KeyError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f'{type(exc).__name__}: {exc}\n')


if __name__ == '__main__':
    main()
