"""Pin the manual and Daily real-clock soak contracts."""

import copy
import json
from pathlib import Path
import tempfile
import unittest

import yaml

from tools.runners.long_soak import main
from tools.runners.long_soak_engine import validate_long_soak_evidence

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / '.github/workflows/long-soak.yml'


class LongSoakWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(WORKFLOW.read_text(encoding='utf-8'))
        cls.triggers = cls.workflow.get(True, cls.workflow.get('on', {}))
        cls.dispatch = cls.triggers['workflow_dispatch']
        cls.job = cls.workflow['jobs']['soak']
        cls.steps = {step.get('name'): step for step in cls.job['steps']}

    def test_workflow_allows_daily_and_manual_runs_only(self):
        self.assertEqual(set(self.triggers), {'workflow_dispatch', 'workflow_call'})
        defaults = {k: v['default'] for k, v in self.dispatch['inputs'].items()}
        self.assertEqual({k: v['default'] for k, v in self.triggers['workflow_call']['inputs'].items()}, defaults)
        self.assertEqual(self.job['timeout-minutes'], 150)
        self.assertNotIn('pull_request', self.triggers)
        self.assertNotIn('push', self.triggers)

    def test_dispatch_inputs_require_a_real_clock_window_and_select_backend(self):
        inputs = self.dispatch['inputs']
        self.assertEqual(inputs['duration_minutes']['default'], '70')
        prepare = self.steps['Prepare long-soak profile']['run']
        self.assertIn('10#$DURATION_MINUTES', prepare)
        self.assertIn('between 65 and 120', prepare)
        self.assertEqual(inputs['backend']['type'], 'choice')
        self.assertEqual(inputs['backend']['options'], ['sqlite', 'postgres'])
        self.assertEqual(inputs['backend']['default'], 'sqlite')
        self.assertEqual(inputs['workload']['default'], 'mixed')
        self.assertEqual(inputs['mixload_profile']['default'], 'tools/profiles/mixload-soak-4h.json')

    def test_postgres_service_and_database_route_are_explicit(self):
        service = self.job['services']['postgres']
        self.assertEqual(service['image'], "${{ inputs.backend == 'postgres' && 'pgvector/pgvector:pg16' || '' }}")
        run = self.steps['Run long real-clock soak']['run']
        self.assertIn('--database-url "$DATABASE_URL"', run)
        self.assertIn('--mixload-profile .qa/long-soak/mixload-profile.json', run)
        self.assertIn('--thread-drift-allowance 16', run)
        self.assertIn('--budget-seconds "$budget_seconds"', run)
        self.assertIn('BACKEND', self.job['env'])
        self.assertIn('docker pull python:3.12-alpine', self.steps['Prepare sandbox image']['run'])

    def test_health_resource_and_strict_log_gates_are_mandatory(self):
        assertion = self.steps['Assert long-soak health and resource evidence']
        self.assertEqual(assertion['if'], 'always()')
        self.assertIn('tools.runners.long_soak', assertion['run'])
        scan = self.steps['Scan service logs strictly']
        self.assertEqual(scan['if'], 'always()')
        self.assertIn('tools.runners.log_scan', scan['run'])
        self.assertIn('tools/log_scan_allowlist.yaml', scan['run'])
        self.assertNotIn('tools/log_scan_fault_allowlist.yaml', scan['run'])
        self.assertNotIn('baseline_compare.py', '\n'.join(step.get('run', '') for step in self.steps.values()))

    def test_evidence_is_retained_for_thirty_days_and_reported(self):
        artifact = self.steps['Preserve long-soak evidence']
        self.assertEqual(artifact['if'], 'always()')
        self.assertEqual(artifact['with']['retention-days'], 30)
        paths = artifact['with']['path']
        self.assertIn('.qa/long-soak/run/gate/mixed.json', paths)
        self.assertIn('.qa/long-soak/run/gate/suite/*.log', paths)
        self.assertIn('.qa/long-soak/run/cleanup-errors.json', paths)
        self.assertIn('GITHUB_STEP_SUMMARY', self.steps['Publish long-soak report']['run'])


class LongSoakEvidenceTests(unittest.TestCase):
    def _phase(self):
        metrics = {'baseline_median': 1, 'cooldown_median': 1, 'growth': 0, 'allowance': 1}
        return {
            'name': 'long-soak',
            'duration_requested_seconds': 3900,
            'load_elapsed_seconds': 3901,
            'health_samples': 5,
            'health_failures': 0,
            'observation_failures': 0,
            'sampling_errors': [],
            'requests': 10,
            'successful_requests': 10,
            'group_failures': [],
            'ledger_closeout': {'matched': True},
            'resources': {
                'errors': [],
                'incomplete': [],
                'targets': {
                    target: {metric: copy.deepcopy(metrics) for metric in ('rss_bytes', 'open_fds', 'threads')}
                    for target in ('core', 'runtime', 'box')
                },
            },
        }

    def _write_run(self, root, phase):
        (root / 'gate/suite').mkdir(parents=True)
        (root / 'gate/gate.json').write_text(json.dumps({'passed': True}), encoding='utf-8')
        (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True, 'phases': [phase]}), encoding='utf-8')

    def test_assertion_script_accepts_the_real_suite_schema(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self._write_run(root, self._phase())
            self.assertEqual(validate_long_soak_evidence(root), [])
            self.assertEqual(main(['--run', str(root)]), 0)

    def test_requested_duration_cannot_substitute_for_real_elapsed_time(self):
        with tempfile.TemporaryDirectory() as folder:
            for seconds in (None, 3899, float('nan'), float('inf'), '3900'):
                with self.subTest(seconds=seconds):
                    root = Path(folder) / str(seconds)
                    phase = self._phase() | {'load_elapsed_seconds': seconds}
                    self._write_run(root, phase)
                    self.assertTrue(any('load_elapsed_seconds' in e for e in validate_long_soak_evidence(root)))

    def test_assertion_script_rejects_missing_phase_resources(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            phase = self._phase()
            del phase['resources']['targets']['core']['rss_bytes']
            self._write_run(root, phase)
            errors = validate_long_soak_evidence(root)
            self.assertTrue(any('core/rss_bytes' in error for error in errors))
            self.assertEqual(main(['--run', str(root)]), 1)

    def test_assertion_script_rejects_short_or_empty_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            phase = self._phase()
            phase['duration_requested_seconds'] = 60
            self._write_run(root, phase)
            errors = validate_long_soak_evidence(root)
            self.assertTrue(any('duration_requested_seconds' in error for error in errors))

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'gate/suite').mkdir(parents=True)
            (root / 'gate/gate.json').write_text(json.dumps({'passed': True}), encoding='utf-8')
            (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True, 'phases': []}), encoding='utf-8')
            self.assertTrue(validate_long_soak_evidence(root))


if __name__ == '__main__':
    unittest.main()
