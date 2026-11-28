#!/usr/bin/env python3
"""Compare two LangBot golden baseline directories.

The command is deliberately a reader of existing regression artifacts.  It
does not rerun a workload and it never treats an absent measurement as zero.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from tools.entrypoints.gc_baseline import compare_reports as compare_gc_reports


DEFAULT_THRESHOLDS = {
    'delivery_drop': 0.10,
    'p95_increase': 0.10,
    'throughput_drop': 0.10,
    'rss_increase': 0.10,
    'pss_increase': 0.10,
    'gc_scan_increase': 0.15,
}

class BaselineError(ValueError):
    """Raised when a baseline artifact cannot be read or validated."""


def _read_json(path: Path) -> Any:
    try:
        with path.open(encoding='utf-8') as stream:
            return json.load(stream)
    except FileNotFoundError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise BaselineError(f'{path}: invalid JSON ({exc})') from exc


def _require_object(value: Any, path: Path) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BaselineError(f'{path}: expected a JSON object')
    return value


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError as exc:
        raise BaselineError(f'{path}: cannot read ({exc})') from exc
    if not lines:
        raise BaselineError(f'{path}: no resource samples')
    for number, line in enumerate(lines, 1):
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BaselineError(f'{path}:{number}: invalid JSON ({exc})') from exc
        if not isinstance(value, dict):
            raise BaselineError(f'{path}:{number}: expected a JSON object')
        rows.append(value)
    return rows


def _walk(value: Any, path: tuple[str, ...] = ()):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _walk(child, (*path, str(key)))
            yield path + (str(key),), child
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, (*path, str(index)))


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _key_name(path: tuple[str, ...]) -> str:
    return path[-1].lower().replace('-', '_')


def _numbers_for_keys(value: Any, keys: set[str]) -> list[tuple[tuple[str, ...], float]]:
    result = []
    for path, child in _walk(value):
        if _key_name(path) not in keys:
            continue
        number = _number(child)
        if number is not None:
            result.append((path, number))
    return result


def _normalize_metric(value: float, key: str) -> float:
    if key.endswith('_ms'):
        return value / 1000
    if key.endswith('_kb'):
        return value * 1024
    if key.endswith('_mb'):
        return value * 1024**2
    return value


def _metric(value: Any, keys: set[str], *, maximum: bool = False) -> float | None:
    found = _numbers_for_keys(value, keys)
    if not found:
        return None
    normalized = [(_normalize_metric(number, _key_name(path)), path) for path, number in found]
    return (max(item[0] for item in normalized) if maximum else normalized[0][0])


def _find_values(value: Any, keys: set[str]) -> list[Any]:
    return [child for path, child in _walk(value) if _key_name(path) in keys]


def _bool_value(value: Any, keys: set[str]) -> bool | None:
    values = _find_values(value, keys)
    booleans = [item for item in values if isinstance(item, bool)]
    if not booleans:
        return None
    return all(booleans)


def _strings(value: Any, keys: set[str]) -> list[str]:
    result = []
    for item in _find_values(value, keys):
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, list):
            result.extend(str(entry) for entry in item if isinstance(entry, (str, int, float)))
    return result


def _error_items(value: Any) -> list[str]:
    return _strings(value, {'errors', 'error', 'failures', 'unhandled_errors', 'resource_errors'})


def _exempted_errors(value: Any) -> set[str]:
    return set(
        _strings(value, {'ignored_errors', 'exempted_errors', 'allowlisted_errors', 'allowed_errors'})
    )


def _effective_errors(value: Any) -> list[str]:
    exempted = _exempted_errors(value)
    return [item for item in _error_items(value) if item not in exempted]


def _safe_ratio(before: float, after: float) -> float | None:
    if before == 0:
        return None if after == 0 else math.inf
    return (after - before) / abs(before)


def _comparison(before: float | None, after: float | None) -> dict[str, Any]:
    if before is None or after is None:
        return {'before': before, 'after': after, 'delta': None, 'change_ratio': None, 'status': 'MISSING'}
    ratio = _safe_ratio(before, after)
    return {
        'before': before,
        'after': after,
        'delta': after - before,
        'change_ratio': ratio,
        'status': 'OK',
    }


def _threshold_failure(comparison: dict[str, Any], threshold: float, *, increase: bool) -> bool:
    ratio = comparison['change_ratio']
    if ratio is None:
        return False
    return ratio > threshold if increase else ratio < -threshold


def _load_mixload(directory: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    artifacts: dict[str, Any] = {}
    missing = []
    for name in ('mixed.json', 'gate.json', 'run-manifest.json'):
        path = directory / 'gate' / name
        if not path.is_file():
            missing.append(f'gate/{name}')
            continue
        artifacts[name] = _require_object(_read_json(path), path)
    for path in sorted((directory / 'gate' / 'suite').glob('*/summary.json')):
        artifacts[f'suite/{path.parent.name}/summary.json'] = _require_object(_read_json(path), path)
    resources_path = directory / 'gate' / 'resources.jsonl'
    if resources_path.is_file():
        resources = _read_jsonl(resources_path)
    else:
        resources = []
        missing.append('gate/resources.jsonl')
    return artifacts, resources, missing


def _extract_mixload(artifacts: dict[str, Any], resources: list[dict[str, Any]]) -> dict[str, Any]:
    combined = list(artifacts.values())
    delivery_keys = {'delivery_ratio', 'delivery_rate', 'deliveryrate', 'successful_delivery_ratio'}
    delivery = next(
        (_metric(item, delivery_keys) for item in combined if _metric(item, delivery_keys) is not None),
        None,
    )
    throughput_keys = {'achieved_rps', 'throughput', 'successful_rps', 'requests_per_second'}
    throughput = next(
        (_metric(item, throughput_keys) for item in combined if _metric(item, throughput_keys) is not None), None
    )
    p95_keys = {'p95', 'p95_seconds', 'p95_latency', 'p95_latency_seconds', 'p95_ms', 'p95_latency_ms'}
    p95 = _metric(combined, p95_keys, maximum=True)
    errors = [item for value in combined for item in _effective_errors(value)]
    gate_passed = _bool_value(artifacts.get('gate.json', {}), {'passed'})
    mixed_outcome = next(iter(_strings(artifacts.get('mixed.json', {}), {'outcome'})), None)
    ledger_values = [
        item
        for value in combined
        for item in _find_values(value, {'matched', 'ledger_consistency'})
        if isinstance(item, bool)
    ]
    ledger = all(ledger_values) if ledger_values else None
    error_rate = _metric(combined, {'error_rate', 'errorratio', 'failure_rate'})
    if error_rate is None and delivery is not None:
        error_rate = max(0.0, 1.0 - delivery)
    rss_keys = {'rss_bytes', 'rss', 'peak_rss', 'peak_rss_bytes'}
    rss = _metric(resources, rss_keys, maximum=True) or _metric(combined, rss_keys, maximum=True)
    cpu_keys = {'cpu_seconds', 'cpu', 'cpu_usage_seconds', 'cpu_percent'}
    cpu = _metric(resources, cpu_keys, maximum=True) or _metric(combined, cpu_keys, maximum=True)
    completeness = artifacts.get('run-manifest.json', {}).get('completeness')
    return {
        'delivery_ratio': delivery,
        'error_rate': error_rate,
        'throughput': throughput,
        'p95_seconds': p95,
        'peak_rss_bytes': rss,
        'peak_cpu': cpu,
        'ledger_consistent': ledger,
        'completeness': completeness,
        'errors': errors,
        'gate_passed': gate_passed,
        'mixed_outcome': mixed_outcome,
    }


def _load_cold_memory(directory: Path) -> tuple[dict[str, float | None], list[str]]:
    path = directory / 'core-cold-startup-memory.json'
    if not path.is_file():
        return {'pss_bytes': None, 'rss_bytes': None}, [path.name]
    value = _require_object(_read_json(path), path)
    return {
        'pss_bytes': _metric(value, {'pss_bytes', 'pss', 'peak_pss', 'peak_pss_bytes'}, maximum=True),
        'rss_bytes': _metric(value, {'rss_bytes', 'rss', 'peak_rss', 'peak_rss_bytes'}, maximum=True),
    }, []


def _gc_files(directory: Path) -> dict[str, Path]:
    return {path.name: path for path in directory.glob('gc-baseline-*.json') if path.is_file()}


def compare_baselines(
    before: str | Path, after: str | Path, *, thresholds: dict[str, float] | None = None
) -> dict[str, Any]:
    """Compare two artifact directories and return a structured verdict."""
    before_path, after_path = Path(before), Path(after)
    if not before_path.is_dir() or not after_path.is_dir():
        raise BaselineError('BEFORE and AFTER must both be directories')
    limits = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    for name, value in limits.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise BaselineError(f'threshold {name} must be a finite nonnegative number')

    result: dict[str, Any] = {
        'status': 'PASS',
        'outcome': 'PASS',
        'passed': True,
        'before': str(before_path),
        'after': str(after_path),
        'thresholds': limits,
        'metrics': {},
        'regressions': [],
        'missing': [],
        'errors': [],
    }
    try:
        before_mix, before_resources, before_missing = _load_mixload(before_path)
        after_mix, after_resources, after_missing = _load_mixload(after_path)
    except BaselineError:
        raise
    if before_mix or after_mix or before_resources or after_resources:
        result['missing'].extend(f'before: {item}' for item in before_missing)
        result['missing'].extend(f'after: {item}' for item in after_missing)
        before_values = _extract_mixload(before_mix, before_resources)
        after_values = _extract_mixload(after_mix, after_resources)
        result['mixload'] = {'before': before_values, 'after': after_values}
        metric_limits = {
            'delivery_ratio': ('delivery_drop', False),
            'p95_seconds': ('p95_increase', True),
            'throughput': ('throughput_drop', False),
            'peak_rss_bytes': ('rss_increase', True),
        }
        for metric, (limit_name, increase) in metric_limits.items():
            comparison = _comparison(before_values[metric], after_values[metric])
            result['metrics'][metric] = comparison
            if comparison['status'] == 'MISSING':
                result['missing'].append(f'mixload metric: {metric}')
            elif _threshold_failure(comparison, limits[limit_name], increase=increase):
                direction = 'increased' if increase else 'decreased'
                result['regressions'].append(
                    f'{metric} {direction} by {abs(comparison["change_ratio"]) * 100:.1f}% '
                    f'(limit {limits[limit_name] * 100:.1f}%)'
                )
        error_comparison = _comparison(before_values['error_rate'], after_values['error_rate'])
        result['metrics']['error_rate'] = error_comparison
        if error_comparison['status'] == 'MISSING':
            result['missing'].append('mixload metric: error_rate')
        ledger_values = (before_values['ledger_consistent'], after_values['ledger_consistent'])
        result['metrics']['ledger_consistent'] = {
            'before': ledger_values[0],
            'after': ledger_values[1],
            'status': 'OK' if all(item is True for item in ledger_values) else 'MISSING',
        }
        completeness_values = (before_values['completeness'], after_values['completeness'])
        result['metrics']['completeness'] = {
            'before': completeness_values[0],
            'after': completeness_values[1],
            'status': 'OK' if all(item is not None for item in completeness_values) else 'MISSING',
        }
        if any(value is not None and value is not True for value in ledger_values):
            result['regressions'].append('ledger consistency is false')
        elif any(value is None for value in ledger_values):
            result['missing'].append('mixload metric: ledger_consistent')
        if any(value is not None and value != 'complete' for value in completeness_values):
            result['regressions'].append('run-manifest completeness is not complete')
        elif any(value is None for value in completeness_values):
            result['missing'].append('mixload metric: completeness')
        if before_values['errors'] or after_values['errors']:
            result['regressions'].append('unexempted errors present')
        if before_values['gate_passed'] is False or after_values['gate_passed'] is False:
            result['regressions'].append('gate passed=false')
        if before_values['mixed_outcome'] == 'INCOMPLETE' or after_values['mixed_outcome'] == 'INCOMPLETE':
            result['missing'].append('mixed workload outcome is INCOMPLETE')
        result['metrics']['peak_cpu'] = _comparison(before_values['peak_cpu'], after_values['peak_cpu'])
        if result['metrics']['peak_cpu']['status'] == 'MISSING':
            result['missing'].append('mixload metric: peak_cpu')

    cold_paths = (before_path / 'core-cold-startup-memory.json', after_path / 'core-cold-startup-memory.json')
    if any(path.is_file() for path in cold_paths):
        before_cold, before_cold_missing = _load_cold_memory(before_path)
        after_cold, after_cold_missing = _load_cold_memory(after_path)
        if before_cold_missing or after_cold_missing:
            result['missing'].extend(f'before: {item}' for item in before_cold_missing)
            result['missing'].extend(f'after: {item}' for item in after_cold_missing)
        for metric, limit_name in (('pss_bytes', 'pss_increase'), ('rss_bytes', 'rss_increase')):
            comparison = _comparison(before_cold[metric], after_cold[metric])
            result['metrics'][f'cold_{metric}'] = comparison
            if comparison['status'] == 'MISSING':
                result['missing'].append(f'cold-start memory metric: {metric}')
            elif _threshold_failure(comparison, limits[limit_name], increase=True):
                result['regressions'].append(
                    f'cold_{metric} increased by {comparison["change_ratio"] * 100:.1f}% '
                    f'(limit {limits[limit_name] * 100:.1f}%)'
                )

    before_gc, after_gc = _gc_files(before_path), _gc_files(after_path)
    for name in sorted(set(before_gc) | set(after_gc)):
        if name not in before_gc or name not in after_gc:
            result['missing'].append(f'GC artifact pair: {name}')
            continue
        before_report = _require_object(_read_json(before_gc[name]), before_gc[name])
        after_report = _require_object(_read_json(after_gc[name]), after_gc[name])
        comparison = compare_gc_reports(before_report, after_report)
        result.setdefault('gc', {})[name] = comparison
        scan = comparison['metrics']['scan_median_ms']
        result['metrics'][f'{name}:scan_median_ms'] = scan
        if scan['delta_pct'] is None:
            result['missing'].append(f'GC metric: {name}/scan_median_ms')
        elif scan['delta_pct'] / 100 > limits['gc_scan_increase']:
            result['regressions'].append(
                f'{name} GC scan increased by {scan["delta_pct"]:.1f}% '
                f'(limit {limits["gc_scan_increase"] * 100:.1f}%)'
            )
        result['errors'].extend(f'{name}: {warning}' for warning in comparison['warnings'])

    if result['regressions']:
        result['status'] = result['outcome'] = 'REGRESSION'
        result['passed'] = False
    elif result['missing']:
        result['status'] = result['outcome'] = 'INCOMPLETE'
        result['passed'] = False
    return result


compare = compare_baselines


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        f'# Baseline comparison: **{result["status"]}**',
        '',
        f'BEFORE: `{result["before"]}`',
        f'AFTER: `{result["after"]}`',
        '',
    ]
    lines.append('| Metric | BEFORE | AFTER | Change | Status |')
    lines.append('| --- | ---: | ---: | ---: | --- |')
    for name, item in result['metrics'].items():
        before = item.get('before')
        after = item.get('after')
        ratio = item.get('change_ratio')
        change = '—' if ratio is None else f'{ratio * 100:+.1f}%'
        lines.append(
            f'| `{name}` | {before if before is not None else "MISSING"} | '
            f'{after if after is not None else "MISSING"} | {change} | {item.get("status", "OK")} |'
        )
    for label, entries in (
        ('Regressions', result['regressions']),
        ('Missing', result['missing']),
        ('Warnings', result['errors']),
    ):
        if entries:
            lines.extend(['', f'## {label}', *[f'- {entry}' for entry in entries]])
    return '\n'.join(lines) + '\n'


def _nonnegative(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError('must be a finite nonnegative number')
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path, metavar='BEFORE')
    parser.add_argument('after', type=Path, metavar='AFTER')
    parser.add_argument('--output', type=Path, help='write the Markdown summary to this path')
    parser.add_argument('--json', action='store_true', help='print structured JSON instead of Markdown')
    for name, default in DEFAULT_THRESHOLDS.items():
        parser.add_argument(f'--{name.replace("_", "-")}', type=_nonnegative, default=default)
    args = parser.parse_args(argv)
    thresholds = {name: getattr(args, name) for name in DEFAULT_THRESHOLDS}
    try:
        result = compare_baselines(args.before, args.after, thresholds=thresholds)
    except (BaselineError, OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    markdown = render_markdown(result)
    if args.output:
        args.output.write_text(markdown, encoding='utf-8')
    print(json.dumps(result, indent=2) if args.json else markdown, end='' if args.json else '')
    return 0 if result['status'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
