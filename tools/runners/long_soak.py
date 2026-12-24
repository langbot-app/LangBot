"""Validate the saved evidence contract for a long real-clock soak run."""

from __future__ import annotations
import argparse
import os
from pathlib import Path
from tools.runners.long_soak_engine import validate_long_soak_evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True, type=Path, help='regression_ci output directory')
    args = parser.parse_args(argv)
    metrics = {}
    errors = validate_long_soak_evidence(args.run, case_metrics=metrics)
    if metrics:
        rows = [
            '### Long-soak traffic by scenario',
            '',
            '| Case | Successful | Admitted / planned | Rate / floor | P95 | P99 | P95 policy |',
            '| --- | ---: | ---: | ---: | ---: | ---: | --- |',
        ]
        for case, sample in metrics.items():
            limit = sample['p95_limit']
            policy = 'No limit'
            if limit is not None:
                policy = f'{sample["mode"]} ({limit:g}s)'
                if sample['p95_seconds'] > limit:
                    policy += ' exceeded'
            rows.append(
                f'| {case} | {sample["successful"]} | {sample["admitted"]} / {sample["offered"]} | '
                f'{sample["delivery_ratio"]:.2%} / {sample["floor"]:.2%} | '
                f'{sample["p95_seconds"]:.3f}s | {sample["p99_seconds"]:.3f}s | {policy} |'
            )
        report = '\n'.join(rows) + '\n'
        print(report)
        if output := os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(output, 'a', encoding='utf-8') as stream:
                print(report, file=stream)
    if errors:
        print('\n'.join(errors))
        return 1
    print('Long-soak health, request, ledger, and RSS/FD/thread drift evidence passed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
