"""Run an isolated AST mutation audit on a Python module without modifying the checkout."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from tools.capabilities.mutation import OPERATOR_GROUPS, run_mutation_audit


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m tools.runners.mutation_audit',
        description='Generate and run isolated AST mutants for a Python module.',
    )
    parser.add_argument('--target', required=True, help='Path to target .py file (relative to repo root).')
    parser.add_argument('--test-cmd', required=True, help='Test command to execute per mutant (e.g. "pytest -q ...").')
    parser.add_argument(
        '--repo-root',
        type=Path,
        default=Path.cwd(),
        help='Repository root containing the target module (defaults to cwd).',
    )
    parser.add_argument(
        '--operators',
        default=','.join(sorted(OPERATOR_GROUPS)),
        help=f'Comma-separated operator groups (default: {",".join(sorted(OPERATOR_GROUPS))}).',
    )
    parser.add_argument('--only', help='Comma-separated mutant IDs to run (e.g. M005,M014).')
    parser.add_argument('--max-mutants', type=int, default=None, help='Cap the number of generated mutants.')
    parser.add_argument('--workers', type=int, default=4, help='Concurrent isolated overlay workers (default: 4).')
    parser.add_argument('--timeout', type=float, default=20.0, help='Per-mutant timeout in seconds (default: 20).')
    parser.add_argument('--repeat', type=int, default=1, help='Independent runs per mutant (default: 1).')
    parser.add_argument('--dry-run', action='store_true', help='Only list generated mutants without executing tests.')
    parser.add_argument('--output', type=Path, default=None, help='Directory for JSON and Markdown reports.')
    parser.add_argument('--json', action='store_true', help='Print full JSON report to stdout.')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    operators = {item.strip() for item in args.operators.split(',') if item.strip()}
    only_ids = {item.strip() for item in args.only.split(',') if item.strip()} if args.only is not None else None
    try:
        report = run_mutation_audit(
            args.repo_root,
            Path(args.target),
            args.test_cmd,
            operators=operators,
            only_ids=only_ids,
            max_mutants=args.max_mutants,
            workers=args.workers,
            timeout_seconds=args.timeout,
            repeats=args.repeat,
            dry_run=args.dry_run,
            output_dir=args.output,
            python_executable=sys.executable,
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f'mutation_audit error: {exc}', file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        summary = ', '.join(f'{k}={v}' for k, v in report['summary'].items()) or 'none'
        print(
            f'target={report["target"]} generated={report["total_generated"]} '
            f'executed={report["total_executed"]} summary=({summary}) elapsed={report["elapsed_seconds"]}s'
        )
        if args.output:
            print(f'reports: {args.output / "mutation-report.json"}, {args.output / "mutation-report.md"}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
