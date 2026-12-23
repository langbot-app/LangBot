"""Check schedule UI coverage when Daily reuses the full browser run."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from xml.etree import ElementTree

import yaml


ROOT = Path(__file__).resolve().parents[2]


def workflow(name):
    return yaml.safe_load((ROOT / '.github/workflows' / f'{name}.yml').read_text())


class ScheduleWorkflowTests(unittest.TestCase):
    def test_only_daily_delegates_schedule_ui_to_the_full_browser_run(self):
        daily = workflow('daily-endurance')['jobs']
        caller = daily['scheduled-tasks']
        self.assertEqual(caller['if'], daily['frontend']['if'])
        self.assertIs(caller['with']['frontend_covers_schedules'], True)
        self.assertEqual(caller['with']['soak_seconds'], '600')
        schedules = workflow('scheduled-tasks-e2e-soak')
        # PyYAML parses the unquoted workflow key "on" as True.
        inputs = schedules[True]['workflow_call']['inputs']
        self.assertIs(inputs['frontend_covers_schedules']['default'], False)
        self.assertEqual(inputs['soak_seconds']['type'], 'string')
        jobs = schedules['jobs']
        ui = jobs['scheduled-tasks-webui-e2e']
        self.assertEqual(ui['if'], '${{ !inputs.frontend_covers_schedules }}')
        self.assertTrue(any('tests/e2e/schedules.spec.ts' in step.get('run', '') for step in ui['steps']))
        self.assertNotIn('if', jobs['scheduled-tasks-e2e'])
        soak = jobs['scheduled-tasks-load-soak']
        self.assertNotIn('if', soak)
        self.assertIn('inputs.soak_seconds', soak['env']['LANGBOT_SCHEDULE_SOAK_SECONDS'])

    def test_full_report_requires_schedule_cases_and_allows_unrelated_skips(self):
        steps = workflow('frontend-tests')['jobs']['playwright-smoke']['steps']
        browser = next(step for step in steps if 'pnpm test:e2e' in step.get('run', ''))
        self.assertIn('--reporter=github,list,junit', browser['run'])
        report = browser['env']['PLAYWRIGHT_JUNIT_OUTPUT_NAME']
        gate = next(step for step in steps if step.get('name') == 'Require scheduled task browser evidence')
        self.assertFalse(gate.get('continue-on-error', False))
        paths = next(step for step in steps if step.get('uses') == 'actions/upload-artifact@v4')['with']['path']
        self.assertIn(f'web/{report}', paths)
        self.assertIn('web/schedules-junit.xml', paths)

        with tempfile.TemporaryDirectory() as directory:
            web = Path(directory) / 'web'
            web.mkdir()
            (web.parent / 'tools').mkdir()
            shutil.copy(ROOT / 'tools/verify_junit.py', web.parent / 'tools')
            skipped = '<testcase name="optional"><skipped/></testcase>'
            other = f'<testsuite name="other.spec.ts" tests="1">{skipped}</testsuite>'
            passed = '<testcase name="create" classname="schedules.spec.ts"/>'
            chromium = f'<testsuite name="schedules.spec.ts" hostname="chromium" tests="1">{passed}</testsuite>'
            second_project = f'<testsuite name="web/tests/e2e/schedules.spec.ts" tests="1">{skipped}</testsuite>'
            cases = [
                ('', False),
                (f'<testsuite name="other/schedules.spec.ts" tests="1">{passed}</testsuite>', False),
                ('<testsuite name="schedules.spec.ts" tests="0"/>', False),
                (f'<testsuite name="schedules.spec.ts" tests="2">{passed}</testsuite>', False),
                (chromium + second_project, False),
                (chromium, True),
            ]
            for suite, expected in cases:
                with self.subTest(suite=suite):
                    (web / report).write_text(f'<testsuites>{other}{suite}</testsuites>')
                    result = subprocess.run(['bash', '-e', '-c', gate['run']], cwd=web, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, expected, result.stderr)
            evidence = ElementTree.parse(web / 'schedules-junit.xml')
            self.assertEqual([case.get('name') for case in evidence.iter('testcase')], ['create'])
