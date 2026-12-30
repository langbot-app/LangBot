#!/usr/bin/env python3
"""Drive independent CLI requests or persistent group conversations with Linux resource sampling."""

import argparse
from pathlib import Path
from tools.capabilities.traffic import run_command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lbctl', required=True)
    parser.add_argument('--config', required=True)
    parser.add_argument(
        '--cases', type=Path, required=True, help='JSON cases with name, expect, and args or http_group'
    )
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--duration', type=float, default=600)
    parser.add_argument('--rps', type=float, default=2)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--sender-workers', type=int, help='Open-loop sender workers, up to 256')
    parser.add_argument('--arrival-mode', choices=('paced', 'open-loop'), default='paced')
    parser.add_argument(
        '--queue-capacity', type=int, default=128, help='Maximum waiting arrivals, zero is unbounded in drain mode'
    )
    parser.add_argument(
        '--drain-all',
        action='store_true',
        help='Dispatch and drain all scheduled open-loop arrivals after the load window',
    )
    parser.add_argument('--drain-timeout', type=float, default=300, help='Maximum pending-queue drain time in seconds')
    parser.add_argument(
        '--max-requests',
        type=int,
        help='Require this many requests, including enabled per-request ledger checks, to finish within --duration',
    )
    parser.add_argument(
        '--groups', type=int, default=0, help='Stable group sessions; zero uses independent CLI requests'
    )
    parser.add_argument('--members-per-group', type=int, default=3)
    parser.add_argument(
        '--group-state', type=Path, help='Carry group histories across load phases; refuses interrupted runs'
    )
    parser.add_argument(
        '--open-loop-groups', action='store_true', help='Use absolute offered slots; report missed admissions'
    )
    parser.add_argument('--ledger-db', type=Path)
    parser.add_argument('--workspace')
    parser.add_argument('--verification-timeout', type=float, default=5)
    parser.add_argument('--cooldown', type=float, default=30)
    parser.add_argument('--pid', action='append', default=[], metavar='NAME=PID')
    parser.add_argument('--health', action='append', default=[], metavar='NAME=URL')
    parser.add_argument('--container', action='append', default=[])
    parser.add_argument('--opensandbox-instance', help='Sample OpenSandbox containers owned by this Box instance')
    parser.add_argument('--box-data-root', type=Path, help='Dynamically sample Box containers mounted under this root')
    parser.add_argument(
        '--service-log',
        action='append',
        default=[],
        metavar='[NAME=]PATH',
        help='Service log file to hash in run-manifest.json and index timings in trace-index.json',
    )
    parser.add_argument(
        '--shared-case-sequence', action='store_true', help='Share the weighted case sequence across workers'
    )
    args = parser.parse_args()
    return run_command(args, parser.error)


if __name__ == '__main__':
    main()
