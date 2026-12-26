"""Tests for the standalone isolated AST mutation audit tool."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.capabilities.mutation import _pytest_status, generate_mutants, run_mutation_audit
from tools.runners.mutation_audit import main


SAMPLE_MODULE = """def classify_score(score: int, strict: bool = False) -> str:
    if score < 0:
        return "invalid"
    if strict and score == 10:
        return "perfect"
    return "ok"
"""

SAMPLE_TESTS = """import unittest
from pkg.sample import classify_score


class SampleTest(unittest.TestCase):
    def test_negative_is_invalid(self):
        self.assertEqual(classify_score(-1), "invalid")

    def test_zero_is_ok(self):
        self.assertEqual(classify_score(0), "ok")
"""


class MutationAuditTests(unittest.TestCase):
    def _make_mini_repo(self, root: Path, *, test_source: str = SAMPLE_TESTS) -> tuple[Path, Path]:
        pkg = root / 'pkg'
        pkg.mkdir()
        (pkg / '__init__.py').write_text('', encoding='utf-8')
        target = pkg / 'sample.py'
        target.write_text(SAMPLE_MODULE, encoding='utf-8')
        tests_dir = root / 'tests'
        tests_dir.mkdir()
        test_file = tests_dir / 'test_sample.py'
        test_file.write_text(test_source, encoding='utf-8')
        return target, test_file

    def test_generate_mutants_deduplicates_and_respects_operators(self):
        mutants = generate_mutants(SAMPLE_MODULE, operators={'cmp', 'bool'})
        self.assertTrue(mutants)
        self.assertTrue(all(m.operator.startswith(('cmp:', 'bool:')) for m in mutants))
        self.assertEqual(len({m.source for m in mutants}), len(mutants))
        with self.assertRaises(ValueError):
            generate_mutants(SAMPLE_MODULE, operators={'unknown_op'})

    def test_audit_detects_killed_and_survived_without_touching_checkout(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target, _ = self._make_mini_repo(root)
            original = target.read_text(encoding='utf-8')
            out = root / 'out'
            report = run_mutation_audit(
                root,
                Path('pkg/sample.py'),
                'python -m unittest discover -s tests -p test_*.py -q',
                operators={'cmp', 'bool'},
                workers=2,
                timeout_seconds=10,
                output_dir=out,
                python_executable=sys.executable,
            )
            self.assertEqual(target.read_text(encoding='utf-8'), original)
            self.assertEqual(report['baseline']['status'], 'PASSED')
            self.assertGreater(report['summary'].get('KILLED', 0), 0)
            self.assertGreater(report['summary'].get('SURVIVED', 0), 0)
            self.assertTrue((out / 'mutation-report.json').is_file())
            self.assertTrue((out / 'mutation-report.md').is_file())

    def test_audit_fails_fast_when_baseline_is_red(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_mini_repo(
                root,
                test_source='import unittest\nclass Bad(unittest.TestCase):\n    def test_fail(self): self.fail("boom")\n',
            )
            with self.assertRaisesRegex(RuntimeError, 'Baseline test command failed'):
                run_mutation_audit(
                    root,
                    Path('pkg/sample.py'),
                    'python -m unittest discover -s tests -p test_*.py -q',
                    operators={'cmp'},
                    workers=1,
                    python_executable=sys.executable,
                )

    def test_never_claim_full_detection_when_requested_ids_are_missing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target, _ = self._make_mini_repo(root)
            for ids in (set(), {'M001', 'S07'}, {'M999'}):
                with self.subTest(ids), self.assertRaises(ValueError):
                    run_mutation_audit(root, target, 'pytest', only_ids=ids, dry_run=True)

    def test_pytest_requires_evidence_even_on_zero_or_one_exit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / 'impl.py'

            def status(code, outcome, **kwargs):
                data = dict(
                    modules=['impl'], tests=['case'], executed=['case'], sha256='ok', source=str(target), incomplete=[]
                )
                (root / 'loaded.json').write_text(json.dumps({**data, **kwargs}))
                (root / 'pytest.xml').write_text(f'<testsuite><testcase name="case">{outcome}</testcase></testsuite>')
                return _pytest_status(root, target, 'ok', code)

            failed = '<failure message="AssertionError: missing result"/>'
            self.assertEqual(status(0, ''), 'SURVIVED')
            self.assertEqual(status(1, failed), 'KILLED')
            self.assertEqual(status(1, '<failure message="KeyError"/>'), 'TEST_FAILURE')
            for outcome in ('<error/>', '<skipped/>', ''):
                self.assertEqual(status(1, outcome), 'INCOMPLETE')
            for bad in (dict(modules=[]), dict(sha256='original'), dict(executed=[]), dict(incomplete=['case'])):
                self.assertEqual(status(1, failed, **bad), 'INCOMPLETE')
            self.assertEqual(status(0, '', tests=['case', 'missing']), 'INCOMPLETE')

    def test_cli_dry_run_only_and_repeat(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_mini_repo(root)
            out = root / 'report'
            rc = main(
                [
                    '--repo-root',
                    str(root),
                    '--target',
                    'pkg/sample.py',
                    '--test-cmd',
                    'python -m unittest discover -s tests -p test_*.py -q',
                    '--operators',
                    'cmp',
                    '--dry-run',
                    '--output',
                    str(out),
                ]
            )
            self.assertEqual(rc, 0)
            dry = json.loads((out / 'mutation-report.json').read_text(encoding='utf-8'))
            self.assertTrue(dry['dry_run'])
            self.assertEqual(dry['total_executed'], 0)
            first_id = dry['mutants'][0]['id']

            proc = subprocess.run(
                [
                    sys.executable,
                    '-m',
                    'tools.runners.mutation_audit',
                    '--repo-root',
                    str(root),
                    '--target',
                    'pkg/sample.py',
                    '--test-cmd',
                    'python -m unittest discover -s tests -p test_*.py -q',
                    '--operators',
                    'cmp',
                    '--only',
                    first_id,
                    '--repeat',
                    '2',
                    '--workers',
                    '1',
                    '--json',
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            rerun = json.loads(proc.stdout)
            self.assertEqual(rerun['total_executed'], 1)
            self.assertEqual(len(rerun['mutants'][0]['runs']), 2)


if __name__ == '__main__':
    unittest.main()
