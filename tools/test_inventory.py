"""Reproducible static test-asset and JUnit cost inventory for LangBot."""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import tokenize
from typing import Any
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
IGNORED_DIRS = frozenset(
    {'.git', '.venv', 'venv', '__pycache__', 'node_modules', 'dist', 'build', '.next', 'coverage', '.pytest_cache'}
)
HEAVY_FIXTURE_MARKERS = (
    'subprocess',
    'Popen',
    'playwright',
    'chromium',
    'alembic',
    'docker',
    'start_core',
    'TestClient',
    'create_engine',
    'create_async_engine',
)


def _count_lines(text: str) -> int:
    return text.count('\n') + (1 if text and not text.endswith('\n') else 0)


def _analyze_python_test(path: Path, rel: str) -> dict[str, Any]:
    try:
        with tokenize.open(path) as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError, SyntaxError):
        return {'rel': rel, 'loc': 0, 'test_funcs': 0, 'parse_error': True}

    loc = _count_lines(text)
    result: dict[str, Any] = {
        'rel': rel,
        'loc': loc,
        'test_funcs': 0,
        'parametrize_decorators': 0,
        'sleeps_total': 0,
        'sleeps_ge_0_5s': 0,
        'skips': 0,
        'xfails': 0,
        'private_attr_refs': 0,
        'mock_patch_calls': 0,
        'fake_classes': [],
        'heavy_fixtures': [],
        'parse_error': False,
    }
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        result['parse_error'] = True
        return result

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and re.match(r'^(Fake|Mock|Dummy|Stub)[A-Za-z0-9_]*$', node.name):
            result['fake_classes'].append(node.name)
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith('_') and not node.attr.startswith('__') and node.attr != '_':
                result['private_attr_refs'] += 1
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute):
                parent = fn.value.id if isinstance(fn.value, ast.Name) else ''
                full = f'{parent}.{fn.attr}' if parent else fn.attr
                fn_name = fn.attr
            elif isinstance(fn, ast.Name):
                full = fn.id
                fn_name = fn.id
            else:
                full = ''
                fn_name = ''
            if full in ('time.sleep', 'asyncio.sleep'):
                result['sleeps_total'] += 1
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, (int, float))
                    and node.args[0].value >= 0.5
                ):
                    result['sleeps_ge_0_5s'] += 1
            elif full in ('pytest.skip', 'self.skipTest'):
                result['skips'] += 1
            elif full == 'pytest.xfail':
                result['xfails'] += 1
            elif fn_name in ('setattr', 'patch', 'object', 'dict') and ('patch' in full or 'monkeypatch' in full):
                result['mock_patch_calls'] += 1

    def visit_body(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                visit_body(stmt.body)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_fixture = False
                scope = 'function'
                for dec in stmt.decorator_list:
                    dec_src = ast.unparse(dec)
                    if 'parametrize' in dec_src:
                        result['parametrize_decorators'] += 1
                    if 'mark.skip' in dec_src or 'unittest.skip' in dec_src:
                        result['skips'] += 1
                    if 'mark.xfail' in dec_src:
                        result['xfails'] += 1
                    if 'pytest.fixture' in dec_src or dec_src.startswith('fixture'):
                        is_fixture = True
                        match = re.search(r"scope\s*=\s*['\"](\w+)['\"]", dec_src)
                        if match:
                            scope = match.group(1)
                if is_fixture:
                    segment = ast.get_source_segment(text, stmt) or ''
                    if any(marker in segment for marker in HEAVY_FIXTURE_MARKERS):
                        result['heavy_fixtures'].append({'name': stmt.name, 'scope': scope})
                if stmt.name.startswith('test_'):
                    result['test_funcs'] += 1

    visit_body(tree.body)
    return result


def _classify(rel: str) -> str | None:
    if rel.startswith('tests/unit_tests/'):
        return 'Core/Unit'
    if rel.startswith('tests/integration/'):
        return 'Core/Integration'
    if rel.startswith('tests/e2e/'):
        return 'Core/E2E'
    if rel.startswith('tests/daily/'):
        return 'Core/Daily'
    if rel.startswith('tests/smoke/'):
        return 'Core/Smoke'
    if rel.startswith('tools/tests/'):
        return 'Tools/Tests'
    if rel.startswith('sdk/tests/'):
        return 'SDK/Tests'
    if rel.startswith('plugins/') and ('/tests/' in rel or Path(rel).name.startswith('test_')):
        return 'Plugins/Tests'
    if rel.startswith('web/tests/unit/') and re.search(r'\.(test|spec)\.(mjs|js|ts|tsx)$', rel):
        return 'WebUI/Unit'
    if rel.startswith('web/tests/daily/') and re.search(r'\.(spec|test)\.(mjs|js|ts|tsx)$', rel):
        return 'WebUI/DailyBrowser'
    if rel.startswith('web/tests/e2e/') and re.search(r'\.(spec|test)\.(mjs|js|ts|tsx)$', rel):
        return 'WebUI/PlaywrightE2E'
    return None


def scan_repository(root: Path = ROOT) -> dict[str, Any]:
    """Scan Python and WebUI test trees under root and summarize scale and health metrics."""
    areas: dict[str, dict[str, int]] = {}
    fake_files: dict[str, list[str]] = defaultdict(list)
    fixture_scopes: Counter[str] = Counter()
    sleep_files: list[dict[str, Any]] = []
    private_files: list[dict[str, Any]] = []

    for path in sorted(root.rglob('*')):
        if not path.is_file():
            continue
        rel_path = path.relative_to(root)
        if any(part in IGNORED_DIRS for part in rel_path.parts):
            continue
        rel = rel_path.as_posix()
        area = _classify(rel)
        if not area:
            continue
        bucket = areas.setdefault(
            area,
            {
                'test_files': 0,
                'test_loc': 0,
                'static_test_funcs': 0,
                'parametrize_decorators': 0,
                'sleeps_total': 0,
                'sleeps_ge_0_5s': 0,
                'skips': 0,
                'xfails': 0,
                'private_attr_refs': 0,
                'mock_patch_calls': 0,
            },
        )
        if path.suffix == '.py' and path.name.startswith('test_'):
            info = _analyze_python_test(path, rel)
            bucket['test_files'] += 1
            bucket['test_loc'] += info.get('loc', 0)
            bucket['static_test_funcs'] += info.get('test_funcs', 0)
            bucket['parametrize_decorators'] += info.get('parametrize_decorators', 0)
            bucket['sleeps_total'] += info.get('sleeps_total', 0)
            bucket['sleeps_ge_0_5s'] += info.get('sleeps_ge_0_5s', 0)
            bucket['skips'] += info.get('skips', 0)
            bucket['xfails'] += info.get('xfails', 0)
            bucket['private_attr_refs'] += info.get('private_attr_refs', 0)
            bucket['mock_patch_calls'] += info.get('mock_patch_calls', 0)
            for cname in set(info.get('fake_classes', [])):
                fake_files[cname].append(rel)
            for hf in info.get('heavy_fixtures', []):
                fixture_scopes[hf['scope']] += 1
            if info.get('sleeps_total', 0) > 0:
                sleep_files.append(
                    {
                        'file': rel,
                        'sleeps_total': info['sleeps_total'],
                        'sleeps_ge_0_5s': info['sleeps_ge_0_5s'],
                    }
                )
            if info.get('private_attr_refs', 0) > 0:
                private_files.append(
                    {
                        'file': rel,
                        'test_funcs': info['test_funcs'],
                        'private_attr_refs': info['private_attr_refs'],
                        'mock_patch_calls': info['mock_patch_calls'],
                    }
                )
        elif path.suffix in ('.ts', '.tsx', '.js', '.jsx', '.mjs'):
            text = path.read_text(encoding='utf-8', errors='ignore')
            bucket['test_files'] += 1
            bucket['test_loc'] += _count_lines(text)
            bucket['static_test_funcs'] += len(re.findall(r'(?:^|\s)(?:test|it)\s*\(', text, flags=re.MULTILINE))
            bucket['skips'] += len(re.findall(r'(?:test|it|describe)\.skip\s*\(|test\.fixme\s*\(', text))
            bucket['sleeps_total'] += len(re.findall(r'waitForTimeout\s*\(|setTimeout\s*\(', text))

    return {
        'areas': dict(sorted(areas.items())),
        'heavy_fixture_scopes': dict(fixture_scopes),
        'top_duplicate_fakes': sorted(
            [{'class_name': k, 'file_count': len(v)} for k, v in fake_files.items() if len(v) >= 3],
            key=lambda x: (-x['file_count'], x['class_name']),
        )[:20],
        'top_sleep_files': sorted(
            sleep_files,
            key=lambda x: (-x['sleeps_ge_0_5s'], -x['sleeps_total'], x['file']),
        )[:20],
        'top_private_coupling_files': sorted(
            private_files,
            key=lambda x: (-x['private_attr_refs'], x['file']),
        )[:20],
    }


def summarize_junit(paths: list[Path]) -> dict[str, Any]:
    """Summarize execution counts, skips, duration buckets, and slow classes from JUnit XML files."""
    suites: dict[str, Any] = {}
    for xml_path in paths:
        tree = ET.parse(xml_path)
        cases = tree.getroot().findall('.//testcase')
        durs: list[float] = []
        skipped = 0
        by_class: dict[str, float] = defaultdict(float)
        by_class_cnt: Counter[str] = Counter()
        for tc in cases:
            cname = tc.attrib.get('classname') or tc.attrib.get('file') or 'unknown'
            try:
                sec = float(tc.attrib.get('time', '0') or 0.0)
            except ValueError:
                sec = 0.0
            if tc.find('skipped') is not None:
                skipped += 1
            durs.append(sec)
            by_class[cname] += sec
            by_class_cnt[cname] += 1
        total_sec = sum(durs)
        ranked = sorted(by_class.items(), key=lambda kv: kv[1], reverse=True)
        top5_n = max(1, int(len(ranked) * 0.05)) if ranked else 0
        top5_share = round(100.0 * sum(v for _, v in ranked[:top5_n]) / total_sec, 1) if total_sec > 0 else 0.0
        suites[str(xml_path)] = {
            'total_cases': len(cases),
            'skipped': skipped,
            'total_time_sec': round(total_sec, 2),
            'buckets': {
                'lt_100ms': sum(1 for d in durs if d < 0.1),
                '100ms_to_1s': sum(1 for d in durs if 0.1 <= d < 1.0),
                '1s_to_10s': sum(1 for d in durs if 1.0 <= d < 10.0),
                'ge_10s': sum(1 for d in durs if d >= 10.0),
            },
            'top5pct_class_time_share_pct': top5_share,
            'top10_classes': [
                {'classname': k, 'cases': by_class_cnt[k], 'time_sec': round(v, 2)} for k, v in ranked[:10]
            ],
        }
    return suites


def format_markdown(report: dict[str, Any]) -> str:
    lines = [
        '| Area | Files | LOC | Static Funcs | Parametrize | Sleeps (>=0.5s) | Skips | Private Refs |',
        '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |',
    ]
    for area, info in report['areas'].items():
        lines.append(
            f'| {area} | {info["test_files"]} | {info["test_loc"]} | {info["static_test_funcs"]} | '
            f'{info["parametrize_decorators"]} | {info["sleeps_total"]} ({info["sleeps_ge_0_5s"]}) | '
            f'{info["skips"]} | {info["private_attr_refs"]} |'
        )
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT, help='Repository root to scan.')
    parser.add_argument('--junit', nargs='*', type=Path, default=[], help='Optional JUnit XML files to summarize.')
    parser.add_argument('--json', action='store_true', help='Emit machine-readable JSON.')
    args = parser.parse_args(argv)

    payload = scan_repository(args.root)
    if args.junit:
        payload['junit'] = summarize_junit(args.junit)
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(format_markdown(payload))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
