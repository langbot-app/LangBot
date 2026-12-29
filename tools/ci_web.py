"""Plan WebUI checks from the complete PR diff and verify the selected Playwright files."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from xml.etree import ElementTree as ET

if __package__:
    from .ci_web_areas import WEB_ANCHORS, WEB_AREAS, WEB_INSTALLED, WEB_UNIT_ANCHORS
    from .verify_junit import verify_report
else:
    from ci_web_areas import WEB_ANCHORS, WEB_AREAS, WEB_INSTALLED, WEB_UNIT_ANCHORS
    from verify_junit import verify_report

WEB = Path(__file__).resolve().parents[1] / 'web'
SPECIAL = ('schedules', 'workflow')
INPUTS = {
    '.github/workflows/frontend-tests.yml',
    '.github/workflows/lint.yml',
    '.github/actions/classify-test-changes/action.yml',
    '.github/actions/classify-test-changes/classify.py',
    'tools/ci_web.py',
    'tools/ci_web_areas.py',
    'tools/verify_junit.py',
    'tools/tests/test_ci_web.py',
    'tools/tests/test_scheduled_tasks_workflow.py',
}


def select_web(paths, event='pull_request', web=WEB):
    """Only narrow a nonempty, fully understood, WebUI-only pull request."""

    def full(reason):
        return dict(mode='full', reason=reason, groups='all')

    if event != 'pull_request' or not paths:
        return full('full run or unavailable diff')
    if not any(p.startswith('web/') or p in INPUTS for p in paths):
        # Changes outside WebUI may still need the installed stack via Core CI.
        return dict(mode='none', reason='no frontend inputs', groups='all')
    areas = set()
    specs = set(WEB_ANCHORS)
    units = set(WEB_UNIT_ANCHORS)
    groups = set()
    for path in paths:
        if not path.startswith('web/'):
            return full('mixed change or CI configuration')
        rel = path.removeprefix('web/')
        if '..' in Path(rel).parts or not (web / rel).is_file() or (web / rel).is_symlink():
            return full('missing, renamed or indirect source')
        spec = re.fullmatch(r'tests/e2e/([\w-]+)\.spec\.ts', rel)
        unit = re.fullmatch(r'tests/unit/([\w-]+)\.test\.mjs', rel)
        if spec and spec[1] != 'runner-real-runtime':
            specs.add(spec[1])
            continue
        if unit:
            units.add(unit[1])
            continue
        if not rel.endswith(('.tsx', '.ts')):
            return full('shared fixture, asset or configuration')
        matched = {
            area
            for area, (prefixes, _, _) in WEB_AREAS.items()
            if any(rel.startswith(p) if p.endswith('/') else rel == p for p in prefixes)
        }
        if not matched:
            return full('shared or unmapped file')
        areas.update(matched)
    for area in areas:
        _, browser, node = WEB_AREAS[area]
        specs.update(browser)
        units.update(node)
        groups.update(WEB_INSTALLED.get(area, ()))
    if not specs or not units or any(not (web / p).is_file() for p in targets(specs, units)):
        return full('missing mapped test file')
    return dict(
        mode='focused',
        reason='mapped WebUI files',
        areas=sorted(areas),
        specs=sorted(specs),
        units=sorted(units),
        groups=sorted(groups),
    )


def targets(specs, units):
    return [f'tests/e2e/{s}.spec.ts' for s in sorted(specs)] + [f'tests/unit/{s}.test.mjs' for s in sorted(units)]


def command(plan, kind):
    """Pass file filters as separate arguments, never shell fragments."""
    if plan['mode'] not in ('full', 'focused'):
        raise ValueError('No WebUI command selected')
    focused = plan['mode'] == 'focused'
    if kind == 'unit':
        return ['node', '--test', *targets([], plan['units'])] if focused else ['pnpm', 'test:unit']
    argv = ['pnpm', 'test:e2e', '--reporter=github,list,junit']
    if focused:
        argv.extend('/' + re.escape(p) + '$' for p in targets(plan['specs'], []))
    return argv


def verify_browser(plan, directory):
    """Require every selected spec. Preserve separate receipts for the two specialist workflows."""
    report = directory / 'frontend-junit.xml'
    by_file = {}
    for suite in ET.parse(report).iter('testsuite'):
        name = suite.get('name', '').replace('\\', '/').split('/tests/e2e/')[-1]
        by_file.setdefault(name, []).append(suite)
    focused = plan['mode'] == 'focused'
    required = {s + '.spec.ts' for s in (plan['specs'] if focused else SPECIAL)}
    if not required or (focused and set(by_file) != required):
        raise ValueError(f'Playwright report differs from the selected files: {required ^ set(by_file)}')
    for name in sorted(required):
        suites = by_file.get(name, [])
        if len(suites) != 1:
            raise ValueError(f'Expected one browser suite for {name}, found {len(suites)}')
        for suite in suites:
            cases = suite.findall('testcase')
            if not cases or len(cases) != int(suite.attrib['tests']):
                raise ValueError(f'Incomplete Playwright suite: {name}')
        stem = name.removesuffix('.spec.ts')
        if stem in SPECIAL:
            root = ET.Element('testsuites')
            root.extend(suites)
            path = directory / (stem + '-junit.xml')
            ET.ElementTree(root).write(path, encoding='utf-8')
            verify_report(path)
    if focused:
        verify_report(report)
    return sum(len(s.findall('testcase')) for suites in by_file.values() for s in suites)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('plan').add_argument('--paths', nargs='+', help='Preview a PR from repository-relative paths')
    for action in ('unit', 'browser', 'verify'):
        sub.add_parser(action)
    args = parser.parse_args()
    if args.action == 'plan':
        if args.paths:
            print(json.dumps(select_web(args.paths), indent=2))
            return
        paths = json.loads(os.environ['CHANGED_PATHS'])
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise ValueError('Expected an array of changed paths')
        event = os.environ['GITHUB_EVENT_NAME']
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            plan = select_web(paths, event)
            print('mode=' + plan['mode'], file=out)
            print('plan=' + json.dumps(plan, separators=(',', ':')), file=out)
        print(json.dumps(plan, indent=2))
        if os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
                print(f'### WebUI · {plan["mode"]}\n\n{plan["reason"]}', file=out)
                if plan['mode'] == 'focused':
                    for key in ('areas', 'specs', 'units', 'groups'):
                        print(f'- {key}: {", ".join(plan[key]) or "none"}', file=out)
        return
    plan = json.loads(os.environ['WEB_PLAN'])
    if args.action == 'verify':
        count = verify_browser(plan, WEB)
        print(f'Checked {count} browser cases')
        if os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
                print(f'Playwright reported {count} cases.', file=out)
    else:
        subprocess.run(command(plan, args.action), check=True, cwd=WEB)


if __name__ == '__main__':
    main()
