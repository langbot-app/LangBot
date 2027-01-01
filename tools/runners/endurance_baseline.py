"""Compare two untraced mixed runs, or their extracted Daily artifact roots."""

import argparse
import json
import sys
from pathlib import Path

from tools.capabilities.baseline_compare import render_markdown
from tools.capabilities.endurance_baseline import NIGHTLY, compare_endurance


def render_box_rss(shadow):
    def percent(ratio):
        return '—' if ratio is None else f'{ratio:+.1%}'

    def mib(sample):
        return '—' if not sample else f'{sample["max_30s_mean_bytes"] / 2**20:.2f}'

    heading = f'### Docker Box RSS · shadow only · {shadow["status"]}'
    if not shadow['phases']:
        return f'{heading}\n\nThe primary comparison has incomplete evidence. No shadow comparison was made.'
    notes = ['This diagnostic compares raw 30 s means and cooldown. The load gate above accounts for overlap.']
    if any(item['status'] == 'NO_BASELINE' for item in shadow['phases'].values()):
        notes.append('No comparable one-second baseline is available for the marked phases.')
    lines = [
        heading,
        '',
        *notes,
        '',
        '| Phase | 3 s peak Δ | 1 s peak Δ | 30 s mean before (MiB) | After (MiB) | Mean Δ | Cooldown Δ | Shadow |',
        '| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |',
    ]
    for name, item in shadow['phases'].items():
        label = item['status']
        if item.get('reason'):
            label += f' ({item["reason"]})'
        lines.append(
            f'| `{name}` | {percent(item["peak_change_ratio"])} | {percent(item.get("sampled_peak_change_ratio"))} | '
            f'{mib(item.get("baseline"))} | '
            f'{mib(item.get("candidate"))} | {percent(item.get("sustained_change_ratio"))} | '
            f'{percent(item["cooldown_change_ratio"])} | {label} |'
        )
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--backend', required=True, choices=('sqlite', 'postgresql'))
    parser.add_argument('--box-backend', choices=('docker', 'opensandbox'), default='docker')
    parser.add_argument('--profile', type=Path, default=NIGHTLY, help='expected phase JSON (default nightly-pressure)')
    parser.add_argument('--hosted', action='store_true', help='ignore ephemeral VM names, keeping CPU count and arch')
    parser.add_argument('--output', type=Path, help='write machine-readable result here')
    parser.add_argument(
        '--allow-series-start',
        action='store_true',
        help='Allow version changes, oracle revisions or a reviewed migration to start a validated scheduled series',
    )
    args = parser.parse_args(argv)
    result = compare_endurance(
        args.before,
        args.after,
        backend=args.backend,
        box_backend=args.box_backend,
        profile=args.profile,
        hosted=args.hosted,
        allow_series_start=args.allow_series_start,
    )
    if args.output:
        args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    print(f'## Daily Endurance · {args.backend} · {args.box_backend}')
    print(render_markdown(result), end='')
    print()
    if 'box_rss_gate' in result:
        print('### Docker Box load gate\n')
        print('| Phase | Box requests | Child samples/request | Allowance per extra child (MiB) | Reason |')
        print('| --- | ---: | ---: | ---: | --- |')
        for phase, item in result['box_rss_gate'].items():
            old, new = item['baseline'], item['candidate']
            print(
                f'| `{phase}` | {old["requests"]} → {new["requests"]} | '
                f'{old["child_samples_per_request"]:.2f} → {new["child_samples_per_request"]:.2f} | '
                f'{item["allowance_per_child_bytes"] / 2**20:.2f} | {item["reason"]} |'
            )
        print()
    if 'box_rss_shadow' in result:
        print(render_box_rss(result['box_rss_shadow']))
    if result['status'] == 'BASELINE_ONLY':
        # The workflow redirects stdout to the Markdown step summary.
        print('::warning::New Daily baseline only. No relative performance verdict for this pair.', file=sys.stderr)
        return 0
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
