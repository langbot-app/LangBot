"""Seeded input contracts on disposable Workspace fixtures."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
import json
import re
from threading import Barrier
import time
import warnings
from zipfile import ZipFile, ZipInfo

from tools.entrypoints.log_scan import VARIABLE
from tools.entrypoints.regression_coverage import route_inventory
from tools.regression.regression_api_checks import (
    check,
    expected_access,
    owned_resource,
    request,
    unique_name,
    user_headers,
)
from tools.regression.regression_local_cases import require
from tools.regression.regression_resource_cases import raw_request
from tools.regression.resource_cleanup import cleanup


SKILLS = '/api/v1/skills'
PROVIDERS = '/api/v1/provider/providers'
PIPELINES = '/api/v1/pipelines'
SENTINEL = 'FUZZ_SENTINEL_KEY_778899'
CASE_NAMES = (
    'fuzz.migration',
    'fuzz.skill_revision',
    'fuzz.provider_crud',
    'fuzz.pipeline_crud',
    'fuzz.archives',
    'fuzz.fields',
    'fuzz.route_matrix',
)
# Skip destructive lifecycle/auth mutations, websockets/SSE streams, and routes
# that make outbound public-internet requests during an offline blackbox run.
ROUTE_MATRIX_SKIP_SUBSTRINGS = (
    '/ws',
    '/stream',
    '/shutdown',
    '/restart',
    '/reset',
    '/setup',
    '/user/init',
    '/user/auth',
    '/user/password',
    '/user/change-password',
    '/user/set-password',
    '/user/logout',
    '/logout',
    '/user/passkey',
    '/user/space',
    '/user/bind-space',
    '/space-share/',
    '/lark/create-app',
    '/github/',
    '/marketplace',
    '/plugins/install/github',
    '/skills/install/github',
    '/webhooks/',
    '/plugin-webhooks/',
)
PATH_PARAM_RE = re.compile(r'<[^>]+>')


def add_cases(profile):
    require(profile['coverage_suite'] == 'fuzz', 'Input contracts require the fuzz suite')
    profile['scenario_groups'] = ['fuzz']
    profile['cases'].extend({'name': name, 'scenario': name, 'stage': name, 'expect': 'OK'} for name in CASE_NAMES)


def examples(seed_value):
    from hypothesis import Phase, given, seed, settings, strategies as st

    values = []

    @seed(seed_value)
    @settings(max_examples=6, database=None, deadline=None, phases=(Phase.generate,))
    @given(st.integers(1, 65535), st.binary(min_size=1, max_size=64))
    def collect(number, content):
        values.append((number, content))

    collect()
    return values


def provider_body(suite):
    return {
        'name': unique_name(),
        'requester': 'openai-chat-completions',
        'base_url': suite.variables['mock_base_url'],
        'api_keys': [SENTINEL],
    }


def observe(suite, row, method, path, response, allowed, started, label, *, check_business_code=True):
    status, _, content = response
    row.setdefault('http_steps', []).append({'method': method, 'path': path, 'status': status, 'input': label})
    if status >= 400:
        row['sentinel_leaks'] += content.count(SENTINEL.encode())
    if 400 <= status < 500 and status in allowed:
        normalized = '/'.join('#' if VARIABLE.fullmatch(piece) else piece for piece in path.split('/'))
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


def discover_matrix_routes(root=None):
    """Discover RouterGroup HTTP routes eligible for automated negative-input probing."""
    inventory = route_inventory({'contracts': []}, root=root)
    groups = 'src/langbot/pkg/api/http/controller/groups/'
    discovered = []
    seen = set()
    for entry in inventory['routes']:
        if not entry['source'].startswith(groups):
            continue
        method, template = entry['route'].split(' ', 1)
        if method not in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE'):
            continue
        if any(token in template for token in ROUTE_MATRIX_SKIP_SUBSTRINGS):
            continue
        if (method, template) in seen:
            continue
        seen.add((method, template))
        discovered.append((method, template))
    discovered.sort(key=lambda item: (item[1], item[0]))
    return discovered


def _materialize_probe_path(template):
    def replace(match):
        token = match.group(0)
        return '99999999' if token.startswith('<int:') else 'nonexistent-fuzz-id-123'

    return PATH_PARAM_RE.sub(replace, template)


def route_matrix(suite, row):
    routes = discover_matrix_routes()
    allowed = tuple(range(200, 500))
    probed = 0
    for method, template in routes:
        path = _materialize_probe_path(template)
        if method in ('POST', 'PUT', 'PATCH'):
            for label, payload in (
                ('Malformed JSON', b'{not-json'),
                ('JSON array root', b'[]'),
                ('JSON null root', b'null'),
                ('Empty JSON object', b'{}'),
            ):
                send(suite, row, method, path, payload, allowed, label, check_business_code=False)
                probed += 1
        elif PATH_PARAM_RE.search(template):
            send(suite, row, method, path, None, allowed, 'Nonexistent resource ID', check_business_code=False)
            probed += 1
    row['matrix_routes_discovered'] = len(routes)
    row['matrix_requests_sent'] = probed
    check(row, 'route_matrix_discovered', len(routes) >= 150 and probed > 0, f'Only discovered {len(routes)} routes')


def field_contracts(suite, row):
    values = examples(suite.variables['fuzz_seed'])
    invalid = (400, 422)
    with owned_resource(suite, row, PROVIDERS, provider_body(suite), item_key='provider', list_key='providers') as (
        path,
        uid,
    ):
        current = request(suite, row, 'GET', path + '?include_secret=true', headers=user_headers(suite))['provider']
        check(row, 'sentinel_registered', current['api_keys'] == [SENTINEL], 'Provider fixture key was not stored')
        for content in (b'{not-json', b'[]', b'null', b'"x"', b'123'):
            send(suite, row, 'PUT', path, content, invalid, 'Non-object provider update')
        for number, _ in values:
            for field in ('name', 'requester', 'base_url', 'api_keys'):
                send(suite, row, 'PUT', path, json.dumps({field: number}).encode(), invalid, 'Invalid ' + field)
        current = request(suite, row, 'GET', path + '?include_secret=false', headers=user_headers(suite))['provider']
        check(row, 'provider_redacted', SENTINEL not in json.dumps(current), 'Public provider readback exposed the key')
        send(suite, row, 'POST', SKILLS, b'{}', invalid, 'Missing Skill name')
        kb = '/api/v1/knowledge/bases/' + suite.variables['knowledge_base'] + '/retrieve'
        for number, _ in values:
            for field in ('filters', 'top_k'):
                setting = {'nested': number} if field == 'top_k' else [number]
                body = {'query': 'fixture', 'retrieval_settings': {field: setting}}
                send(suite, row, 'POST', kb, json.dumps(body).encode(), (200, *invalid), 'Invalid ' + field)
            invalid_uuid = json.dumps({'uuid': number}).encode()
            send(suite, row, 'PUT', '/api/v1/provider/models/llm/_/starred', invalid_uuid, invalid, 'Invalid model ID')
        execute = PIPELINES + '/_/migration/execute'
        for boundary in ('\x00', 'x' * 65536):
            for collection, body in (
                (PIPELINES, {'name': 'fixture', 'config': boundary}),
                ('/api/v1/agents', {'name': 'fixture', 'config': boundary}),
                ('/api/v1/mcp/servers', {'name': 'fixture', 'mode': boundary}),
                ('/api/v1/apikeys', {'name': 'fixture', 'expires_at': boundary}),
                (execute, {'confirmed': boundary, 'items': []}),
            ):
                allowed_codes = (*invalid, 429) if collection == execute else invalid
                send(
                    suite,
                    row,
                    'POST',
                    collection,
                    json.dumps(body).encode(),
                    allowed_codes,
                    'Invalid field type or value',
                )
        for token in (False, {}, 'x' * 65536):
            body = {'confirmed': True, 'items': [{'pipeline_uuid': uid, 'preview_token': token}]}
            send(suite, row, 'POST', execute, json.dumps(body).encode(), (*invalid, 429), 'Invalid migration selection')


def package(members):
    buf = BytesIO()
    with ZipFile(buf, 'w') as archive:
        for filename, content in members:
            archive.writestr(ZipInfo(filename), content)
    return buf.getvalue()


def skill_doc(name, text):
    return f'---\nname: {name}\ndescription: Fixture\n---\n{text}\n'.encode()


def invalid_archives(name, sample):
    valid = skill_doc(name, sample.hex())
    yield 'Empty upload', b''
    yield 'Non-ZIP input', sample.replace(b'PK', b'pk')
    yield 'Truncated ZIP', package([('SKILL.md', valid)])[:-22]
    yield 'Missing entry document', package([('notes.txt', sample)])
    yield 'Invalid UTF-8', package([('SKILL.md', b'\xff' + sample)])
    yield 'Broken frontmatter', package([('SKILL.md', b'---\nname: [\n---\n' + sample.hex().encode())])
    yield 'Non-mapping frontmatter', package([('SKILL.md', b'---\n- item\n---\n' + sample.hex().encode())])
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message="Duplicate name: 'SKILL.md'", category=UserWarning)
        duplicate = package([('SKILL.md', valid), ('SKILL.md', valid)])
    yield 'Duplicate entry document', duplicate


@contextmanager
def skill_fixture(suite, row):
    name = unique_name()
    path = SKILLS + '/' + name
    headers = user_headers(suite)

    def remove():
        catalog = request(suite, row, 'GET', SKILLS, headers=headers)['skills']
        if any(item['name'] == name for item in catalog):
            request(suite, row, 'DELETE', path, headers=headers)
        request(suite, row, 'GET', path, expected=404, headers=headers)

    body = {'name': name, 'description': name, 'instructions': 'First.'}
    try:
        created = request(suite, row, 'POST', SKILLS, body, headers=headers)['skill']
        yield name, path, created['revision']
    finally:
        cleanup(suite, row, 'skill_removed', remove)


def multipart(name, content, revision):
    from urllib3.filepost import encode_multipart_formdata

    return encode_multipart_formdata({'file': (name + '.zip', content, 'application/zip'), 'base_revision': revision})


def archive_contracts(suite, row):
    with skill_fixture(suite, row) as (name, path, revision):
        install = SKILLS + '/install/upload'
        publish = path + '/package'
        control, mime = multipart(name, package([('SKILL.md', skill_doc(name, 'Preview.'))]), revision)
        for preview in (install + '/preview', publish + '/preview'):
            send(suite, row, 'POST', preview, control, (200,), 'Valid multipart preview', mime)
        for _, sample in examples(suite.variables['fuzz_seed']):
            for label, content in invalid_archives(name, sample):
                body, mime = multipart(name, content, revision)
                for destination in (install, install + '/preview', publish, publish + '/preview'):
                    send(suite, row, 'POST', destination, body, (400, 422), label, mime)
        current = request(suite, row, 'GET', path, headers=user_headers(suite))['skill']
        check(row, 'publication_unchanged', current['revision'] == revision, 'Rejected package changed the revision')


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


def skill_revisions(suite, row):
    with skill_fixture(suite, row) as (name, path, revision):
        update = {'base_revision': revision, 'instructions': 'Updated.'}
        current = request(suite, row, 'PUT', path, update, headers=user_headers(suite))['skill']
        check(row, 'new_revision', current['revision'] != revision, 'Update did not advance the revision')
        for stale in (revision, 'invalid-revision'):
            body = json.dumps({'base_revision': stale, 'instructions': 'Unexpected.'}).encode()
            send(suite, row, 'PUT', path, body, (400, 409, 422), 'Stale Skill edit')
        readback = request(suite, row, 'GET', path)['skill']
        check(row, 'stale_edit_rejected', readback['revision'] == current['revision'], 'Stale write changed Skill')
        operations = []
        for index in range(8):
            content = package([('SKILL.md', skill_doc(name, f'Editor {index}.'))])
            data, mime = multipart(name, content, current['revision'])
            operations.append(('POST', data, mime, (200, 201, 204, 409, 429)))
        responses = burst(suite, row, path + '/package', operations)
        winners = [index for index, (status, _, _) in enumerate(responses) if 200 <= status < 300]
        check(row, 'one_publication', len(winners) == 1, f'{len(winners)} edits committed against one revision')
        latest = request(suite, row, 'GET', path)['skill']
        check(row, 'winning_content', latest['instructions'].strip() == f'Editor {winners[0]}.', 'Lost committed edit')
        request(suite, row, 'DELETE', path, headers=user_headers(suite))
        send(suite, row, 'DELETE', path, None, (400, 404), 'Delete an already removed Skill')


def concurrent_crud(suite, row, kind):
    collection = PROVIDERS if kind == 'provider' else PIPELINES
    body = provider_body(suite) if kind == 'provider' else {'name': unique_name()}
    with owned_resource(suite, row, collection, body, item_key=kind, list_key=kind + 's') as (path, uid):
        methods = ('GET', 'PUT', 'GET', 'PUT', 'DELETE', 'GET', 'PUT', 'GET')
        edit = json.dumps({'name': body['name'] + '-updated'}).encode()
        operations = [
            (method, edit if method == 'PUT' else None, 'application/json', (200, 204, 404, 409)) for method in methods
        ]
        responses = burst(suite, row, path, operations)
        for method, (status, _, content) in zip(methods, responses, strict=True):
            if method == 'GET' and status == 200:
                item = json.loads(content)['data'][kind]
                names = (body['name'], body['name'] + '-updated')
                require(item['uuid'] == uid and item['name'] in names, 'Unexpected fixture readback')
            if method == 'DELETE' and 200 <= status < 300:
                request(suite, row, 'GET', path, expected=404)


@contextmanager
def previewed_legacy_pipeline(suite, row, headers):
    body = {
        'name': unique_name(),
        'config': {
            'ai': {
                'runner': {'id': '', 'runner': 'local-agent'},
                'local-agent': {'model': suite.variables['chat_model']},
            }
        },
    }
    with owned_resource(
        suite, row, PIPELINES, body, item_key='pipeline', list_key='pipelines', record_absence=True
    ) as (path, uid):
        preview = request(suite, row, 'GET', PIPELINES + '/_/migration/preview', headers=headers)
        require(preview['workspace_uuid'] == suite.variables['workspace_uuid'], 'Preview Workspace changed')
        (item,) = [entry for entry in preview['items'] if entry['pipeline_uuid'] == uid]
        require(item['state'] == 'ready' and bool(item['preview_token']), 'Expected an actionable Pipeline preview')
        yield path, {'confirmed': True, 'items': [{'pipeline_uuid': uid, 'preview_token': item['preview_token']}]}


def obsolete_migration_previews(suite, row):
    from tools.regression.regression_storage_cases import rejected_request

    headers = user_headers(suite)
    execute = PIPELINES + '/_/migration/execute'
    with previewed_legacy_pipeline(suite, row, headers) as (path, selection):
        description = 'Edited after migration preview'
        request(suite, row, 'PUT', path, {'description': description}, headers=headers)
        edited = request(suite, row, 'GET', path, headers=headers)['pipeline']
        require(edited['description'] == description, 'Pipeline edit did not persist')
        rejection = rejected_request(suite, row, 'POST', execute, selection, expected=409, headers=headers)
        latest = request(suite, row, 'GET', path, headers=headers)['pipeline']
        check(
            row,
            'edited_preview_rejected',
            rejection['msg'] == 'preview_stale'
            and latest['config'] == edited['config']
            and latest['description'] == description,
            'Stale preview rejection must preserve the edited Pipeline',
        )

    with previewed_legacy_pipeline(suite, row, headers) as (path, selection):
        request(suite, row, 'DELETE', path, headers=headers)
        rejection = rejected_request(suite, row, 'POST', execute, selection, expected=404, headers=headers)
        check(row, 'deleted_preview_rejected', rejection['msg'] == 'pipeline_not_found', 'Expected a missing Pipeline')


def concurrent_migration_execute(suite, row):
    headers = user_headers(suite)
    execute = PIPELINES + '/_/migration/execute'
    with previewed_legacy_pipeline(suite, row, headers) as (_, selection):
        payload = json.dumps(selection).encode()
        operations = [('POST', payload, 'application/json', (200, 201, 202, 400, 409, 429)) for _ in range(8)]
        responses = burst(suite, row, execute, operations)
        task_ids = []
        for status, _, content in responses:
            if 200 <= status < 300:
                task_id = (json.loads(content).get('data') or {}).get('task_id')
                if task_id:
                    task_ids.append(task_id)
        migrated = 0
        task_exceptions = []
        for task_id in task_ids:
            deadline = time.monotonic() + suite.timeout(60)
            while True:
                task = request(suite, row, 'GET', f'/api/v1/system/tasks/{task_id}', headers=headers)
                if task['runtime']['done']:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError('Concurrent migration task did not finish')
                time.sleep(0.2)
            if task['runtime'].get('exception'):
                task_exceptions.append(task['runtime']['exception'])
            for item in (task.get('task_context') or {}).get('metadata', {}).get('results', []):
                if item.get('state') == 'migrated':
                    migrated += 1
        check(
            row,
            'concurrent_migration_winner',
            migrated == 1 and not task_exceptions,
            f'Expected 1 migrated result and 0 task exceptions, got migrated={migrated}, exceptions={task_exceptions}',
        )


def run_case(suite, case, row):
    row['sentinel_leaks'] = 0
    if SENTINEL not in suite.secrets:
        suite.secrets.append(SENTINEL)
    name = case['scenario']
    if name == 'fuzz.route_matrix':
        route_matrix(suite, row)
    elif name == 'fuzz.migration':
        from tools.regression.regression_storage_cases import pipeline_migration

        pipeline_migration(suite, row)
        obsolete_migration_previews(suite, row)
        concurrent_migration_execute(suite, row)
    elif name == 'fuzz.fields':
        field_contracts(suite, row)
    elif name == 'fuzz.archives':
        archive_contracts(suite, row)
    elif name == 'fuzz.skill_revision':
        skill_revisions(suite, row)
    else:
        concurrent_crud(suite, row, {'fuzz.provider_crud': 'provider', 'fuzz.pipeline_crud': 'pipeline'}[name])
    errors = row.get('input_errors', [])
    check(
        row,
        'input_contract',
        not errors and not row['sentinel_leaks'],
        f'{len(errors)} unexpected responses, {row["sentinel_leaks"]} key disclosures',
    )
    return {'result': case['expect']}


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
