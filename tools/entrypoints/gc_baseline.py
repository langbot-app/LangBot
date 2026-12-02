#!/usr/bin/env python3
"""Measure GC pressure so a performance claim can be re-run instead of trusted.

The GC section of langbot-app/LangBot#2852 was produced with an ad-hoc script
that was never committed, so its numbers cannot be reproduced. This tool is that
method in the repo: it counts GC-tracked objects, measures full-generation scan
cost, and attributes cost to a cause with ``gc.freeze()``.

Every phase keeps only scalars. Holding object references between phases shifts
the very counters being measured, so types are summarized as counts and dropped.
``gc.DEBUG_SAVEALL`` is opt-in and its timings are reported separately, because
it changes what the collector does.

Run from the repository root:

    uv run --no-sync python -m tools.entrypoints.gc_baseline --help
    uv run --no-sync python -m tools.entrypoints.gc_baseline measure --profile core --samples 5
    uv run --no-sync python -m tools.entrypoints.gc_baseline compare before.json after.json

``--json`` writes the same data for comparison between runs. A baseline is a
measurement, not a regression gate: compare two outputs rather than gates on one.
This tool measures controlled offline heap scans rather than live request-window
natural GC frequency; ``gc.freeze()`` is a diagnostic, not a production setting.
"""

import argparse
import json
import sys
from pathlib import Path
from tools.regression.gc_baseline_lib import (
    _DEFAULT_PROFILES_PATH,
    build_report,
    compare_reports,
    positive_int,
    summarize,
    summarize_comparison,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest='command', required=True)
    measure = subparsers.add_parser('measure', help='run the measurement phases')
    measure.add_argument('--samples', type=positive_int, default=3, help='collections per scan phase (default: 3)')
    measure.add_argument(
        '--saveall',
        action='store_true',
        help='also sample unreachable-object types (reports 0 on a freshly imported, cycle-free heap)',
    )
    measure.add_argument(
        '--profile',
        default=None,
        metavar='NAME',
        help='preload a named module set from tools/profiles/gc-baseline.json',
    )
    measure.add_argument(
        '--profiles-file',
        type=Path,
        default=_DEFAULT_PROFILES_PATH,
        metavar='PATH',
        help='override the profiles JSON path (default: tools/profiles/gc-baseline.json)',
    )
    measure.add_argument(
        '--load',
        action='append',
        default=[],
        metavar='MODULE',
        help='import MODULE before measuring (repeatable); see tools/profiles/gc-baseline.json',
    )
    measure.add_argument('--json', action='store_true', help='emit JSON instead of a text summary')

    compare = subparsers.add_parser('compare', help='compare two measure --json reports')
    compare.add_argument('before', type=Path, help='baseline JSON report path')
    compare.add_argument('after', type=Path, help='candidate JSON report path')
    compare.add_argument('--json', action='store_true', help='emit JSON instead of a text summary')

    args = parser.parse_args(argv)

    if args.command == 'measure':
        try:
            report = build_report(args)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2) if args.json else summarize(report))
        return 0

    try:
        before = json.loads(args.before.read_text(encoding='utf-8'))
        after = json.loads(args.after.read_text(encoding='utf-8'))
        comparison = compare_reports(before, after)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    print(json.dumps(comparison, indent=2) if args.json else summarize_comparison(comparison))
    return 0


if __name__ == '__main__':
    sys.exit(main())
