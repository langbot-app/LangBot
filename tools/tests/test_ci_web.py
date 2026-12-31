"""Verify WebUI selection and evidence without browser dependencies."""

import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

from tools.ci_core_tests import build_plan, suggest
from tools.ci_web import WEB, command, select_web, targets, verify_browser
from tools.ci_web_areas import WEB_ANCHORS, WEB_AREAS, WEB_INSTALLED, WEB_UNIT_ANCHORS

ROOT = WEB.parent
CLASSIFIER = runpy.run_path(str(ROOT / '.github/actions/classify-test-changes/classify.py'))
TITLE = 'web/src/app/home/components/entity-basic-info/EntityTitleEditButton.tsx'
SCHEDULE = 'web/src/app/home/schedules/page.tsx'
KNOWLEDGE = 'web/src/app/home/knowledge/page.tsx'
WORKFLOW = 'web/src/app/home/workflows/page.tsx'


def core(paths, event='pull_request'):
    lanes = CLASSIFIER['classify'](paths)
    flags = {key.upper(): json.dumps(key in lanes) for key in CLASSIFIER['LANES']}
    with patch.dict(os.environ, GITHUB_EVENT_NAME=event, CHANGED_PATHS=json.dumps(paths), **flags):
        return build_plan()


class WebSelectionTests(unittest.TestCase):
    def test_area_targets_exist_and_match_the_installed_suite(self):
        self.assertTrue(WEB_ANCHORS and WEB_UNIT_ANCHORS)
        self.assertLessEqual(WEB_INSTALLED.keys(), WEB_AREAS.keys())
        # The standalone tools job has no pytest installation.
        import ast

        source = ast.parse((ROOT / 'tests/utils/required_suites.py').read_text())
        approved = next(
            ast.literal_eval(n.value)
            for n in source.body
            if isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '') == 'PR_BROWSER_FEATURES'
        )
        for name, (paths, specs, units) in WEB_AREAS.items():
            with self.subTest(name=name):
                self.assertTrue(paths and specs)
                for path in paths:
                    self.assertEqual((WEB / path).is_dir(), path.endswith('/'), path)
                    self.assertTrue((WEB / path).exists(), path)
                for target in targets((*WEB_ANCHORS, *specs), (*WEB_UNIT_ANCHORS, *units)):
                    self.assertTrue((WEB / target).is_file(), target)
                    self.assertNotIn('runner-real-runtime', target)
                self.assertLessEqual(set(WEB_INSTALLED.get(name, ())), set(approved))

    def test_feedback_editor_requires_the_retry_regression_without_booting_core(self):
        path = 'web/src/app/home/components/home-sidebar/FeedbackPopover.tsx'
        plan = select_web([path])
        self.assertEqual(plan['mode'], 'focused')
        self.assertIn('survey-widget', plan['specs'])
        self.assertFalse(core([path])['startup_lanes'])

    def test_leaf_button_keeps_consumers_but_does_not_boot_core(self):
        plan = select_web([TITLE])
        self.assertEqual(plan['mode'], 'focused')
        self.assertEqual(plan['areas'], ['entity-title'])
        consumers = {
            p.name.removesuffix('.spec.ts')
            for p in (WEB / 'tests/e2e').glob('*.spec.ts')
            if 'Edit basic information' in p.read_text()
        }
        self.assertIn('crud-smoke', consumers)
        self.assertLessEqual(consumers, set(plan['specs']))
        self.assertNotIn('schedules', plan['specs'])
        self.assertFalse(CLASSIFIER['affects_smoke']([TITLE]))
        jobs = core([TITLE])
        self.assertFalse(any(jobs['selection'].values()))
        self.assertEqual(jobs['browser_groups'], [])
        self.assertEqual(jobs['startup_lanes'], [])
        local = suggest([TITLE])
        self.assertEqual(local['web'], plan)
        self.assertFalse(any('browser_pr' in c['command'] for c in local['commands']))

    def test_union_is_order_independent_and_preserves_both_stack_groups(self):
        paths = [KNOWLEDGE, SCHEDULE, WORKFLOW, SCHEDULE]
        plan = select_web(paths)
        self.assertEqual(plan, select_web(list(reversed(paths))))
        self.assertEqual(plan['groups'], ['dispatch', 'knowledge'])
        self.assertEqual(core(paths)['browser_groups'], plan['groups'])
        self.assertEqual(core(paths)['startup_lanes'], ['browser'])
        self.assertEqual(core([KNOWLEDGE])['browser_groups'], ['knowledge'])
        self.assertEqual(core([SCHEDULE])['browser_groups'], ['dispatch'])
        self.assertLessEqual({'workflow', 'schedules', 'knowledge-full-text'}, set(plan['specs']))
        self.assertEqual(len(plan['specs']), len(set(plan['specs'])))
        self.assertIn('schedules', plan['units'])
        self.assertIn('knowledge-upload-formats', plan['units'])

    def test_shared_inputs_mixed_changes_and_uncertain_diffs_keep_full_checks(self):
        for path in (
            'web/src/components/ui/button.tsx',
            'web/src/router.tsx',
            'web/src/app/infra/http/BackendClient.ts',
            'web/src/app/home/components/workspace-settings/ExecutionEnvironmentPanel.tsx',
            'web/src/app/home/bots/gone.tsx',
            'web/playwright.config.ts',
            'web/pnpm-lock.yaml',
            'web/tests/e2e/fixtures/langbot-api.ts',
            'web/tests/daily/models.spec.ts',
            'web/tests/e2e/runner-real-runtime.spec.ts',
            'web/index.html',
            'src/langbot/pkg/core/app.py',
            'tools/ci_web_areas.py',
            '.github/workflows/frontend-tests.yml',
        ):
            with self.subTest(path=path):
                paths = [TITLE, path]
                self.assertEqual(select_web(paths)['mode'], 'full')
                self.assertTrue(CLASSIFIER['affects_smoke'](paths))
                self.assertEqual(core(paths)['browser_groups'], 'all')
        self.assertEqual(select_web([])['mode'], 'full')
        for event in ('schedule', 'workflow_dispatch', 'push'):
            self.assertEqual(select_web([TITLE], event)['mode'], 'full')
            self.assertEqual(core([TITLE], event)['browser_groups'], 'all')
        self.assertEqual(select_web(['docs/en/index.mdx'])['mode'], 'none')
        self.assertEqual(core(['src/langbot/pkg/provider/modelmgr/requester.py'])['browser_groups'], 'all')

    def test_changed_leaf_tests_run_with_literal_file_filters(self):
        plan = select_web(['web/tests/e2e/login.spec.ts', 'web/tests/unit/workflow-graph.test.mjs'])
        self.assertEqual(plan['mode'], 'focused')
        self.assertIn('tests/unit/workflow-graph.test.mjs', command(plan, 'unit'))
        args = command(plan, 'browser')
        self.assertIn('--reporter=github,list,junit', args)
        self.assertTrue(any(re.search(p, '/repo/web/tests/e2e/login.spec.ts') for p in args[3:]))
        self.assertFalse(any(re.search(p, '/repo/web/tests/e2e/wizard-login.spec.ts') for p in args[3:]))
        self.assertEqual(command(select_web([]), 'unit'), ['pnpm', 'test:unit'])
        self.assertEqual(command(select_web([]), 'browser'), args[:3])

    def test_installed_groups_cover_the_pages_they_visit(self):
        for group in {name for names in WEB_INSTALLED.values() for name in names}:
            spec = (WEB / f'tests/daily/{group}.spec.ts').read_text()
            routes = set(re.findall(r'/home/([a-z-]+)', spec))
            self.assertTrue(routes)
            for route in routes:
                with self.subTest(route=route, group=group):
                    page = f'web/src/app/home/{route}/page.tsx'
                    plan = select_web([page])
                    self.assertEqual(plan['mode'], 'focused')
                    self.assertIn(group, plan['groups'])

    def test_schedule_and_workflow_files_are_covered_by_frontend(self):
        for path, name in ((SCHEDULE, 'schedules'), (WORKFLOW, 'workflow')):
            with self.subTest(path=path):
                self.assertIn(name, select_web([path])['specs'])
                self.assertIn(name, select_web([f'web/tests/e2e/{name}.spec.ts'])['specs'])
                self.assertEqual(select_web([*(['docs/foo.md'] * 301), path])['mode'], 'full')

    def test_frontend_job_uses_full_diff_and_the_same_plan_for_execution_and_evidence(self):
        wf = yaml.safe_load((ROOT / '.github/workflows/frontend-tests.yml').read_text())
        self.assertNotIn('paths', wf[True]['pull_request'])
        scope = wf['jobs']['scope']
        self.assertEqual(scope['steps'][0]['with']['fetch-depth'], 0)
        self.assertIn('changed_paths', scope['steps'][-1]['env']['CHANGED_PATHS'])
        job = wf['jobs']['playwright-smoke']
        self.assertIn('needs.scope.outputs.plan', job['env']['WEB_PLAN'])
        for action in ('browser', 'unit', 'verify'):
            self.assertTrue(any('ci_web.py ' + action in s.get('run', '') for s in job['steps']))
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder, 'output')
            env = dict(
                os.environ,
                GITHUB_OUTPUT=str(output),
                GITHUB_EVENT_NAME='pull_request',
                CHANGED_PATHS=json.dumps([TITLE]),
                GITHUB_STEP_SUMMARY='',
            )
            subprocess.run(
                [sys.executable, '-m', 'tools.ci_web', 'plan'], cwd=ROOT, env=env, check=True, capture_output=True
            )
            results = dict(line.split('=', 1) for line in output.read_text().splitlines())
            self.assertEqual(json.loads(results['plan']), select_web([TITLE]))

    def test_missing_skipped_empty_and_substituted_specs_are_rejected(self):
        plan = {'mode': 'focused', 'specs': ['login', 'schedules']}
        valid = '<testsuite name="login.spec.ts" tests="1"><testcase name="one"/></testsuite>'
        schedule = valid.replace('login', 'schedules')
        with tempfile.TemporaryDirectory() as temp:
            web = Path(temp)
            report = web / 'frontend-junit.xml'

            def check(fragment):
                report.write_text(f'<testsuites>{fragment}</testsuites>')
                return verify_browser(plan, web)

            for broken in (
                '',
                schedule,
                valid,
                valid + valid + schedule,
                valid.replace('login', 'other') + schedule,
                valid.replace('tests="1"', 'tests="0"') + schedule,
                valid.replace('name="one"/>', 'name="one"><skipped/></testcase>') + schedule,
            ):
                with self.subTest(broken=broken), self.assertRaises(ValueError):
                    check(broken)
            self.assertEqual(check(valid + schedule), 2)
            self.assertTrue((web / 'schedules-junit.xml').is_file())
