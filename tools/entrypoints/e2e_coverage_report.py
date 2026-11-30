#!/usr/bin/env python3
"""Report source coverage produced exclusively by the E2E Core process."""

import argparse
import ast
from collections import defaultdict
import json
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = ROOT / 'src/langbot'


def _number(value):
    return int(value or 0)


def _percent(covered, total):
    return round(covered * 100 / total, 2) if total else 100.0


def normalize_source_path(filename):
    """Use repository-relative source paths for absolute coverage filenames."""
    path = Path(filename).as_posix()
    marker = 'src/langbot/'
    if marker in path:
        return path[path.index(marker) :]
    if path == 'src/langbot':
        return path
    if path.startswith('langbot/'):
        return 'src/' + path
    return path


def merge_coverage_json(paths):
    """Merge line data from one or more coverage.py JSON reports."""
    merged = {}
    branch_totals = defaultdict(lambda: {'num': 0, 'covered': 0})
    for path in paths:
        try:
            payload = json.loads(Path(path).read_text())
        except (ValueError, OSError) as exc:
            raise ValueError(f'{path}: {exc}') from exc
        files = payload.get('files') if isinstance(payload, dict) else None
        if not isinstance(files, dict) or not any(normalize_source_path(f).startswith('src/langbot/') for f in files):
            raise ValueError(f'{path}: no src/langbot coverage files')
        for filename, data in files.items():
            for field in ('executed_lines', 'missing_lines'):
                lines = data.get(field) if isinstance(data, dict) else None
                if not isinstance(lines, list) or not all(type(line) is int and line > 0 for line in lines):
                    raise ValueError(f'{path}: invalid {field} for {filename}')
            filename = normalize_source_path(filename)
            summary = data.get('summary', {})
            record = merged.setdefault(
                filename,
                {
                    'executed_lines': set(),
                    'missing_lines': set(),
                    'excluded_lines': set(),
                    'executed_branches': set(),
                    'missing_branches': set(),
                    'functions': {},
                    'classes': {},
                    'num_statements': 0,
                    'num_branches': 0,
                    'covered_branches': 0,
                },
            )
            record['executed_lines'].update(data.get('executed_lines', []))
            record['missing_lines'].update(data.get('missing_lines', []))
            record['excluded_lines'].update(data.get('excluded_lines', []))
            record['executed_branches'].update(tuple(branch) for branch in data.get('executed_branches', []))
            record['missing_branches'].update(tuple(branch) for branch in data.get('missing_branches', []))
            for name, function in data.get('functions', {}).items():
                target = record['functions'].setdefault(name, {'executed_lines': set(), 'missing_lines': set()})
                target['executed_lines'].update(function.get('executed_lines', []))
                target['missing_lines'].update(function.get('missing_lines', []))
            for class_name, class_data in data.get('classes', {}).items():
                class_target = record['classes'].setdefault(class_name, {'functions': {}})
                for name, function in class_data.get('functions', {}).items():
                    target = class_target['functions'].setdefault(
                        name, {'executed_lines': set(), 'missing_lines': set()}
                    )
                    target['executed_lines'].update(function.get('executed_lines', []))
                    target['missing_lines'].update(function.get('missing_lines', []))
            record['num_statements'] = max(record['num_statements'], _number(summary.get('num_statements')))
            record['num_branches'] = max(record['num_branches'], _number(summary.get('num_branches')))
            branch_totals[filename]['num'] = record['num_branches']
            branch_totals[filename]['covered'] = max(
                branch_totals[filename]['covered'], _number(summary.get('covered_branches'))
            )
    result = {}
    for filename, record in merged.items():
        record['missing_lines'].difference_update(record['executed_lines'])
        record['missing_branches'].difference_update(record['executed_branches'])
        if record['executed_branches'] or record['missing_branches']:
            record['num_branches'] = max(
                record['num_branches'], len(record['executed_branches'] | record['missing_branches'])
            )
            record['covered_branches'] = len(record['executed_branches'])
        else:
            record['covered_branches'] = min(record['num_branches'], branch_totals[filename]['covered'])
        record['num_statements'] = max(
            record['num_statements'], len(record['executed_lines'] | record['missing_lines'])
        )
        record['executed_lines'] = sorted(record['executed_lines'])
        record['missing_lines'] = sorted(record['missing_lines'])
        record['excluded_lines'] = sorted(record['excluded_lines'])
        record['executed_branches'] = [list(branch) for branch in sorted(record['executed_branches'])]
        record['missing_branches'] = [list(branch) for branch in sorted(record['missing_branches'])]
        for function in record['functions'].values():
            function['executed_lines'] = sorted(function['executed_lines'])
            function['missing_lines'] = sorted(set(function['missing_lines']) - set(function['executed_lines']))
        for class_data in record['classes'].values():
            for function in class_data['functions'].values():
                function['executed_lines'] = sorted(function['executed_lines'])
                function['missing_lines'] = sorted(set(function['missing_lines']) - set(function['executed_lines']))
        result[filename] = record
    return result


def _load_tree(path):
    try:
        return ast.parse(Path(path).read_text(encoding='utf-8'))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None


def _statement_lines(node):
    if node is None:
        return set()
    decorator_lines = {
        decorator.lineno for decorator in getattr(node, 'decorator_list', []) if hasattr(decorator, 'lineno')
    }
    docstring_lines = set()
    body = getattr(node, 'body', [])
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], 'value', None), ast.Constant):
        if isinstance(body[0].value.value, str):
            docstring_lines.update(range(body[0].lineno, getattr(body[0], 'end_lineno', body[0].lineno) + 1))
    lines = set()

    def visit(current, *, root=False):
        if not root and isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(current, ast.stmt) and not root and hasattr(current, 'lineno'):
            lines.add(current.lineno)
        for child in ast.iter_child_nodes(current):
            visit(child)

    visit(node, root=True)
    return lines - decorator_lines - docstring_lines


def _function_nodes(tree):
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and hasattr(node, 'lineno')
    ]


def _coverage_function_lines(record, symbol):
    """Read executable lines from coverage.py's native function data."""
    if not record or not symbol or symbol.startswith('<module>'):
        return set()
    symbol = symbol.split('(', 1)[0].strip()
    functions = record.get('functions', {})
    data = functions.get(symbol)
    if data is None and '.' in symbol:
        class_name, method_name = symbol.rsplit('.', 1)
        data = functions.get(method_name) if class_name == '' else None
        classes = record.get('classes', {})
        class_data = classes.get(class_name, {})
        data = class_data.get('functions', {}).get(method_name, data)
    if not data:
        return set()
    return set(data.get('executed_lines', [])) | set(data.get('missing_lines', []))


def _find_symbol(tree, symbol):
    if not symbol or symbol.startswith('<module>'):
        return tree
    symbol = symbol.split('(', 1)[0].strip()
    parts = symbol.split('.')
    if len(parts) == 1:
        return next((node for node in _function_nodes(tree) if node.name == parts[0]), None)
    class_name, method_name = parts[-2:]
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return next(
                (
                    child
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == method_name
                ),
                None,
            )
    return None


def _file_stats(path, records):
    normalized = normalize_source_path(path)
    record = records.get(normalized, {})
    tree = _load_tree(path)
    source_lines = _statement_lines(tree) if tree else set()
    executed = set(record.get('executed_lines', []))
    missing = set(record.get('missing_lines', []))
    statements = _number(record.get('num_statements')) or len(source_lines) or len(executed | missing)
    covered = min(statements, len(executed & (source_lines or executed)))
    if record:
        covered = min(statements, max(covered, len(executed)))
    functions = []
    if tree:
        for node in _function_nodes(tree):
            lines = _statement_lines(node)
            if record and record.get('missing_lines'):
                lines &= executed | missing
            hit = len(lines & executed)
            functions.append(
                {
                    'name': node.name,
                    'line': node.lineno,
                    'end_line': getattr(node, 'end_lineno', node.lineno),
                    'statements': len(lines),
                    'covered': hit,
                    'coverage_percent': _percent(hit, len(lines)),
                }
            )
    return {
        'file': normalized,
        'statements': statements,
        'covered_statements': covered,
        'coverage_percent': _percent(covered, statements),
        'executed_lines': sorted(executed),
        'missing_lines': sorted(missing - executed),
        'functions': functions,
        'branch_count': _number(record.get('num_branches')),
        'covered_branches': _number(record.get('covered_branches')),
    }


def _note_location(note):
    match = re.search(r'\bL(\d+)\s+([A-Za-z_][\w.]*)', note or '')
    if not match:
        return None, None
    return int(match.group(1)), match.group(2).strip()


def _storage_items(payload):
    for filename, groups in payload.items():
        for boundary, group in groups.items():
            raw_items = group.get('items') or [group]
            for item in raw_items:
                merged = {**group, **item, 'file': filename, 'boundary': boundary}
                line, symbol = _note_location(merged.get('notes', ''))
                merged['line'] = merged.get('line') or line
                merged['symbol'] = merged.get('symbol') or symbol
                yield merged


def analyze_storage_boundaries(payload, records):
    """Return exact-line and AST function-level E2E status for every boundary."""
    results = []
    for item in _storage_items(payload):
        path = ROOT / item['file']
        file_record = records.get(normalize_source_path(item['file']), {})
        executed = set(file_record.get('executed_lines', []))
        executable = executed | set(file_record.get('missing_lines', []))
        tree = _load_tree(path)
        node = _find_symbol(tree, item.get('symbol')) if tree else None
        native_lines = _coverage_function_lines(file_record, item.get('symbol'))
        if node and item.get('symbol') and not item['symbol'].startswith('<module>'):
            lines = native_lines or _statement_lines(node)
            if file_record.get('missing_lines'):
                lines &= executable
            scope = 'function'
        else:
            lines = executable if file_record.get('missing_lines') else (_statement_lines(tree) if tree else set())
            scope = 'module'
        covered = len(lines & executed)
        classification = (
            'e2e_covered' if lines and covered == len(lines) else 'e2e_partial' if covered else 'e2e_uncovered'
        )
        result = {
            'id': item.get('id'),
            'file': item['file'],
            'line': item.get('line'),
            'symbol': item.get('symbol'),
            'scope': scope,
            'boundary': item['boundary'],
            'e2e_line_hit': bool(item.get('line') and item['line'] in executed),
            'function_statements': len(lines),
            'function_covered_statements': covered,
            'function_coverage_percent': _percent(covered, len(lines)),
            'classification': classification,
            'coverage_tier': item.get('coverage_tier'),
            'mutation_status': item.get('mutation_status'),
            'refactor_admitted': item.get('refactor_admitted'),
            'notes': item.get('notes', ''),
        }
        results.append(result)
    return results


def _module_files(module):
    root = SOURCE_ROOT / 'pkg' / module
    return sorted(root.rglob('*.py')) if root.exists() else []


def analyze_module_graph(payload, records):
    """Map each legacy upward edge to its E2E file and function coverage."""
    results = []
    priorities = []
    for module, config in payload.get('modules', {}).items():
        for dependency in config.get('legacy_upward_depends_on', []):
            files = [_file_stats(path, records) for path in _module_files(module)]
            statements = sum(item['statements'] for item in files)
            covered = sum(item['covered_statements'] for item in files)
            functions = [function for item in files for function in item['functions']]
            function_statements = sum(item['statements'] for item in functions)
            function_covered = sum(item['covered'] for item in functions)
            readiness = config.get('legacy_upward_readiness', {}).get(dependency, {})
            edge = {
                'source_module': module,
                'dependency': dependency,
                'readiness': readiness,
                'files': files,
                'file_coverage_percent': _percent(covered, statements),
                'function_coverage_percent': _percent(function_covered, function_statements),
                'statements': statements,
                'covered_statements': covered,
                'functions': len(functions),
                'covered_functions': sum(1 for item in functions if item['coverage_percent'] == 100.0),
            }
            results.append(edge)
            priorities.append(
                {
                    'kind': 'legacy_upward_dependency',
                    'name': f'{module} -> {dependency}',
                    'gap_percent': round(100 - edge['file_coverage_percent'], 2),
                    'file_coverage_percent': edge['file_coverage_percent'],
                    'function_coverage_percent': edge['function_coverage_percent'],
                    'readiness': readiness,
                }
            )
    results.sort(key=lambda item: (item['file_coverage_percent'], item['source_module'], item['dependency']))
    priorities.sort(key=lambda item: (-item['gap_percent'], item['name']))
    return results, priorities


def build_report(coverage_paths, module_graph_path, storage_boundaries_path):
    records = merge_coverage_json(coverage_paths)
    source_records = {name: record for name, record in records.items() if name.startswith('src/langbot/')}
    statements = sum(record['num_statements'] for record in source_records.values())
    covered = sum(min(record['num_statements'], len(record['executed_lines'])) for record in source_records.values())
    branches = sum(record['num_branches'] for record in source_records.values())
    covered_branches = sum(
        min(record['num_branches'], record['covered_branches']) for record in source_records.values()
    )
    storage = analyze_storage_boundaries(json.loads(Path(storage_boundaries_path).read_text()), records)
    edges, priorities = analyze_module_graph(json.loads(Path(module_graph_path).read_text()), records)
    file_table = {}
    for edge in edges:
        details = edge.pop('files')
        edge['file_paths'] = [item['file'] for item in details]
        file_table.update({item['file']: item for item in details})
    for item in storage:
        priorities.append(
            {
                'kind': 'storage_boundary',
                'name': f'{item["id"]} {item["file"]}:{item["line"]}',
                'gap_percent': round(100 - item['function_coverage_percent'], 2),
                'file_coverage_percent': item['function_coverage_percent'],
                'function_coverage_percent': item['function_coverage_percent'],
                'readiness': {'refactor_admitted': item['refactor_admitted']},
            }
        )
    priorities.sort(key=lambda item: (-item['gap_percent'], item['name']))
    return {
        'coverage_json': [str(Path(path)) for path in coverage_paths],
        'errors': ['No src/langbot coverage files were found'] if not source_records else [],
        'files': file_table,
        'core': {
            'files': len(source_records),
            'statements': statements,
            'covered_statements': covered,
            'coverage_percent': _percent(covered, statements),
            'branches': branches,
            'covered_branches': covered_branches,
            'branch_coverage_percent': _percent(covered_branches, branches),
        },
        'storage_boundaries': storage,
        'legacy_upward_dependencies': edges,
        'priorities': priorities,
    }


def render_markdown(report):
    core = report['core']
    lines = [
        '## E2E Core coverage report',
        '',
        f'- Coverage inputs: {len(report["coverage_json"])}',
        f'- Statements: {core["covered_statements"]}/{core["statements"]} ({core["coverage_percent"]:.2f}%)',
        f'- Branches: {core["covered_branches"]}/{core["branches"]} ({core["branch_coverage_percent"]:.2f}%)',
        '',
        '## Storage boundaries',
        '',
        '| ID | File | Line | Symbol | E2E | Refactor admitted |',
        '| --- | --- | ---: | --- | --- | --- |',
    ]

    def cell(value):
        return str(value).replace('|', '\\|').replace('\r', ' ').replace('\n', ' ')

    for item in report['storage_boundaries']:
        lines.append(
            f'| {cell(item["id"])} | `{cell(item["file"])}` | {item["line"] or "-"} | `{cell(item["symbol"] or "-")}` | '
            f'{cell(item["classification"])} ({item["function_coverage_percent"]:.2f}%) | {item["refactor_admitted"]} |'
        )
    lines.extend(
        [
            '',
            '## Legacy upward dependencies',
            '',
            '| Source | Dependency | File E2E | Function E2E |',
            '| --- | --- | ---: | ---: |',
        ]
    )
    for edge in report['legacy_upward_dependencies']:
        lines.append(
            f'| `{cell(edge["source_module"])}` | `{cell(edge["dependency"])}` | {edge["file_coverage_percent"]:.2f}% | '
            f'{edge["function_coverage_percent"]:.2f}% |'
        )
    lines.extend(['', '## Priority gaps', '', '| Kind | Target | Gap |', '| --- | --- | ---: |'])
    for item in report['priorities'][:20]:
        lines.append(f'| {cell(item["kind"])} | `{cell(item["name"])}` | {item["gap_percent"]:.2f}% |')
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--coverage-json', type=Path, nargs='+', required=True)
    parser.add_argument('--module-graph', type=Path, default=ROOT / 'scripts/module_graph.json')
    parser.add_argument('--storage-boundaries', type=Path, default=ROOT / 'scripts/storage_boundaries_readiness.json')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    try:
        report = build_report(args.coverage_json, args.module_graph, args.storage_boundaries)
    except ValueError as exc:
        parser.error(str(exc))
    (args.output / 'e2e-coverage-report.json').write_text(json.dumps(report, indent=2) + '\n')
    (args.output / 'e2e-coverage-report.md').write_text(render_markdown(report))
    if report['errors']:
        parser.error('; '.join(report['errors']))
    print(json.dumps(report['core'], indent=2))


if __name__ == '__main__':
    main()
