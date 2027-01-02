"""Exercise the shrink-only cross-test import hygiene gate."""

from contextlib import redirect_stderr
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from check_test_hygiene import main, scan_cross_test_imports, write_baseline


class TestHygieneGateTests(unittest.TestCase):
    def test_repository_passes_strict_baseline(self):
        self.assertEqual(main(['--strict-baseline']), 0)

    def test_rejects_new_absolute_and_relative_cross_test_imports(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / 'tests' / 'unit_tests' / 'demo'
            base.mkdir(parents=True)
            (base / 'test_alpha.py').write_text('HELPER = 1\n', encoding='utf-8')
            (base / 'test_beta.py').write_text(
                'from tests.unit_tests.demo.test_alpha import HELPER\n'
                'from .test_alpha import HELPER as H2\n'
                'from aiohttp.test_utils import make_mocked_request\n',
                encoding='utf-8',
            )
            baseline_file = root / 'baseline.json'
            write_baseline(baseline_file, {})

            err = io.StringIO()
            with redirect_stderr(err):
                code = main(['--strict-baseline'], root=root, baseline_path=baseline_file)
            self.assertEqual(code, 1)
            output = err.getvalue()
            self.assertIn('tests/unit_tests/demo/test_alpha', output.replace('.', '/'))
            self.assertNotIn('aiohttp', output)

    def test_allows_non_test_helper_modules_and_rejects_stale_baseline(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / 'tests' / 'unit_tests' / 'demo'
            base.mkdir(parents=True)
            (base / 'helpers.py').write_text('HELPER = 1\n', encoding='utf-8')
            (base / 'test_beta.py').write_text(
                'from tests.unit_tests.demo.helpers import HELPER\n',
                encoding='utf-8',
            )
            baseline_file = root / 'baseline.json'
            write_baseline(baseline_file, {'tests/unit_tests/demo/test_beta.py': ['tests.unit_tests.demo.test_old']})

            # Non-strict allows shrinking without updating baseline; strict requires pruning stale entries.
            self.assertEqual(main([], root=root, baseline_path=baseline_file), 0)
            err = io.StringIO()
            with redirect_stderr(err):
                code = main(['--strict-baseline'], root=root, baseline_path=baseline_file)
            self.assertEqual(code, 1)
            self.assertIn('stale baseline entry', err.getvalue())

    def test_detects_local_plugin_test_import(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            pdir = root / 'plugins' / 'Runner' / 'Sample' / 'tests'
            pdir.mkdir(parents=True)
            (pdir / 'test_runtime.py').write_text('X = 1\n', encoding='utf-8')
            (pdir / 'test_consumer.py').write_text('from test_runtime import X\n', encoding='utf-8')
            found = scan_cross_test_imports(root)
            self.assertEqual(found, {'plugins/Runner/Sample/tests/test_consumer.py': ['test_runtime']})


if __name__ == '__main__':
    unittest.main()
