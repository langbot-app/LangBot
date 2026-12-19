"""Summarize the installed browser runs, including failures after the browser exited."""

import argparse
from collections import Counter
import json
from pathlib import Path
import signal

CATALOG = Path(__file__).resolve().parents[2] / 'tests/daily/browser_cases.json'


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
            killed = exit_code == -signal.SIGKILL
            if step['mode'] == 'crash':
                recovered &= killed
                outcomes.append('injected crash')
            else:
                recovered &= (exit_code == 0) if suite == 'workspace' else (killed or exit_code in (0, -signal.SIGTERM))
                outcomes.append('forced after grace period' if killed else 'normal stop')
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
    check(parser.parse_args().directory, json.loads(CATALOG.read_text()))
