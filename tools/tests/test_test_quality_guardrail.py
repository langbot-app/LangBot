"""Inspect discoverable test source without importing it or executing fixtures."""

import ast
import io
from pathlib import Path
import sys
from textwrap import dedent
import tokenize
import unittest


ROOT = Path(__file__).resolve().parents[2]
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
STATEMENTS = (ast.stmt, ast.ExceptHandler)
if hasattr(ast, 'match_case'):
    STATEMENTS += (ast.match_case,)


def _parse_module(path):
    source = path.read_bytes()
    try:
        return ast.parse(source, filename=str(path))
    except SyntaxError:
        if sys.version_info >= (3, 9):
            raise

    # Python 3.8 cannot parse "with (a as b, c as d):". For this
    # statement-body scan, "with (a, b, c, d):" has the same body and lines.
    tokens = list(tokenize.tokenize(io.BytesIO(source).readline))
    depth = 0
    for index, token in enumerate(tokens):
        if token.string == '(' and (depth or tokens[index - 1].string == 'with'):
            depth += 1
        elif depth and token.string == ')':
            depth -= 1
        elif depth == 1 and token.string == 'as':
            tokens[index] = token._replace(type=tokenize.OP, string=', ')
    return ast.parse(tokenize.untokenize(tokens), filename=str(path))


def _is_test_case_base(base):
    names = {'TestCase', 'IsolatedAsyncioTestCase'}
    if isinstance(base, ast.Name):
        return base.id in names
    return (
        isinstance(base, ast.Attribute)
        and isinstance(base.value, ast.Name)
        and base.value.id == 'unittest'
        and base.attr in names
    )


def _always_truthy(node):
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return any(_always_truthy(value) for value in node.values)
    if isinstance(node, (ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict, ast.UnaryOp)):
        try:
            return bool(ast.literal_eval(node))
        except (TypeError, ValueError):
            pass
    return False


def _test_statements(function):
    pending = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            continue
        yield node
        pending.extend(child for child in ast.iter_child_nodes(node) if isinstance(child, STATEMENTS))


def _violations(module):
    scopes = [module]
    for node in module.body:
        if isinstance(node, ast.ClassDef) and (
            node.name.startswith('Test') or any(_is_test_case_base(base) for base in node.bases)
        ):
            scopes.append(node)
    for scope in scopes:
        seen = {}
        for test in scope.body:
            if not isinstance(test, FUNCTIONS) or not test.name.startswith('test_'):
                continue
            name = f'{scope.name}.{test.name}' if isinstance(scope, ast.ClassDef) else test.name
            if test.name in seen:
                yield test.lineno, name, f'duplicate test (first definition on line {seen[test.name]})'
            else:
                seen[test.name] = test.lineno

            body = test.body[1:] if ast.get_docstring(test, clean=False) is not None else test.body
            if all(
                isinstance(node, ast.Pass)
                or (
                    isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and node.value.value is Ellipsis
                )
                for node in body
            ):
                yield test.lineno, name, 'empty test'
            for node in _test_statements(test):
                if isinstance(node, ast.Assert) and _always_truthy(node.test):
                    yield node.lineno, name, 'always-truthy assertion'
                if (
                    isinstance(node, ast.ExceptHandler)
                    and node.type is None
                    and all(isinstance(statement, ast.Pass) for statement in node.body)
                ):
                    yield node.lineno, name, 'bare except with only pass'


class TestQualityGuardrail(unittest.TestCase):
    def test_repository_test_bodies(self):
        findings = []
        for root in (ROOT / 'tests', ROOT / 'tools/tests'):
            for path in sorted(root.rglob('test_*.py')):
                relative = path.relative_to(ROOT)
                module = _parse_module(path)
                for line, name, reason in _violations(module):
                    findings.append(f'{relative}:{line} {name}: {reason}')
        self.assertEqual(findings, [], '\n'.join(findings))

    def test_reports_each_rule_at_its_source(self):
        source = dedent("""\
            def test_result():
                assert [1]
            async def test_result():
                assert value or True
            class TestWork:
                def test_job(self):
                    'A placeholder.'
                    ...
                def test_job(self):
                    try:
                        work()
                    except:
                        pass
            """)
        self.assertEqual(
            sorted(_violations(ast.parse(source))),
            [
                (2, 'test_result', 'always-truthy assertion'),
                (3, 'test_result', 'duplicate test (first definition on line 1)'),
                (4, 'test_result', 'always-truthy assertion'),
                (6, 'TestWork.test_job', 'empty test'),
                (9, 'TestWork.test_job', 'duplicate test (first definition on line 6)'),
                (12, 'TestWork.test_job', 'bare except with only pass'),
            ],
        )

    def test_leaves_dynamic_checks_and_separate_scopes_alone(self):
        source = dedent("""\
            def test_result():
                assert value or fallback
            class Helper:
                def test_method(self):
                    pass
            class TestWork:
                def test_result(self):
                    class Stub:
                        def test_method(self):
                            pass
                    with self.assertRaises(ValueError):
                        work()
                    assert 'assert True' in output
            """)
        self.assertEqual(list(_violations(ast.parse(source))), [])
