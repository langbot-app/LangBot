#!/usr/bin/env python3
"""Compare two LangBot golden baseline directories."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from tools.entrypoints.gc_baseline import compare_reports as compare_gc_reports


DEFAULT_SECTIONS = ('mixload', 'cold', 'gc')
DEFAULT_THRESHOLDS = {
    'delivery_drop': 0.10,
    'p95_increase': 0.10,
    'throughput_drop': 0.10,
    'rss_increase': 0.10,
    'pss_increase': 0.10,
    'cpu_increase': 0.10,
    'gc_scan_increase': 0.15,
}

_MIXLOAD_FILES = ('mixed.json', 'gate.json', 'run-manifest.json')
_MIXLOAD_GATE_CANDIDATES = (
    Path('gate'),
    Path('mixload-pressure') / 'gate',
    Path('artifacts') / 'gate',
    Path('artifacts') / 'mixload-pressure' / 'gate',
)
_COLD_MEMORY_CANDIDATES = (
    Path('core-cold-startup-memory.json'),
    Path('core-cold-start') / 'core-cold-startup-memory.json',
    Path('artifacts') / 'core-cold-startup-memory.json',
    Path('artifacts') / 'core-cold-start' / 'core-cold-startup-memory.json',
)
_GC_DIR_CANDIDATES = (Path('.'), Path('artifacts'))
_COLD_METRIC_KEYS = {
    'pss_bytes': (
        'pss_bytes',
        'pss_mib',
        'pss_mb',
        'pss_kib',
        'pss_kb',
        'pss_gib',
        'pss_gb',
        'pss',
        'peak_pss_bytes',
        'peak_pss',
    ),
    'rss_bytes': (
        'rss_bytes',
        'rss_mib',
        'rss_mb',
        'rss_kib',
        'rss_kb',
        'rss_gib',
        'rss_gb',
        'rss',
        'peak_rss_bytes',
        'peak_rss',
    ),
}
_SUMMARY_ERROR_KEYS = {'group_failures', 'health_failures', 'observation_failures'}
_ERROR_KEYS = {
    'errors',
    'error',
    'failures',
    'unhandled_errors',
    'resource_errors',
    'coverage_errors',
    'infrastructure_error',
    'sampling_errors',
} | _SUMMARY_ERROR_KEYS
_EXEMPTION_KEYS = {'ignored_errors', 'exempted_errors', 'allowlisted_errors', 'allowed_errors'}
_FAILURE_SUMMARY_PREVIEW_LIMIT = 5


class BaselineError(ValueError):
    """Raised when a baseline artifact cannot be read or validated."""


def _read_json(path: Path) -> Any:
    try:
        with path.open(encoding='utf-8') as stream:
            return json.load(stream)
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
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BaselineError(f'{path}:{number}: invalid JSON ({exc})') from exc
        if not isinstance(value, dict):
            raise BaselineError(f'{path}:{number}: expected a JSON object')
        rows.append(value)
    if not rows:
        raise BaselineError(f'{path}: no resource samples')
    return rows


def _walk(value: Any, path: tuple[str, ...] = ()):
    if isinstance(value, dict):
        for key, child in value.items():
            current = path + (str(key),)
            yield current, child
            yield from _walk(child, current)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, path + (str(index),))


def _key_name(path: tuple[str, ...]) -> str:
    return path[-1].lower().replace('-', '_')


def _find_values(value: Any, keys: set[str]) -> list[Any]:
    return [child for path, child in _walk(value) if _key_name(path) in keys]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _normalize_metric(value: float, key: str) -> float:
    if key.endswith('_ms'):
        return value / 1000
    if key.endswith(('_kb', '_kib')):
        return value * 1024
    if key.endswith('_mb'):
        return value * 1024**2
    if key.endswith('_mib'):
        return value * 1024**2
    if key.endswith('_gb'):
        return value * 1024**3
    if key.endswith('_gib'):
        return value * 1024**3
    return value


def _number_for_keys(value: Any, keys: set[str], *, maximum: bool = False) -> float | None:
    found = []
    for path, child in _walk(value):
        key = _key_name(path)
        if key in keys:
            number = _number(child)
            if number is not None:
                found.append(_normalize_metric(number, key))
    if not found:
        return None
    return max(found) if maximum else found[0]


def _direct_metric(mapping: Any, keys: tuple[str, ...]) -> float | None:
    if not isinstance(mapping, dict):
        return None
    normalized = {str(key).lower().replace('-', '_'): value for key, value in mapping.items()}
    for key in keys:
        if key in normalized:
            number = _number(normalized[key])
            if number is not None:
                return _normalize_metric(number, key)
    return None


def _error_text(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [f'{value:g}'] if value != 0 and math.isfinite(float(value)) else []
    if isinstance(value, bool):
        return ['true'] if value else []
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_error_text(item))
        return result
    if isinstance(value, dict):
        return [json.dumps(value, ensure_ascii=False, sort_keys=True)] if value else []
    return []


def _strings(value: Any, keys: set[str]) -> list[str]:
    result: list[str] = []
    for path, child in _walk(value):
        if _key_name(path) in keys:
            result.extend(_error_text(child))
    return result


def _walk_error_entries(value: Any):
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = str(key).lower().replace('-', '_')
            if normalized in _ERROR_KEYS:
                yield normalized, child
            else:
                yield from _walk_error_entries(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_error_entries(child)


def _format_error_entry(key: str, child: Any, exempted: set[str]) -> list[str]:
    if key in _SUMMARY_ERROR_KEYS:
        if isinstance(child, bool):
            text = f'{key}=true'
            return [] if not child or text in exempted or 'true' in exempted else [text]
        if isinstance(child, (int, float)):
            if child == 0 or not math.isfinite(float(child)):
                return []
            text = f'{key}={child:g}'
            return [] if text in exempted or f'{child:g}' in exempted or str(child) in exempted else [text]
        if isinstance(child, list):
            items = list(dict.fromkeys(item for item in _error_text(child) if item not in exempted))
            if not items:
                return []
            if len(items) <= _FAILURE_SUMMARY_PREVIEW_LIMIT:
                summary = f'{key} ({len(items)}): {", ".join(items)}'
            else:
                shown = ', '.join(items[:_FAILURE_SUMMARY_PREVIEW_LIMIT])
                summary = f'{key} ({len(items)}): {shown}, ... (+{len(items) - _FAILURE_SUMMARY_PREVIEW_LIMIT} more)'
            return [] if summary in exempted else [summary]
        if isinstance(child, dict):
            if not child:
                return []
            raw = json.dumps(child, ensure_ascii=False, sort_keys=True)
            summary = f'{key}: {raw}'
            return [] if raw in exempted or summary in exempted else [summary]
        if isinstance(child, str):
            stripped = child.strip()
            if not stripped or stripped in exempted:
                return []
            summary = f'{key}: {stripped}'
            return [] if summary in exempted else [summary]
        return []

    if isinstance(child, (int, float)) and not isinstance(child, bool):
        if child == 0 or not math.isfinite(float(child)):
            return []
        text = f'{key}={child:g}'
        return [] if text in exempted or f'{child:g}' in exempted or str(child) in exempted else [text]
    return [item for item in _error_text(child) if item not in exempted]


def _effective_errors(value: Any) -> list[str]:
    exempted = set(_strings(value, _EXEMPTION_KEYS))
    result: list[str] = []
    for key, child in _walk_error_entries(value):
        result.extend(_format_error_entry(key, child, exempted))
    return list(dict.fromkeys(result))


def _merge_sided_failures(before_items: list[str], after_items: list[str]) -> list[str]:
    before_unique = list(dict.fromkeys(before_items))
    after_unique = list(dict.fromkeys(after_items))
    before_set = set(before_unique)
    after_set = set(after_unique)
    merged: list[str] = []
    for item in before_unique:
        prefix = 'before/after' if item in after_set else 'before'
        merged.append(f'{prefix}: {item}')
    for item in after_unique:
        if item not in before_set:
            merged.append(f'after: {item}')
    return merged


def _normalize_sections(sections: Iterable[str] | str | None) -> tuple[str, ...]:
    if sections is None:
        return DEFAULT_SECTIONS
    raw_items: list[str]
    if isinstance(sections, str):
        raw_items = [part.strip().lower() for part in sections.split(',')]
    else:
        raw_items = []
        for entry in sections:
            if not isinstance(entry, str):
                raise BaselineError(f'section name must be a string: {entry!r}')
            raw_items.extend(part.strip().lower() for part in entry.split(','))
    if not raw_items or any(not item for item in raw_items):
        raise BaselineError(f'sections must specify at least one section ({", ".join(DEFAULT_SECTIONS)})')
    unknown = [item for item in dict.fromkeys(raw_items) if item not in DEFAULT_SECTIONS]
    if unknown:
        raise BaselineError(f'unknown section(s): {", ".join(unknown)} (expected: {", ".join(DEFAULT_SECTIONS)})')
    chosen = set(raw_items)
    return tuple(section for section in DEFAULT_SECTIONS if section in chosen)


def _resolve_mixload_gate(directory: Path) -> Path | None:
    for candidate in _MIXLOAD_GATE_CANDIDATES:
        path = directory / candidate
        if path.is_dir():
            return path
    return None


def _resolve_cold_memory(directory: Path) -> Path | None:
    for candidate in _COLD_MEMORY_CANDIDATES:
        path = directory / candidate
        if path.is_file():
            return path
    return None


def _comparison(
    before: float | None,
    after: float | None,
    *,
    require_positive: bool = False,
) -> dict[str, Any]:
    if before is None or after is None:
        return {'before': before, 'after': after, 'delta': None, 'change_ratio': None, 'status': 'MISSING'}
    if require_positive and (before <= 0 or after <= 0):
        return {'before': before, 'after': after, 'delta': None, 'change_ratio': None, 'status': 'MISSING'}
    if before == 0:
        if after == 0:
            return {'before': before, 'after': after, 'delta': 0.0, 'change_ratio': 0.0, 'status': 'OK'}
        return {'before': before, 'after': after, 'delta': None, 'change_ratio': None, 'status': 'MISSING'}
    ratio = (after - before) / abs(before)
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


def _load_mixload(directory: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[str], bool]:
    gate = _resolve_mixload_gate(directory)
    if gate is None:
        return {}, [], ['section mixload is missing (gate/)'], False
    artifacts: dict[str, Any] = {}
    missing: list[str] = []
    has_any = False
    for name in _MIXLOAD_FILES:
        path = gate / name
        if not path.is_file():
            missing.append(f'gate/{name}')
            continue
        has_any = True
        artifacts[name] = _require_object(_read_json(path), path)

    root_summary_path = gate / 'suite' / 'summary.json'
    if root_summary_path.is_file():
        has_any = True
        artifacts['suite/summary.json'] = _require_object(_read_json(root_summary_path), root_summary_path)
    else:
        missing.append('gate/suite/summary.json')

    for path in sorted((gate / 'suite').glob('*/summary.json')):
        has_any = True
        artifacts[f'suite/{path.parent.name}/summary.json'] = _require_object(_read_json(path), path)

    resources_path = gate / 'resources.jsonl'
    if resources_path.is_file():
        has_any = True
        resources = _read_jsonl(resources_path)
    else:
        resources = []
        missing.append('gate/resources.jsonl')
    return artifacts, resources, missing, has_any


def _phase_map(artifacts: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    phases: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    root = artifacts.get('suite/summary.json')
    if root is not None:
        raw_phases = root.get('phases')
        if isinstance(raw_phases, list):
            for index, phase in enumerate(raw_phases):
                if not isinstance(phase, dict) or not isinstance(phase.get('name'), str) or not phase['name']:
                    problems.append(f'suite phase {index} has no name')
                    continue
                phases[phase['name']] = dict(phase)
        elif raw_phases is not None:
            problems.append('suite summary phases must be an array')

    for key, phase in artifacts.items():
        if not key.startswith('suite/') or key == 'suite/summary.json':
            continue
        name = key.removeprefix('suite/').removesuffix('/summary.json')
        phases[name] = {**phases.get(name, {}), **phase}
    if root is not None and not phases:
        problems.append('suite summary contains no phases')
    return phases, problems


def _resource_peaks(rows: list[dict[str, Any]]) -> dict[str, dict[str, float | None]]:
    targets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        sources = row.get('targets')
        if not isinstance(sources, dict):
            sources = row.get('processes')
        if not isinstance(sources, dict):
            continue
        for name, snapshot in sources.items():
            if isinstance(snapshot, dict):
                targets.setdefault(str(name), []).append(snapshot)

    peaks: dict[str, dict[str, float | None]] = {}
    for name, snapshots in targets.items():
        peaks[name] = {
            'rss_bytes': _number_for_keys(
                snapshots,
                {'rss_bytes', 'rss', 'peak_rss', 'peak_rss_bytes', 'rss_kb', 'rss_mb', 'rss_mib'},
                maximum=True,
            ),
            'cpu_seconds': _number_for_keys(
                snapshots,
                {'cpu_seconds', 'cpu_time_seconds', 'cpu'},
                maximum=True,
            ),
        }
    return peaks


def _phase_status_errors(phase: dict[str, Any], label: str) -> list[str]:
    reasons: list[str] = []
    status = phase.get('status')
    if isinstance(status, str) and status.lower() not in {'ok', 'pass', 'passed', 'complete', 'success'}:
        reasons.append(f'{label} status={status}')
    elif isinstance(status, dict):
        for name, count in status.items():
            if name.lower() in {'ok', 'passed', 'success'}:
                continue
            number = _number(count)
            if number is None or number > 0:
                reasons.append(f'{label} status {name}={count}')
    return reasons


def _suite_root_without_named_phases(artifact: dict[str, Any]) -> dict[str, Any]:
    raw_phases = artifact.get('phases')
    if not isinstance(raw_phases, list):
        return artifact
    unmerged = [
        phase
        for phase in raw_phases
        if not (isinstance(phase, dict) and isinstance(phase.get('name'), str) and phase['name'])
    ]
    cleaned = {key: value for key, value in artifact.items() if key != 'phases'}
    if unmerged:
        cleaned['phases'] = unmerged
    return cleaned


def _artifact_failures(artifacts: dict[str, Any], phases: dict[str, dict[str, Any]]) -> tuple[list[str], list[str]]:
    regressions: list[str] = []
    incomplete: list[str] = []
    for name, artifact in artifacts.items():
        if name.startswith('suite/') and name != 'suite/summary.json':
            continue
        target = _suite_root_without_named_phases(artifact) if name == 'suite/summary.json' else artifact
        if target.get('passed') is False:
            regressions.append(f'{name} passed=false')
        ledger = target.get('ledger_closeout')
        if isinstance(ledger, dict) and ledger.get('matched') is False:
            regressions.append(f'{name} ledger_closeout.matched=false')
        outcome = target.get('outcome')
        if isinstance(outcome, str) and outcome.upper() not in {'PASS', 'OK', 'SUCCESS', 'COMPLETE'}:
            (incomplete if outcome.upper() in {'INCOMPLETE', 'UNKNOWN'} else regressions).append(
                f'{name} outcome={outcome}'
            )
        for error in _effective_errors(target):
            regressions.append(f'{name}: {error}')
        requests = _number(target.get('requests'))
        successful = _number(target.get('successful_requests'))
        if requests is not None and successful is not None:
            if requests < 0 or successful < 0 or successful > requests:
                regressions.append(f'{name} request accounting is invalid')
            elif requests != successful:
                regressions.append(f'{name} requests != successful_requests ({requests:g} != {successful:g})')

    for name, phase in phases.items():
        if phase.get('passed') is False:
            regressions.append(f'{name} passed=false')
        outcome = phase.get('outcome')
        if isinstance(outcome, str) and outcome.upper() not in {'PASS', 'OK', 'SUCCESS', 'COMPLETE'}:
            (incomplete if outcome.upper() in {'INCOMPLETE', 'UNKNOWN'} else regressions).append(
                f'{name} outcome={outcome}'
            )
        regressions.extend(_phase_status_errors(phase, name))
        ledger = phase.get('ledger_closeout')
        if isinstance(ledger, dict) and ledger.get('matched') is False:
            regressions.append(f'{name} ledger_closeout.matched=false')
        elif not isinstance(ledger, dict):
            incomplete.append(f'{name} ledger_closeout is missing')
        requests = _number(phase.get('requests'))
        successful = _number(phase.get('successful_requests'))
        if requests is None or successful is None:
            incomplete.append(f'{name} requests/successful_requests are missing')
        elif requests < 0 or successful < 0 or successful > requests:
            regressions.append(f'{name} request accounting is invalid')
        elif requests != successful:
            regressions.append(f'{name} requests != successful_requests ({requests:g} != {successful:g})')
        for error in _effective_errors(phase):
            regressions.append(f'{name}: {error}')
    return list(dict.fromkeys(regressions)), list(dict.fromkeys(incomplete))


def _record_metric(
    result: dict[str, Any],
    name: str,
    before: float | None,
    after: float | None,
    *,
    threshold: float | None = None,
    increase: bool = True,
    require_positive: bool = False,
) -> dict[str, Any]:
    item = _comparison(before, after, require_positive=require_positive)
    if item['status'] == 'MISSING':
        result['missing'].append(f'metric: {name}')
    elif threshold is not None and _threshold_failure(item, threshold, increase=increase):
        item['status'] = 'REGRESSION'
        direction = 'increased' if increase else 'decreased'
        result['regressions'].append(
            f'{name} {direction} by {abs(item["change_ratio"]) * 100:.1f}% (limit {threshold * 100:.1f}%)'
        )
    result['metrics'][name] = item
    return item


def _compare_mixload(
    result: dict[str, Any],
    before: tuple[dict[str, Any], list[dict[str, Any]], list[str], bool],
    after: tuple[dict[str, Any], list[dict[str, Any]], list[str], bool],
    limits: dict[str, float],
) -> None:
    before_artifacts, before_resources, before_missing, before_has_any = before
    after_artifacts, after_resources, after_missing, after_has_any = after
    result['missing'].extend(f'before: {item}' for item in before_missing)
    result['missing'].extend(f'after: {item}' for item in after_missing)
    if not before_has_any and not after_has_any:
        return
    before_phases, before_phase_problems = _phase_map(before_artifacts)
    after_phases, after_phase_problems = _phase_map(after_artifacts)
    result['missing'].extend(f'before: {item}' for item in before_phase_problems)
    result['missing'].extend(f'after: {item}' for item in after_phase_problems)
    result['mixload'] = {
        'before': {'phases': before_phases, 'processes': _resource_peaks(before_resources)},
        'after': {'phases': after_phases, 'processes': _resource_peaks(after_resources)},
    }

    before_failures, before_incomplete = _artifact_failures(before_artifacts, before_phases)
    after_failures, after_incomplete = _artifact_failures(after_artifacts, after_phases)
    result['regressions'].extend(_merge_sided_failures(before_failures, after_failures))
    result['missing'].extend(f'before: {item}' for item in before_incomplete)
    result['missing'].extend(f'after: {item}' for item in after_incomplete)

    manifests = (before_artifacts.get('run-manifest.json'), after_artifacts.get('run-manifest.json'))
    completeness = tuple(item.get('completeness') if item else None for item in manifests)
    completeness_status = 'OK'
    if any(value is None for value in completeness):
        completeness_status = 'MISSING'
        result['missing'].append('metric: completeness')
    elif any(value != 'complete' for value in completeness):
        completeness_status = 'REGRESSION'
        before_bad = ['run-manifest completeness is not complete'] if completeness[0] != 'complete' else []
        after_bad = ['run-manifest completeness is not complete'] if completeness[1] != 'complete' else []
        result['regressions'].extend(_merge_sided_failures(before_bad, after_bad))
    result['metrics']['completeness'] = {
        'before': completeness[0],
        'after': completeness[1],
        'delta': None,
        'change_ratio': None,
        'status': completeness_status,
    }

    phase_names = set(before_phases) | set(after_phases)
    if set(before_phases) != set(after_phases):
        result['missing'].append('phase sets differ')
    for phase_name in sorted(phase_names):
        old, new = before_phases.get(phase_name), after_phases.get(phase_name)
        if old is None or new is None:
            continue
        prefix = f'phase/{phase_name}'
        _record_metric(
            result,
            f'{prefix}/delivery_ratio',
            _number(old.get('delivery_ratio')),
            _number(new.get('delivery_ratio')),
            threshold=limits['delivery_drop'],
            increase=False,
        )
        _record_metric(
            result,
            f'{prefix}/achieved_rps',
            _number(old.get('achieved_rps')),
            _number(new.get('achieved_rps')),
            threshold=limits['throughput_drop'],
            increase=False,
            require_positive=True,
        )
        requests = (_number(old.get('requests')), _number(new.get('requests')))
        successful = (_number(old.get('successful_requests')), _number(new.get('successful_requests')))
        error_rates: list[float | None] = []
        for request_count, successful_count in zip(requests, successful):
            error_rates.append(
                None
                if request_count is None or successful_count is None or request_count <= 0
                else (request_count - successful_count) / request_count
            )
        error_item = _record_metric(result, f'{prefix}/error_rate', error_rates[0], error_rates[1])
        if any(rate is not None and rate > 0 for rate in error_rates):
            error_item['status'] = 'REGRESSION'
            before_bad = [f'{prefix} error_rate > 0'] if error_rates[0] is not None and error_rates[0] > 0 else []
            after_bad = [f'{prefix} error_rate > 0'] if error_rates[1] is not None and error_rates[1] > 0 else []
            result['regressions'].extend(_merge_sided_failures(before_bad, after_bad))

        old_cases, new_cases = old.get('cases'), new.get('cases')
        if not isinstance(old_cases, dict) or not isinstance(new_cases, dict):
            result['missing'].append(f'{prefix} case map is missing')
            continue
        if set(old_cases) != set(new_cases):
            result['missing'].append(f'{prefix} case sets differ')
        for case_name in sorted(set(old_cases) & set(new_cases)):
            old_case, new_case = old_cases[case_name], new_cases[case_name]
            if not isinstance(old_case, dict) or not isinstance(new_case, dict):
                result['missing'].append(f'{prefix}/case/{case_name} is malformed')
                continue
            _record_metric(
                result,
                f'{prefix}/case/{case_name}/p95_seconds',
                _number(old_case.get('p95_seconds')),
                _number(new_case.get('p95_seconds')),
                threshold=limits['p95_increase'],
                require_positive=True,
            )

    process_names = set(result['mixload']['before']['processes']) | set(result['mixload']['after']['processes'])
    if set(result['mixload']['before']['processes']) != set(result['mixload']['after']['processes']):
        result['missing'].append('resource process sets differ')
    for process_name in sorted(process_names):
        old = result['mixload']['before']['processes'].get(process_name, {})
        new = result['mixload']['after']['processes'].get(process_name, {})
        _record_metric(
            result,
            f'process/{process_name}/peak_rss_bytes',
            old.get('rss_bytes'),
            new.get('rss_bytes'),
            threshold=limits['rss_increase'],
            require_positive=True,
        )
        old_cpu, new_cpu = old.get('cpu_seconds'), new.get('cpu_seconds')
        if old_cpu is not None or new_cpu is not None:
            _record_metric(
                result,
                f'process/{process_name}/peak_cpu_seconds',
                old_cpu,
                new_cpu,
                threshold=limits['cpu_increase'],
                require_positive=True,
            )


def _extract_cold_memory(value: dict[str, Any]) -> dict[str, float | None]:
    """Extract Core cold-start PSS/RSS, preferring steady_state.core then first_ready.core."""
    steady_state = value.get('steady_state')
    first_ready = value.get('first_ready')
    has_structured = isinstance(steady_state, dict) or isinstance(first_ready, dict)
    snapshots: list[dict[str, Any]] = []
    for phase in (steady_state, first_ready):
        if isinstance(phase, dict):
            core = phase.get('core')
            if isinstance(core, dict):
                snapshots.append(core)

    extracted: dict[str, float | None] = {}
    for metric_name, keys in _COLD_METRIC_KEYS.items():
        found: float | None = None
        for snapshot in snapshots:
            found = _direct_metric(snapshot, keys)
            if found is not None:
                break
        if found is None and not has_structured:
            found = _number_for_keys(value, set(keys), maximum=True)
        extracted[metric_name] = found
    return extracted


def _load_cold_memory(directory: Path) -> tuple[dict[str, float | None], list[str], bool]:
    path = _resolve_cold_memory(directory)
    if path is None:
        return {'pss_bytes': None, 'rss_bytes': None}, ['core-cold-startup-memory.json'], False
    value = _require_object(_read_json(path), path)
    return _extract_cold_memory(value), [], True


def _gc_files(directory: Path) -> dict[str, Path]:
    for candidate in _GC_DIR_CANDIDATES:
        target = directory / candidate
        if not target.is_dir():
            continue
        files = {path.name: path for path in sorted(target.glob('gc-baseline-*.json')) if path.is_file()}
        if files:
            return files
    return {}


def _compare_gc(result: dict[str, Any], before_path: Path, after_path: Path, limits: dict[str, float]) -> bool:
    before_files, after_files = _gc_files(before_path), _gc_files(after_path)
    if not before_files:
        result['missing'].append('before: gc-baseline-*.json')
    if not after_files:
        result['missing'].append('after: gc-baseline-*.json')
    for name in sorted(set(before_files) | set(after_files)):
        if name not in before_files or name not in after_files:
            result['missing'].append(f'GC artifact pair: {name}')
            continue
        try:
            comparison = compare_gc_reports(
                _require_object(_read_json(before_files[name]), before_files[name]),
                _require_object(_read_json(after_files[name]), after_files[name]),
            )
        except (BaselineError, KeyError, TypeError, ValueError) as exc:
            raise BaselineError(f'{name}: invalid GC comparison ({exc})') from exc
        result.setdefault('gc', {})[name] = comparison
        for metric_name, raw in comparison['metrics'].items():
            before = raw.get('before')
            after = raw.get('after')
            delta = raw.get('delta')
            ratio = raw.get('delta_pct')
            ratio = ratio / 100 if ratio is not None else None
            status = 'OK' if before is not None and after is not None and ratio is not None else 'MISSING'
            metric = {
                'before': before,
                'after': after,
                'delta': delta,
                'change_ratio': ratio,
                'status': status,
            }
            result['metrics'][f'{name}:{metric_name}'] = metric
            if status == 'MISSING':
                result['missing'].append(f'GC metric: {name}/{metric_name}')
            elif metric_name == 'scan_median_ms' and ratio > limits['gc_scan_increase']:
                metric['status'] = 'REGRESSION'
                result['regressions'].append(
                    f'{name} GC scan increased by {ratio * 100:.1f}% (limit {limits["gc_scan_increase"] * 100:.1f}%)'
                )
        warnings = comparison.get('warnings', [])
        result.setdefault('warnings', []).extend(f'{name}: {warning}' for warning in warnings)
        result['errors'].extend(f'{name}: {warning}' for warning in warnings)
        result['missing'].extend(f'GC warning: {name}: {warning}' for warning in warnings)
    return bool(before_files or after_files)


def compare_baselines(
    before: str | Path,
    after: str | Path,
    *,
    thresholds: dict[str, float] | None = None,
    sections: Iterable[str] | str | None = None,
) -> dict[str, Any]:
    """Compare two artifact directories and return a structured verdict."""
    before_path, after_path = Path(before), Path(after)
    if not before_path.is_dir() or not after_path.is_dir():
        raise BaselineError('BEFORE and AFTER must both be directories')
    selected_sections = _normalize_sections(sections)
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
        'sections': list(selected_sections),
        'thresholds': limits,
        'metrics': {},
        'regressions': [],
        'missing': [],
        'errors': [],
        'warnings': [],
    }
    any_found = False

    if 'mixload' in selected_sections:
        before_mix = _load_mixload(before_path)
        after_mix = _load_mixload(after_path)
        any_found = any_found or before_mix[3] or after_mix[3]
        _compare_mixload(result, before_mix, after_mix, limits)

    if 'cold' in selected_sections:
        before_cold, before_missing, before_cold_found = _load_cold_memory(before_path)
        after_cold, after_missing, after_cold_found = _load_cold_memory(after_path)
        any_found = any_found or before_cold_found or after_cold_found
        result['missing'].extend(f'before: {item}' for item in before_missing)
        result['missing'].extend(f'after: {item}' for item in after_missing)
        if before_cold_found or after_cold_found:
            for metric, limit_name in (('pss_bytes', 'pss_increase'), ('rss_bytes', 'rss_increase')):
                _record_metric(
                    result,
                    f'cold/{metric}',
                    before_cold[metric],
                    after_cold[metric],
                    threshold=limits[limit_name],
                    require_positive=True,
                )

    if 'gc' in selected_sections:
        any_found = _compare_gc(result, before_path, after_path, limits) or any_found

    if not any_found:
        result['missing'].append('no comparable baseline artifacts found')
    result['regressions'] = list(dict.fromkeys(result['regressions']))
    result['missing'] = list(dict.fromkeys(result['missing']))
    if result['regressions']:
        result['status'] = result['outcome'] = 'REGRESSION'
        result['passed'] = False
    elif result['missing']:
        result['status'] = result['outcome'] = 'INCOMPLETE'
        result['passed'] = False
    return result


compare = compare_baselines


def _display(value: Any) -> str:
    if value is None:
        return 'MISSING'
    if isinstance(value, float):
        return f'{value:g}'
    return str(value)


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        f'# Baseline comparison: **{result["status"]}**',
        '',
        f'BEFORE: `{result["before"]}`',
        f'AFTER: `{result["after"]}`',
        '',
        '| Metric | BEFORE | AFTER | Change | Status |',
        '| --- | ---: | ---: | ---: | --- |',
    ]
    for name, item in result['metrics'].items():
        ratio = item.get('change_ratio')
        change = '—' if ratio is None else f'{ratio * 100:+.1f}%'
        lines.append(
            f'| `{name}` | {_display(item.get("before"))} | {_display(item.get("after"))} | '
            f'{change} | {item.get("status", "MISSING")} |'
        )
    for label, entries in (
        ('Regressions', result['regressions']),
        ('Missing', result['missing']),
        ('Warnings', [f'WARNING: {entry}' for entry in result['warnings']]),
    ):
        if entries:
            lines.extend(['', f'## {label}', *[f'- {entry}' for entry in entries]])
    return '\n'.join(lines) + '\n'


def _nonnegative(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError('must be a finite nonnegative number')
    return value


def _parse_sections(text: str) -> tuple[str, ...]:
    try:
        return _normalize_sections(text)
    except BaselineError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path, metavar='BEFORE')
    parser.add_argument('after', type=Path, metavar='AFTER')
    parser.add_argument('--output', type=Path, help='write the Markdown summary to this path')
    parser.add_argument('--json', action='store_true', help='print structured JSON instead of Markdown')
    parser.add_argument(
        '--sections',
        type=_parse_sections,
        default=None,
        help='comma-separated required sections to compare (default: mixload,cold,gc)',
    )
    for name, default in DEFAULT_THRESHOLDS.items():
        parser.add_argument(f'--{name.replace("_", "-")}', type=_nonnegative, default=default)
    args = parser.parse_args(argv)
    thresholds = {name: getattr(args, name) for name in DEFAULT_THRESHOLDS}
    try:
        result = compare_baselines(args.before, args.after, thresholds=thresholds, sections=args.sections)
    except (BaselineError, OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    markdown = render_markdown(result)
    if args.output:
        args.output.write_text(markdown, encoding='utf-8')
    if args.json:
        print(json.dumps(result, indent=2, allow_nan=False))
    else:
        print(markdown, end='')
    return 0 if result['status'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
