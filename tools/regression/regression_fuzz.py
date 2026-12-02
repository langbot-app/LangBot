"""Seeded input contracts on disposable Workspace fixtures."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from io import BytesIO
import json
import re
from threading import Barrier
import time
import warnings
from urllib.parse import urlencode
from uuid import uuid4
from zipfile import ZipFile, ZipInfo

from tools.entrypoints.log_scan import VARIABLE
from tools.entrypoints.regression_coverage import route_inventory
from tools.regression.fuzz_mcp import RESOURCE_TEXT, RESOURCE_URI, loopback_mcp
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
    'fuzz.stateful_lifecycle',
    'fuzz.monitoring_queries',
    'fuzz.workspace_embed_ops',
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


def bot_body(adapter, pipeline_id, enabled):
    config = {}
    if adapter == 'http_bot':
        config = {'signature_required': True, 'inbound_secret': 'offline-fixture'}
    return {
        'adapter': adapter,
        'adapter_config': config,
        'enable': enabled,
        'event_bindings': [
            {
                'event_pattern': 'message.received',
                'target_type': 'pipeline',
                'target_uuid': pipeline_id,
                'enabled': True,
            }
        ],
    }


def exercise_mcp(client, path, *, run_test=True):
    deadline = time.monotonic() + client.suite.timeout(30)
    while True:
        info = client.api('GET', path)['server']['runtime_info'] or {}
        if info.get('status') == 'connected' and info['resource_count']:
            break
        require(info.get('status') != 'error' and time.monotonic() < deadline, 'MCP fixture did not connect')
        time.sleep(0.1)

    if run_test:
        task = client.api('POST', path + '/test', {})
        deadline = time.monotonic() + client.suite.timeout(30)
        while True:
            runtime = client.api('GET', f'/api/v1/system/tasks/{task["task_id"]}')['runtime']
            if runtime['done']:
                require(not runtime.get('exception'), 'MCP connection test failed')
                break
            require(time.monotonic() < deadline, 'MCP connection test timed out')
            time.sleep(0.1)
    listed = client.api('GET', path + '/resources')['resources']
    require([item['uri'] for item in listed] == [RESOURCE_URI], 'Loopback resource missing')
    templates = client.api('GET', path + '/resource-templates')['resource_templates']
    require([item['uri_template'] for item in templates] == ['fixture://fuzz/{name}'], 'Loopback template missing')
    require(isinstance(client.api('GET', path + '/logs')['logs'], list), 'Missing MCP logs')
    result = client.api('POST', path + '/resources/read', {'uri': RESOURCE_URI})
    require([item['text'] for item in result['contents']] == [RESOURCE_TEXT], 'MCP resource readback differs')


def stateful_lifecycle(suite, row):
    from hypothesis import Phase, seed, settings, strategies as st
    from hypothesis.stateful import RuleBasedStateMachine, initialize, rule, run_state_machine_as_test

    client = FuzzClient(suite, row)
    api = client.api
    exercised = set()
    mcp_tested = False
    row['stateful_steps_executed'] = 0
    mutable = ('provider', 'model', 'pipeline', 'agent', 'base', 'webhook', 'key')

    @seed(suite.variables['fuzz_seed'])
    @settings(max_examples=3, stateful_step_count=18, database=None, deadline=None, phases=(Phase.generate,))
    class Lifecycle(RuleBasedStateMachine):
        def __init__(self):
            super().__init__()
            self.resources = ExitStack()
            self.webhooks = self.resources.enter_context(ExitStack())
            self.paths = {}
            self.names = {}

        def create(self, kind, **fields):
            name = fields.pop('name', None) or unique_name()
            stack = self.webhooks if kind == 'webhook' else self.resources
            path, uid = stack.enter_context(client.disposable(kind, name, {'name': name, **fields}))
            self.paths[kind] = path
            self.names[kind] = name
            self.verify(kind)
            exercised.add(kind)
            row['stateful_resource_types_exercised'] = sorted(exercised)
            return uid

        def verify(self, kind):
            path = self.paths[kind]
            public = '?include_secret=false' if kind in ('provider', 'model') else ''
            item = api('GET', path + public)[kind]
            identity = COLLECTIONS[kind][2]
            require(str(item[identity]) == path.rsplit('/', 1)[1], f'{kind} identity changed')
            require(item['name'] == self.names[kind], f'{kind} readback lost the last write')
            if kind == 'key':
                require('key' not in item and item['secret_available'] is False, 'Key readback exposed the secret')
            return item

        def rename(self, kind, name):
            api('PUT', self.paths[kind], {'name': name})
            self.names[kind] = name
            self.verify(kind)

        @initialize()
        def models(self):
            provider = self.create('provider', **provider_body(suite))
            model = self.create('model', provider_uuid=provider)
            self.rename('provider', self.names['provider'] + '-edited')
            self.rename('model', self.names['model'] + '-edited')
            starred = COLLECTIONS['model'][0] + '/_/starred'
            original = api('GET', starred)['uuid']
            try:
                api('PUT', starred, {'uuid': model})
                require(api('GET', starred)['uuid'] == model, 'Star did not select owned model')
            finally:
                api('PUT', starred, {'uuid': original})
                require(api('GET', starred)['uuid'] == original, 'Previous starred model was not restored')
            row['stateful_steps_executed'] += 1

        @initialize()
        def routing(self):
            pipeline = self.create('pipeline')
            path = self.paths['pipeline']
            self.rename('pipeline', self.names['pipeline'] + '-edited')
            api('PUT', path + '/extensions', {'enable_all_skills': False})
            require(api('GET', path + '/extensions')['enable_all_skills'] is False, 'Extension update lost')
            name = self.names['pipeline'] + ' (Copy)'
            _, copy_id = self.resources.enter_context(client.disposable('pipeline', name, {}, create_at=path + '/copy'))
            require(api('GET', f'{PIPELINES}/{copy_id}')['pipeline']['name'] == name, 'Unexpected Pipeline copy')
            self.create('bot', **bot_body('http_bot', pipeline, False))
            bindings = bot_body('http_bot', copy_id, True)['event_bindings']
            api('PUT', self.paths['bot'], {'enable': True, 'event_bindings': bindings})
            bot = self.verify('bot')
            require(
                bot['enable'] and bot['event_bindings'][0]['target_uuid'] == bindings[0]['target_uuid'],
                'Bot did not adopt the enabled route',
            )
            api('GET', '/api/v1/agents/_/metadata')
            self.create('agent')
            self.rename('agent', self.names['agent'] + '-edited')
            require(api('GET', self.paths['agent'] + '/runs')['items'] == [], 'New Agent has runs')
            row['stateful_steps_executed'] += 1

        @initialize(top_k=st.integers(1, 8))
        def knowledge(self, top_k):
            api('GET', '/api/v1/knowledge/engines')
            api('GET', '/api/v1/knowledge/parsers')
            self.create(
                'base',
                knowledge_engine_plugin_id='langbot-team/LangRAG',
                creation_settings={
                    'embedding_model_uuid': suite.variables['embedding_model'],
                    'index_type': 'chunk',
                    'chunk_size': 512,
                    'overlap': 50,
                },
                retrieval_settings={'search_type': 'vector', 'top_k': top_k, 'query_rewrite': 'off', 'rerank': 'off'},
            )
            self.rename('base', self.names['base'] + '-edited')
            path = self.paths['base']
            require(api('GET', path + '/files')['files'] == [], 'New KB has files')
            query = {'query': 'fuzz fixture', 'retrieval_settings': {'top_k': top_k, 'filters': {}}}
            require(api('POST', path + '/retrieve', query)['results'] == [], 'Empty KB returned results')
            for invalid in ({'top_k': 0}, {'filters': []}):
                client.response('POST', path + '/retrieve', {**query, 'retrieval_settings': invalid}, allowed=(400,))
            row['stateful_steps_executed'] += 1

        @initialize()
        def credentials(self):
            self.create('webhook', url='http://127.0.0.1:9/fuzz-unused', enabled=False)
            self.create('key', scopes=['resource.view'])
            for kind in ('key', 'webhook'):
                self.rename(kind, self.names[kind] + '-edited')
            row['stateful_steps_executed'] += 1

        @initialize(number=st.integers(0, 65535))
        def skill(self, number):
            self.create('skill', description='Fixture', instructions='First.')
            path = self.paths['skill']
            revision = self.verify('skill')['revision']
            content = f'Fixture {number}'
            update = api('PUT', path, {'base_revision': revision, 'instructions': content})['skill']
            file = path + '/files/notes.txt'
            api('PUT', file, {'content': content, 'base_revision': update['revision']})
            require(api('GET', file)['content'] == content, 'Skill file readback differs')
            require(any(f['path'] == 'notes.txt' for f in api('GET', path + '/files')['entries']), 'Skill file missing')
            require(api('GET', path + '/preview')['instructions'].strip() == content, 'Skill preview lost edit')
            _, package_bytes = client.response('GET', path + '/package', envelope=False)
            with ZipFile(BytesIO(package_bytes)) as archive:
                require(archive.read('notes.txt') == content.encode(), 'Published Skill package lost file edit')
            row['stateful_steps_executed'] += 1

        @initialize()
        def mcp(self):
            nonlocal mcp_tested
            self.create('server', mode='http', enable=False, extra_args={'url': url})
            path = self.paths['server']
            api('PUT', path, {'enable': True})
            exercise_mcp(client, path, run_test=not mcp_tested)
            mcp_tested = True
            row['stateful_steps_executed'] += 1

        @rule(kind=st.sampled_from(mutable), number=st.integers(0, 65535))
        def edit(self, kind, number):
            self.verify(kind)
            self.rename(kind, f'qa-fuzz-{kind}-{number}')
            row['stateful_steps_executed'] += 1

        @rule(number=st.integers(0, 65535))
        def replace_webhook(self, number):
            self.webhooks.close()
            self.create('webhook', url='http://127.0.0.1:9/fuzz-unused', enabled=False, description=str(number))
            row['stateful_steps_executed'] += 1

        @rule(kind=st.sampled_from(tuple(COLLECTIONS)))
        def read_after_other_operations(self, kind):
            self.verify(kind)
            row['stateful_steps_executed'] += 1

        def teardown(self):
            self.resources.close()

    with loopback_mcp() as (url, methods):
        run_state_machine_as_test(Lifecycle, _min_steps=10)
    check(row, 'stateful_steps_executed', row['stateful_steps_executed'] >= 20, 'Too few state machine transitions')
    check(row, 'stateful_resource_types_exercised', exercised == COLLECTIONS.keys(), 'Missing resource lifecycle')
    check(
        row,
        'mcp_loopback_exercised',
        {'initialize', 'tools/list', 'resources/read'} <= set(methods),
        'Core did not exchange MCP requests with the fixture',
    )


def query_examples(seed_value):
    from hypothesis import Phase, given, seed, settings, strategies as st

    values = []

    @seed(seed_value)
    @settings(max_examples=5, database=None, deadline=None, phases=(Phase.generate,))
    @given(st.sampled_from((-1, 0, 1, 17, 1000000)), st.integers(0, 32), st.text(alphabet="AZ中_%'[]().*", max_size=12))
    def collect(limit, offset, search):
        values.append((limit, offset, search))

    collect()
    return values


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


def monitoring_queries(suite, row):
    client = FuzzClient(suite, row)
    prefix = '/api/v1/monitoring/'
    window = {'startTime': '2025-01-01T00:00:00Z', 'endTime': '2025-01-02T00:00:00Z'}
    pages = [(-1, 0, "fixture_%'[]"), (0, 1, '.*'), (1000000, 2, '中'), *query_examples(suite.variables['fuzz_seed'])]
    for index, (limit, offset, search) in enumerate(pages):
        start_hour = offset % 24
        page = {
            **window,
            'startTime': f'2025-01-01T{start_hour:02}:00:00Z',
            'botId': 'nonexistent-id',
            'limit': limit,
            'offset': offset,
        }
        for route in ('messages', 'llm-calls', 'tool-calls', 'embedding-calls', 'sessions', 'errors'):
            filters = {**page, 'knowledgeBaseId': 'nonexistent-id'} if route == 'embedding-calls' else page
            if route == 'sessions':
                filters = {**page, 'userQuery': search, 'isActive': 'true'}
            result = client.api('GET', prefix + route + '?' + urlencode(filters))
            require(result[route.replace('-', '_')] == [] and result['total'] == 0, f'Unexpected filtered {route}')
            require(1 <= result['limit'] <= max(1, limit) and result['offset'] == offset, 'Invalid page window')
        query = urlencode({**page, 'source': 'agent', 'summary': 'false', 'agentId': 'nonexistent-id'})
        require(client.api('GET', prefix + 'executions?' + query)['items'] == [], 'Unknown Agent returned executions')
        query = urlencode({**window, 'botId': 'nonexistent-id', 'bucket': ('hour', 'day')[index % 2]})
        require('summary' in client.api('GET', prefix + 'token-statistics?' + query), 'Missing token summary')
    recent = client.api('GET', prefix + 'messages?limit=2')
    require(isinstance(recent['messages'], list) and len(recent['messages']) <= 2, 'Message page exceeded its limit')
    query = '?' + urlencode({**window, 'botId': 'nonexistent-id', 'limit': 2})
    for route, field in (('overview', 'total_messages'), ('data', 'totalCount'), ('feedback', 'feedback')):
        result = client.api('GET', prefix + route + query)
        require(field in result, f'Missing {route} field {field}')
    client.api('GET', prefix + 'feedback/stats' + query)
    for fmt in ('json', 'csv'):
        headers, content = client.response(
            'GET', prefix + 'export' + query + '&type=messages&format=' + fmt, envelope=False
        )
        require(
            headers.get('content-type', '').startswith('text/csv')
            and content.decode('utf-8-sig').startswith('id,timestamp,bot_id,'),
            'Invalid monitoring export',
        )
    _, content = client.response('GET', prefix + 'executions/agent/nonexistent-id', envelope=False)
    require(json.loads(content)['code'] == 404, 'Missing execution did not return the documented business error')
    client.missing(prefix + 'messages/nonexistent-id/details')
    analysis = client.api('GET', prefix + 'sessions/nonexistent-id/analysis')
    require(analysis['found'] is False, 'Missing session returned an analysis')
    reset = prefix + 'sessions/reset-context'
    client.response('POST', reset, {}, allowed=(400,))
    client.response('POST', reset, {'bot_id': 'nonexistent-id', 'session_id': 'nonexistent-id'}, allowed=(404,))
    # Collect all negative window findings before applying the shared input gate.
    for path in (
        'sessions?status=failed',
        'overview?startTime=2025-01-02&endTime=2025-01-01',
        'overview?startTime=not-an-iso-timestamp',
    ):
        send(suite, row, 'GET', prefix + path, None, (400, 422), 'Invalid monitoring filter')
    count_endpoints(row, 'monitoring_endpoints_probed')


def offline_invitation(client, path):
    email = unique_name() + '@example.test'
    try:
        created = client.api('POST', path, {'email': email, 'role': 'viewer'})
        token = created['token']
        client.suite.secrets.append(token)
        require(created['delivery']['status'] == 'link_only', 'Unexpected invitation delivery')
        inspected = client.api('POST', '/api/v1/invitations/inspect', {'token': token})
        require(
            inspected['invitation'] == created['invitation'] and inspected['invitation']['normalized_email'] == email,
            'Invitation inspection differs from the issued invitation',
        )
    finally:
        # Listing by our unique email also recovers a create whose response failed.
        for item in client.api('GET', path)['invitations']:
            if item['normalized_email'] == email:
                revoked = client.api('DELETE', path + '/' + item['uuid'])['invitation']
                require(revoked['status'] == 'revoked', 'Invitation was not revoked')
        require(
            all(i['normalized_email'] != email for i in client.api('GET', path)['invitations']),
            'Invitation is still pending',
        )


def workspace_embed_ops(suite, row):
    client = FuzzClient(suite, row)
    api = client.api
    workspace = suite.variables['workspace_uuid']
    base = '/api/v1/workspaces'
    require(workspace in [w['uuid'] for w in api('GET', base)['workspaces']], 'Workspace missing from list')
    bootstrap = api('GET', base + '/bootstrap')['workspaces']
    require(any(w['workspace']['uuid'] == workspace for w in bootstrap), 'Workspace missing from bootstrap')
    current = api('GET', base + '/current')
    require(current['workspace']['uuid'] == workspace, 'Wrong current Workspace')
    require(api('GET', base + '/current/message-quota') == current['message_quota'], 'Workspace quota differs')
    api('GET', base + '/current/sandbox')
    require(api('GET', f'{base}/{workspace}/members')['members'], 'Workspace has no members')
    invitations = f'{base}/{workspace}/invitations'
    api('GET', invitations)
    system = api('GET', '/api/v1/system/info')
    if system['invitation_delivery'] == {'enabled': False, 'provider': None}:
        offline_invitation(client, invitations)
    state = base + '/current/language'
    languages = api('GET', state)
    original = languages['language']
    alternatives = [lang for lang in languages['supported_languages'] if lang != original]
    values = query_examples(suite.variables['fuzz_seed'])

    def catalog(filters):
        _, content = client.response('GET', '/api/v1/operations?' + urlencode(filters), envelope=False)
        return json.loads(content)['operations']

    try:
        for page_size, page, search in values:
            selected = alternatives[page % len(alternatives)]
            api('PUT', state, {'language': selected})
            client.response('PUT', state, {'language': 'fuzz-invalid'}, allowed=(400,))
            require(api('GET', state)['language'] == selected, 'Rejected edit changed Workspace language')
            # Only domain and q filter this catalog. Pagination and audit filters are ignored.
            fields = {'page': page, 'page_size': page_size, 'resource_type': 'bot', 'action': 'get', 'status': 'ok'}
            for domain, query in (('pipeline', 'pipeline'), ('workspace', search)):
                baseline = catalog({'domain': domain})
                require(baseline and all(item['domain'] == domain for item in baseline), 'Invalid operation domain')
                expected = [
                    item['id']
                    for item in baseline
                    if query.casefold() in json.dumps(item, ensure_ascii=False).casefold()
                ]
                items = catalog({**fields, 'domain': domain, 'q': query})
                require([item['id'] for item in items] == expected, 'Operation search changed the matching catalog')
                if domain == 'pipeline':
                    require('pipeline.list' in expected, 'Pipeline catalog missing pipeline.list')
    finally:
        api('PUT', state, {'language': original})
        require(api('GET', state)['language'] == original, 'Workspace language was not restored')
    client.missing('/api/v1/operations/nonexistent-id')
    require(isinstance(api('GET', '/api/v1/system/tasks')['tasks'], list), 'Missing task list')
    require(isinstance(api('GET', '/api/v1/knowledge/migration/status')['needed'], bool), 'Invalid migration status')
    require(api('GET', PIPELINES + '/_/metadata')['configs'], 'Missing Pipeline metadata')

    _, logo = client.response('GET', '/api/v1/embed/logo', envelope=False)
    require(logo.startswith(b'RIFF') and logo[8:12] == b'WEBP', 'Unexpected embed logo format')
    with ExitStack() as resources:
        name = unique_name()
        _, pipeline = resources.enter_context(client.disposable('pipeline', name, {'name': name}))
        publication = '/api/v1/operations/artifact.publication.get'
        producer = {'producer_type': 'pipeline', 'producer_id': pipeline}
        grant = api('POST', publication, producer)
        require(
            grant == {**producer, 'enabled': False, 'revision': None}, 'New Pipeline has an artifact publication grant'
        )
        name = unique_name()
        body = {'name': name, **bot_body('http_bot', pipeline, False)}
        path, uid = resources.enter_context(client.disposable('bot', name, body))
        embed = f'/api/v1/embed/{uid}'
        client.missing(embed + '/widget.js')
        # The public resolver serves only enabled web_page_bot adapters.
        api('PUT', path, bot_body('web_page_bot', pipeline, True))
        _, widget = client.response('GET', embed + '/widget.js', envelope=False)
        require(uid.encode() in widget, 'Widget did not embed the owned Bot identity')
        session = '?session_id=' + str(uuid4())
        require(api('GET', embed + '/messages/person' + session)['messages'] == [], 'New embed session has history')
        api('POST', embed + '/reset/person' + session, {})
        # Successful feedback persists a monitoring record without a deletion API.
        client.response('POST', embed + '/feedback', {'feedback_type': 0}, allowed=(400,))
        require(
            api('POST', embed + '/turnstile/verify', {'token': 'offline'})['token'].endswith('.dummy'),
            'Token verification did not use the offline configuration',
        )
        absent = '/api/v1/embed/' + str(uuid4())
        for method, suffix in (
            ('GET', '/widget.js'),
            ('GET', '/messages/person'),
            ('POST', '/reset/person'),
            ('POST', '/feedback'),
            ('POST', '/turnstile/verify'),
        ):
            client.response(method, absent + suffix, {} if method == 'POST' else None, allowed=(404,))
    client.response('POST', publication, producer, allowed=(404,))
    count_endpoints(row, 'workspace_embed_probed')


def run_case(suite, case, row):
    row['sentinel_leaks'] = 0
    if SENTINEL not in suite.secrets:
        suite.secrets.append(SENTINEL)
    name = case['scenario']
    if name == 'fuzz.route_matrix':
        route_matrix(suite, row)
    elif name == 'fuzz.stateful_lifecycle':
        stateful_lifecycle(suite, row)
    elif name == 'fuzz.monitoring_queries':
        monitoring_queries(suite, row)
    elif name == 'fuzz.workspace_embed_ops':
        workspace_embed_ops(suite, row)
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
