"""Check startup selection and the strict cross-job JUnit gate without starting services."""

import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

import yaml

from tools.ci_core_tests import build_plan
from tools.ci_startup import BROWSER_CASE, RECEIVER, RECEIVER_CASES, STARTUP_CASES, focused_targets, lane_for, verify


ALL = ['browser', 'startup', 'telemetry', 'permissions']
FAST = ['browser', 'startup']
ROOT = Path(__file__).resolve().parents[2]


class StartupTests(unittest.TestCase):
    def plan(self, paths, *, event='pull_request', broad=True):
        flags = ('CORE', 'CORE_FULL', 'SDK', 'COMPATIBILITY', 'PERSISTENCE', 'PERMISSIONS', 'BOX', 'FRONTEND')
        env = dict.fromkeys(flags, 'false')
        env.update(
            CORE_FULL=json.dumps(broad), FRONTEND='true', CHANGED_PATHS=json.dumps(paths), GITHUB_EVENT_NAME=event
        )
        with patch.dict(os.environ, env):
            return build_plan()

    def test_selection_for_focused_broad_and_full_runs(self):
        self.assertEqual(self.plan(['web/src/app.tsx'], broad=False)['startup_lanes'], ['browser'])
        unrelated = ['src/langbot/pkg/box/service.py']
        self.assertEqual(self.plan(unrelated)['startup_lanes'], FAST)
        for event in ('schedule', 'workflow_dispatch'):
            self.assertEqual(self.plan(unrelated, event=event)['startup_lanes'], ALL)
        self.assertEqual(self.plan([])['startup_lanes'], ALL)
        for path in (
            'tests/e2e/utils/process_manager.py',
            'tests/e2e/test_message_policy_telemetry.py',
            'src/langbot/pkg/persistence/heartbeat.py',
            'src/langbot/pkg/plugin/connector.py',
            'src/langbot/pkg/message_policy/manager.py',
            'src/langbot/pkg/command/permissions.py',
            'uv.lock',
        ):
            with self.subTest(path=path):
                plan = self.plan([*unrelated, path])
                self.assertEqual(plan['startup_lanes'], ALL)

    def test_actual_diff_selects_exactly_one_receiver_path(self):
        classify = runpy.run_path(str(ROOT / '.github/actions/classify-test-changes/classify.py'))
        for path in (
            'src/langbot/pkg/command/permissions.py',
            'src/langbot/pkg/message_policy/manager.py',
            'src/langbot/pkg/telemetry/heartbeat.py',
            'src/langbot/pkg/platform/adapters/http_bot/adapter.py',
            'src/langbot/pkg/agent/runner/local.py',
            'src/langbot/pkg/api/http/service/monitoring.py',
            'src/langbot/pkg/plugin/connector.py',
        ):
            selected = classify['classify']([path])
            env = {key.upper(): json.dumps(key in selected) for key in classify['LANES']}
            env.update(GITHUB_EVENT_NAME='pull_request', CHANGED_PATHS=json.dumps([path]))
            with self.subTest(path=path), patch.dict(os.environ, env):
                plan = build_plan()
                self.assertTrue(plan['selection']['e2e'])
                self.assertEqual(plan['startup_lanes'], ALL if plan['full_e2e'] else ['telemetry', 'permissions'])

    def test_focused_browser_and_receiver_targets_can_coexist(self):
        self.assertEqual(focused_targets(['browser']), [BROWSER_CASE])
        self.assertEqual(focused_targets(ALL[2:]), ['tests/e2e/test_message_policy_telemetry.py'])
        self.assertEqual(focused_targets(['browser', *ALL[2:]]), [BROWSER_CASE, RECEIVER[:-2]])
        self.assertEqual(lane_for(RECEIVER + 'test_new', focused=True), 'telemetry')

    def test_browser_owns_build_public_journeys_and_log_gate(self):
        jobs = yaml.safe_load((ROOT / '.github/workflows/run-tests.yml').read_text())['jobs']
        job = jobs['e2e']
        self.assertFalse(job['strategy']['fail-fast'])
        self.assertIn('needs.plan.outputs.startup_lanes', job['strategy']['matrix']['lane'])
        self.assertIn('e2e', jobs['coverage']['needs'])
        for step in job['steps']:
            if step.get('working-directory') == 'web' or 'inputs.daily_public' in step.get('if', ''):
                self.assertIn("matrix.lane == 'browser'", step['if'])
        upload = next(s for s in job['steps'] if s.get('name') == 'Upload browser and startup results')
        self.assertIn('matrix.lane', upload['with']['name'])
        self.assertIn('startup-collection.json', upload['with']['path'])
        self.assertEqual(upload['with']['if-no-files-found'], 'error')
        check = next(s for s in jobs['coverage']['steps'] if 'tools.ci_startup verify' in s.get('run', ''))
        self.assertEqual(check['env']['STARTUP_LANES'], '${{ needs.plan.outputs.startup_lanes }}')
        self.assertEqual(check['if'], "needs.e2e.result == 'success'")
        self.assertEqual(job['needs'], 'plan')
        self.assertFalse(
            any('test_message_policy_telemetry.py' in step.get('run', '') for step in jobs['test']['steps'])
        )

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def receipts(self, lanes):
        # A new test, even in the telemetry module, stays mandatory on PRs.
        new = RECEIVER + 'test_new[one::two]'
        ids = sorted([BROWSER_CASE, *STARTUP_CASES, *RECEIVER_CASES, new])
        self.assertEqual(lane_for(new), 'startup')
        for lane in lanes:
            part = self.root / f'e2e-startup-results-{lane}'
            part.mkdir(exist_ok=True)
            (part / 'startup-collection.json').write_text(json.dumps(ids))
            report = ET.Element('testsuite')
            for nodeid in ids:
                if lane_for(nodeid) == lane:
                    path, _, method = nodeid.partition('.py::')
                    parts = method.split('::', 1) if method.startswith('Test') else [method]
                    classname = '.'.join([path.replace('/', '.'), *parts[:-1]])
                    ET.SubElement(report, 'testcase', classname=classname, name=parts[-1])
            ET.ElementTree(report).write(part / 'e2e-results.xml')

    def test_only_pr_can_defer_receiver_tests(self):
        self.receipts(FAST)
        verify(self.root, FAST, is_pr=True)
        with self.assertRaises(ValueError):
            verify(self.root, FAST, is_pr=False)
        with self.assertRaises(ValueError):
            verify(self.root, ALL, is_pr=True)
        self.receipts(ALL)
        verify(self.root, ALL, is_pr=False)
        with self.assertRaises(ValueError):
            verify(self.root, FAST, is_pr=True)

    def test_inconsistent_manifest_and_invalid_receipts_block_the_gate(self):
        part = self.root / 'e2e-startup-results-telemetry'
        for fault in ('drift', 'missing', 'duplicate', 'skipped', 'error', 'failure'):
            with self.subTest(fault=fault):
                self.receipts(ALL)
                report = ET.parse(part / 'e2e-results.xml')
                cases = report.findall('testcase')
                if fault == 'drift':
                    (part / 'startup-collection.json').write_text('[]')
                elif fault == 'missing':
                    report.getroot().remove(cases[-1])
                elif fault == 'duplicate':
                    cases[-1].attrib.update(cases[0].attrib)
                else:
                    ET.SubElement(cases[-1], fault)
                report.write(part / 'e2e-results.xml')
                with self.assertRaises(ValueError):
                    verify(self.root, ALL, is_pr=True)
