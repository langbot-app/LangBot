"""Validate the saved evidence contract for a long real-clock soak run."""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from tools.base.common import percentile
from tools.capabilities.mixload_pacing import planned_group_slots

MIN_DURATION_SECONDS = 65 * 60
REQUIRED_TARGETS = ('core', 'runtime', 'box')
REQUIRED_METRICS = ('rss_bytes', 'open_fds', 'threads')


def _read_json(path: Path, errors: list[str]) -> Mapping:
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        errors.append(f'{path}: cannot read JSON ({exc})')
        return {}
    if not isinstance(value, Mapping):
        errors.append(f'{path}: expected a JSON object')
        return {}
    return value


def _valid_measurement(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _request_latencies(path, sequence, planned):
    times = {case: [] for case in sequence}
    statuses = {case: Counter() for case in sequence}
    slots = set()
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            case, slot, seconds = row['case'], row['offered_slot'], row['seconds']
            if (
                type(slot) is not int
                or not 0 <= slot < planned
                or slot in slots
                or sequence[slot % len(sequence)] != case
            ):
                raise ValueError('invalid, duplicate or misassigned request slot')
            if not _valid_measurement(seconds):
                raise ValueError(f'{case}: invalid latency')
            statuses[case][row['status']] += 1
            # Match the traffic recorder's successful-response percentiles.
            # Every received row still counts towards admission.
            if row['status'] == 'ok':
                times[case].append(seconds)
            slots.add(slot)
    return times, statuses, len(slots)


def _case_metrics(root, summary, errors):
    """Audit per-family receipts independently of the aggregate delivery floor."""
    folder = root / 'gate/suite'
    profile = _read_json(folder / 'profile.json', errors)
    (plan,) = profile['phases']
    weights = plan['scenario_weights']
    if plan['name'] != 'long-soak' or plan['duration_seconds'] != summary['duration_requested_seconds']:
        raise ValueError('measurement does not match long-soak profile')
    # The workflow pins this mix. Do not infer required traffic from whatever arrived.
    expected = {'chat', 'box', 'rag_chat', 'media_chat'}
    if {name for name, _ in weights} != expected or len(weights) != len(expected):
        raise ValueError('missing or unexpected scenario in long-soak profile')
    if not all(type(weight) is int and weight > 0 for _, weight in weights) or sum(dict(weights).values()) > 1000:
        raise ValueError('invalid scenario weights')
    sequence = [name for name, weight in weights for _ in range(weight)]
    planned = planned_group_slots(plan['duration_seconds'], plan['rps'], plan.get('max_requests'))
    floor = plan['min_delivery_ratio']
    mode = profile['performance_mode']
    if (
        not _valid_measurement(floor)
        or not 0 < floor <= 1
        or mode not in ('observe', 'gate')
        or summary['performance_mode'] != mode
    ):
        raise ValueError('invalid delivery floor or performance mode')
    limits = profile['thresholds']['max_p95_seconds']
    if not isinstance(limits, Mapping) or any(not _valid_measurement(v) for v in limits.values()):
        raise ValueError('invalid P95 limits')
    if set(summary['slot_accounting']) != expected or set(summary['cases']) != expected:
        raise ValueError('missing or unexpected scenario in measurement')
    times, statuses, count = _request_latencies(folder / 'long-soak/requests.jsonl', sequence, planned)
    if count != summary['requests'] or planned != summary['planned_requests']:
        raise ValueError('requested or offered totals do not match the workload')
    turns, remainder = divmod(planned, len(sequence))
    results = {}
    for case, samples in times.items():
        offered = turns * sequence.count(case) + sequence[:remainder].count(case)
        admitted = statuses[case].total()
        counters = summary['slot_accounting'][case]
        stats = summary['cases'][case]
        if len(samples) != admitted:
            errors.append(f'{case}: {admitted - len(samples)} failed requests or unknown outcomes')
        if (
            not samples
            or counters['offered'] != offered
            or counters['admitted'] != admitted
            or counters['not_admitted'] != offered - admitted
            or stats['requests'] != admitted
        ):
            raise ValueError(f'{case}: missing samples or inconsistent slot accounting')
        if stats['status'] != statuses[case]:
            errors.append(f'{case}: request status counts do not match receipts')
        p95, p99 = percentile(samples, 0.95), percentile(samples, 0.99)
        if (stats['p95_seconds'], stats['p99_seconds']) != (p95, p99):
            errors.append(f'{case}: reported P95/P99 differs from request evidence')
        ratio = admitted / offered
        if ratio < floor:
            errors.append(f'{case}: delivery {admitted}/{offered} ({ratio:.2%}) below {floor:.2%}')
        # The built-in workflow is observe-only for latency. A reference limit
        # on another mix is not an SLA. A gated profile must enforce its limit.
        limit = limits.get(case)
        if mode == 'gate' and limit is not None and p95 > limit:
            errors.append(f'{case}: P95 {p95:g}s exceeds {limit:g}s')
        results[case] = {
            'offered': offered,
            'admitted': admitted,
            'successful': len(samples),
            'delivery_ratio': ratio,
            'floor': floor,
            'p95_seconds': p95,
            'p99_seconds': p99,
            'p95_limit': limit,
            'mode': mode,
        }
    return results


def validate_long_soak_evidence(
    run_root: str | Path,
    *,
    minimum_duration_seconds=MIN_DURATION_SECONDS,
    case_metrics: dict | None = None,
):
    """Return blocking evidence errors from a completed regression run."""

    root = Path(run_root)
    errors: list[str] = []
    gate = _read_json(root / 'gate/gate.json', errors)
    suite = _read_json(root / 'gate/suite/summary.json', errors)
    if gate.get('passed') is not True:
        errors.append('gate verdict did not pass')
    if suite.get('passed') is not True:
        errors.append('suite verdict did not pass')

    phases = suite.get('phases')
    if not isinstance(phases, list) or not phases:
        errors.append('suite verdict has no measured phases')
        return errors

    long_soak_phases = []
    for phase in phases:
        if not isinstance(phase, Mapping):
            errors.append('suite verdict contains a non-object phase')
            continue
        name = phase.get('name', '<unnamed>')
        if name == 'long-soak':
            long_soak_phases.append(phase)
            try:
                observed = _case_metrics(root, phase, errors)
            except (OSError, KeyError, ValueError, TypeError, OverflowError) as exc:
                errors.append(f'{name}: incomplete case evidence ({exc})')
            else:
                if case_metrics is not None:
                    case_metrics.update(observed)
        duration = phase.get('duration_requested_seconds')
        elapsed = phase.get('load_elapsed_seconds')
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration < minimum_duration_seconds:
            errors.append(f'{name}: duration_requested_seconds is below the long-soak minimum')
        elif type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < duration:
            errors.append(f'{name}: load_elapsed_seconds does not reach the requested duration')
        if (
            type(phase.get('health_samples')) is not int
            or phase['health_samples'] <= 0
            or phase.get('health_failures') != 0
        ):
            errors.append(f'{name}: incomplete health sampling')
        if phase.get('observation_failures', 0) or phase.get('sampling_errors'):
            errors.append(f'{name}: resource sampling failed')
        requests = phase.get('requests')
        if type(requests) is not int or requests <= 0 or requests != phase.get('successful_requests'):
            errors.append(f'{name}: request error rate is non-zero or no requests ran')
        if phase.get('group_failures'):
            errors.append(f'{name}: group contract failures present')
        ledger = phase.get('ledger_closeout')
        if (
            not isinstance(ledger, Mapping)
            or ledger.get('matched') is not True
            or requests != phase.get('verified_runs')
            or requests != ledger.get('expected_count')
            or requests != ledger.get('actual_count')
        ):
            errors.append(f'{name}: ledger closeout did not match')

        resources = phase.get('resources')
        if not isinstance(resources, Mapping):
            errors.append(f'{name}: resource verdict is missing')
            continue
        for field in ('errors', 'incomplete'):
            values = resources.get(field)
            if not isinstance(values, list) or values:
                errors.append(f'{name}: resource verdict contains errors or incomplete evidence')
        targets = resources.get('targets')
        if not isinstance(targets, Mapping):
            errors.append(f'{name}: resource targets are missing')
            continue
        for target in REQUIRED_TARGETS:
            metrics = targets.get(target)
            if not isinstance(metrics, Mapping):
                errors.append(f'{name}: missing {target} resource evidence')
                continue
            for metric in REQUIRED_METRICS:
                evidence = metrics.get(metric)
                if not isinstance(evidence, Mapping):
                    errors.append(f'{name}: missing {target}/{metric} resource evidence')
                    continue
                before, after, limit = (
                    evidence.get(key) for key in ('baseline_median', 'cooldown_median', 'allowance')
                )
                if not all(_valid_measurement(v) for v in (before, after, limit)) or after - before != evidence.get(
                    'growth'
                ):
                    errors.append(f'{name}: inconsistent {target}/{metric} resource evidence')
                elif after - before > limit:
                    errors.append(f'{name}: retained {target}/{metric} growth exceeds allowance')

    if len(long_soak_phases) != 1 or len(phases) != 1:
        errors.append('suite verdict must contain exactly one long-soak phase')
    return errors
