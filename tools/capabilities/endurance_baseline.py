"""Compare Daily Endurance phases independently of the suite's observe mode."""

import hashlib
import json
import math
import re
from pathlib import Path
from statistics import median

from tools.base.common import percentile
from tools.capabilities.box_rss_shadow import compare_box_rss, has_box_samples, measure_box_rss
from tools.capabilities.baseline_compare import (
    BaselineError,
    DEFAULT_THRESHOLDS,
    _number,
    _read_jsonl,
    _record_metric,
)

NIGHTLY = Path(__file__).resolve().parents[1] / 'profiles/nightly-pressure.json'
CASES = ('chat', 'rag_chat', 'box')
LIMITS = {
    'delivery': DEFAULT_THRESHOLDS['delivery_drop'],
    'rps': DEFAULT_THRESHOLDS['throughput_drop'],
    'p95': 0.20,
    'rss': DEFAULT_THRESHOLDS['rss_increase'],
    'gc': DEFAULT_THRESHOLDS['gc_scan_increase'],
}


def _require(condition, reason):
    if not condition:
        raise BaselineError(reason)


def _load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _run(path, backend):
    # upload-artifact can preserve either the lane root or its parent.
    lane = 'daily-pg' if backend == 'postgresql' else 'daily'
    choices = [path, *(root / 'mixed/run' for root in (path, path / lane, path / '.qa' / lane))]
    matches = [folder for folder in choices if (folder / 'gate/gate.json').is_file()]
    _require(len(matches) == 1, 'missing or ambiguous mixed run')
    return matches[0]


def _contract(root, backend, phases, hosted, box_backend):
    gate = root / 'gate'
    verdict = _load(gate / 'gate.json')
    _require(verdict.get('suite') == 'endurance' and verdict.get('database_backend') == backend, 'wrong suite/backend')
    _require(
        box_backend in ('docker', 'opensandbox') and verdict.get('box_backend') == box_backend, 'wrong Box backend'
    )
    if box_backend == 'opensandbox':
        evidence = _load(root / 'opensandbox.json')
        _require(
            evidence['database'] == backend and evidence['peak_sampled_sandboxes'] > 0, 'missing OpenSandbox evidence'
        )
    _require(verdict.get('passed') is True and _load(gate / 'mixed.json').get('passed') is True, 'business gate failed')
    _require(not (root / 'perf').exists(), 'traced load is diagnostic only')
    suite = gate / 'suite'
    summary = _load(suite / 'summary.json')
    _require(summary.get('passed') is True, 'suite failed')
    _require([p['name'] for p in summary['phases']] == [p['name'] for p in phases], 'phase set or order differs')
    contract = _load(suite / 'workload.json')
    _require(contract.get('phases') == phases and contract.get('verified_runs') is True, 'load or verification differs')
    for key in ('mock_scenarios_sha256', 'oracle_sha256', 'timing_contract', 'resources', 'cases'):
        _require(contract.get(key), f'missing workload fingerprint {key}')
    host = contract['observer_host']
    _require(host.get('machine') and host.get('cpus') and host.get('name'), 'missing observer identity')
    if hosted:
        # GitHub-hosted VMs are ephemeral. Keep architecture and CPU count.
        del host['name']
    plugins = _load(root / 'plugins/manifest.json')['plugins']
    _require(plugins and all(p.get('id') and p.get('version') for p in plugins), 'missing plugin identity')
    contract['plugins'] = sorted((p['id'], p['version']) for p in plugins)
    manifest = _load(gate / 'run-manifest.json')
    _require(manifest.get('completeness') == 'complete', 'incomplete run manifest')
    return contract, manifest['run_id']


def _valid(value, *, positive=False):
    return _number(value) is not None and (value > 0 if positive else value >= 0)


def _resources(directory, phase, count, elapsed, *, baseline):
    rows = _read_jsonl(directory / 'resources.jsonl')
    load = [s for s in rows if s.get('phase') == 'load']
    cooldown = [s for s in rows if s.get('phase') == 'cooldown']
    _require(len(load) >= 5 and len(cooldown) >= 5, 'insufficient resource samples')
    times = [s['elapsed'] for s in rows]
    _require(all(_valid(t) for t in times) and times == sorted(times), 'invalid resource clock')
    _require(load[0]['elapsed'] <= 10 and load[-1]['elapsed'] >= elapsed - 10, 'short load samples')
    _require(abs(cooldown[0]['elapsed'] - elapsed) <= 10, 'load clock differs from observed cooldown')
    _require(all(b - a <= 15 for a, b in zip(times, times[1:])), 'gap in resource observations')
    _require(cooldown[-1]['elapsed'] - cooldown[0]['elapsed'] >= phase['cooldown_seconds'] - 10, 'short cooldown')
    result = {}
    tail = [s for s in cooldown if s['elapsed'] >= cooldown[-1]['elapsed'] - 30]
    _require(len(tail) >= 5, 'insufficient cooldown tail')
    for process in ('core', 'runtime', 'box'):
        peak = [row['targets'][process]['rss_bytes'] for row in load]
        recovery = [row['targets'][process]['rss_bytes'] for row in tail]
        _require(all(_valid(v, positive=True) for v in peak + recovery), 'invalid RSS samples')
        result[f'{process}/peak_rss_bytes'] = max(peak)
        result[f'{process}/cooldown_rss_bytes'] = median(recovery)

    # New Core builds expose process-wide counters even without --perf-trace.
    # Read the first cooldown sample to include the final in-flight requests.
    samples = [row['health']['core'] for row in [*load, cooldown[0]]]
    prefix = 'body.resources.gc.process.'
    if baseline and not any(key.startswith(prefix) for sample in samples for key in sample):
        return result
    total = 0
    for generation in range(3):
        key = f'{prefix}gen{generation}.duration_ms_total'
        values = [sample.get(key) for sample in samples]
        _require(all(_valid(v) for v in values) and values == sorted(values), 'missing or reset Core GC counters')
        total += values[-1] - values[0]
    _require(total > 0, 'no observed Core GC time')
    result['core/gc_ms_per_ok'] = total / count
    return result


def _measure(root, phase, *, baseline):
    directory = root / 'gate/suite' / phase['name']
    summary = _load(directory / 'summary.json')
    rows = _read_jsonl(directory / 'requests.jsonl')
    duration, rate = phase['duration_seconds'], phase['rps']
    plan = math.ceil(duration * rate)
    groups = summary['groups']
    _require(
        summary['duration_requested_seconds'] == duration
        and summary['target_rps'] == rate
        and summary['workers'] == phase['workers']
        and summary['cooldown_seconds'] == phase['cooldown_seconds']
        and groups['configured'] == phase['groups']
        and groups['members_per_group'] == phase['members_per_group']
        and summary['request_limit'] is None
        and not summary.get('arrival_mode')
        and not summary.get('slot_accounting'),
        'phase geometry differs',
    )
    count = len(rows)
    _require(
        summary['verification_enabled'] is True
        and summary['ledger_closeout']['matched'] is True
        and summary['requests'] == summary['successful_requests'] == summary['verified_runs'] == count
        and summary['runner_requests'] == count
        and summary['planned_requests'] == plan
        and math.isclose(summary['delivery_ratio'], count / plan),
        'request or ledger accounting differs',
    )
    elapsed = summary['load_elapsed_seconds']
    _require(_valid(elapsed) and elapsed >= duration, 'short or invalid elapsed time')
    runs = set()
    for row in rows:
        run = row['run']['run_id']
        _require(isinstance(run, str) and run and run not in runs, 'missing or repeated Run')
        runs.add(run)
        _require(row['status'] == 'ok' and row['case'] in CASES, 'failed or unexpected request')
        _require(_valid(row['elapsed']) and _valid(row['seconds'], positive=True), 'invalid HTTP timings')
        _require(row['elapsed'] + row['seconds'] <= elapsed, 'load clock excludes HTTP drain')
    metrics = {'delivery_ratio': count / plan, 'success_rps': count / elapsed}
    for case in CASES:
        times = [row['seconds'] for row in rows if row['case'] == case]
        _require(len(times) >= 30, f'{case} needs at least 30 successful receipts')
        metrics[f'{case}/http_p95_s'] = percentile(times, 0.95)
    if duration >= 900:
        # Isolate sustained-load deterioration hidden by a fast first half.
        late = sum(duration / 2 <= row['elapsed'] < duration for row in rows)
        metrics['second_half_dispatch_rps'] = late / (duration / 2)
    metrics.update(_resources(directory, phase, count, elapsed, baseline=baseline))
    # A new series must be usable as the next run's reference, even though
    # there is no relative comparison to validate the metrics on this run.
    for key, value in metrics.items():
        _require(_valid(value, positive=True), f'invalid metric {key}')
    return metrics, (sum(row['case'] == 'box' for row in rows), elapsed)


def _limit(metric):
    if metric == 'delivery_ratio':
        return 'delivery'
    if metric.endswith('_rps'):
        return 'rps'
    if metric.endswith('_rss_bytes'):
        return 'rss'
    return 'gc' if metric.endswith('gc_ms_per_ok') else 'p95'


# Direction matters. These identify the plugin IDs and expanded resources
# on either side of a workload migration, not particular run IDs or versions.
REVIEWED_MIGRATIONS = {
    (
        'f4d3036e1e4ce0d70004c6f072db7db0f2741542200804fe636bc16630bc68f5',
        'f475625a7b2a2d853cc686bffd3a639fd2b62b27579d97c1f2d510c347759ef2',
    ): 'GeneralParsers moved into LangRAG (#3929)',
    (
        'f475625a7b2a2d853cc686bffd3a639fd2b62b27579d97c1f2d510c347759ef2',
        '0b9240230b40596bfee694c22e0ac06fa150acbd6287ea05070df39d52a50d1b',
    ): 'Removed legacy model capability flags (#4170)',
}


def _resource_key(contract):
    ids = sorted(name for name, _ in contract['plugins'])
    data = json.dumps([ids, contract['resources']], sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _components(contract):
    oracles = contract['oracle_sha256']
    plugins = contract['plugins']
    _require(
        isinstance(oracles, dict) and all(re.fullmatch('[0-9a-f]{64}', v) for v in oracles.values()),
        'invalid oracle',
    )
    _require(all(isinstance(v, str) and v for pair in plugins for v in pair), 'invalid plugin')
    return set(oracles), [name for name, _ in plugins]


def compare_endurance(
    before, after, *, backend, box_backend='docker', profile=NIGHTLY, hosted=False, allow_series_start=False
):
    """A missing, failed or incompatible pair never counts as a pass."""
    result = dict(
        before=str(before),
        after=str(after),
        backend=backend,
        box_backend=box_backend,
        thresholds=LIMITS,
        metrics={},
        missing=[],
        regressions=[],
        warnings=[],
    )
    context = 'load profile'
    try:
        phases = _load(profile)['phases']
        _require(phases and len({p['name'] for p in phases}) == len(phases), 'empty or duplicate phases')
        roots, contracts, ids = [], [], []
        for context, path in [('baseline', before), ('candidate', after)]:
            root = _run(Path(path), backend)
            contract, identity = _contract(root, backend, phases, hosted, box_backend)
            roots.append(root)
            contracts.append(contract)
            ids.append(identity)
        context = 'pair'
        _require(all(ids) and ids[0] != ids[1], 'missing or identical run IDs')
        series_change = []
        migration = None
        if contracts[0] != contracts[1]:
            # Only report known field names, never values or arbitrary artifact keys.
            fields = (
                'cases',
                'mock_scenarios_sha256',
                'observer_host',
                'oracle_sha256',
                'phases',
                'plugins',
                'resource_limits',
                'resources',
                'thresholds',
                'timing_contract',
                'verified_runs',
            )
            before_contract, after_contract = contracts
            differences = {
                k
                for k in before_contract.keys() | after_contract.keys()
                if k not in before_contract or k not in after_contract or before_contract[k] != after_contract[k]
            }
            changed = [key for key in fields if key in differences]
            compatible = False
            if 'resources' in differences:
                keys = tuple(_resource_key(contract) for contract in contracts)
                result['resource_keys'] = {'baseline': keys[0], 'candidate': keys[1]}
                migration = REVIEWED_MIGRATIONS.get(keys)
            if allow_series_start and differences <= {'oracle_sha256', 'plugins', 'resources'}:
                (old_oracles, old_plugins), (new_oracles, new_plugins) = map(_components, contracts)
                versions_only = 'resources' not in differences and old_plugins == new_plugins
                compatible = old_oracles == new_oracles and (versions_only or migration is not None)
            if not compatible:
                raise BaselineError('fingerprints differ: ' + (', '.join(changed) or 'other workload fields'))
            series_change = changed
        validate_new_series = (
            series_change and box_backend == 'docker' and any(has_box_samples(root, phases) for root in roots)
        )
        traffic = {}
        for phase in phases:
            name = phase['name']
            context = f'baseline/{name}'
            old, before_work = _measure(roots[0], phase, baseline=True)
            context = f'candidate/{name}'
            new, after_work = _measure(roots[1], phase, baseline=False)
            traffic[name] = before_work, after_work
            attained = new['success_rps'] / phase['rps']
            if attained < 1:
                result['warnings'].append(
                    f'{name} delivered {new["delivery_ratio"]:.1%} of planned requests and achieved '
                    f'{attained:.1%} of target RPS including drain. A relative pass does not certify capacity.'
                )
            if series_change:
                # Only the candidate will become a reference. Never compare across series.
                if validate_new_series:
                    measure_box_rss(roots[1] / 'gate/suite' / name)
                continue
            for key, value in new.items():
                if key not in old:
                    result['warnings'].append(
                        f'{name} legacy baseline lacks Core GC counters. GC comparison unavailable.'
                    )
                    continue
                limit = _limit(key)
                # A single full collection can move between adjacent short phases.
                # Compare all counters, and enforce GC cost on the sustained phase.
                short_gc = limit == 'gc' and phase['duration_seconds'] < 900
                # Docker attribution needs the validated one-second observations on both sides.
                box_peak = box_backend == 'docker' and key == 'box/peak_rss_bytes'
                item = _record_metric(
                    result,
                    f'{name}/{key}',
                    old[key],
                    value,
                    threshold=None if short_gc or box_peak else LIMITS[limit],
                    increase=limit not in ('rps', 'delivery'),
                    require_positive=True,
                )
                if short_gc and (item.get('change_ratio') or 0) > LIMITS['gc']:
                    result['warnings'].append(f'{name} Core GC cost increased in a short phase.')
        if series_change:
            result.update(status='BASELINE_ONLY', passed=False, changed_fields=series_change)
            if migration:
                result['migration'] = migration
                result['warnings'].append('Reviewed workload migration: ' + migration)
            result['warnings'].append(
                'Starting a new series after changes to '
                + ', '.join(series_change)
                + '. No relative performance verdict.'
            )
            return result
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        # Never include raw artifact data or credentials in the CI summary.
        reason = str(exc) if isinstance(exc, BaselineError) else type(exc).__name__
        result['missing'].append(f'{context} {reason}')
    if box_backend == 'docker':
        if result['missing']:
            result['box_rss_shadow'] = {'status': 'INCOMPLETE', 'enforced': False, 'phases': {}}
        else:
            result['box_rss_shadow'] = compare_box_rss(roots, phases, result, traffic, LIMITS['rss'])
    status = 'INCOMPLETE' if result['missing'] else 'REGRESSION' if result['regressions'] else 'PASS'
    result.update(status=status, passed=status == 'PASS')
    return result
