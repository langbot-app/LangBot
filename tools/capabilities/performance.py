"""Join opt-in local spans to measured traffic without exposing requests or SQL."""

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


def _spans(files, warnings):
    for path in files:
        for row in _rows(path):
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
                warnings['invalid_span'] += 1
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
    for row in _spans(files, warnings):
        if key := row.get('run_id'):
            trace = row['trace_id']
            if owner.setdefault(trace, key) != key:
                owner[trace] = None
    groups = defaultdict(list)
    for key, req in requests.items():
        groups[req['phase'], req['case']].append(key)
    samples = {}
    for keys in groups.values():
        ordered = sorted(keys, key=lambda key: requests[key]['http_ms'])
        samples[ordered[math.ceil(len(keys) * 0.95) - 1]] = []
    data = defaultdict(lambda: defaultdict(list))
    markers = defaultdict(lambda: defaultdict(list))
    outcomes = Counter()
    terminal = defaultdict(Counter)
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
        data[key][label].append((max(0, start), min(end, window), row['duration_ns']))
        outcomes[row.get('outcome', 'unknown')] += 1
    for key, req in requests.items():
        req['first_delta_ms'] = _first_delta_ms(markers[key], round(req['http_ms'] * 1e6))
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
