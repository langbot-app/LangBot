#!/usr/bin/env python3
"""Compare two LangBot golden baseline directories."""

from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path
from tools.capabilities.baseline_compare import (
    BaselineError,
    DEFAULT_THRESHOLDS,
    _nonnegative,
    _parse_sections,
    compare_baselines,
    render_markdown,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path, metavar='BEFORE')
    parser.add_argument('after', type=Path, metavar='AFTER')
    parser.add_argument('--output', type=Path, help='write the Markdown summary to this path')
    parser.add_argument('--json', action='store_true', help='print structured JSON instead of Markdown')
    parser.add_argument(
        '--sections',
        type=_parse_sections,
        default=None,
        help='comma-separated required sections to compare (default: mixload,cold,gc)',
    )
    for name, default in DEFAULT_THRESHOLDS.items():
        parser.add_argument(f'--{name.replace("_", "-")}', type=_nonnegative, default=default)
    args = parser.parse_args(argv)
    thresholds = {name: getattr(args, name) for name in DEFAULT_THRESHOLDS}
    try:
        result = compare_baselines(args.before, args.after, thresholds=thresholds, sections=args.sections)
    except (BaselineError, OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    markdown = render_markdown(result)
    if args.output:
        args.output.write_text(markdown, encoding='utf-8')
    if args.json:
        print(json.dumps(result, indent=2, allow_nan=False))
    else:
        print(markdown, end='')
    return 0 if result['status'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
