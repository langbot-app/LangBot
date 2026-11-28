"""Deterministic tests for the golden baseline comparison tool."""

import json
import shutil
import subprocess
import sys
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
    def _write(
        directory,
        *,
        delivery,
        p95,
        throughput,
        rss,
        pss,
        scan,
        errors=None,
        phase_name='warm',
        cases=None,
        ledger=True,
        completeness='complete',
    ):
        if directory.exists():
            shutil.rmtree(directory)
        gate = directory / 'gate'
        suite = gate / 'suite'
        phase = suite / phase_name
        phase.mkdir(parents=True, exist_ok=True)
        cases = cases or {'chat': p95}
        phase_summary = {
            'name': phase_name,
            'requests': 100,
            'successful_requests': 100,
            'delivery_ratio': delivery,
            'achieved_rps': throughput,
            'ledger_closeout': {'matched': ledger},
            'status': {'ok': 100},
            'cases': {
                name: {'requests': 100, 'p95_seconds': value} for name, value in cases.items()
            },
        }
        (phase / 'summary.json').write_text(json.dumps(phase_summary))
        (suite / 'summary.json').write_text(
            json.dumps({'passed': not errors, 'outcome': 'FAIL' if errors else 'PASS', 'phases': [phase_summary]})
        )
        (gate / 'mixed.json').write_text(
            json.dumps({'passed': not errors, 'outcome': 'FAIL' if errors else 'PASS', 'errors': errors or []})
        )
        (gate / 'gate.json').write_text(json.dumps({'passed': not errors}))
        (gate / 'run-manifest.json').write_text(json.dumps({'completeness': completeness}))
        (gate / 'resources.jsonl').write_text(
            '\n'.join(
                [
                    json.dumps(
                        {
                            'targets': {
                                'core': {'rss_bytes': rss, 'cpu_seconds': 2.0},
                                'runtime': {'rss_bytes': rss / 2, 'cpu_seconds': 1.0},
                            }
                        }
                    ),
                    '',
                ]
            )
        )
        (directory / 'core-cold-startup-memory.json').write_text(json.dumps({'pss_kb': pss, 'rss_kb': rss}))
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
        self.assertEqual(result['metrics']['phase/warm/case/chat/p95_seconds']['status'], 'OK')
        self.assertIn('Baseline comparison: **PASS**', render_markdown(result))

    def test_business_error_is_a_regression(self):
        self._write(
            self.after,
            delivery=0.95,
            p95=1.0,
            throughput=10.0,
            rss=100,
            pss=50,
            scan=10.0,
            errors=[{'kind': 'boom'}],
        )

        result = compare_baselines(self.before, self.after)

        self.assertEqual(result['status'], 'REGRESSION')
        self.assertTrue(any('boom' in item for item in result['regressions']))

    def test_performance_and_memory_limits_are_enforced(self):
        self._write(self.after, delivery=0.95, p95=1.2, throughput=8.0, rss=120, pss=60, scan=12.0)

        result = compare_baselines(self.before, self.after)

        self.assertEqual(result['status'], 'REGRESSION')
        self.assertTrue(any('p95_seconds' in item for item in result['regressions']))
        self.assertTrue(any('achieved_rps' in item for item in result['regressions']))
        self.assertTrue(any('cold/pss_bytes' in item for item in result['regressions']))
        self.assertTrue(any('peak_rss_bytes' in item for item in result['regressions']))
        self.assertTrue(any('scan increased' in item for item in result['regressions']))

    def test_second_phase_and_case_are_aligned_independently(self):
        self._write(
            self.before,
            delivery=0.95,
            p95=1.0,
            throughput=10.0,
            rss=100,
            pss=50,
            scan=10.0,
            phase_name='cold',
            cases={'chat': 1.0, 'box': 1.0},
        )
        self._write(
            self.after,
            delivery=0.95,
            p95=1.0,
            throughput=10.0,
            rss=100,
            pss=50,
            scan=10.0,
            phase_name='cold',
            cases={'chat': 1.0, 'box': 1.3},
        )
        result = compare_baselines(self.before, self.after)
        self.assertEqual(result['status'], 'REGRESSION')
        self.assertTrue(any('phase/cold/case/box/p95_seconds' in item for item in result['regressions']))

    def test_business_counters_and_ledger_are_fail_closed(self):
        self._write(
            self.after,
            delivery=0.95,
            p95=1.0,
            throughput=10.0,
            rss=100,
            pss=50,
            scan=10.0,
            ledger=False,
            completeness='incomplete',
        )
        phase = self.after / 'gate/suite/warm/summary.json'
        data = json.loads(phase.read_text())
        data.update(requests=10, successful_requests=9)
        phase.write_text(json.dumps(data))

        result = compare_baselines(self.before, self.after)

        self.assertEqual(result['status'], 'REGRESSION')
        self.assertTrue(any('ledger_closeout' in item for item in result['regressions']))
        self.assertTrue(any('requests != successful_requests' in item for item in result['regressions']))
        self.assertTrue(any('completeness' in item for item in result['regressions']))

    def test_missing_artifact_is_incomplete_and_explicit(self):
        (self.after / 'gate' / 'resources.jsonl').unlink()

        result = compare_baselines(self.before, self.after)

        self.assertEqual(result['status'], 'INCOMPLETE')
        self.assertIn('after: gate/resources.jsonl', result['missing'])
        self.assertIn('MISSING', render_markdown(result))

    def test_empty_directories_are_incomplete(self):
        before, after = self.root / 'empty-before', self.root / 'empty-after'
        before.mkdir()
        after.mkdir()
        result = compare_baselines(before, after)
        self.assertEqual(result['status'], 'INCOMPLETE')
        self.assertIn('no comparable baseline artifacts found', result['missing'])

    def test_zero_latency_and_throughput_are_not_ok(self):
        self._write(self.after, delivery=0.95, p95=0, throughput=0, rss=0, pss=50, scan=10.0)
        result = compare_baselines(self.before, self.after)
        self.assertEqual(result['status'], 'INCOMPLETE')
        self.assertNotEqual(result['metrics']['phase/warm/achieved_rps']['status'], 'OK')

    def test_gc_context_warning_is_incomplete(self):
        report = json.loads((self.after / 'gc-baseline-core.json').read_text())
        report['preload']['profile'] = 'other'
        (self.after / 'gc-baseline-core.json').write_text(json.dumps(report))
        result = compare_baselines(self.before, self.after)
        self.assertEqual(result['status'], 'INCOMPLETE')
        self.assertTrue(result['warnings'])
        self.assertIn('WARNING:', render_markdown(result))

    def test_malformed_json_raises_a_clear_error(self):
        (self.after / 'gate' / 'mixed.json').write_text('{')
        with self.assertRaises(BaselineError):
            compare_baselines(self.before, self.after)

    def test_cli_json_has_newline_and_nonzero_regression_exit(self):
        self._write(self.after, delivery=0.95, p95=1.2, throughput=10.0, rss=100, pss=50, scan=10.0)
        completed = subprocess.run(
            [
                sys.executable,
                '-m',
                'tools.entrypoints.baseline_compare',
                str(self.before),
                str(self.after),
                '--json',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertTrue(completed.stdout.endswith('\n'))
        self.assertEqual(json.loads(completed.stdout)['status'], 'REGRESSION')


if __name__ == '__main__':
    unittest.main()
