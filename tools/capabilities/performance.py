"""Join opt-in local spans to measured traffic without exposing requests or SQL."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import re


def _rows(path):
    with path.open('rb') as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            yield row if isinstance(row, dict) else {}


def _quantile(values, percent=95):
    return round(sorted(values)[math.ceil(len(values) * percent / 100) - 1], 3) if values else None


def _covered(intervals):
    """Union time for one operation within one request. Child stages may overlap."""
    end = total = 0
    for left, right, _ in sorted(intervals):
        total += max(0, right - max(left, end))
        end = max(end, right)
    return total / 1e6


def _measurements(root, warnings):
    requests = {}
    phases = []
    for path in sorted((root / 'gate/suite').glob('*/requests.jsonl')):
        summary = path.with_name('summary.json')
        planned = json.loads(summary.read_text()).get('planned_requests') if summary.exists() else None
        total = ok = without_run = 0
        for row in _rows(path):
            total += 1
            if not row.get('status'):
                warnings['invalid_request'] += 1
            run = row.get('run')
            run_id = run.get('run_id') if isinstance(run, dict) else None
            if not isinstance(run_id, str) or not run_id:
                without_run += 1
                run_id = None
            if row.get('status') != 'ok':
                continue
            ok += 1
            if not run_id or 'seconds' not in row:
                warnings['unmeasurable_success'] += 1
                continue
            key = hashlib.blake2s(run_id.encode(), digest_size=16).hexdigest()
            if key in requests:
                raise ValueError('Duplicate measured Run')
            requests[key] = {
                'phase': path.parent.name,
                'case': row['case'],
                'http_ms': row['seconds'] * 1000,
                'begin': round((row['time'] + row.get('ledger_setup_seconds', 0)) * 1e9),
            }
        phases.append(
            dict(
                phase=path.parent.name,
                planned=planned,
                sent=total,
                ok=ok,
                failed=total - ok,
                without_run=without_run,
                success_ratio=round(ok / planned, 5) if planned else None,
            )
        )
    return requests, phases


def _spans(files, warnings, gc_events=None):
    for path in files:
        for row in _rows(path):
            is_gc = row.get('role') == 'core' and row.get('name') in ('gc.pause', 'gc.coverage')
            if row.get('incomplete'):
                warnings['incomplete_stream'] += 1
            elif not (
                isinstance(row.get('name'), str)
                and isinstance(row.get('trace_id'), str)
                and all(
                    isinstance(row[key], str) and len(row[key]) <= 160
                    for key in ('role', 'operation', 'run_id', 'outcome', 'name', 'trace_id')
                    if key in row
                )
                and type(row.get('start_ns')) is int
                and type(row.get('duration_ns')) is int
                and row['duration_ns'] >= 0
            ):
                warnings['invalid_gc' if is_gc else 'invalid_span'] += 1
            elif is_gc:
                # Process intervals must never inherit a request through a shared trace.
                if (
                    type(row.get('pid')) is not int
                    or row['pid'] <= 0
                    or not row['duration_ns']
                    or (
                        row['name'] == 'gc.pause'
                        and row.get('operation') not in ('gen0', 'gen1', 'gen2', 'maintenance')
                    )
                ):
                    warnings['invalid_gc'] += 1
                elif gc_events is not None:
                    gc_events.append(row)
            else:
                yield row


def _label(row):
    label = row.get('role', 'process') + '/' + row['name']
    return label + ('/' + row['operation'] if row.get('operation') else '')


def _links(row):
    """Keep only SDK-generated identifier formats in uploadable samples."""
    result = {}
    if type(row.get('pid')) is int and row['pid'] > 0:
        result['pid'] = row['pid']
    for name in ('trace_id', 'span_id', 'parent_span_id', 'rpc_id'):
        value = row.get(name)
        pattern = r'[0-9a-f]{32}' if name == 'trace_id' else r'[0-9a-f]{16}'
        if isinstance(value, str) and re.fullmatch(pattern, value):
            result[name] = value
    return result


_FIRST_DELTA = ('core/runner.prepare', 'core/runner.first_delta', 'plugin/agent.assemble', 'plugin/agent.first_delta')


def _first_delta_ms(markers, window):
    """Validate original timestamps before clipping. A model may emit a first delta in each turn."""
    prepare, runner, assemble, deltas = (markers.get(k, ()) for k in _FIRST_DELTA)
    if len(prepare) != 1 or len(runner) != 1 or len(assemble) != 1 or not deltas:
        return None
    # runner.first_delta spans invocation through receipt, enclosing plugin work.
    model_start, model_end = min(deltas, key=lambda pair: pair[1])
    if (
        0 <= prepare[0][0] <= prepare[0][1] <= runner[0][0] <= assemble[0][0]
        and assemble[0][1] <= model_start <= model_end <= runner[0][1] <= window
    ):
        return round(runner[0][1] / 1e6, 3)
    return None


def _case(requests, data, ids):
    ordered = sorted(ids, key=lambda key: requests[key]['http_ms'])
    measured = [key for key in ordered if data.get(key)]
    durations = [requests[key]['http_ms'] for key in ordered]
    first = [requests[key]['first_delta_ms'] for key in ordered if requests[key]['first_delta_ms'] is not None]
    operations = defaultdict(list)
    roles = Counter()
    for key in measured:
        roles.update({label.split('/')[0] for label in data[key]})
        for name, intervals in data[key].items():
            operations[name].append((len(intervals), _covered(intervals)))
    stats = {
        label: dict(
            runs=len(items),
            calls=sum(n for n, _ in items),
            calls_per_matched_run=round(sum(n for n, _ in items) / len(measured), 2),
            call_p95_ms=_quantile([ns / 1e6 for key in measured for _, _, ns in data[key].get(label, ())]),
            covered_p95_ms=_quantile([ms for _, ms in items]),
        )
        for label, items in sorted(operations.items())
    }
    # Never silently replace a missing P95 request with a faster sampled run.
    return dict(
        n=len(ids),
        matched=len(measured),
        first_delta_complete=len(first),
        first_delta_p50_ms=_quantile(first, 50),
        first_delta_p95_ms=_quantile(first),
        by_role=dict(roles),
        http_p50_ms=_quantile(durations, 50),
        http_p95_ms=_quantile(durations),
        p95_run=ordered[math.ceil(len(ordered) * 0.95) - 1],
        stages=stats,
    )


def _gc_summary(successes, windows, polls, timeouts, core_pids, events, lost):
    """Compare observed LocalAgent polls against the single Core process on this host."""
    start = min((a for a, _ in windows), default=0)
    end = max((b for _, b in windows), default=0)
    intervals, gaps, pauses = [], [], set()
    pids = set(core_pids)
    for row in events:
        left = row['start_ns']
        right = left + row['duration_ns']
        if left >= end or right <= start or left == right:
            continue
        pids.add(row['pid'])
        if row['name'] == 'gc.coverage':
            (intervals if row.get('outcome') == 'ok' else gaps).append((left, right))
        elif row.get('operation') in ('gen2', 'maintenance'):
            pauses.add((left, right))

    coverage = []
    if not lost and len(pids) == 1:
        for left, right in sorted(intervals):
            if coverage and left <= coverage[-1][1]:
                coverage[-1] = (coverage[-1][0], max(coverage[-1][1], right))
            else:
                coverage.append((left, right))

    def covered(a, b):
        i = bisect_right(coverage, (a, math.inf)) - 1
        return i >= 0 and coverage[i][1] >= b and not any(left < b and right > a for left, right in gaps)

    complete = bool(windows) and len(windows) == successes and covered(start, end)
    uncovered_runs = successes - sum(covered(a, b) for a, b in windows)
    starts = sorted(a for a, _ in pauses)
    ends = sorted(b for _, b in pauses)
    durations = {True: [], False: []}
    timed_out = Counter()
    pending = {(run, parent): stop for run, parent, stop in timeouts if isinstance(parent, str) and parent}
    for run, span, a, b in polls:
        # The parent also includes cancelling and draining the unfinished RPC.
        # A pause during cleanup cannot have caused the earlier timeout.
        timeout = pending.pop((run, span), None) if isinstance(span, str) else None
        if timeout is not None:
            b = min(b, timeout)
        if b <= a or a < start or b > end or not covered(a, b):
            continue
        # A pause ending exactly at the poll start or starting at its end is disjoint.
        overlaps = bisect_left(starts, b) > bisect_right(ends, a)
        durations[overlaps].append((b - a) / 1e6)
        if timeout is not None:
            timed_out[overlaps] += 1
    observed = sum(map(len, durations.values()))

    def group(overlaps):
        if not observed:
            return None
        values = durations[overlaps]
        return dict(checks=len(values), timeouts=timed_out[overlaps], p99_ms=_quantile(values, 99))

    state = 'complete' if complete else 'partial' if observed or uncovered_runs < successes else 'unknown'
    return dict(
        coverage=state,
        uncovered_runs=uncovered_runs,
        runs_without_checks=successes - len({run for run, *_ in polls}),
        uncovered_checks=len(polls) - observed,
        uncovered_timeouts=len(timeouts) - sum(timed_out.values()),
        full_pauses=len(pauses) if complete else None,
        max_pause_ms=round(max(b - a for a, b in pauses) / 1e6, 3) if complete and pauses else None,
        overlap=group(True),
        no_overlap=group(False),
    )


def _markdown(result):
    lines = ['# Endurance performance', '', 'Stage times include children. Overlapping stages must not be added.', '']
    state = 'complete' if result['diagnostics_complete'] else 'incomplete'
    loss_markers = result['warnings'].get('incomplete_stream', 0)
    lines.extend([f'First-delta diagnostics {state} · {loss_markers} loss markers', ''])
    for phase in result['phases']:
        lines.append(
            f'- {phase["phase"]} · {phase["ok"]} successful / {phase["sent"]} sent / {phase["planned"]} planned'
            f' · {phase["failed"]} failed · {phase["without_run"]} without Run'
        )
        gc = phase['gc']
        pauses = 'unknown' if gc['full_pauses'] is None else str(gc['full_pauses'])
        if gc['max_pause_ms'] is not None:
            pauses += f' (longest {gc["max_pause_ms"]} ms)'
        lines.append(f'  - Core GC coverage {gc["coverage"]} · full pauses {pauses}')
        lines.append(
            f'  - {gc["uncovered_runs"]} successful requests outside full coverage'
            f' · {gc["runs_without_checks"]} without observed cancellation checks'
            f' · {gc["uncovered_checks"]} checks and {gc["uncovered_timeouts"]} timeouts unclassified'
        )
        for key, title in (('overlap', 'Overlapping full GC'), ('no_overlap', 'Outside full GC')):
            group = gc[key]
            counts = 'unknown' if group is None else 'no checks'
            if group and group['checks']:
                counts = f'{group["timeouts"]}/{group["checks"]} checks timed out · check P99 {group["p99_ms"]} ms'
            lines.append(f'  - {title} · {counts}')
    for row in result['cases']:
        first = f'First delta {row["first_delta_complete"]}/{row["n"]} complete'
        if row['first_delta_complete']:
            first += f' · P50 {row["first_delta_p50_ms"]} ms · P95 {row["first_delta_p95_ms"]} ms'
        lines.extend(
            [
                '',
                f'## {row["phase"]} / {row["case"]}',
                '',
                f'HTTP P50 {row["http_p50_ms"]} ms · P95 {row["http_p95_ms"]} ms · matched {row["matched"]}/{row["n"]}',
                first,
                '',
                '| Process / stage / operation | Runs | Calls | Call P95 (ms) | Covered P95 (ms) |',
                '|---|---:|---:|---:|---:|',
            ]
        )
        for name, item in sorted(row['stages'].items(), key=lambda pair: -pair[1]['covered_p95_ms']):
            lines.append(
                f'| {name} | {item["runs"]} | {item["calls"]} | {item["call_p95_ms"]} | {item["covered_p95_ms"]} |'
            )
        if row['terminal_writes']:
            lines.extend(['', 'Terminal writes including work after the HTTP response', ''])
            for name, counts in sorted(row['terminal_writes'].items()):
                lines.append(f'- {name} · {counts}')
    if result['warnings']:
        lines.extend(['', '## Coverage warnings', '', str(result['warnings'])])
    return '\n'.join(lines) + '\n'


def report(root: Path):
    """Build bounded per-case waterfall samples and per-Run stage counts."""
    output = root / 'perf'
    output.mkdir(exist_ok=True)
    files = sorted(output.glob('*/spans-*.jsonl'))
    # CI artifacts deliberately omit raw spans. Preserve the original report.
    if not files and (output / 'summary.json').is_file():
        return json.loads((output / 'summary.json').read_text())
    warnings = Counter()
    requests, phases = _measurements(root, warnings)
    if not files:
        warnings['missing_spans'] += 1
    if not requests:
        warnings['missing_measured_runs'] += 1
    # A connector may reuse its logging context for multiple Runs. Never
    # attribute anonymous rows on such a trace to just one of its callers.
    owner = {}
    gc_events = []
    for row in _spans(files, warnings, gc_events):
        if key := row.get('run_id'):
            trace = row['trace_id']
            if owner.setdefault(trace, key) != key:
                owner[trace] = None
    groups = defaultdict(list)
    windows = defaultdict(list)
    for key, req in requests.items():
        groups[req['phase'], req['case']].append(key)
        windows[req['phase']].append((req['begin'], req['begin'] + round(req['http_ms'] * 1e6)))
    samples = {}
    for keys in groups.values():
        ordered = sorted(keys, key=lambda key: requests[key]['http_ms'])
        samples[ordered[math.ceil(len(keys) * 0.95) - 1]] = []
    data = defaultdict(lambda: defaultdict(list))
    markers = defaultdict(lambda: defaultdict(list))
    outcomes = Counter()
    terminal = defaultdict(Counter)
    polls = defaultdict(list)
    timeouts = defaultdict(list)
    core_pids = defaultdict(set)
    for row in _spans(files, Counter()):
        trace = row['trace_id']
        key = row.get('run_id') or owner.get(trace)
        if key not in requests:
            if key is None and trace in owner:
                warnings['ambiguous_spans'] += 1
            continue
        req = requests[key]
        start = row['start_ns'] - req['begin']
        end = start + row['duration_ns']
        if row['name'] == 'monitoring.terminal':
            terminal[key][f'{row.get("operation", "unknown")}/{row.get("outcome", "unknown")}'] += 1
        if key in samples:
            samples[key].append(
                {
                    'name': row['name'],
                    'operation': row.get('operation', ''),
                    'role': row.get('role', 'process'),
                    'offset_ms': round(start / 1e6, 3),
                    'duration_ms': round(row['duration_ns'] / 1e6, 3),
                    'outcome': row.get('outcome', 'unknown'),
                    **_links(row),
                }
            )
        # Background work remains visible in a sample, but cannot establish HTTP coverage.
        window = round(req['http_ms'] * 1e6)
        label = _label(row)
        if label in _FIRST_DELTA and row.get('outcome', 'ok') == 'ok':
            markers[key][label].append((start, end))
        if end <= 0 or start >= window:
            warnings['outside_http_window'] += 1
            continue
        if row.get('role') == 'core' and type(row.get('pid')) is int:
            core_pids[req['phase']].add(row['pid'])
        elif row.get('role') == 'plugin':
            if row['name'] == 'agent.cancel_timeout':
                timeouts[req['phase']].append((key, row.get('parent_span_id'), req['begin'] + end))
            elif row['name'] == 'agent.cancel_poll':
                polls[req['phase']].append((key, row.get('span_id'), row['start_ns'], req['begin'] + end))
        data[key][label].append((max(0, start), min(end, window), row['duration_ns']))
        outcomes[row.get('outcome', 'unknown')] += 1
    for key, req in requests.items():
        req['first_delta_ms'] = _first_delta_ms(markers[key], round(req['http_ms'] * 1e6))
    lost = bool({'incomplete_stream', 'invalid_span', 'invalid_gc'}.intersection(warnings))
    for phase in phases:
        name = phase['phase']
        phase['gc'] = _gc_summary(
            phase['ok'], windows[name], polls[name], timeouts[name], core_pids[name], gc_events, lost
        )
    cases = []
    for (phase, case), ids in sorted(groups.items()):
        group = _case(requests, data, ids)
        group['terminal_writes'] = dict(sum((terminal[key] for key in ids), Counter()))
        cases.append(dict(phase=phase, case=case, **group))
        if group['matched'] < group['n']:
            warnings['unmatched_runs'] += group['n'] - group['matched']
        if group['first_delta_complete'] < group['n']:
            warnings['missing_first_delta'] += group['n'] - group['first_delta_complete']
        if not samples[group['p95_run']]:
            warnings['missing_p95_sample'] += 1
    incomplete = {'invalid_request', 'invalid_span', 'incomplete_stream', 'unmeasurable_success', 'missing_first_delta'}
    result = dict(
        schema_version=2,
        diagnostics_complete=bool(cases) and not incomplete.intersection(warnings),
        phases=phases,
        cases=cases,
        outcomes=dict(outcomes),
        warnings=dict(warnings),
    )
    (output / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
    (output / 'summary.md').write_text(_markdown(result))
    waterfall = {
        'cases': [
            {
                **{k: v for k, v in item.items() if k != 'stages'},
                'spans': sorted(samples[item['p95_run']], key=lambda row: row['offset_ms']),
            }
            for item in cases
        ]
    }
    (output / 'waterfall.json').write_text(json.dumps(waterfall) + '\n')
    with (output / 'runs.jsonl').open('w') as stream:
        for key, request in requests.items():
            stream.write(
                json.dumps(
                    dict(
                        run_id=key,
                        phase=request['phase'],
                        case=request['case'],
                        http_ms=round(request['http_ms'], 3),
                        first_delta_ms=request['first_delta_ms'],
                        stages={name: [len(times), round(_covered(times), 3)] for name, times in data[key].items()},
                    )
                )
                + '\n'
            )
    return result
