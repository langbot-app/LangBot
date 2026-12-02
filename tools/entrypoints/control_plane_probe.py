"""Check an existing Core instance's unauthenticated control-plane contracts and latency."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from itertools import cycle, islice
import json
import math
import os
from urllib.parse import urlsplit

from tools.regression.observations import EndpointContractError, read_endpoint_snapshot
from tools.regression.traffic import percentile


def probe(backend_url, requests, concurrency, timeout, max_error_rate, budgets):
    routes = {'/healthz': (), '/api/v1/system/info': ('version', 'edition', 'enable_marketplace')}
    paths = list(routes)

    def sample(path):
        try:
            snapshot = read_endpoint_snapshot(
                backend_url.rstrip('/') + path, timeout_seconds=timeout, required_data_fields=routes[path]
            )
            return {'path': path, 'latency_ms': snapshot['http.latency_ms']}
        except EndpointContractError as exc:
            return {'path': path, 'error': str(exc), 'contract_error': True}
        except (RuntimeError, ValueError) as exc:
            return {'path': path, 'error': str(exc)}

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        samples = list(pool.map(sample, islice(cycle(paths), requests)))
    endpoints = {}
    for path, budget in zip(paths, budgets, strict=True):
        successful = [sample['latency_ms'] for sample in samples if sample['path'] == path and 'error' not in sample]
        p95 = percentile(successful, 0.95)
        endpoints[path] = {'p95_ms': p95, 'budget_ms': budget, 'passed': p95 is not None and p95 <= budget}
    error_rate = sum('error' in sample for sample in samples) / requests
    contract_errors = sum(bool(sample.get('contract_error')) for sample in samples)
    passed = not contract_errors and error_rate <= max_error_rate and all(item['passed'] for item in endpoints.values())
    return {
        'passed': passed,
        'error_rate': error_rate,
        'max_error_rate': max_error_rate,
        'contract_errors': contract_errors,
        'endpoints': endpoints,
        'samples': samples,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend-url', default=os.getenv('LANGBOT_BACKEND_URL'), help='Core HTTP origin')
    parser.add_argument('--requests', type=int, default=20)
    parser.add_argument('--concurrency', type=int, default=4)
    parser.add_argument('--timeout', type=float, default=5, help='Per-request timeout in seconds')
    parser.add_argument('--max-error-rate', type=float, default=0)
    parser.add_argument('--healthz-p95-ms', type=float, default=500)
    parser.add_argument('--system-info-p95-ms', type=float, default=1000)
    args = parser.parse_args(argv)
    try:
        url = urlsplit(args.backend_url or '')
    except ValueError as exc:
        parser.error(str(exc))
    if (
        url.scheme not in ('http', 'https')
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        parser.error('provide a valid HTTP backend URL without credentials, query, or fragment')
    if args.requests < 2 or args.concurrency < 1:
        parser.error('provide at least two requests and positive concurrency')
    budgets = (args.healthz_p95_ms, args.system_info_p95_ms)
    if any(not math.isfinite(value) or value <= 0 for value in (*budgets, args.timeout)):
        parser.error('latency budgets and timeout must be finite and positive')
    if not 0 <= args.max_error_rate <= 1:
        parser.error('--max-error-rate must be between 0 and 1')
    report = probe(args.backend_url, args.requests, args.concurrency, args.timeout, args.max_error_rate, budgets)
    print(json.dumps(report, indent=2))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
