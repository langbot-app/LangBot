"""Enforce shrink-only cross-test-file import boundaries across test trees."""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from importlib.util import resolve_name
import json
from pathlib import Path
import sys
import tokenize

ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path(__file__).resolve().with_name('test_cross_imports_baseline.json')
SCAN_ROOTS = ('tests', 'tools/tests', 'sdk/tests', 'plugins')
IGNORED_DIRS = frozenset({'.git', '.venv', 'venv', '__pycache__', 'node_modules', 'dist', 'build', '.pytest_cache'})
REPO_TEST_PREFIXES = ('tests.', 'tools.tests.', 'sdk.tests.', 'plugins.')


def _iter_test_files(root: Path):
    for rel_root in SCAN_ROOTS:
        base = root / rel_root
        if not base.exists():
            continue
        for path in sorted(base.rglob('*.py')):
            rel = path.relative_to(root)
            if any(part in IGNORED_DIRS for part in rel.parts):
                continue
            if rel_root == 'plugins' and 'tests' not in rel.parts and not path.name.startswith('test_'):
                continue
            yield path


def _test_module_targets(node: ast.AST, package: str, path: Path, root: Path) -> list[str]:
    """Return canonical target module names when an import targets a repo test_*.py module."""
    candidates: list[str] = []
    if isinstance(node, ast.Import):
        candidates.extend(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        module = node.module or ''
        if node.level:
            try:
                module = resolve_name('.' * node.level + module, package)
            except ImportError:
                return []
            if any(seg.startswith('test_') for seg in module.split('.')):
                candidates.append(module)
            else:
                for alias in node.names:
                    if alias.name.startswith('test_'):
                        candidates.append(f'{module}.{alias.name}' if module else alias.name)
        else:
            if module:
                if any(seg.startswith('test_') for seg in module.split('.')):
                    candidates.append(module)
                else:
                    for alias in node.names:
                        if alias.name.startswith('test_'):
                            candidates.append(f'{module}.{alias.name}')
            else:
                for alias in node.names:
                    if alias.name.startswith('test_'):
                        candidates.append(alias.name)
    else:
        return []

    hits: list[str] = []
    local_dir = path.parent
    for mod in candidates:
        segs = [s for s in mod.split('.') if s]
        if not segs or not any(s.startswith('test_') for s in segs):
            continue
        # Match repo-rooted test imports (tests.*, tools.tests.*, sdk.tests.*, plugins.*)
        if mod.startswith(REPO_TEST_PREFIXES):
            hits.append(mod)
            continue
        # Match local/plugin-scoped test module imports (e.g. `from test_runtime import ...` or `tests.test_runner`)
        if segs[0].startswith('test_') and (local_dir / f'{segs[0]}.py').is_file():
            hits.append(mod)
            continue
        if segs[0] == 'tests' and len(segs) >= 2 and any(s.startswith('test_') for s in segs[1:]):
            # Plugin/SDK local package import such as `from tests.test_runner import ...`
            parent = path.parent
            while parent != root and parent.parent != parent:
                candidate = parent.joinpath(*segs).with_suffix('.py')
                if candidate.is_file():
                    hits.append(mod)
                    break
                parent = parent.parent
    return hits


def scan_cross_test_imports(root: Path = ROOT) -> dict[str, list[str]]:
    """Return sorted mapping of importer relpath -> sorted list of imported test_* targets."""
    edges: dict[str, set[str]] = defaultdict(set)
    for path in _iter_test_files(root):
        rel = path.relative_to(root).as_posix()
        package = '.'.join(path.relative_to(root).parent.parts)
        try:
            with tokenize.open(path) as handle:
                tree = ast.parse(handle.read(), filename=rel)
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            for target in _test_module_targets(node, package, path, root):
                edges[rel].add(target)
    return {k: sorted(v) for k, v in sorted(edges.items()) if v}


def compare_baseline(current: dict[str, list[str]], baseline: dict[str, list[str]]) -> tuple[list[str], list[str]]:
    """Return (new_violations, stale_baseline_entries)."""
    cur_pairs = {(src, dst) for src, dsts in current.items() for dst in dsts}
    base_pairs = {(src, dst) for src, dsts in baseline.items() for dst in dsts}
    added = [
        f'{src}: must not add cross-test import `{dst}` (extract shared helpers to a non-test_* module)'
        for src, dst in sorted(cur_pairs - base_pairs)
    ]
    stale = [
        f'{src}: stale baseline entry `{dst}` (remove from test_cross_imports_baseline.json)'
        for src, dst in sorted(base_pairs - cur_pairs)
    ]
    return added, stale


def load_baseline(path: Path) -> dict[str, list[str]]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    entries = data.get('cross_test_imports', data) if isinstance(data, dict) else {}
    return {str(k): sorted(str(x) for x in v) for k, v in entries.items()}


def write_baseline(path: Path, edges: dict[str, list[str]]) -> None:
    payload = {
        'description': (
            'Shrink-only baseline of existing cross-test-file imports. '
            'Extract shared helpers into non-test_* modules and remove entries rather than adding new ones.'
        ),
        'edge_count': sum(len(v) for v in edges.values()),
        'file_count': len(edges),
        'cross_test_imports': edges,
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=False) + '\n', encoding='utf-8')


def main(argv: list[str] | None = None, root: Path = ROOT, baseline_path: Path = BASELINE_PATH) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--strict-baseline', action='store_true', help='Fail on stale baseline entries as well as additions.'
    )
    parser.add_argument(
        '--write-baseline', action='store_true', help='Regenerate baseline JSON from current repository.'
    )
    parser.add_argument('--summary', action='store_true', help='Print edge counts by test tree.')
    args = parser.parse_args(argv)

    current = scan_cross_test_imports(root)
    if args.write_baseline:
        write_baseline(baseline_path, current)
        print(f'Wrote {sum(len(v) for v in current.values())} edges across {len(current)} files to {baseline_path}')
        return 0

    if args.summary:
        buckets: dict[str, int] = defaultdict(int)
        for src, dsts in current.items():
            prefix = '/'.join(src.split('/')[:2])
            buckets[prefix] += len(dsts)
        print(f'Total cross-test import edges: {sum(buckets.values())} across {len(current)} files')
        for k, v in sorted(buckets.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f'  {k}: {v}')

    baseline = load_baseline(baseline_path)
    added, stale = compare_baseline(current, baseline)
    errors = list(added)
    if args.strict_baseline:
        errors.extend(stale)
    if errors:
        print('\n'.join(errors), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
