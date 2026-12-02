#!/usr/bin/env python3
"""Compare compatible load runs and check resource recovery without treating missing data as zero."""

import argparse
import json
import math
from pathlib import Path
from tools.capabilities.analysis import compare


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--max-p95-ratio', type=float, default=1.2)
    parser.add_argument('--min-rps-ratio', type=float, default=0.9)
    parser.add_argument('--min-requests', type=int, default=30)
    args = parser.parse_args()
    if (
        not math.isfinite(args.max_p95_ratio)
        or args.max_p95_ratio < 1
        or not 0 < args.min_rps_ratio <= 1
        or args.min_requests < 1
    ):
        parser.error('require finite max-p95-ratio >= 1, min-rps-ratio in (0,1], min-requests >= 1')
    result = compare(
        args.baseline,
        args.candidate,
        max_p95_ratio=args.max_p95_ratio,
        min_rps_ratio=args.min_rps_ratio,
        min_requests=args.min_requests,
    )
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result['passed'] else 1)


if __name__ == '__main__':
    main()
