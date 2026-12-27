"""Separate Docker Box memory growth from the cost of concurrent CLI children."""

import math
from statistics import median

from tools.capabilities.baseline_compare import _record_metric

WINDOW = 30


def windows(points):
    """Pair the mean RSS and mean child count of each complete 30-second window."""
    rss = children = 0
    for i, (value, count) in enumerate(points):
        rss += value
        children += count
        if i >= WINDOW:
            rss -= points[i - WINDOW][0]
            children -= points[i - WINDOW][1]
        if i >= WINDOW - 1:
            yield rss / WINDOW, children / WINDOW


def _components(samples, requests, elapsed):
    active = [(s['rss_bytes'] - s['root_rss_bytes']) / (s['processes'] - 1) for s in samples if s['processes'] > 1]
    roots = [(s['root_rss_bytes'], 0) for s in samples]
    return {
        'requests': requests,
        'rps': requests / elapsed,
        'child_samples_per_request': sum(s['processes'] - 1 for s in samples) / requests,
        'active_samples': len(active),
        'root_peak_rss_bytes': max(roots)[0],
        'root_30s_rss_bytes': max(windows(roots))[0],
        'child_median_rss_bytes': median(active) if len(active) >= WINDOW else None,
    }


def _allowance(before, after, limit):
    # Slower or accumulating children must not buy a higher memory budget.
    if not before['child_median_rss_bytes'] or not after['child_median_rss_bytes']:
        return 0, 'too few active child samples'
    if after['rps'] <= before['rps']:
        return 0, 'Box throughput did not increase'
    if after['child_samples_per_request'] > before['child_samples_per_request'] * (1 + limit):
        return 0, 'child occupancy per Box request increased'
    # The median itself has an independent gate. Charge extra children at
    # their observed cost so a within-limit change does not compound with
    # throughput. Never credit costs beyond the reference tolerance.
    ceiling = before['child_median_rss_bytes'] * (1 + limit)
    return min(ceiling, after['child_median_rss_bytes']), 'higher Box throughput'


def _trees(rows):
    # The three-second observer reports counts as floats.
    points = []
    for row in rows:
        n = row.get('processes')
        if type(n) not in (int, float) or not 1 <= n < 2**63 or int(n) != n:
            return None
        points.append((row['rss_bytes'], int(n) - 1))
    return points


def apply_load_gate(result, name, pair, traffic, limit):
    """Only adjust load peaks. The cooldown tail always uses the full process tree."""
    before, after = [_components(load, *work) for (load, _), work in zip(pair, traffic, strict=True)]
    price, reason = _allowance(before, after, limit)
    report = result.setdefault('box_rss_gate', {})[name] = {
        'baseline': before,
        'candidate': after,
        'allowance_per_child_bytes': price,
        'reason': reason,
    }

    def check(key, old, new):
        # Floating point window means can put an exact 10% rise one ulp over the limit.
        ratio = (new - old) / old
        threshold = None if math.isclose(ratio, limit, rel_tol=1e-12) else limit
        return _record_metric(result, f'{name}/box/{key}', old, new, threshold=threshold)

    for key in ('root_peak_rss_bytes', 'root_30s_rss_bytes', 'child_median_rss_bytes'):
        if before[key] is not None and after[key] is not None:
            check(key, before[key], after[key])

    def peak(key, old_points, new_points, cap):
        # Prefer more children on ties, and subtract only the extra overlap.
        # Recheck every point so a busy peak cannot mask a second, quieter spike.
        baseline, children = max(old_points)
        raw, current = max(new_points)
        adjusted = max(rss - max(0, min(n, cap) - children) * price for rss, n in new_points)
        report[key] = dict(baseline_children=children, candidate_children=current, adjusted_bytes=adjusted)
        if adjusted == raw:
            check(key, baseline, raw)
            return
        metric = check('adjusted_' + key, baseline, adjusted)
        observed = _record_metric(result, f'{name}/box/{key}', baseline, raw)
        if metric['status'] == 'REGRESSION':
            observed['status'] = 'REGRESSION'
        elif observed['change_ratio'] > limit:
            observed['status'] = 'WARN'
            result['warnings'].append(
                f'{name}/box/{key} rose {observed["change_ratio"]:.1%} with more concurrent children '
                f'({children:g} to {current:g}). Check capacity even when the adjusted peak passes.'
            )

    coarse = [_trees(rows) for _, rows in pair]
    fine = [_trees(load) for load, _ in pair]
    if all(coarse):
        # An exited process may still be counted by the coarse observer. Never
        # grant more concurrency than the live one-second samples support.
        peak('peak_rss_bytes', *coarse, max(n for _, n in fine[1]))
    else:
        raw = result['metrics'][f'{name}/box/peak_rss_bytes']
        check('peak_rss_bytes', raw['before'], raw['after'])
        report['peak_rss_bytes'] = {'reason': 'missing process counts, unadjusted peak'}

    # A small throughput gain cannot explain an arbitrarily long burst.
    old, new = (list(windows(seq)) for seq in fine)
    cap = max(old)[1] * after['rps'] / before['rps']
    peak('max_30s_rss_bytes', old, new, cap)
