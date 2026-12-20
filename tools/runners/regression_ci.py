#!/usr/bin/env python3
"""Prepare a disposable Linux CI stack from this checkout, then run a regression suite."""

import argparse
import json
import math
import shlex
import sys
import os
from pathlib import Path
from tools.cases.local import DEFAULT_GROUPS
from tools.runners import ci_engine as ci_runner
from tools.runners.ci_scenarios import SUITE_BUDGETS, case_inventory, scenario_groups, select_case, suite_profile
from tools.base.env import ROOT, validate_database_options


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='New output directory, required for execution')
    parser.add_argument('--lbctl', type=Path, help='Path to lbctl, required for execution')
    plugins = parser.add_mutually_exclusive_group()
    plugins.add_argument('--plugins', type=Path, help='Build and install plugins from this source root')
    plugins.add_argument('--plugin-manifest', type=Path, help='Replay published versions and hashes from a prior run')
    parser.add_argument(
        '--extra-plugins', nargs='*', default=[], help='Additional paths under --plugins, e.g. misc/HelloPlugin'
    )
    parser.add_argument('--suite', choices=tuple(SUITE_BUDGETS), default='smoke')
    parser.add_argument(
        '--perf-trace',
        action='store_true',
        help='Record local performance spans and summarize Endurance requests under OUTPUT/perf',
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        '--list-cases',
        action='store_true',
        help='List enabled smoke or scenarios cases as JSON without starting services',
    )
    selection.add_argument('--case', help='Run one exact smoke or scenarios case for diagnosis only')
    parser.add_argument(
        '--database-url',
        default=None,
        help='PostgreSQL DSN for the Core and read-only regression ledger (or LANGBOT_REGRESSION_DATABASE_URL)',
    )
    profiles = parser.add_mutually_exclusive_group()
    profiles.add_argument(
        '--load-profile',
        type=Path,
        help='Endurance JSON overrides for load geometry, thresholds, resource limits and Box command delay',
    )
    parser.add_argument('--budget-seconds', type=int, help='Endurance execution guard, excluding service preparation')
    parser.add_argument(
        '--thread-drift-allowance',
        type=float,
        help='Optional retained thread allowance for explicit endurance runs; defaults to the profile',
    )
    parser.add_argument(
        '--box-backend',
        choices=('docker', 'host', 'opensandbox'),
        default='docker',
        help='Host is an unsafe, loopback-only fixture lane, not Docker or a sandbox acceptance test',
    )
    parser.add_argument('--plugin-wheelhouse', type=Path, help='Prefetched local plugin dependency wheels for Host')
    profiles.add_argument(
        '--mixload-profile', type=Path, help='Run a configured mixed benchmark (endurance suite only)'
    )
    parser.add_argument(
        '--scenario-groups',
        nargs='*',
        choices=DEFAULT_GROUPS,
        help='Local groups for scenarios/daily (default: all); an empty list selects only the base cases',
    )
    parser.add_argument('--fuzz-seed', type=int, default=20261201, help='Seed for the Daily input contract cases')
    parser.add_argument('--api-seed', type=int, default=1, help='Replay the API suite chain shuffle (default: 1)')
    parser.add_argument('--api-fixed-only', action='store_true', help='Run one fixed pass of the API chains')
    parser.add_argument('--restart-services', action='store_true', help='Check owned Core/Runtime restarts once')
    parser.add_argument(
        '--collect-coverage',
        action='store_true',
        help='Collect source and branch coverage from the E2E Core process',
    )
    args = parser.parse_args()
    if args.list_cases or args.case is not None:
        if args.suite not in ('smoke', 'scenarios'):
            parser.error(f'Case selection supports smoke and scenarios only. Run --suite {args.suite} as a whole.')
        if args.restart_services:
            parser.error('Run --suite scenarios --scenario-groups faults --restart-services without case selection.')
        if args.suite == 'smoke' and args.scenario_groups is not None:
            parser.error('--scenario-groups requires --suite scenarios for case selection')
        try:
            profile, path = suite_profile(args.suite, 'selection', scenario_groups(args))
            if args.list_cases:
                print(json.dumps({'suite': args.suite, 'cases': list(case_inventory(profile))}, indent=2))
                return
            select_case(profile, args.case)
            args.case_profile = profile, path
        except ValueError as exc:
            parser.error(str(exc))
    if args.output is None or args.lbctl is None:
        parser.error('--output and --lbctl are required for execution')
    if args.database_url is None:
        args.database_url = os.environ.get('LANGBOT_REGRESSION_DATABASE_URL')
    try:
        validate_database_options(
            args.database_url,
            sqlite_queue=os.environ.get('LANGBOT_REGRESSION_SQLITE_WRITE_QUEUE'),
            sqlite_timing=os.environ.get('LANGBOT_REGRESSION_SQLITE_WRITE_TIMING'),
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.api_fixed_only and args.suite != 'api':
        parser.error('--api-fixed-only requires --suite api')
    if args.extra_plugins and args.plugins is None:
        parser.error('--extra-plugins requires --plugins')
    if args.suite not in ('scenarios', 'daily') and (args.scenario_groups is not None or args.restart_services):
        parser.error('Optional scenarios and restarts require --suite scenarios or --suite daily')
    if args.suite != 'endurance' and (args.load_profile is not None or args.budget_seconds is not None):
        parser.error('--load-profile and --budget-seconds require --suite endurance')
    if args.budget_seconds is not None and args.budget_seconds <= 0:
        parser.error('--budget-seconds must be positive')
    if args.thread_drift_allowance is not None:
        if args.suite != 'endurance':
            parser.error('--thread-drift-allowance requires --suite endurance')
        if not math.isfinite(args.thread_drift_allowance) or args.thread_drift_allowance < 0:
            parser.error('--thread-drift-allowance must be finite and nonnegative')
    args.load_settings = None
    if args.load_profile is not None:
        try:
            args.load_settings = json.loads(args.load_profile.read_text())
            suite_profile('endurance', 'validation', load_settings=args.load_settings)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    if args.mixload_profile is not None and args.suite != 'endurance':
        parser.error('--mixload-profile requires --suite endurance')
    if args.box_backend == 'opensandbox' and args.suite != 'endurance':
        parser.error('OpenSandbox requires --suite endurance')
    if args.box_backend == 'host':
        if args.plugins is None or args.plugins.resolve() != (ROOT / 'plugins').resolve():
            parser.error('Host requires --plugins pointing to this checkout’s bundled trusted fixtures')
        if args.plugin_wheelhouse is None or not any(args.plugin_wheelhouse.glob('*.whl')):
            parser.error('Host requires --plugin-wheelhouse with prefetched local wheels')
        if args.suite == 'endurance' and args.mixload_profile is None:
            parser.error('Host endurance requires --mixload-profile; the stock verifier requires isolated containers')
    elif args.plugin_wheelhouse is not None:
        parser.error('--plugin-wheelhouse is only supported for --box-backend host')
    if args.output.exists():
        parser.error('--output must be a new directory')
    result = None
    try:
        result = ci_runner.run_with_failure_report(args)
    finally:
        if args.suite in ('smoke', 'scenarios') and not (result and result['passed']):
            print(
                'Inspect this run: uv run --no-sync python -m tools.runners.regression_report diagnose '
                + shlex.quote(str(args.output)),
                file=sys.stderr,
            )
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result['passed'] else 1)


if __name__ == '__main__':
    main()
