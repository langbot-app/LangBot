"""Pin the opt-in long real-clock soak workflow contract."""

from pathlib import Path
import unittest

import yaml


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

    def test_workflow_is_opt_in_and_has_a_long_timeout(self):
        self.assertEqual(set(self.triggers), {'workflow_dispatch'})
        self.assertEqual(self.job['timeout-minutes'], 150)
        self.assertNotIn('pull_request', self.triggers)
        self.assertNotIn('push', self.triggers)

    def test_dispatch_inputs_require_a_real_clock_window_and_select_backend(self):
        inputs = self.dispatch['inputs']
        self.assertEqual(inputs['duration_minutes']['default'], '70')
        self.assertIn('65', self.steps['Prepare long-soak profile']['run'])
        self.assertEqual(inputs['backend']['type'], 'choice')
        self.assertEqual(inputs['backend']['options'], ['sqlite', 'postgres'])
        self.assertEqual(inputs['backend']['default'], 'sqlite')
        self.assertEqual(inputs['workload']['default'], 'mixed')
        self.assertEqual(inputs['mixload_profile']['default'], 'tools/profiles/mixload-soak-4h.json')

    def test_postgres_service_and_database_route_are_explicit(self):
        service = self.job['services']['postgres']
        self.assertEqual(service['image'], 'pgvector/pgvector:pg16')
        run = self.steps['Run long real-clock soak']['run']
        self.assertIn('--database-url "$DATABASE_URL"', run)
        self.assertIn('--mixload-profile .qa/long-soak/mixload-profile.json', run)
        self.assertIn('--thread-drift-allowance 16', run)
        self.assertIn('BACKEND', self.job['env'])

    def test_health_resource_and_strict_log_gates_are_mandatory(self):
        assertion = self.steps['Assert long-soak health and resource evidence']
        self.assertEqual(assertion['if'], 'always()')
        for metric in ('rss_bytes', 'open_fds', 'threads'):
            self.assertIn(metric, assertion['run'])
        scan = self.steps['Scan service logs strictly']
        self.assertEqual(scan['if'], 'always()')
        self.assertIn('tools.entrypoints.log_scan', scan['run'])
        self.assertIn('tools/log_scan_allowlist.yaml', scan['run'])
        self.assertNotIn('tools/log_scan_fault_allowlist.yaml', scan['run'])
        self.assertNotIn('baseline_compare.py', '\n'.join(step.get('run', '') for step in self.steps.values()))

    def test_evidence_is_retained_for_thirty_days_and_reported(self):
        artifact = self.steps['Preserve long-soak evidence']
        self.assertEqual(artifact['if'], 'always()')
        self.assertEqual(artifact['with']['retention-days'], 30)
        self.assertIn('GITHUB_STEP_SUMMARY', self.steps['Publish long-soak report']['run'])


if __name__ == '__main__':
    unittest.main()
