"""Validate Box observations once for the raw shadow report and the Daily gate."""

import json
import math
from pathlib import Path

from tools.capabilities.baseline_compare import _comparison, _read_jsonl, _record_metric
from tools.capabilities.box_rss_gate import WINDOW, apply_load_gate, windows


class InvalidSample(ValueError):
    """Only fixed diagnostic strings from this class may reach a report."""


def _positive(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def _identity(row):
    pair = row['pid'], row['start_ticks']
    if not all(type(v) is int and v > 0 for v in pair):
        raise InvalidSample('invalid Box process identity')
    return pair


def measure_box_rss(directory: Path):
    """Measure one phase even if no comparable earlier Daily is available."""
    return _load_samples(directory)[0]


def _load_samples(directory):
    samples = _read_jsonl(directory / 'box-rss.jsonl')
    # The observer surrounds the traffic subprocess. Use its actual load
    # clock, including drain, to exclude startup and cooldown samples.
    reference = _read_jsonl(directory / 'resources.jsonl')
    start = reference[0]['time'] - reference[0]['elapsed']
    duration = json.loads((directory / 'summary.json').read_text())['load_elapsed_seconds']
    identities = set()
    coarse_peak = 0
    for row in reference:
        box = row['targets']['box']
        if row['phase'] == 'load':
            if not _positive(box['rss_bytes']):
                raise InvalidSample('invalid legacy RSS sample')
            coarse_peak = max(coarse_peak, box['rss_bytes'])
        # read_process_snapshot omits both identity fields with the CPU
        # counters if a child exits mid-read. Require a unique known root.
        if 'pid' in box or 'start_ticks' in box:
            identities.add(_identity(box))
        if not _positive(row['time']) or abs(row['time'] - start - row['elapsed']) > 0.5:
            raise InvalidSample('inconsistent phase clock')
    if not identities or not coarse_peak:
        raise InvalidSample('missing reference load or process identity')
    if len(identities) != 1:
        raise InvalidSample('Box process changed')
    (identity,) = identities

    if not all(_positive(s['time']) for s in samples):
        raise InvalidSample('invalid sample clock')
    load = [s for s in samples if start <= s['time'] < start + duration]
    if len(load) < WINDOW or load[0]['time'] - start > 1.5 or start + duration - load[-1]['time'] > 1.5:
        raise InvalidSample('incomplete load coverage')
    for i, sample in enumerate(load):
        if 'error' in sample or _identity(sample) != identity:
            raise InvalidSample('unavailable or changed Box process')
        if not all(
            type(sample[k]) is int and 0 < sample[k] < 2**63 for k in ('rss_bytes', 'root_rss_bytes', 'processes')
        ):
            raise InvalidSample('invalid Box sample')
        if sample['root_rss_bytes'] > sample['rss_bytes'] or (sample['processes'] == 1) != (
            sample['root_rss_bytes'] == sample['rss_bytes']
        ):
            raise InvalidSample('invalid Box process tree')
        if i and not 0.5 <= sample['time'] - load[i - 1]['time'] <= 1.5:
            raise InvalidSample('gap or duplicate in one-second samples')
        if i >= WINDOW - 1 and abs(sample['time'] - load[i - WINDOW + 1]['time'] - (WINDOW - 1)) > 0.5:
            raise InvalidSample('inconsistent 30-second window')

    # A window advances by one sample. Never bridge gaps or impute missing RSS.
    series = windows([(s['rss_bytes'], s['processes'] - 1) for s in load])
    end, (best, _) = max(enumerate(series, WINDOW - 1), key=lambda row: row[1][0])
    peak = max(load, key=lambda s: s['rss_bytes'])
    summary = {
        'samples': len(load),
        'legacy_peak_rss_bytes': coarse_peak,
        'max_30s_mean_bytes': best,
        'window_end_seconds': load[end]['time'] - start,
        'peak_rss_bytes': peak['rss_bytes'],
        'peak_elapsed_seconds': peak['time'] - start,
        'peak_root_rss_bytes': peak['root_rss_bytes'],
        'peak_processes': peak['processes'],
    }
    return summary, (load, [row['targets']['box'] for row in reference if row['phase'] == 'load'])


def has_box_samples(root, phases):
    return any((root / 'gate/suite' / p['name'] / 'box-rss.jsonl').exists() for p in phases)


def compare_box_rss(roots, phases, result, traffic, limit):
    """Reuse the verified legacy peak and cooldown. Only the load rule changes."""
    metrics = result['metrics']
    results = {}
    paired = set()
    legacy = not has_box_samples(roots[0], phases)
    unobserved = legacy and not has_box_samples(roots[1], phases)
    for phase in phases:
        name = phase['name']
        item = results[name] = {'status': 'INCOMPLETE'}
        peak = metrics[f'{name}/box/peak_rss_bytes']
        cooldown = metrics[f'{name}/box/cooldown_rss_bytes']
        item.update(peak_change_ratio=peak['change_ratio'], cooldown_change_ratio=cooldown['change_ratio'])
        try:
            old, new = (root / 'gate/suite' / name for root in roots)
            source = 'candidate'
            if unobserved:
                item['status'] = 'NO_BASELINE'
                continue
            item['candidate'], candidate = _load_samples(new)
            source = 'baseline'
            if legacy:
                item['status'] = 'NO_BASELINE'
                continue
            item['baseline'], baseline = _load_samples(old)
            for key, metric in [('sustained', 'max_30s_mean_bytes'), ('sampled_peak', 'peak_rss_bytes')]:
                change = _comparison(item['baseline'][metric], item['candidate'][metric])
                item[f'{key}_change_ratio'] = change['change_ratio']
            if item['sustained_change_ratio'] > limit or cooldown['change_ratio'] > limit:
                item['status'] = 'REGRESSION'
            elif max(peak['change_ratio'], item['sampled_peak_change_ratio']) > limit:
                item['status'] = 'WARN'
            else:
                item['status'] = 'PASS'
        except InvalidSample as exc:
            item['reason'] = f'{source} {exc}'
        except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError, RecursionError):
            item['reason'] = f'{source} missing or malformed RSS evidence'
        else:
            apply_load_gate(result, name, (baseline, candidate), traffic[name], limit)
            paired.add(name)
    for name, item in results.items():
        if name in paired:
            continue
        key = f'{name}/box/peak_rss_bytes'
        peak = metrics[key]
        _record_metric(result, key, peak['before'], peak['after'], threshold=limit)
        if item['status'] == 'INCOMPLETE':
            result['missing'].append(f'{name}/box: {item["reason"]}')
        else:
            result['warnings'].append(f'{name}/box: no one-second baseline. Using the unadjusted peak.')
    statuses = {r['status'] for r in results.values()}
    if 'NO_BASELINE' in statuses and len(statuses) > 1:
        statuses.add('INCOMPLETE')
    status = next(s for s in ('INCOMPLETE', 'NO_BASELINE', 'REGRESSION', 'WARN', 'PASS') if s in statuses)
    return {'status': status, 'enforced': False, 'phases': results}
