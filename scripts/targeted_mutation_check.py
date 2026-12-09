#!/usr/bin/env python3
"""Single-site AST boundary audit in disposable overlays; never edits the target.

Example: .venv/bin/python scripts/targeted_mutation_check.py --target
src/langbot/pkg/vector/filter_utils.py --test-cmd
'.venv/bin/pytest tests/unit_tests/vector/test_filter_utils.py -q' --output /tmp/audit
"""

import argparse
import ast
from collections import Counter
import copy
import difflib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time

SWAPS = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}


def mutants(source):
    tree = ast.parse(source)
    for index, node in enumerate(ast.walk(tree)):
        edits = []
        if isinstance(node, ast.Compare):
            edits = [('ops', i, SWAPS[type(op)]()) for i, op in enumerate(node.ops) if type(op) in SWAPS]
        elif isinstance(node, ast.BoolOp):
            edits = [('op', None, ast.Or() if isinstance(node.op, ast.And) else ast.And())]
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            edits = [('operand', None, None)]
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            edits = [('value', None, not node.value)]
        for attr, slot, value in edits:
            changed = copy.deepcopy(tree)
            victim = list(ast.walk(changed))[index]
            if attr == 'operand':
                # Preserve location and semantics of the operand while removing `not`.

                # A transformer removes the unary node rather than coercing booleans to integers.
                class RemoveNot(ast.NodeTransformer):
                    def visit_UnaryOp(self, current):
                        return current.operand if current is victim else self.generic_visit(current)

                changed = RemoveNot().visit(changed)
            elif slot is None:
                setattr(victim, attr, value)
            else:
                getattr(victim, attr)[slot] = value
            rendered = ast.unparse(ast.fix_missing_locations(changed)) + '\n'
            yield node.lineno, f'{type(node).__name__}.{attr}', rendered


def overlay(root, target, destination, source):
    current = root
    for depth, part in enumerate(target.parts):
        for entry in current.iterdir():
            if entry.name == '__pycache__':
                continue
            dest = destination / entry.name
            if entry.name != part:
                dest.symlink_to(entry)
            elif depth == len(target.parts) - 1:
                dest.write_text(source)
            else:
                dest.mkdir()
        current, destination = current / part, destination / part


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path, required=True)
    parser.add_argument('--test-cmd', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=float, default=15)
    args = parser.parse_args()
    root = Path.cwd().resolve()
    target = args.target.resolve().relative_to(root)
    source = (root / target).read_text()
    args.output.mkdir(parents=True, exist_ok=True)

    def run(label, replacement):
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix='targeted-mutant-') as temp:
            directory = Path(temp)
            overlay(root, target, directory, replacement)
            env = dict(
                os.environ,
                PYTHONDONTWRITEBYTECODE='1',
                PYTHONPATH=os.pathsep.join([str(directory / 'src'), str(directory), os.environ.get('PYTHONPATH', '')]),
            )
            try:
                result = subprocess.run(
                    shlex.split(args.test_cmd),
                    cwd=directory,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=args.timeout,
                )
                log = result.stdout.decode(errors='replace')
                # pytest 1 indicates test failures; collection/tool errors are inconclusive.
                status = {0: 'survived', 1: 'killed'}.get(result.returncode, 'error')
            except subprocess.TimeoutExpired as exc:
                log, status = (exc.stdout or b'').decode(errors='replace'), 'timeout'
        (args.output / f'{label}.log').write_text(log)
        return {'status': status, 'seconds': round(time.monotonic() - started, 3)}

    baseline = run('baseline', source)
    if baseline['status'] != 'survived':
        raise SystemExit('Baseline failed; inspect baseline.log before interpreting mutants')
    results = []
    for index, (line, operator, replacement) in enumerate(mutants(source), 1):
        label = f'M{index:03}'
        diff = ''.join(
            difflib.unified_diff((ast.unparse(ast.parse(source)) + '\n').splitlines(True), replacement.splitlines(True))
        )
        (args.output / f'{label}.diff').write_text(diff)
        result = dict(id=label, line=line, operator=operator, **run(label, replacement))
        results.append(result)
        print(json.dumps(result), flush=True)
    report = dict(
        target=str(target),
        command=args.test_cmd,
        baseline=baseline,
        mutants=results,
        summary=dict(Counter(row['status'] for row in results)),
    )
    (args.output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report['summary']))
    return int(any(row['status'] in ('error', 'timeout') for row in results))


if __name__ == '__main__':
    raise SystemExit(main())
