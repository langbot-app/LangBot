"""Summarize the installed browser runs, including failures after the browser exited."""

import argparse
from collections import Counter
import json
from pathlib import Path
import signal
from xml.etree import ElementTree as ET

CATALOG = Path(__file__).resolve().parents[2] / 'tests/daily/browser_cases.json'


def pr_groups(raw, allowed):
    """Use the same approved names for pytest targets and receipt verification."""
    groups = json.loads(raw)
    if groups == 'all':
        return allowed
    if (
        not isinstance(groups, list)
        or not groups
        or not all(isinstance(group, str) and group in allowed for group in groups)
        or len(groups) != len(set(groups))
    ):
        raise ValueError('Expected a nonempty list of distinct PR browser groups')
    return groups


def check_junit_groups(path, required):
    # verify_junit.py rejects unsuccessful cases. Also reject a passing
    # report that lost, duplicated or substituted a selected pytest wrapper.
    actual = Counter((t.get('classname'), t.get('name')) for t in ET.parse(path).iter('testcase'))
    expected = Counter(('tests.daily.test_browser_journeys', f'test_browser_roundtrip[{name}]') for name in required)
    if not expected or actual != expected:
        raise ValueError('Browser JUnit cases do not match the selected groups')


def explain_log_failures(work, report, required):
    """Locate the aggregate gate's blockers without publishing logs or fingerprints."""
    from tools.base.log_scan import blocking_anomalies, scan

    blocked = {
        (group['kind'], group['fingerprint']): index for index, group in enumerate(blocking_anomalies(report), 1)
    }
    print('### Browser log failures\n')
    print('| Feature | Process | Finding | Kind | Count | First | Last |')
    print('| --- | --- | ---: | --- | ---: | --- | --- |')
    # Do not recount the symlink aliases created by pytest.
    for marker in sorted({p.resolve() for p in work.glob('test_browser_*/feature')}):
        feature = marker.read_text()
        if feature not in required:
            raise ValueError('Unrecognized browser feature')
        core = marker.parent / 'core'
        # Runtime survives Core restarts. Reuse the global verdict so a count
        # limit exceeded across several processes still shows every source.
        sources = [('Runtime', core.glob('plugin-runtime.*.log'))]
        for generation, folder in enumerate([*sorted(core.glob('previous-*')), core]):
            sources.append((f'Core {generation}', folder.glob('langbot.*.log')))
        for process, logs in sources:
            local = scan([(p, p.stem) for p in logs], [], [])
            for group in blocking_anomalies(local):
                kind = group['kind']
                if index := blocked.get((kind, group['fingerprint'])):
                    print(
                        f'| {feature} | {process} | {index} | {kind} | {group["count"]} | '
                        f'{group["first_ts"]} | {group["last_ts"]} |'
                    )


def check(directory, required):
    expected = {f'{suite}.json' for suite in required}
    actual = {p.name for p in directory.glob('*.json')}
    if not expected or expected != actual:
        raise ValueError(f'Unexpected or missing browser reports: {sorted(expected ^ actual)}')
    print('### Installed browser journeys\n')
    print('| Feature | Browser cases | Core shutdown before recovery | Verdict |')
    print('| --- | ---: | --- | --- |')
    routes = json.loads(CATALOG.with_name('browser_routes.json').read_text())
    failed = []
    missing = {}
    for suite, names in required.items():
        evidence = json.loads((directory / f'{suite}.json').read_text())
        cases = evidence['cases']
        passed = [case['name'] for case in cases if case['status'] == 'passed']
        complete = bool(names) and len(names) == len(set(names)) == len(cases) and Counter(passed) == Counter(names)
        if suite == 'sequences':
            from tests.daily.browser_sequences import expected_steps, plan

            steps = expected_steps(plan(evidence.get('seed')))
            complete &= evidence.get('steps') == steps
        restarts = evidence['restarts']
        expected_modes = ['restart', 'crash'] if suite == 'console' else ['restart']
        recovered = [step['mode'] for step in restarts] == expected_modes
        outcomes = []
        for step in restarts:
            exit_code = step['exit_code']
            termination = step.get('termination')
            recovered &= type(exit_code) is int
            if step['mode'] == 'crash':
                recovered &= exit_code == -signal.SIGKILL and termination == 'crash'
                outcomes.append('injected crash')
            else:
                stopped = exit_code == 0 and termination == 'stopped'
                recovered &= stopped
                outcomes.append('normal stop' if stopped else f'unexpected exit {exit_code} ({termination})')
            recovered &= step['runner_reply'] is True
        # Count successful browser responses in the owning feature only.
        # Setup calls and an incidental response in a different group cannot
        # stand in for a UI action that disappeared.
        if suite in routes:
            observed = {
                route
                for case in cases
                for route, statuses in case.get('http', {}).items()
                if any(type(code) is int and 200 <= code < 300 for code in statuses)
            }
            absent = set(routes[suite]) - observed
            if absent:
                missing[suite] = sorted(absent)
        ok = evidence['passed'] is True and complete and recovered and suite not in missing
        print(f'| {suite} | {len(passed)}/{len(names)} | {", ".join(outcomes)} | {"pass" if ok else "fail"} |')
        if not ok:
            failed.append(suite)
    if failed:
        detail = f'. Missing browser 2xx responses: {missing}' if missing else ''
        raise ValueError(f'Incomplete browser journeys: {failed}{detail}')
    if 'sequences' in required:
        run = json.loads((directory / 'sequences.json').read_text())
        print(
            f'\nBrowser sequences completed {len(run["steps"])} steps. Replay with `LANGBOT_BROWSER_SEED={run["seed"]}`.'
        )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--blocked-logs', type=Path)
    parser.add_argument('--pr', action='store_true', help='Require exactly the PR browser groups')
    parser.add_argument('--groups', help='JSON selection from the PR browser plan')
    parser.add_argument('--nodes', action='store_true', help='Print the selected pytest node IDs before execution')
    parser.add_argument('--junit', type=Path, help='Match the pytest wrappers against the selected groups')
    parser.add_argument('--coverage', type=Path, help='Write the browser route index and report unvisited pages')
    args = parser.parse_args()
    if (args.groups is not None or args.nodes) and not args.pr:
        parser.error('--groups and --nodes require --pr')
    required = json.loads(CATALOG.read_text())
    if args.pr:
        from tests.utils.required_suites import PR_BROWSER_FEATURES

        groups = PR_BROWSER_FEATURES if args.groups is None else pr_groups(args.groups, PR_BROWSER_FEATURES)
        required = {name: required[name] for name in groups}
    if args.nodes:
        for name in required:
            print(f'tests/daily/test_browser_journeys.py::test_browser_roundtrip[{name}]')
    elif args.blocked_logs:
        explain_log_failures(args.directory, json.loads(args.blocked_logs.read_text()), required)
    else:
        check(args.directory, required)
        if args.junit:
            check_junit_groups(args.junit, required)
        if args.coverage:
            from tools.capabilities.browser_coverage import browser_inventory, render_browser, summarize_browser

            report = summarize_browser(args.directory, required, browser_inventory())
            args.coverage.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
            print(render_browser(report))
