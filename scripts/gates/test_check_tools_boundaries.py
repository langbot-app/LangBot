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

    def test_same_layer_and_downward_imports_pass(self):
        allowed = {
            'base': ('base',),
            'capabilities': ('base', 'capabilities'),
            'cases': ('base', 'capabilities', 'cases'),
            'evaluation': ('base', 'capabilities', 'cases', 'evaluation'),
            'runners': ('base', 'capabilities', 'cases', 'evaluation', 'runners'),
        }
        for layer, targets in allowed.items():
            with self.subTest(layer=layer):
                source = 'import pathlib\nfrom . import sibling\n'
                source += ''.join(f'from ..{target} import helper\n' for target in targets)
                self.assert_check(f'tools/{layer}/task.py', source)

    def test_forbidden_imports_fail_at_module_and_function_scope(self):
        forbidden = {
            'base': ('capabilities', 'cases', 'evaluation', 'runners', 'entrypoints', 'regression'),
            'capabilities': ('cases', 'evaluation', 'runners', 'entrypoints', 'regression'),
            'cases': ('evaluation', 'runners', 'entrypoints', 'regression'),
            'evaluation': ('runners', 'entrypoints', 'regression'),
            'runners': ('entrypoints', 'regression'),
        }
        for layer, targets in forbidden.items():
            for target in targets:
                with self.subTest(layer=layer, target=target):
                    self.assert_check(
                        f'tools/{layer}/sub/task.py',
                        f'import tools.{target}.helper\n'
                        f'from tools import {target} as other\n'
                        f'\ndef build():\n    from ...{target} import helper\n',
                        (1, 2, 5),
                    )

    def test_base_layer_must_not_import_tests(self):
        self.assert_check(
            'tools/base/env.py',
            'from tests.e2e.utils.config_factory import parse_postgresql_url\ndef helper():\n    import tests.utils\n',
            (1, 3),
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
