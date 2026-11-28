"""Keep the unittest discovery boundary executable and observable."""

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
TOOLS_TESTS = ROOT / 'tools/tests'


def _is_test_case_base(node):
    return ast.unparse(node) in {
        'TestCase',
        'unittest.TestCase',
        'IsolatedAsyncioTestCase',
        'unittest.IsolatedAsyncioTestCase',
    }


def _test_methods(node):
    return [
        child
        for child in node.body
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith('test_')
    ]


def _module_violations(path):
    module = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    violations = []
    top_level_tests = [
        node
        for node in module.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith('test_')
    ]
    violations.extend(
        f'top-level test function at line {node.lineno}'
        for node in top_level_tests
    )

    test_case_classes = [
        node
        for node in module.body
        if isinstance(node, ast.ClassDef) and any(_is_test_case_base(base) for base in node.bases)
    ]
    for node in module.body:
        if not isinstance(node, ast.ClassDef):
            continue
        methods = _test_methods(node)
        if methods and node not in test_case_classes:
            violations.append(f'non-unittest test class {node.name!r} at line {node.lineno}')

    if not test_case_classes:
        violations.append('no unittest.TestCase subclass')
    elif not any(_test_methods(node) for node in test_case_classes):
        violations.append('no discoverable test methods')
    return violations


class ToolsTestDiscoveryTests(unittest.TestCase):
    def test_tool_test_modules_have_no_pytest_only_top_level_tests(self):
        violations = {
            path.relative_to(ROOT).as_posix(): _module_violations(path)
            for path in sorted(TOOLS_TESTS.rglob('test_*.py'))
        }
        violations = {path: reasons for path, reasons in violations.items() if reasons}
        self.assertFalse(violations, f'tools test modules bypass unittest discovery: {violations}')

    def test_discovery_guard_rejects_top_level_and_pytest_style_modules(self):
        fixtures = {
            'top_level.py': 'def test_top_level():\n    pass\n',
            'pytest_style.py': 'class TestNew:\n    def test_case(self):\n        pass\n',
            'empty_case.py': 'import unittest\nclass Empty(unittest.TestCase):\n    pass\n',
        }
        for name, source in fixtures.items():
            with self.subTest(name=name):
                path = TOOLS_TESTS / name
                try:
                    path.write_text(source, encoding='utf-8')
                    self.assertTrue(_module_violations(path))
                finally:
                    path.unlink(missing_ok=True)

    def test_discovery_guard_accepts_a_unittest_module(self):
        path = TOOLS_TESTS / '_discovery_fixture.py'
        try:
            path.write_text(
                'import unittest\n\nclass FixtureTests(unittest.TestCase):\n'
                '    def test_case(self):\n        pass\n',
                encoding='utf-8',
            )
            self.assertEqual(_module_violations(path), [])
        finally:
            path.unlink(missing_ok=True)

    def test_script_self_tests_are_covered_by_lint_workflow(self):
        workflow = (ROOT / '.github/workflows/lint.yml').read_text()
        scripts = sorted((ROOT / 'scripts').glob('test_*.py'))
        self.assertTrue(scripts, 'expected at least one script self-test')
        for script in scripts:
            relative = script.relative_to(ROOT).as_posix()
            with self.subTest(script=relative):
                self.assertIn(f'python {relative}', workflow)


if __name__ == '__main__':
    unittest.main()
