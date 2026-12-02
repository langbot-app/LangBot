#!/usr/bin/env python3
"""Run secret-gated opt-in live LLM/Embedding and real platform adapter verification."""

from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys
from tools.regression.ci_runner import ROOT
from tools.regression.regression_live_cases import (
    LIVE_MODES,
    redact_text,
)
from tools.regression.live import run, validate_live_environment


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=(*LIVE_MODES, 'all'), required=True)
    parser.add_argument('--lbctl', type=Path, required=True)
    parser.add_argument('--plugins', type=Path, default=ROOT / 'plugins')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        # Fail closed BEFORE creating any output directory or starting any service.
        validate_live_environment(args.mode, dict(os.environ))
    except ValueError as exc:
        print(f'Live verification configuration error: {exc}', file=sys.stderr)
        return 2
    try:
        summary = run(args)
    except Exception as exc:
        secrets_in_env = [
            value
            for key, value in os.environ.items()
            if value and any(marker in key.upper() for marker in ('KEY', 'TOKEN', 'SECRET', 'PASSWORD'))
        ]
        print(f'Live verification failed: {redact_text(str(exc), secrets_in_env)}', file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
