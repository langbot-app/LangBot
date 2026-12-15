"""Compare two untraced mixed runs, or their extracted Daily artifact roots."""

import argparse
import json
from pathlib import Path

from tools.capabilities.baseline_compare import render_markdown
from tools.capabilities.endurance_baseline import NIGHTLY, compare_endurance


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--backend', required=True, choices=('sqlite', 'postgresql'))
    parser.add_argument('--profile', type=Path, default=NIGHTLY, help='expected phase JSON (default nightly-pressure)')
    parser.add_argument('--hosted', action='store_true', help='ignore ephemeral VM names, keeping CPU count and arch')
    parser.add_argument('--output', type=Path, help='write machine-readable result here')
    args = parser.parse_args(argv)
    result = compare_endurance(args.before, args.after, backend=args.backend, profile=args.profile, hosted=args.hosted)
    if args.output:
        args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    print(f'## Daily Endurance · {args.backend}')
    print(render_markdown(result), end='')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
