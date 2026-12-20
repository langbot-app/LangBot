"""Compare sustained Docker Box RSS without changing the Daily gate."""

import json
import math
from pathlib import Path

from tools.capabilities.baseline_compare import _comparison, _read_jsonl


WINDOW = 30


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
        if sample['root_rss_bytes'] > sample['rss_bytes']:
            raise InvalidSample('invalid Box process tree')
        if i and not 0.5 <= sample['time'] - load[i - 1]['time'] <= 1.5:
            raise InvalidSample('gap or duplicate in one-second samples')
        if i >= WINDOW - 1 and abs(sample['time'] - load[i - WINDOW + 1]['time'] - (WINDOW - 1)) > 0.5:
            raise InvalidSample('inconsistent 30-second window')

    # A window advances by one sample. Never bridge gaps or impute missing RSS.
    values = [s['rss_bytes'] for s in load]
    total = best = sum(values[:WINDOW])
    end = WINDOW - 1
    for i in range(WINDOW, len(load)):
        total += values[i] - values[i - WINDOW]
        if total > best:
            best, end = total, i
    peak = max(load, key=lambda s: s['rss_bytes'])
    return {
        'samples': len(load),
        'legacy_peak_rss_bytes': coarse_peak,
        'max_30s_mean_bytes': best / WINDOW,
        'window_end_seconds': load[end]['time'] - start,
        'peak_rss_bytes': peak['rss_bytes'],
        'peak_elapsed_seconds': peak['time'] - start,
        'peak_root_rss_bytes': peak['root_rss_bytes'],
        'peak_processes': peak['processes'],
    }


def compare_box_rss(roots, phases, metrics, limit):
    """Reuse the verified legacy peak and cooldown. Only the load rule changes."""
    results = {}
    for phase in phases:
        name = phase['name']
        item = results[name] = {'status': 'INCOMPLETE'}
        peak = metrics[f'{name}/box/peak_rss_bytes']
        cooldown = metrics[f'{name}/box/cooldown_rss_bytes']
        item.update(peak_change_ratio=peak['change_ratio'], cooldown_change_ratio=cooldown['change_ratio'])
        try:
            old, new = (root / 'gate/suite' / name for root in roots)
            source = 'candidate'
            item['candidate'] = measure_box_rss(new)
            source = 'baseline'
            if not (old / 'box-rss.jsonl').exists():
                item['status'] = 'NO_BASELINE'
                continue
            item['baseline'] = measure_box_rss(old)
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
    statuses = {r['status'] for r in results.values()}
    if 'NO_BASELINE' in statuses and len(statuses) > 1:
        statuses.add('INCOMPLETE')
    status = next(s for s in ('INCOMPLETE', 'NO_BASELINE', 'REGRESSION', 'WARN', 'PASS') if s in statuses)
    return {'status': status, 'enforced': False, 'phases': results}
