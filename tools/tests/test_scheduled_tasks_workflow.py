"""Check ownership of scheduled task and workflow browser evidence."""

from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree

import yaml

from tools.ci_web import verify_browser


ROOT = Path(__file__).resolve().parents[2]


def workflow(name):
    return yaml.safe_load((ROOT / '.github/workflows' / f'{name}.yml').read_text())


class ScheduleWorkflowTests(unittest.TestCase):
    def test_daily_delegates_schedule_ui_to_the_full_browser_run(self):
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
        self.assertTrue(any('tests/e2e/schedules.spec.ts' in step.get('run', '') for step in ui['steps']))
        self.assertNotIn('if', jobs['scheduled-tasks-e2e'])
        soak = jobs['scheduled-tasks-load-soak']
        self.assertNotIn('if', soak)
        self.assertIn('inputs.soak_seconds', soak['env']['LANGBOT_SCHEDULE_SOAK_SECONDS'])

    def test_frontend_only_prs_do_not_start_the_specialist_backend_stacks(self):
        for name, suite, caller_flag in (
            ('scheduled-tasks-e2e-soak', 'schedules', 'frontend_covers_schedules'),
            ('workflow-e2e', 'workflow', 'stack_only'),
        ):
            with self.subTest(suite=suite):
                config = workflow(name)
                inputs = config[True]['workflow_call']['inputs']
                self.assertIs(inputs[caller_flag]['default'], False)
                jobs = config['jobs']
                paths = config[True]['pull_request']['paths']
                self.assertFalse(any(p.startswith('web/') for p in paths))
                self.assertTrue(any(p.startswith('src/langbot/') for p in paths))
                ui = jobs['scheduled-tasks-webui-e2e' if suite == 'schedules' else 'workflow-webui-e2e']
                self.assertEqual(ui['if'], '${{ !inputs.' + caller_flag + ' }}')
                commands = '\n'.join(step.get('run', '') for step in ui['steps'])
                self.assertIn(f'pnpm test:e2e tests/e2e/{suite}.spec.ts', commands)
                self.assertIn(f'python ../tools/verify_junit.py {suite}-junit.xml', commands)

    def test_full_report_requires_schedule_cases_and_allows_unrelated_skips(self):
        steps = workflow('frontend-tests')['jobs']['playwright-smoke']['steps']
        browser = next(step for step in steps if 'ci_web.py browser' in step.get('run', ''))
        report = browser['env']['PLAYWRIGHT_JUNIT_OUTPUT_NAME']
        gate = next(step for step in steps if step.get('name') == 'Require selected browser evidence')
        self.assertFalse(gate.get('continue-on-error', False))
        self.assertIn('ci_web.py verify', gate['run'])
        paths = next(step for step in steps if step.get('uses') == 'actions/upload-artifact@v4')['with']['path']
        self.assertIn(f'web/{report}', paths)
        self.assertIn('web/schedules-junit.xml', paths)

        with tempfile.TemporaryDirectory() as directory:
            web = Path(directory) / 'web'
            web.mkdir()
            workflow_suite = '<testsuite name="workflow.spec.ts" tests="1"><testcase name="run"/></testsuite>'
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
                    (web / report).write_text(f'<testsuites>{workflow_suite}{other}{suite}</testsuites>')
                    if expected:
                        verify_browser({'mode': 'full'}, web)
                    else:
                        with self.assertRaises(ValueError):
                            verify_browser({'mode': 'full'}, web)
            evidence = ElementTree.parse(web / 'schedules-junit.xml')
            self.assertEqual([case.get('name') for case in evidence.iter('testcase')], ['create'])
