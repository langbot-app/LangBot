"""Summarize a completed Core regression run from its saved evidence."""

import argparse
import json
from pathlib import Path
from tools.capabilities.report import diagnose, summarize


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog='diagnose prints JSON for a smoke or scenarios directory. Other modes print Markdown. Non-passes exit 1.',
    )
    parser.add_argument(
        'mode',
        choices=('diagnose', 'api-fixed', 'api-daily', 'daily', 'core-smoke', 'perf'),
        help='Expected kind of run',
    )
    parser.add_argument('run_dir', type=Path, help='Run directory containing gate/ and plugins/')
    parser.add_argument('--sha', help='Core revision to show in the heading')
    parser.add_argument(
        '--step-outcome',
        choices=('success', 'failure', 'cancelled', 'skipped'),
        help='CI runner step outcome, when available',
    )
    args = parser.parse_args()
    try:
        if args.mode == 'perf':
            from tools.capabilities.performance import report as performance_report

            summary = performance_report(args.run_dir)
            print((args.run_dir / 'perf' / 'summary.md').read_text())
            passed = summary.get('diagnostics_complete') is True
        elif args.mode == 'diagnose':
            report = diagnose(args.run_dir, args.step_outcome)
            print(json.dumps(report, indent=2, ensure_ascii=False))
            passed = report['verdict'] == 'passed'
        else:
            passed = summarize(args.mode, args.run_dir, args.sha, args.step_outcome)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if args.mode == 'diagnose':
            print(json.dumps({'verdict': 'incomplete', 'errors': [str(exc)]}))
        else:
            print(f'Regression report: FAIL / incomplete\n\n- Could not read run evidence: {exc}')
        passed = False
    raise SystemExit(0 if passed else 1)


if __name__ == '__main__':
    main()
