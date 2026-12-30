"""Reconcile Daily skips with exact parameterized JUnit cases from the same run."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from xml.etree import ElementTree as ET


# Public runners do not have the dedicated E2B installation or delegated cgroup v1.
# Keep each deferred parameter visible. Docker alone runs in daily-supplemental.
WORKSPACE = 'tests.integration.api.test_workspace_sandbox_live::'
DEDICATED = {
    WORKSPACE + 'test_live_e2b_save_never_creates_and_explicit_test_cleans_up',
    WORKSPACE + 'test_live_workspace_limits_snapshot_capacity_timeout_and_kernel[nsjail]',
    *(WORKSPACE + f'test_live_e2b_concurrent_boxes_create_execute_isolate_and_cleanup[{size}]' for size in (2, 8, 16)),
    *(
        WORKSPACE + f'test_live_workspace_switch_preserves_running_task[{pair}]'
        for pair in (
            'docker-e2b',
            'docker-nsjail',
            'e2b-docker',
            'e2b-e2b',
            'e2b-nsjail',
            'nsjail-docker',
            'nsjail-e2b',
        )
    ),
}
EXPECTED_FAILURES = {
    f'tests.unit_tests.vector.test_vdb_filter_hypothesis::test_pg_missing_negative_predicate[${op}]'
    for op in ('ne', 'nin')
}
# Directory patterns refer to artifact names, not arbitrary XML under the checkout.
RECEIPTS = {
    'postgres-contract-results': ('postgres-contract-results.xml', 'idle-restore.xml'),
    'session-summary-results': ('session-summary-results.xml',),
    'postgres-daily': ('postgres-daily.xml', 'workflow-session-migrations.xml'),
    'migrations-postgres': ('migrations-postgres.xml',),
    'daily-persistence-runtime-*-*': ('skill-persistence.xml', 'artifact-gc.xml', 'storage-backends.xml'),
    'box-results': ('box-results.xml', 'box-checkpoint-results.xml', 'box-release-results.xml', 'box-e2b-core.xml'),
    'compiled-cli-contract-result': ('compiled-cli-results.xml',),
    'daily-opensandbox-checks': ('meter.xml', 'managed.xml'),
    'daily-windows-host': ('windows-host.xml',),
    'daily-supplemental': ('permissions.xml', 'audio.xml', 'docker-limits.xml'),
}


def read_cases(path: Path):
    seen = set()
    for case in ET.parse(path).iter('testcase'):
        if not case.get('classname') or not case.get('name'):
            raise ValueError('missing testcase identity')
        key = case.attrib['classname'] + '::' + case.attrib['name']
        if key in seen:
            raise ValueError(f'duplicate testcase {key}')
        seen.add(key)
        if case.find('failure') is not None or case.find('error') is not None:
            yield key, 'failed', ''
        elif (skip := case.find('skipped')) is not None:
            yield key, skip.get('type') or 'skipped', skip.get('message', '')
        else:
            yield key, 'passed', ''
    if not seen:
        raise ValueError('no testcases')


def audit(root: Path, versions: list[str]) -> dict:
    errors = []
    if not versions or len(set(versions)) != len(versions):
        errors.append('missing or duplicate Python matrix')
    skipped = defaultdict(dict)
    passed = defaultdict(list)

    def report(pattern, filename):
        try:
            # Reruns retain artifacts. Never borrow cases from an older attempt
            # when the latest artifact for this producer is incomplete.
            directories = [d for d in root.glob(pattern) if d.is_dir()]
            if not directories:
                raise ValueError('artifact missing')
            directory = (
                max(directories, key=lambda d: int(d.name.rsplit('-', 1)[1])) if '*' in pattern else directories[0]
            )
            path = directory / filename
            return str(path.relative_to(root)), list(read_cases(path))
        except (ValueError, OSError, ET.ParseError) as exc:
            errors.append(f'{pattern}/{filename}: {exc}')
            return '', []

    sources = [('integration-results', 'integration-results.xml')]
    sources.extend((f'core-test-results-{v}-*', 'core-unit-results.xml') for v in versions)
    for pattern, filename in sources:
        source, cases = report(pattern, filename)
        for key, status, reason in cases:
            if status == 'failed':
                errors.append(f'{source}: failed {key}')
            elif status != 'passed':
                skipped[key][source] = (status, reason)

    for pattern, filenames in RECEIPTS.items():
        for filename in filenames:
            source, cases = report(pattern, filename)
            for key, status, _ in cases:
                if status != 'passed':
                    errors.append(f'{source}: {status} {key}')
                else:
                    passed[key].append(source)

    # Daily omits the two narrower Playwright jobs in favor of the full suite.
    source, browser = report('frontend-browser-*', 'frontend-junit.xml')
    frontend = {}
    for spec in ('workflow.spec.ts', 'schedules.spec.ts'):
        statuses = [status for key, status, _ in browser if key.startswith(spec + '::')]
        frontend[spec] = statuses.count('passed')
        if not statuses or set(statuses) != {'passed'}:
            errors.append(f'{source}: missing or incomplete {spec}')

    rows = []
    for key, observations in sorted(skipped.items()):
        outcomes = set(observations.values())
        if key in EXPECTED_FAILURES and outcomes == {('pytest.xfail', 'SQL NULL is excluded by != and NOT IN')}:
            disposition = 'xfail'
        elif key in DEDICATED and outcomes == {('pytest.skip', 'requires three live backends')}:
            disposition = 'dedicated_not_run'
        elif passed[key] and all(status == 'pytest.skip' for status, _ in outcomes):
            disposition = 'covered'
        else:
            disposition = 'unresolved'
            errors.append(f'no matching execution or unexpected skip: {key}')
        rows.append({'case': key, 'status': disposition, 'observations': observations, 'passed_in': passed[key]})
    return {'counts': dict(Counter(r['status'] for r in rows)), 'frontend': frontend, 'cases': rows, 'errors': errors}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--versions', required=True)
    args = parser.parse_args()
    result = audit(args.root, json.loads(args.versions or '[]'))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print('## Daily skip audit\n')
    for status in ('covered', 'dedicated_not_run', 'xfail', 'unresolved'):
        print(f'- {status} — {result["counts"].get(status, 0)}')
    for spec, count in result['frontend'].items():
        print(f'- {spec} — {count} passed')
    for row in result['cases']:
        if row['status'] == 'dedicated_not_run':
            print(f'- Requires dedicated infrastructure, untested here — {row["case"]}')
    for error in result['errors'][:30]:
        print(f'- ERROR — {error}')
    return int(bool(result['errors']))


if __name__ == '__main__':
    raise SystemExit(main())
