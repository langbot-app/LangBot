"""Seeded input contracts on disposable Workspace fixtures."""

from contextlib import ExitStack, contextmanager
from io import BytesIO
import json
import time
from urllib.parse import urlencode
from uuid import uuid4
from zipfile import ZipFile

from tools.base.cleanup import cleanup
from tools.base.common import require
from tools.capabilities.api_checks import (
    check,
    owned_resource,
    request,
    unique_name,
    user_headers,
)
from tools.capabilities.fuzz_generators import (
    SENTINEL,
    bot_body,
    examples,
    invalid_archives,
    multipart,
    package,
    provider_body,
    query_examples,
    skill_doc,
)
from tools.capabilities.fuzz_inventory import PATH_PARAM_RE, discover_matrix_routes, materialize_probe_path
from tools.capabilities.fuzz_mcp import RESOURCE_TEXT, RESOURCE_URI, loopback_mcp
from tools.capabilities.fuzz_oracle import (
    COLLECTIONS,
    PIPELINES,
    PROVIDERS,
    SKILLS,
    FuzzClient,
    burst,
    count_endpoints,
    send,
)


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


def add_cases(profile):
    require(profile['coverage_suite'] == 'fuzz', 'Input contracts require the fuzz suite')
    profile['scenario_groups'] = ['fuzz']
    profile['cases'].extend({'name': name, 'scenario': name, 'stage': name, 'expect': 'OK'} for name in CASE_NAMES)


def route_matrix(suite, row):
    routes = discover_matrix_routes()
    allowed = tuple(range(200, 500))
    probed = 0
    for method, template in routes:
        path = materialize_probe_path(template)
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
    from tools.cases.storage import rejected_request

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


def mask_email(email):
    local, _, domain = email.partition('@')
    return f'{local[0]}***@{domain}'


def offline_invitation(client, path):
    email = unique_name() + '@example.test'
    try:
        created = client.api('POST', path, {'email': email, 'role': 'viewer'})
        token = created['token']
        client.suite.secrets.append(token)
        require(created['delivery']['status'] == 'link_only', 'Unexpected invitation delivery')
        inspected = client.api('POST', '/api/v1/invitations/inspect', {'token': token})
        require(
            inspected['invitation']
            == {
                'masked_email': mask_email(created['invitation']['normalized_email']),
                **{key: created['invitation'][key] for key in ('role', 'status', 'expires_at')},
            }
            and set(inspected['workspace']) == {'name', 'slug'},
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
        from tools.cases.storage import pipeline_migration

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
