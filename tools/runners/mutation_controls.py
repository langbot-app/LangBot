"""Run the four-module mutation pilot. Only a fixed control can earn a confirmed detection."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
from xml.etree import ElementTree as ET

from tools.capabilities.mutation_controls import ROOT, explore, replay
from tools.ci_core_tests import changed_paths, invariant_plan


def select(args):
    rules, controls = invariant_plan(changed_paths(args.base) if args.base else None)
    if args.only is not None:
        requested = args.only.split(',')
        index = {c['id']: c for c in controls}
        if len(requested) != len(set(requested)) or set(requested) - index.keys():
            raise ValueError('Expected distinct known control IDs')
        controls = [index[key] for key in requested]
    if args.explore:
        group = args.explore
        if group == 'rotate':
            groups = ('LA', 'RAG', 'SCH', 'MSG', 'CORE', 'VDB')
            group = groups[datetime.now(timezone.utc).date().toordinal() % len(groups)]
        controls = explore(controls, group, args.seed, args.limit)
    if not args.base and not controls:
        raise ValueError('No controls selected')
    if args.only or args.explore:
        keys = {c['invariant'] for c in controls}
        rules = {k: v for k, v in rules.items() if k in keys}
    return rules, controls


def clean_log_rules(rows):
    """Only this provider fixture deliberately raises before the successful retry."""
    return [
        {
            'pattern': f'{row["id"]}-{stage}|||RuntimeError|RuntimeError: no visible response',
            'max_count': 1,
            'reason': 'The primary provider fails before its first visible output in the fallback usage test.',
        }
        for row in rows
        if row['test']
        == 'plugins/Runner/LocalAgent/tests/test_stream_consumption.py::test_fallback_does_not_inherit_failed_candidate_usage'
        for stage in ('baseline', 'restored')
    ]


def report(directory, rows, *, sha, elapsed, seed):
    (directory / 'log-rules.json').write_text(json.dumps(clean_log_rules(rows), indent=2) + '\n', encoding='utf-8')
    counts = dict(sorted(Counter(row['status'] for row in rows).items()))
    result = dict(sha=sha, elapsed_seconds=elapsed, seed=seed, summary=counts, results=rows)
    (directory / 'results.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    title = 'AST exploration (review required)' if seed is not None else 'Fixed controls'
    lines = [
        f'## {title}',
        '',
        f'Commit `{sha}` · {elapsed}s · {len(rows)} selected · {counts}',
        '',
        '| Control | Rule | Status | Test |',
        '|---|---|---|---|',
    ]
    suite = ET.Element('testsuite', name='mutation-controls', tests=str(len(rows)))
    failures = 0
    for row in rows:
        status = row['status']
        lines.append(f'| {row["id"]} | {row["invariant"]} | {status} | `{row["test"].split("::")[-1]}` |')
        case = ET.SubElement(suite, 'testcase', name=row['id'], classname=row['invariant'])
        accepted = ('TEST_FAILURE', 'SURVIVED') if seed is not None else ('KILLED',)
        if status not in accepted:
            failures += 1
            ET.SubElement(case, 'failure', message=status).text = row.get('error', str(row['runs']))
    if not rows:
        lines.append('No fixed PR controls apply to this diff.')
    if seed is not None:
        lines.append(f'\nSeed `{seed}`. Test failures and survivors are candidates for triage, not a mutation score.')
    suite.set('failures', str(failures))
    if rows:
        ET.ElementTree(suite).write(directory / 'supervisor.xml', encoding='utf-8')
    (directory / 'summary.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print('\n'.join(lines))
    return int(bool(failures))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        '--base', help='Select the PR controls affected since this Git revision, including local changes.'
    )
    mode.add_argument('--only', help='Comma-separated control IDs, for example S01,S07.')
    mode.add_argument('--daily', action='store_true', help='Run every fixed control.')
    mode.add_argument(
        '--explore', choices=['LA', 'RAG', 'SCH', 'MSG', 'CORE', 'VDB', 'rotate'], help='Sample AST changes separately.'
    )
    parser.add_argument('--seed', default=datetime.now(timezone.utc).date().isoformat())
    parser.add_argument('--limit', type=int, default=12, help='Maximum number of exploratory mutations.')
    parser.add_argument('--list', action='store_true', help='Show the selected IDs without starting tests.')
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--timeout', type=int, default=90, help='Timeout per pytest process, in seconds.')
    parser.add_argument('--output', type=Path, help='New directory for logs, patches, JUnit and verified imports.')
    args = parser.parse_args(argv)
    if min(args.workers, args.timeout, args.limit) < 1 or (not args.list and args.output is None):
        parser.error('Use positive budgets and a new --output directory for execution.')
    start = time.monotonic()
    try:
        rules, controls = select(args)
        if args.list:
            print(json.dumps({'invariants': rules, 'controls': [c['id'] for c in controls]}))
            return 0
        out = args.output.resolve()
        out.mkdir(parents=True, exist_ok=False)
        sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
        plan = {'sha': sha, 'invariants': rules, 'controls': [c['id'] for c in controls]}
        (out / 'plan.json').write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            rows = list(pool.map(lambda c: replay(c, out, args.timeout), controls))
        return report(
            out, rows, sha=sha, elapsed=round(time.monotonic() - start, 2), seed=args.seed if args.explore else None
        )
    except (ValueError, KeyError, OSError, SyntaxError, subprocess.CalledProcessError) as exc:
        print(f'mutation_controls: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
