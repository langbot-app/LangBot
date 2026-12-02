"""Scan regression service logs for anomalies and enforce hard-gate exit codes."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

from tools.regression.log_scanner import line_findings, run_command


def parse_bound(value):
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.astimezone()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', nargs='+', required=True)
    parser.add_argument('--service-map', default='')
    parser.add_argument('--allowlist', type=Path)
    parser.add_argument('--baseline', nargs='+', type=Path, default=[])
    parser.add_argument('--expected-anomalies', type=Path, action='append', default=[])
    parser.add_argument('--output', type=Path)
    parser.add_argument(
        '--findings-json',
        action='store_true',
        help='Print per-line findings and scan ranges for one file (or - for stdin)',
    )
    parser.add_argument('--since', help='Inclusive lower ISO-8601 bound in findings mode')
    parser.add_argument('--until', help='Inclusive upper ISO-8601 bound in findings mode')
    parser.add_argument('--tail-lines', type=int, help='Keep the last N lines of the selected window in findings mode')
    parser.add_argument(
        '--strict',
        action='store_true',
        help='Fail on any unallowlisted anomaly (including warnings, warning growth, and unparsed ratio), not only blocking errors/tracebacks/5xx.',
    )
    args = parser.parse_args(argv)
    if args.findings_json:
        if len(args.input) != 1:
            parser.error('--findings-json requires exactly one input')
        if args.allowlist or args.output or args.baseline or args.expected_anomalies or args.service_map or args.strict:
            parser.error('--findings-json does not use regression gate options')
        if args.tail_lines is not None and args.tail_lines < 1:
            parser.error('--tail-lines must be positive')
        try:
            since = parse_bound(args.since)
            until = parse_bound(args.until)
            if since and until and since > until:
                raise ValueError('--since is after --until')
            source = args.input[0]
            text = sys.stdin.read() if source == '-' else Path(source).read_text(encoding='utf-8', errors='replace')
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(json.dumps(line_findings(text, since=since, until=until, tail_lines=args.tail_lines)))
        return 0
    if args.since is not None or args.until is not None or args.tail_lines is not None:
        parser.error('time and tail filters require --findings-json')
    if args.allowlist is None or args.output is None:
        missing = [
            flag for flag, value in (('--allowlist', args.allowlist), ('--output', args.output)) if value is None
        ]
        parser.error('the following arguments are required: ' + ', '.join(missing))
    return run_command(args, parser.error)


if __name__ == '__main__':
    raise SystemExit(main())
