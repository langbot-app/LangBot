"""Deterministic checks for the golden baseline comparison tool."""

import json
import tempfile
import unittest
from pathlib import Path

from tools.entrypoints.baseline_compare import BaselineError, compare_baselines, render_markdown


class BaselineCompareTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.before = self.root / 'before'
        self.after = self.root / 'after'
        self._write(self.before, delivery=0.95, p95=1.0, throughput=10.0, rss=100, pss=50, scan=10.0)
        self._write(self.after, delivery=0.94, p95=1.05, throughput=10.5, rss=105, pss=52, scan=11.0)

    @staticmethod
    def _write(directory, *, delivery, p95, throughput, rss, pss, scan, errors=None):
        gate = directory / 'gate'
        gate.mkdir(parents=True, exist_ok=True)
        (gate / 'mixed.json').write_text(
            json.dumps(
                {
                    'passed': not errors,
                    'outcome': 'FAIL' if errors else 'PASS',
                    'errors': errors or [],
                    'delivery_ratio': delivery,
                    'achieved_rps': throughput,
                    'p95_seconds': p95,
                    'ledger_closeout': {'matched': True},
                }
            )
        )
        (gate / 'gate.json').write_text(json.dumps({'passed': not errors}))
        (gate / 'run-manifest.json').write_text(json.dumps({'completeness': 'complete'}))
        (gate / 'resources.jsonl').write_text(
            json.dumps({'processes': {'core': {'rss_bytes': rss, 'cpu_seconds': 2.0}}}) + '\n'
        )
        (directory / 'core-cold-startup-memory.json').write_text(json.dumps({'pss_bytes': pss, 'rss_bytes': rss}))
        gc_report = {
            'platform': {'python': '3.11'},
            'preload': {'profile': 'core', 'loaded': [], 'failed': []},
            'objects': {'tracked': 1, 'top_types': {}, 'top_function_modules': {}},
            'scan': {'median_ms': scan},
            'frozen_scan': {'median_ms': 1.0},
            'attribution': {'scan_share_pct': 90.0},
        }
        (directory / 'gc-baseline-core.json').write_text(json.dumps(gc_report))

    def test_healthy_comparison_passes_and_renders_markdown(self):
        result = compare_baselines(self.before, self.after)

        self.assertEqual(result['status'], 'PASS')
        self.assertTrue(result['passed'])
        self.assertEqual(result['metrics']['p95_seconds']['status'], 'OK')
        self.assertIn('Baseline comparison: **PASS**', render_markdown(result))

    def test_business_error_is_a_regression(self):
        self._write(self.after, delivery=0.95, p95=1.0, throughput=10.0, rss=100, pss=50, scan=10.0, errors=['boom'])

        result = compare_baselines(self.before, self.after)

        self.assertEqual(result['status'], 'REGRESSION')
        self.assertIn('unexempted errors present', result['regressions'])

    def test_performance_and_memory_limits_are_enforced(self):
        self._write(self.after, delivery=0.95, p95=1.2, throughput=8.0, rss=120, pss=60, scan=12.0)

        result = compare_baselines(self.before, self.after)

        self.assertEqual(result['status'], 'REGRESSION')
        self.assertTrue(any('p95_seconds' in item for item in result['regressions']))
        self.assertTrue(any('throughput' in item for item in result['regressions']))
        self.assertTrue(any('cold_pss_bytes' in item for item in result['regressions']))

    def test_missing_artifact_is_incomplete_and_explicit(self):
        (self.after / 'gate' / 'resources.jsonl').unlink()

        result = compare_baselines(self.before, self.after)

        self.assertEqual(result['status'], 'INCOMPLETE')
        self.assertIn('after: gate/resources.jsonl', result['missing'])
        self.assertIn('MISSING', render_markdown(result))

    def test_malformed_json_raises_a_clear_error(self):
        (self.after / 'gate' / 'mixed.json').write_text('{')

        with self.assertRaises(BaselineError):
            compare_baselines(self.before, self.after)

    def test_optional_memory_and_gc_groups_can_be_absent_from_both_runs(self):
        for directory in (self.before, self.after):
            (directory / 'core-cold-startup-memory.json').unlink()
            (directory / 'gc-baseline-core.json').unlink()

        result = compare_baselines(self.before, self.after)

        self.assertEqual(result['status'], 'PASS')


if __name__ == '__main__':
    unittest.main()
