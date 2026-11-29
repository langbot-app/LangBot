"""Scan regression service logs for anomalies and enforce hard-gate exit codes."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import fnmatch
import glob
import json
from pathlib import Path
import re
from statistics import median
import sys

import yaml

from tools.regression.service_logs import TRACE, records


BLOCKING_KINDS = frozenset({'error', 'traceback', 'http_5xx', 'empty_exception_message'})


SECRET = re.compile(
    r"""(?ix)(\b(?:authorization|(?:[\w-]+[_-])?token|(?:[\w-]+[_-])?key|password|secret)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|(?:bearer\s+|basic\s+)?[^\s,;&}\]]+)|\b(bearer\s+)[^\s,;"']+"""
)
VARIABLE = re.compile(
    r""""[^"]*"|'[^']*'|\b[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}\b|\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b|\b(?:0x[\da-fA-F]+|[\da-fA-F]{8,})\b|\d+"""
)
EMPTY = re.compile(r'(?:\bfailed\b.*|[\w.]+(?:Error|Exception)):\s*$', re.I)


def _parse_expected_timestamp(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} must be a non-empty UTC timestamp')
    try:
        timestamp = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError(f'{field} must be an ISO-8601 timestamp') from exc
    if timestamp.tzinfo is None or timestamp.utcoffset() != timedelta(0):
        raise ValueError(f'{field} must be a UTC timestamp')
    return timestamp


def _validate_expected_pattern(pattern, field):
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError(f'{field} has an empty pattern')
    pattern = pattern.strip()
    parts = pattern.split('|', 4)
    if len(parts) != 5:
        raise ValueError(f'{field} pattern must have service|module|func|exc|msg fields')
    service, resource, _func, _exc, message = parts
    if not service or not resource:
        raise ValueError(f'{field} pattern requires service and module fields')
    if any(character in '*?[' for character in service + resource):
        raise ValueError(f'{field} pattern cannot wildcard service or module fields')
    if not message.strip():
        raise ValueError(f'{field} pattern requires a message field')
    if set(message) <= {'*', '?', '[', ']'}:
        raise ValueError(f'{field} pattern message cannot be only wildcards')
    return pattern


def validate_expected_anomalies(rules):
    """Validate and prepare bounded, auditable run-time anomaly rules."""
    if rules is None:
        return []
    if not isinstance(rules, list):
        raise ValueError('expected anomalies must be a list of rules')
    prepared = []
    for index, item in enumerate(rules):
        if not isinstance(item, dict):
            raise ValueError(f'expected anomaly rule {index} must be an object')
        pattern = _validate_expected_pattern(item.get('pattern'), f'expected anomaly rule {index}')
        reason = item.get('reason')
        max_count = item.get('max_count')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f'expected anomaly rule {index} requires a reason')
        if isinstance(max_count, bool) or not isinstance(max_count, int) or max_count <= 0:
            raise ValueError(f'expected anomaly rule {index} max_count must be a positive integer')
        case = item.get('case')
        if not isinstance(case, str) or not case.strip():
            raise ValueError(f'expected anomaly rule {index} case must be a non-empty string')
        if 'not_before' not in item or 'not_after' not in item:
            raise ValueError(f'expected anomaly rule {index} requires not_before and not_after')
        before = _parse_expected_timestamp(item['not_before'], f'expected anomaly rule {index} not_before')
        after = _parse_expected_timestamp(item['not_after'], f'expected anomaly rule {index} not_after')
        if before > after:
            raise ValueError(f'expected anomaly rule {index} not_before is after not_after')
        prepared.append(
            {
                'pattern': pattern,
                'max_count': max_count,
                'case': case.strip(),
                'reason': reason.strip(),
                'not_before': item['not_before'],
                'not_after': item['not_after'],
                '_not_before': before,
                '_not_after': after,
                '_matched_count': 0,
            }
        )
    return prepared


def load_expected_anomalies(paths):
    rules = []
    for path in paths:
        if not path.is_file():
            continue
        text = path.read_text(encoding='utf-8').strip()
        if not text:
            continue
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            value = []
            for line_number, line in enumerate(text.splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f'{path}:{line_number}: invalid JSONL rule') from exc
                value.append(item)
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, list):
            raise ValueError(f'{path} must contain a JSON list or JSONL objects')
        rules.extend(value)
    return validate_expected_anomalies(rules)


def _expected_match(rule, fingerprint, timestamp):
    if not fnmatch.fnmatchcase(fingerprint, rule['pattern']):
        return False
    if rule['_not_before'] is None and rule['_not_after'] is None:
        return True
    if not timestamp:
        return False
    try:
        parsed = _parse_expected_timestamp(timestamp, 'log timestamp')
    except ValueError:
        return False
    return (rule['_not_before'] is None or parsed >= rule['_not_before']) and (
        rule['_not_after'] is None or parsed <= rule['_not_after']
    )


def _expected_report(rules):
    return [
        {key: value for key, value in rule.items() if not key.startswith('_')}
        | {'matched_count': rule['_matched_count']}
        for rule in rules
    ]


def redact(text):
    return SECRET.sub(lambda match: (match[1] or match[2]) + '<redacted>', text)


def classify(record):
    stack = record.msg == TRACE or any(line.strip() == TRACE for line in record.continuation)
    if not stack and record.level not in ('WARN', 'ERROR', 'FATAL'):
        return None
    message = record.msg
    if record.access:
        method, path, status = record.access
        status_template = '5xx' if status >= 500 else str(status)
        route = '/'.join('#' if VARIABLE.fullmatch(segment) else segment for segment in path.split('/'))
        message = f'{method} {route} {status_template}'
        kind = 'http_5xx' if status >= 500 else 'warn'
    else:
        if stack:
            kind = 'traceback'
            if record.continuation:
                terminal = record.continuation[-1].strip()
                message = terminal if record.msg == TRACE else record.msg
                if not record.exc_type and re.match(r'^[\w.]+:', terminal):
                    record.exc_type = terminal.partition(':')[0]
        elif EMPTY.search(message) or (record.exc_type and not message.strip()):
            kind = 'empty_exception_message'
        else:
            kind = 'warn' if record.level == 'WARN' else 'error'
        message = VARIABLE.sub('#', redact(message)).strip()
    fingerprint = '|'.join(
        [record.service, record.module or record.file, record.func, record.exc_type, redact(message)]
    )
    return kind, fingerprint


def scan(files, allowlist, baselines, expected_anomalies=None):
    expected_anomalies = validate_expected_anomalies(expected_anomalies or [])
    groups = {}
    totals = defaultdict(Counter)
    unknown = {}
    warn_counts = Counter()
    for path, service in files:
        with path.open(encoding='utf-8', errors='replace') as stream:
            for record in records(stream, service):
                counts = totals[record.service]
                counts['lines'] += 1 + len(record.continuation)
                if not record.level:
                    counts['unparsed'] += 1
                    if record.service not in unknown or not unknown[record.service]:
                        unknown[record.service] = redact(record.sample)[:400]
                    continue
                key = classify(record)
                if not key:
                    continue
                kind, fingerprint = key
                if kind == 'warn':
                    warn_counts[fingerprint] += 1
                if key not in groups:
                    groups[key] = dict(
                        kind=kind,
                        service=record.service,
                        fingerprint=fingerprint,
                        count=0,
                        first_ts=record.ts,
                        last_ts=record.ts,
                        sample=redact(record.sample)[:400],
                        _timestamps=[],
                    )
                group = groups[key]
                group['count'] += 1
                group['_timestamps'].append(record.ts)
                if record.ts:
                    group['first_ts'] = min(record.ts, group['first_ts'] or record.ts)
                    group['last_ts'] = max(record.ts, group['last_ts'] or record.ts)
    anomalies = []
    for (kind, fingerprint), group in sorted(groups.items()):
        timestamps = group.pop('_timestamps')
        consumed = [False] * len(timestamps)
        matched_rules = []
        for rule in expected_anomalies:
            matched = 0
            for index, timestamp in enumerate(timestamps):
                if rule['_matched_count'] + matched >= rule['max_count'] or consumed[index]:
                    continue
                if _expected_match(rule, fingerprint, timestamp):
                    consumed[index] = True
                    matched += 1
            if matched:
                rule['_matched_count'] += matched
                matched_rules.append(
                    {
                        'pattern': rule['pattern'],
                        'case': rule['case'],
                        'reason': rule['reason'],
                        'matched_count': matched,
                    }
                )
        remaining_timestamps = [timestamp for index, timestamp in enumerate(timestamps) if not consumed[index]]
        group['count'] = len(remaining_timestamps)
        if matched_rules:
            group['expected_anomalies'] = matched_rules
        if not remaining_timestamps:
            continue
        group['first_ts'] = next((timestamp for timestamp in remaining_timestamps if timestamp), None)
        group['last_ts'] = next((timestamp for timestamp in reversed(remaining_timestamps) if timestamp), None)
        baseline = median([run.get(fingerprint, 0) for run in baselines]) if baselines and kind == 'warn' else None
        group['baseline_median'] = baseline
        count = group['count']
        if baseline is not None and count > max(2 * baseline, baseline + 20):
            group['kind'] = 'warn_growth'
        elif any(
            fnmatch.fnmatchcase(fingerprint, rule['pattern']) and count <= rule.get('max_count', count)
            for rule in allowlist
        ):
            continue
        anomalies.append(group)
    for service, counts in sorted(totals.items()):
        if counts['unparsed'] > 0.05 * counts['lines']:
            anomalies.append(
                dict(
                    kind='unparsed_ratio',
                    service=service,
                    fingerprint=f'{service}|unparsed',
                    count=counts['unparsed'],
                    baseline_median=None,
                    first_ts=None,
                    last_ts=None,
                    sample=unknown[service],
                )
            )
    return dict(
        services={svc: dict(lines=c['lines'], unparsed=c['unparsed']) for svc, c in totals.items()},
        warn_counts=warn_counts,
        anomalies=anomalies,
        expected_anomalies=_expected_report(expected_anomalies),
    )


def blocking_anomalies(report, *, strict=False):
    anomalies = report['anomalies']
    if strict:
        return list(anomalies)
    return [group for group in anomalies if group['kind'] in BLOCKING_KINDS]


def gate_summary(report, *, strict=False):
    blocking = blocking_anomalies(report, strict=strict)
    return dict(
        mode='strict' if strict else 'default',
        passed=not blocking,
        blocking_count=len(blocking),
        total_anomalies=len(report['anomalies']),
        blocking_kinds=sorted(BLOCKING_KINDS),
    )


def _markdown_cell(value):
    return str(value).replace('|', r'\|')


def markdown(report, *, strict=False):
    anomalies = report['anomalies']
    gate = report.get('gate') or gate_summary(report, strict=strict)
    verdict = 'PASS' if gate['passed'] else 'FAIL'
    lines = [
        f'## Service logs: anomaly groups ({len(anomalies)})',
        '',
        f'Gate: **{verdict}** (`mode={gate["mode"]}`, `blocking={gate["blocking_count"]}`, `total={gate["total_anomalies"]}`)',
        '',
        'Service | Lines | Unparsed',
        '--- | ---: | ---:',
    ]
    for service, counts in sorted(report['services'].items()):
        lines.append(f'{service} | {counts["lines"]} | {counts["unparsed"]}')
    expected = report.get('expected_anomalies', [])
    if expected:
        lines.extend(
            [
                '',
                'Expected anomalies consumed during this run',
                '',
                'Case | Count | Pattern | Reason',
                '--- | ---: | --- | ---',
            ]
        )
        for rule in expected:
            lines.append(
                f'{_markdown_cell(rule["case"])} | {rule["matched_count"]}/{rule["max_count"]} | '
                f'{_markdown_cell(rule["pattern"])} | {_markdown_cell(rule["reason"])}'
            )
    for group in anomalies[:30]:
        lines.extend(
            [
                '',
                f'- {group["service"]}: **{group["kind"]}** × {group["count"]} (baseline: {group["baseline_median"] if group["baseline_median"] is not None else "—"})',
                '',
                f'        {group["fingerprint"]}',
                f'        {group["first_ts"] or "—"} → {group["last_ts"] or "—"}',
                f'        {group["sample"]}',
            ]
        )
    if len(anomalies) > 30:
        lines.append('\nFull list in log-anomalies.json.')
    return '\n'.join(lines) + '\n'


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', nargs='+', required=True)
    parser.add_argument('--service-map', default='')
    parser.add_argument('--allowlist', type=Path, required=True)
    parser.add_argument('--baseline', nargs='+', type=Path, default=[])
    parser.add_argument('--expected-anomalies', type=Path, action='append', default=[])
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument(
        '--strict',
        action='store_true',
        help='Fail on any unallowlisted anomaly (including warnings, warning growth, and unparsed ratio), not only blocking errors/tracebacks/5xx.',
    )
    args = parser.parse_args(argv)
    if not args.allowlist.is_file():
        parser.error(f'allowlist file not found: {args.allowlist}')
    mapping = dict(item.split('=', 1) for item in args.service_map.split(',') if item)
    paths = sorted(
        {
            Path(path).resolve()
            for pattern in args.input
            for path in glob.iglob(pattern, recursive=True)
            if Path(path).is_file()
        }
    )
    if not paths:
        parser.error('no input logs matched')
    raw_allowlist = yaml.safe_load(args.allowlist.read_text(encoding='utf-8'))
    if raw_allowlist is None:
        allowlist = []
    elif isinstance(raw_allowlist, list):
        allowlist = raw_allowlist
    else:
        parser.error('allowlist must be a YAML list of rules')
    files = [(path, mapping.get(path.name, path.stem)) for path in paths]
    baselines = [
        json.loads((path / 'log-anomalies.json' if path.is_dir() else path).read_text(encoding='utf-8'))['warn_counts']
        for path in args.baseline
    ]
    try:
        expected_anomalies = load_expected_anomalies(args.expected_anomalies)
    except ValueError as exc:
        parser.error(str(exc))
    report = scan(files, allowlist, baselines, expected_anomalies)
    blocking = blocking_anomalies(report, strict=args.strict)
    report['gate'] = gate_summary(report, strict=args.strict)
    args.output.mkdir(exist_ok=True, parents=True)
    (args.output / 'log-anomalies.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8'
    )
    (args.output / 'log-anomalies.md').write_text(markdown(report, strict=args.strict), encoding='utf-8')
    verdict = 'PASS' if report['gate']['passed'] else 'FAIL'
    summary_line = (
        f'log_scan: {verdict} '
        f'(mode={report["gate"]["mode"]}, services={len(report["services"])}, '
        f'total_anomalies={report["gate"]["total_anomalies"]}, blocking_anomalies={report["gate"]["blocking_count"]})'
    )
    if blocking:
        print(summary_line, file=sys.stderr)
        for group in blocking[:10]:
            print(
                f'  - [{group["kind"]}] {group["service"]} (x{group["count"]}): {group["fingerprint"]}',
                file=sys.stderr,
            )
        if len(blocking) > 10:
            print(f'  ... and {len(blocking) - 10} more blocking anomalies in log-anomalies.json', file=sys.stderr)
        return 1
    print(summary_line)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
