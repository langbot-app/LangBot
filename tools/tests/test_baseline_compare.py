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
            'cases': {name: {'requests': 100, 'p95_seconds': value} for name, value in cases.items()},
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

    def test_missing_gate_dir_is_incomplete_by_default_and_allowed_with_sections_gc(self):
        shutil.rmtree(self.before / 'gate')
        shutil.rmtree(self.after / 'gate')
        (self.before / 'core-cold-startup-memory.json').unlink()
        (self.after / 'core-cold-startup-memory.json').unlink()

        default_result = compare_baselines(self.before, self.after)
        self.assertEqual(default_result['status'], 'INCOMPLETE')
        self.assertFalse(default_result['passed'])
        self.assertIn('before: section mixload is missing (gate/)', default_result['missing'])
        self.assertIn('after: section mixload is missing (gate/)', default_result['missing'])
        self.assertIn('before: core-cold-startup-memory.json', default_result['missing'])
        self.assertIn('after: core-cold-startup-memory.json', default_result['missing'])

        gc_only = compare_baselines(self.before, self.after, sections=['gc'])
        self.assertEqual(gc_only['status'], 'PASS')
        self.assertTrue(gc_only['passed'])
        self.assertEqual(gc_only['sections'], ['gc'])

        completed = subprocess.run(
            [
                sys.executable,
                '-m',
                'tools.entrypoints.baseline_compare',
                str(self.before),
                str(self.after),
                '--sections',
                'gc',
                '--json',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(json.loads(completed.stdout)['status'], 'PASS')

        default_cli = subprocess.run(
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
        self.assertEqual(default_cli.returncode, 1)
        self.assertEqual(json.loads(default_cli.stdout)['status'], 'INCOMPLETE')

    def test_missing_cold_or_gc_section_is_incomplete_by_default(self):
        (self.before / 'core-cold-startup-memory.json').unlink()
        (self.after / 'core-cold-startup-memory.json').unlink()
        no_cold = compare_baselines(self.before, self.after)
        self.assertEqual(no_cold['status'], 'INCOMPLETE')
        self.assertIn('before: core-cold-startup-memory.json', no_cold['missing'])
        self.assertIn('after: core-cold-startup-memory.json', no_cold['missing'])

        mixload_gc = compare_baselines(self.before, self.after, sections='mixload,gc')
        self.assertEqual(mixload_gc['status'], 'PASS')

        (self.before / 'gc-baseline-core.json').unlink()
        (self.after / 'gc-baseline-core.json').unlink()
        no_gc = compare_baselines(self.before, self.after, sections='mixload,gc')
        self.assertEqual(no_gc['status'], 'INCOMPLETE')
        self.assertIn('before: gc-baseline-*.json', no_gc['missing'])
        self.assertIn('after: gc-baseline-*.json', no_gc['missing'])

        with self.assertRaises(BaselineError):
            compare_baselines(self.before, self.after, sections='unknown')

    def _build_nested_186_layout(self, target_root: Path, *, pss_mib: float, rss_mib: float, p95: float) -> Path:
        staging = self.root / f'staging-{target_root.name}'
        self._write(staging, delivery=0.95, p95=p95, throughput=10.0, rss=100, pss=50, scan=10.0)
        artifacts = target_root / 'artifacts'
        (artifacts / 'mixload-pressure').mkdir(parents=True, exist_ok=True)
        shutil.move(str(staging / 'gate'), str(artifacts / 'mixload-pressure' / 'gate'))
        (artifacts / 'core-cold-start').mkdir(parents=True, exist_ok=True)
        (artifacts / 'core-cold-start' / 'core-cold-startup-memory.json').write_text(
            json.dumps(
                {
                    'first_ready': {
                        'runtime': {'rss_mib': 55.0, 'pss_mib': 43.2},
                        'core': {'rss_mib': rss_mib - 1.0, 'pss_mib': pss_mib - 0.5},
                    },
                    'steady_state': {
                        'runtime': {'rss_mib': 55.4, 'pss_mib': 42.8},
                        'core': {'rss_mib': rss_mib, 'pss_mib': pss_mib},
                    },
                }
            )
        )
        shutil.move(str(staging / 'gc-baseline-core.json'), str(artifacts / 'gc-baseline-load-complete.json'))
        shutil.rmtree(staging)
        return artifacts

    def test_nested_186_root_and_artifacts_layouts_resolve_cleanly(self):
        before_root = self.root / 'golden-before'
        after_root = self.root / 'golden-after'
        before_artifacts = self._build_nested_186_layout(before_root, pss_mib=367.6, rss_mib=384.2, p95=1.0)
        after_artifacts = self._build_nested_186_layout(after_root, pss_mib=370.0, rss_mib=386.0, p95=1.02)

        from_roots = compare_baselines(before_root, after_root)
        self.assertEqual(from_roots['status'], 'PASS')
        self.assertAlmostEqual(from_roots['metrics']['cold/pss_bytes']['before'], 367.6 * 1024**2)
        self.assertAlmostEqual(from_roots['metrics']['cold/rss_bytes']['before'], 384.2 * 1024**2)

        from_artifacts = compare_baselines(before_artifacts, after_artifacts)
        self.assertEqual(from_artifacts['status'], 'PASS')
        self.assertAlmostEqual(from_artifacts['metrics']['cold/pss_bytes']['after'], 370.0 * 1024**2)

        # Removing nested mixload gate must still fail closed.
        shutil.rmtree(after_artifacts / 'mixload-pressure' / 'gate')
        missing_nested_gate = compare_baselines(before_root, after_root)
        self.assertEqual(missing_nested_gate['status'], 'INCOMPLETE')
        self.assertIn('after: section mixload is missing (gate/)', missing_nested_gate['missing'])

    def test_cold_memory_prefers_steady_state_core_over_larger_runtime_and_samples(self):
        before_cold = {
            'first_ready': {
                'runtime': {'rss_mib': 900.0, 'pss_mib': 850.0},
                'core': {'rss_mib': 300.0, 'pss_mib': 280.0},
            },
            'steady_state': {
                'runtime': {'rss_mib': 950.0, 'pss_mib': 910.0},
                'core': {'rss_mib': 384.2, 'pss_mib': 367.6},
            },
            'samples': [
                {'core': {'rss_mib': 999.0, 'pss_mib': 999.0}, 'runtime': {'rss_mib': 999.0, 'pss_mib': 999.0}},
            ],
            'unrelated_peak': {'rss_mib': 2048.0, 'pss_mib': 2048.0},
        }
        after_cold = {
            'first_ready': {
                'runtime': {'rss_mib': 900.0, 'pss_mib': 850.0},
                'core': {'rss_mib': 400.0, 'pss_mib': 380.0},
            },
            'steady_state': {
                'runtime': {'rss_mib': 950.0, 'pss_mib': 910.0},
                'core': {'rss_mib': 385.0, 'pss_mib': 368.0},
            },
        }
        (self.before / 'core-cold-startup-memory.json').write_text(json.dumps(before_cold))
        (self.after / 'core-cold-startup-memory.json').write_text(json.dumps(after_cold))

        result = compare_baselines(self.before, self.after)
        self.assertEqual(result['status'], 'PASS')
        self.assertAlmostEqual(result['metrics']['cold/pss_bytes']['before'], 367.6 * 1024**2)
        self.assertAlmostEqual(result['metrics']['cold/rss_bytes']['before'], 384.2 * 1024**2)
        self.assertAlmostEqual(result['metrics']['cold/pss_bytes']['after'], 368.0 * 1024**2)
        self.assertAlmostEqual(result['metrics']['cold/rss_bytes']['after'], 385.0 * 1024**2)

        # Fallback to first_ready.core when steady_state.core is absent.
        after_first_ready_only = {
            'first_ready': {
                'runtime': {'rss_mib': 900.0, 'pss_mib': 850.0},
                'core': {'rss_bytes': 402_000_000, 'pss_bytes': 385_000_000},
            },
            'steady_state': {'runtime': {'rss_mib': 999.0, 'pss_mib': 999.0}},
        }
        (self.after / 'core-cold-startup-memory.json').write_text(json.dumps(after_first_ready_only))
        fallback_result = compare_baselines(self.before, self.after)
        self.assertEqual(fallback_result['metrics']['cold/pss_bytes']['after'], 385_000_000)
        self.assertEqual(fallback_result['metrics']['cold/rss_bytes']['after'], 402_000_000)

        # Structured report without core must fail closed instead of reading runtime.
        runtime_only = {'steady_state': {'runtime': {'rss_mib': 950.0, 'pss_mib': 910.0}}}
        (self.after / 'core-cold-startup-memory.json').write_text(json.dumps(runtime_only))
        missing_core = compare_baselines(self.before, self.after)
        self.assertEqual(missing_core['status'], 'INCOMPLETE')
        self.assertEqual(missing_core['metrics']['cold/pss_bytes']['status'], 'MISSING')
        self.assertEqual(missing_core['metrics']['cold/rss_bytes']['status'], 'MISSING')

    def test_regressions_have_sided_prefixes_dedup_and_summarized_failures(self):
        group_ids = [f'qa-g{i:04d}' for i in range(7)]
        for directory in (self.before, self.after):
            phase_path = directory / 'gate' / 'suite' / 'warm' / 'summary.json'
            phase_data = json.loads(phase_path.read_text())
            phase_data.update(
                group_failures=group_ids,
                health_failures=2,
                observation_failures=1,
            )
            phase_path.write_text(json.dumps(phase_data))
            suite_path = directory / 'gate' / 'suite' / 'summary.json'
            suite_data = json.loads(suite_path.read_text())
            suite_data['phases'] = [phase_data]
            suite_path.write_text(json.dumps(suite_data))

        # Self-compare: identical failures on both sides must deduplicate into before/after entries.
        self_result = compare_baselines(self.before, self.after)
        self.assertEqual(self_result['status'], 'REGRESSION')
        regressions = self_result['regressions']
        self.assertEqual(len(regressions), len(set(regressions)))
        self.assertEqual(
            regressions,
            [
                'before/after: warm: group_failures (7): qa-g0000, qa-g0001, qa-g0002, qa-g0003, qa-g0004, ... (+2 more)',
                'before/after: warm: health_failures=2',
                'before/after: warm: observation_failures=1',
            ],
        )
        # Ensure bare numeric entries like "warm: 1" are never emitted.
        self.assertFalse(any(entry.endswith(': 1') or entry.endswith(': 2') for entry in regressions))

        # Single-sided failure must get explicit before: / after: prefixes.
        self._write(self.before, delivery=0.95, p95=1.0, throughput=10.0, rss=100, pss=50, scan=10.0)
        self._write(
            self.after,
            delivery=0.95,
            p95=1.0,
            throughput=10.0,
            rss=100,
            pss=50,
            scan=10.0,
            errors=['after-only-boom'],
        )
        after_only = compare_baselines(self.before, self.after)
        self.assertTrue(
            any(item.startswith('after: ') and 'after-only-boom' in item for item in after_only['regressions'])
        )
        self.assertFalse(any(item.startswith('before') for item in after_only['regressions']))

        before_only = compare_baselines(self.after, self.before)
        self.assertTrue(
            any(item.startswith('before: ') and 'after-only-boom' in item for item in before_only['regressions'])
        )
        self.assertFalse(any(item.startswith('after:') for item in before_only['regressions']))


if __name__ == '__main__':
    unittest.main()
