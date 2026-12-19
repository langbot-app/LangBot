"""Pin the manual and Daily real-clock soak contracts."""

import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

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
    def setUp(self):
        # Synthetic runs must never publish numbers to a real workflow.
        summary = patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': ''})
        summary.start()
        self.addCleanup(summary.stop)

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
            'requests': 60,
            'successful_requests': 60,
            'group_failures': [],
            'resources': {
                'errors': [],
                'incomplete': [],
                'targets': {
                    target: {metric: copy.deepcopy(metrics) for metric in ('rss_bytes', 'open_fds', 'threads')}
                    for target in ('core', 'runtime', 'box')
                },
            },
        }

    def _write_run(self, root, phase, *, omit=(), box_seconds=1.0, mode='observe'):
        folder = root / 'gate/suite'
        (folder / 'long-soak').mkdir(parents=True)
        (root / 'gate/gate.json').write_text(json.dumps({'passed': True}), encoding='utf-8')
        # 60 planned slots. Exactly 10 of them exercise the Box path.
        profile = {
            'phases': [
                {
                    'name': 'long-soak',
                    'duration_seconds': 3900,
                    'rps': 1 / 65,
                    'scenario_weights': [['chat', 3], ['box', 1], ['rag_chat', 1], ['media_chat', 1]],
                    'min_delivery_ratio': 0.9,
                }
            ],
            'performance_mode': mode,
            'thresholds': {'max_p95_seconds': {'box': 10}},
        }
        (folder / 'profile.json').write_text(json.dumps(profile))
        planned = ['chat', 'chat', 'chat', 'box', 'rag_chat', 'media_chat'] * 10
        rows = [
            {'offered_slot': n, 'case': case, 'status': 'ok', 'seconds': box_seconds if case == 'box' else 1}
            for n, case in enumerate(planned)
            if n not in omit
        ]
        (folder / 'long-soak/requests.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
        cases, slots = {}, {}
        for case, offered in [('box', 10), ('media_chat', 10), ('rag_chat', 10), ('chat', 30)]:
            time = box_seconds if case == 'box' else 1
            admitted = sum(r['case'] == case for r in rows)
            cases[case] = {'requests': admitted, 'status': {'ok': admitted}, 'p95_seconds': time, 'p99_seconds': time}
            slots[case] = {'offered': offered, 'admitted': admitted, 'not_admitted': offered - admitted}
        phase.update(
            slot_accounting=slots,
            cases=cases,
            planned_requests=60,
            performance_mode=mode,
            verified_runs=len(rows),
            ledger_closeout={'matched': True, 'expected_count': len(rows), 'actual_count': len(rows)},
        )
        if omit:
            phase.update(requests=len(rows), successful_requests=len(rows))
        (folder / 'summary.json').write_text(json.dumps({'passed': True, 'phases': [phase]}), encoding='utf-8')
        return folder

    def test_one_slow_family_cannot_hide_behind_the_overall_delivery_floor(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self._write_run(root, self._phase(), omit=(3, 9, 15, 21, 27, 33))
            metrics = {}
            errors = validate_long_soak_evidence(root, case_metrics=metrics)
            self.assertEqual(sum(case['admitted'] for case in metrics.values()), 54)
            self.assertEqual(metrics['box']['delivery_ratio'], 0.4)
            self.assertEqual(len(errors), 1)
            self.assertIn('box: delivery 4/10', errors[0])

    def test_exact_delivery_and_latency_limits_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self._write_run(root, self._phase(), omit=(3,), box_seconds=10, mode='gate')
            self.assertEqual(validate_long_soak_evidence(root), [])

    def test_latency_limit_only_blocks_gated_runs(self):
        for mode in ('gate', 'observe'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                self._write_run(root, self._phase(), box_seconds=11, mode=mode)
                metrics = {}
                errors = validate_long_soak_evidence(root, case_metrics=metrics)
                self.assertEqual(metrics['box']['p95_seconds'], 11)
                self.assertIsNone(metrics['media_chat']['p95_limit'])
                self.assertEqual(errors, ['box: P95 11s exceeds 10s'] if mode == 'gate' else [])

    def test_a_green_summary_cannot_mask_bad_receipts(self):
        for fault, expected in [
            ('tail', 'P95/P99'),
            ('failed', 'failed request'),
            ('duplicate', 'request slot'),
            ('missing', 'offered totals'),
        ]:
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                target = self._write_run(root, self._phase()) / 'long-soak/requests.jsonl'
                rows = [json.loads(line) for line in target.read_text().splitlines()]
                if fault == 'tail':
                    rows[3]['seconds'] = 12
                elif fault == 'failed':
                    rows[3]['status'] = 'failed'
                elif fault == 'duplicate':
                    rows[3] = rows[9]
                else:
                    rows.pop()
                target.write_text(''.join(json.dumps(row) + '\n' for row in rows))
                self.assertTrue(any(expected in e for e in validate_long_soak_evidence(root)))

    def test_resource_growth_is_compared_even_with_empty_error_lists(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            phase = self._phase()
            phase['resources']['targets']['box']['open_fds'].update(cooldown_median=3, growth=2)
            self._write_run(root, phase)
            self.assertTrue(any('box/open_fds growth exceeds' in e for e in validate_long_soak_evidence(root)))

    def test_failure_is_admitted_but_excluded_from_successful_response_latency(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = self._write_run(root, self._phase()) / 'long-soak/requests.jsonl'
            rows = [json.loads(line) for line in target.read_text().splitlines()]
            rows[3].update(status='unknown', seconds=90)
            target.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            metrics = {}
            errors = validate_long_soak_evidence(root, case_metrics=metrics)
            self.assertTrue(any('unknown outcomes' in e for e in errors))
            self.assertEqual(metrics['box']['successful'], 9)
            self.assertEqual(metrics['box']['admitted'], 10)
            self.assertEqual(metrics['box']['p95_seconds'], 1)

    def test_verified_count_and_per_case_status_cannot_contradict_success(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = self._write_run(root, self._phase()) / 'summary.json'
            data = json.loads(target.read_text())
            phase = data['phases'][0]
            phase['ledger_closeout']['actual_count'] -= 1
            phase['cases']['box']['status'] = {'ok': 9, 'failed': 1}
            target.write_text(json.dumps(data))
            errors = validate_long_soak_evidence(root)
            self.assertTrue(any('ledger closeout' in e for e in errors))
            self.assertTrue(any('box: request status' in e for e in errors))

    def test_observation_and_unconfigured_tail_are_visible_in_step_summary(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self._write_run(root, self._phase(), box_seconds=11)
            report = root / 'step-summary.md'
            os.environ['GITHUB_STEP_SUMMARY'] = str(report)
            self.assertEqual(main(['--run', str(root)]), 0)
            self.assertIn('observe (10s) exceeded', report.read_text())
            self.assertIn('No limit', report.read_text())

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
