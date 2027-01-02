"""Unit tests for the reproducible test-asset and JUnit inventory CLI."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools.test_inventory import format_markdown, scan_repository, summarize_junit


class TestInventoryTests(unittest.TestCase):
    def test_scan_repository_reports_python_and_web_metrics(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            py_dir = root / 'tests' / 'unit_tests' / 'sample'
            py_dir.mkdir(parents=True)
            (py_dir / 'test_sample.py').write_text(
                'import time\n'
                'import pytest\n\n'
                '@pytest.mark.parametrize("v", [1, 2])\n'
                'def test_alpha(v):\n'
                '    time.sleep(0.5)\n'
                '    obj = type("O", (), {"_secret": v})()\n'
                '    assert obj._secret == v\n',
                encoding='utf-8',
            )
            web_dir = root / 'web' / 'tests' / 'e2e'
            web_dir.mkdir(parents=True)
            (web_dir / 'sample.spec.ts').write_text(
                'test("renders", async () => { await page.waitForTimeout(100); });\n',
                encoding='utf-8',
            )

            report = scan_repository(root)
            unit = report['areas']['Core/Unit']
            self.assertEqual(unit['test_files'], 1)
            self.assertEqual(unit['static_test_funcs'], 1)
            self.assertEqual(unit['parametrize_decorators'], 1)
            self.assertEqual(unit['sleeps_total'], 1)
            self.assertEqual(unit['sleeps_ge_0_5s'], 1)
            self.assertEqual(unit['private_attr_refs'], 1)

            web = report['areas']['WebUI/PlaywrightE2E']
            self.assertEqual(web['test_files'], 1)
            self.assertEqual(web['static_test_funcs'], 1)
            self.assertEqual(web['sleeps_total'], 1)
            self.assertIn('| Core/Unit |', format_markdown(report))

    def test_summarize_junit_computes_buckets_and_top_classes(self):
        with TemporaryDirectory() as directory:
            xml = Path(directory) / 'results.xml'
            xml.write_text(
                '<testsuite name="pytest" tests="3">'
                '<testcase classname="pkg.test_fast" name="test_a" time="0.02"/>'
                '<testcase classname="pkg.test_slow" name="test_b" time="2.50"/>'
                '<testcase classname="pkg.test_skip" name="test_c" time="0.00"><skipped/></testcase>'
                '</testsuite>',
                encoding='utf-8',
            )
            summary = summarize_junit([xml])[str(xml)]
            self.assertEqual(summary['total_cases'], 3)
            self.assertEqual(summary['skipped'], 1)
            self.assertEqual(summary['buckets']['lt_100ms'], 2)
            self.assertEqual(summary['buckets']['1s_to_10s'], 1)
            self.assertEqual(summary['top10_classes'][0]['classname'], 'pkg.test_slow')


if __name__ == '__main__':
    unittest.main()
