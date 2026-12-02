"""Exercise the tools layer gate against the checkout and small import fixtures."""

from contextlib import redirect_stderr
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from check_tools_boundaries import main


class ToolsBoundaryTests(unittest.TestCase):
    def test_repository_passes(self):
        self.assertEqual(main(), 0)

    def test_library_imports_pass(self):
        self.assert_check(
            'tools/entrypoints/cli.py',
            'from ..regression import suite\nfrom tools.evaluation import traces\n',
        )

    def test_regression_module_and_function_imports_fail(self):
        self.assert_check(
            'tools/regression/client.py',
            'import tools.entrypoints.mock_llm\n\ndef build():\n    from tools import entrypoints\n',
            (1, 4),
        )

    def test_evaluation_relative_reverse_import_fails(self):
        self.assert_check('tools/evaluation/sub/task.py', 'from ...entrypoints import regression_ci\n', (1,))

    def test_entrypoint_absolute_and_relative_sibling_imports_fail(self):
        self.assert_check(
            'tools/entrypoints/cli.py',
            'from tools.entrypoints.mock_llm import main\nfrom . import log_scan\nfrom .regression_ci import main\n',
            (1, 2, 3),
        )

    def assert_check(self, path, source, lines=()):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / path
            fixture.parent.mkdir(parents=True)
            fixture.write_text(source, encoding='utf-8')
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(main(root), int(bool(lines)))
        reported = errors.getvalue().splitlines()
        self.assertEqual([line.split(': ', 1)[0] for line in reported], [f'{path}:{line}' for line in lines])
        for message in reported:
            self.assertIn('must not import', message)


if __name__ == '__main__':
    unittest.main()
