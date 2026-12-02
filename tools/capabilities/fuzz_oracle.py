"""Execute fuzz requests, check responses, and finalize the run evidence."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from threading import Barrier

from tools.base.cleanup import cleanup
from tools.base.common import require
from tools.base.log_scan import VARIABLE
from tools.capabilities.api_checks import check, expected_access, raw_request, user_headers
from tools.capabilities.fuzz_generators import SENTINEL


SKILLS = '/api/v1/skills'
PROVIDERS = '/api/v1/provider/providers'
PIPELINES = '/api/v1/pipelines'


# Collection, item key (also used in detail responses), list key and path identity.
COLLECTIONS = {
    'provider': (PROVIDERS, 'providers', 'uuid'),
    'model': ('/api/v1/provider/models/llm', 'models', 'uuid'),
    'pipeline': (PIPELINES, 'pipelines', 'uuid'),
    'bot': ('/api/v1/platform/bots', 'bots', 'uuid'),
    'agent': ('/api/v1/agents', 'agents', 'uuid'),
    'base': ('/api/v1/knowledge/bases', 'bases', 'uuid'),
    'key': ('/api/v1/apikeys', 'keys', 'id'),
    'webhook': ('/api/v1/webhooks', 'webhooks', 'id'),
    'skill': (SKILLS, 'skills', 'name'),
    'server': ('/api/v1/mcp/servers', 'servers', 'name'),
}


def observe(suite, row, method, path, response, allowed, started, label, *, check_business_code=True):
    status, _, content = response
    row.setdefault('http_steps', []).append({'method': method, 'path': path, 'status': status, 'input': label})
    if status >= 400:
        row['sentinel_leaks'] += content.count(SENTINEL.encode())
    if 400 <= status < 500 and status in allowed:
        normalized = '/'.join(
            '#' if VARIABLE.fullmatch(piece) else piece for piece in path.partition('?')[0].split('/')
        )
        expected_access(suite, row, method, normalized, status, started, label)
    errors = row.setdefault('input_errors', [])
    if status not in allowed:
        errors.append(f'{method} {path} ({label}): unexpected HTTP {status}')
    elif b'database is locked' in content.lower() or b'database table is locked' in content.lower():
        errors.append(f'{method} {path} ({label}): SQLite lock error')
    elif check_business_code and 200 <= status < 300 and status != 204:
        try:
            body = json.loads(content)
        except ValueError:
            body = None
        if not isinstance(body, dict) or body.get('code') != 0:
            errors.append(f'{method} {path} ({label}): unsuccessful business response')


def send(
    suite,
    row,
    method,
    path,
    content,
    allowed,
    label,
    content_type='application/json',
    *,
    check_business_code=True,
):
    started = datetime.now(timezone.utc)
    headers = {**user_headers(suite), 'X-Workspace-Id': suite.variables['workspace_uuid'], 'Content-Type': content_type}
    response = raw_request(suite, method, path, data=content, headers=headers)
    observe(suite, row, method, path, response, allowed, started, label, check_business_code=check_business_code)
    return response


def burst(suite, row, path, operations):
    barrier = Barrier(8, timeout=10)
    require(len(operations) == barrier.parties, 'Expected eight client operations')
    headers = {**user_headers(suite), 'X-Workspace-Id': suite.variables['workspace_uuid']}

    def perform(op):
        method, data, mime, _ = op
        barrier.wait()
        return raw_request(suite, method, path, headers={**headers, 'Content-Type': mime}, data=data)

    started = datetime.now(timezone.utc)
    with ThreadPoolExecutor(max_workers=barrier.parties) as workers:
        responses = list(workers.map(perform, operations))
    for (method, _, _, allowed), response in zip(operations, responses, strict=True):
        observe(suite, row, method, path, response, allowed, started, 'Concurrent fixture operation')
    return responses


class FuzzClient:
    def __init__(self, suite, row):
        self.suite = suite
        self.row = row

    def response(self, method, path, body=None, *, allowed=(200,), envelope=True):
        payload = None if body is None else json.dumps(body).encode()
        before = len(self.row.get('input_errors', []))
        status, headers, content = send(
            self.suite, self.row, method, path, payload, allowed, self.row['case'], check_business_code=envelope
        )
        if status < 400:
            self.row['sentinel_leaks'] += content.count(SENTINEL.encode())
        if len(self.row['input_errors']) > before:
            raise ValueError(self.row['input_errors'][-1])
        return headers, content

    def api(self, method, path, body=None):
        _, content = self.response(method, path, body)
        return json.loads(content)['data']

    def missing(self, path):
        self.response('GET', path, allowed=(404,))

    @contextmanager
    def disposable(self, kind, name, body, *, create_at=None):
        """Recover a committed create by its unique name if its response was lost."""
        collection, list_key, identity = COLLECTIONS[kind]
        path = None

        def remove():
            target = path
            if target is None:
                query = '?include_secret=false' if kind in ('model', 'provider') else ''
                items = self.api('GET', collection + query)[list_key]
                matches = [item[identity] for item in items if item['name'] == name]
                if not matches:
                    return
                require(len(matches) == 1, f'Ambiguous {kind} cleanup')
                target = f'{collection}/{matches[0]}'
            self.api('DELETE', target)
            if kind == 'key':
                revoked = self.api('GET', target)['key']
                require(revoked['status'] == 'revoked' and not revoked['secret_available'], 'API key still active')
            else:
                self.missing(target)

        try:
            result = self.api('POST', create_at or collection, body)
            if kind in ('key', 'webhook', 'skill'):
                result = result[kind]
            uid = name if identity == 'name' else result[identity]
            path = f'{collection}/{uid}'
            if kind == 'key':
                self.suite.secrets.append(result['key'])
            yield path, uid
        finally:
            cleanup(self.suite, self.row, f'removed_{kind}_{name}', remove)


def count_endpoints(row, metric):
    endpoints = {
        (
            step['method'],
            '/'.join('#' if VARIABLE.fullmatch(s) else s for s in step['path'].partition('?')[0].split('/')),
        )
        for step in row['http_steps']
    }
    row[metric] = len(endpoints)
    check(row, metric, len(endpoints) >= 12, f'Only probed {len(endpoints)} distinct endpoints')


def finish_evidence(root, seed_value, gate):
    suite_dir = root / 'gate/suite'
    summary_path = suite_dir / 'summary.json'
    if not summary_path.exists():
        return  # The supervisor already recorded the missing verdict.
    summary = json.loads(summary_path.read_text())
    findings = set()
    counts = {}
    log_path = root / 'core.log'
    with log_path.open('rb') as core_log:
        leaks = sum(line.count(SENTINEL.encode()) for line in core_log)
    for row in summary.get('cases', []):
        bucket = Counter()
        leaks += row.get('sentinel_leaks', 0)
        for step in row.get('http_steps', []):
            if (status := step.get('status')) is not None:
                bucket[str(status)] += 1
                if status >= 500:
                    findings.add((step['method'], step['path'], status))
        counts[row['case']] = dict(bucket)
    summary.update(
        fuzz_seed=seed_value,
        http_status_buckets=counts,
        recorded_case_responses=sum(sum(bucket.values()) for bucket in counts.values()),
        sentinel_leak_count=leaks,
        http_5xx_findings=[
            {'method': method, 'path': path, 'status': status} for method, path, status in sorted(findings)
        ],
    )
    coverage_path = suite_dir / 'coverage.json'
    if coverage_path.exists():
        inventory = json.loads(coverage_path.read_text())['route_inventory']
        groups = 'src/langbot/pkg/api/http/controller/groups/'
        routes = {r['route'] for r in inventory['routes'] if r['source'].startswith(groups)}
        summary['discovered_http_routes'] = len(routes)
        summary['unresolved_route_declarations'] = [item for item in inventory['unresolved'] if item.startswith(groups)]
    if leaks or findings:
        summary['passed'] = gate['passed'] = False
        summary['outcome'] = 'FAIL'
        summary['errors'].append(f'{leaks} key disclosures and {len(findings)} distinct HTTP server errors')
    summary_path.write_text(json.dumps(summary, indent=2) + '\n')
    (root / 'gate/gate.json').write_text(json.dumps(gate, indent=2) + '\n')
    rules = suite_dir / 'expected-log-anomalies.json'
    if not rules.exists():
        rules.write_text('[]\n')
