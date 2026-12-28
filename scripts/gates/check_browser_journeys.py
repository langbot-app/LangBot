"""Summarize the installed browser runs, including failures after the browser exited."""

import argparse
from collections import Counter
import json
from pathlib import Path
import signal

CATALOG = Path(__file__).resolve().parents[2] / 'tests/daily/browser_cases.json'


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
    failed = []
    for suite, names in required.items():
        evidence = json.loads((directory / f'{suite}.json').read_text())
        cases = evidence['cases']
        passed = [case['name'] for case in cases if case['status'] == 'passed']
        complete = bool(names) and len(names) == len(set(names)) == len(cases) and Counter(passed) == Counter(names)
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
        ok = evidence['passed'] is True and complete and recovered
        print(f'| {suite} | {len(passed)}/{len(names)} | {", ".join(outcomes)} | {"pass" if ok else "fail"} |')
        if not ok:
            failed.append(suite)
    if failed:
        raise ValueError(f'Incomplete browser journeys: {failed}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--blocked-logs', type=Path)
    parser.add_argument('--pr', action='store_true', help='Require exactly the PR browser groups')
    args = parser.parse_args()
    required = json.loads(CATALOG.read_text())
    if args.pr:
        from tests.utils.required_suites import PR_BROWSER_FEATURES

        required = {name: required[name] for name in PR_BROWSER_FEATURES}
    if args.blocked_logs:
        explain_log_failures(args.directory, json.loads(args.blocked_logs.read_text()), required)
    else:
        check(args.directory, required)
