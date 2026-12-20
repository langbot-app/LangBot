"""Exercise the fuzz suite's CLI and evidence contracts without starting Core."""

import importlib.util
from contextlib import nullcontext
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tools.runners.regression_ci import main as regression_ci_main
from tools.runners.ci_scenarios import suite_profile
from tools.capabilities import fuzz_oracle
from tools.capabilities.coverage import route_inventory
from tools.capabilities.fuzz_generators import SENTINEL, examples, invalid_archives, package, query_examples
from tools.capabilities.fuzz_inventory import ROUTE_MATRIX_SKIP_SUBSTRINGS, discover_matrix_routes
from tools.capabilities.fuzz_mcp import RESOURCE_TEXT, loopback_mcp
from tools.capabilities.fuzz_oracle import COLLECTIONS, PIPELINES, SKILLS, finish_evidence
from tools.cases import fuzz as fuzz


class FuzzTests(unittest.TestCase):
    def test_catalog_matches_fuzz_cases(self):
        catalog = Path(__file__).resolve().parents[1] / 'contracts/regression_contracts.json'
        bindings = [
            binding
            for contract in json.loads(catalog.read_text())['contracts']
            for binding in contract['bindings']
            if binding['profile'] == 'fuzz'
        ]
        self.assertCountEqual([binding['case'] for binding in bindings], fuzz.CASE_NAMES)
        migration = next(binding for binding in bindings if binding['case'] == 'fuzz.migration')
        self.assertTrue(
            {'edited_preview_rejected', 'deleted_preview_rejected', 'concurrent_migration_winner'}
            <= set(migration['checks'])
        )

        contracts = {item['id']: item for item in json.loads(catalog.read_text())['contracts']}
        routes = {item['route'] for item in route_inventory({'contracts': []})['routes']}
        for case, checks in {
            'fuzz.stateful_lifecycle': {
                'stateful_steps_executed',
                'stateful_resource_types_exercised',
                'mcp_loopback_exercised',
            },
            'fuzz.monitoring_queries': {'monitoring_endpoints_probed'},
            'fuzz.workspace_embed_ops': {'workspace_embed_probed'},
        }.items():
            contract = contracts[case]
            self.assertEqual((contract['priority'], contract['area']), ('P1', 'input-validation'))
            self.assertEqual(set(contract['bindings'][0]['checks']), checks | {'input_contract'})
            self.assertTrue(contract['routes'])
            self.assertFalse(set(contract['routes']) - routes)

    def test_discover_matrix_routes_covers_core_and_skips_destructive_endpoints(self):
        routes = discover_matrix_routes()
        self.assertGreaterEqual(len(routes), 150)
        for _, template in routes:
            for skipped in ROUTE_MATRIX_SKIP_SUBSTRINGS:
                self.assertNotIn(skipped, template)

    def test_offline_matrix_keeps_settings_but_excludes_outbound_connection_tests(self):
        inventory = {entry['route'] for entry in route_inventory({'contracts': []})['routes']}
        routes = discover_matrix_routes()
        for service in ('search', 'render'):
            settings = f'/api/v1/workspaces/current/services/{service}'
            self.assertIn(f'POST {settings}/test', inventory)
            self.assertNotIn(('POST', settings + '/test'), routes)
            self.assertIn(('GET', settings), routes)
            self.assertIn(('PUT', settings), routes)

    def test_migration_rejections_require_the_original_preview_and_preserved_edit(self):
        suite = SimpleNamespace(
            variables={'workspace_uuid': 'workspace', 'chat_model': 'model'},
            env={'LANGBOT_QA_USER_TOKEN': 'test-user'},
            secrets=[],
        )
        edited = {'description': 'Edited after migration preview', 'config': {'runner': 'legacy'}}
        execute = PIPELINES + '/_/migration/execute'

        def preview(uid):
            data = {
                'workspace_uuid': 'workspace',
                'items': [
                    {'state': 'ready', 'pipeline_uuid': uid, 'preview_token': uid + '-preview'},
                ],
            }
            return 200, {'code': 0, 'data': data}

        for conserved in (True, False):
            with self.subTest(conserved=conserved):
                fixtures = [nullcontext((PIPELINES + '/' + uid, uid)) for uid in ('edited', 'deleted')]
                after = edited if conserved else {**edited, 'config': {'runner': 'changed'}}
                replies = [
                    preview('edited'),
                    (200, {'code': 0}),
                    (200, {'code': 0, 'data': {'pipeline': edited}}),
                    (409, {'code': -1, 'msg': 'preview_stale'}),
                    (200, {'code': 0, 'data': {'pipeline': after}}),
                    preview('deleted'),
                    (200, {'code': 0}),
                    (404, {'code': -1, 'msg': 'pipeline_not_found'}),
                ]
                with (
                    patch.object(fuzz, 'owned_resource', side_effect=fixtures),
                    patch('tools.capabilities.api_checks.api', side_effect=replies) as api,
                    patch('tools.cases.storage.expected_access'),
                ):
                    row = {'case': 'fuzz.migration'}
                    if not conserved:
                        with self.assertRaisesRegex(ValueError, 'preserve the edited Pipeline'):
                            fuzz.obsolete_migration_previews(suite, row)
                        continue
                    fuzz.obsolete_migration_previews(suite, row)
                submissions = [c.args[3] for c in api.call_args_list if c.args[1:3] == ('POST', execute)]
                self.assertEqual(
                    submissions,
                    [
                        {'confirmed': True, 'items': [{'pipeline_uuid': uid, 'preview_token': uid + '-preview'}]}
                        for uid in ('edited', 'deleted')
                    ],
                )
                self.assertEqual(api.call_args_list[-2].args[1:3], ('DELETE', PIPELINES + '/deleted'))
                self.assertEqual(row['assertions']['deleted_preview_rejected'], 'passed')

    def test_fuzz_cli_passes_seed_to_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ['regression_ci', '--suite', 'fuzz', '--output', tmp + '/run', '--lbctl', 'lbctl']
            for extra, expected in (([], 20261201), (['--fuzz-seed', '927'], 927)):
                with self.subTest(seed=expected), patch.object(sys, 'argv', argv + extra):
                    with patch('tools.runners.ci_engine.run', return_value={'passed': True}) as run:
                        with self.assertRaises(SystemExit) as stopped:
                            regression_ci_main()
                    self.assertEqual(stopped.exception.code, 0)
                    args = run.call_args.args[0]
                    profile, _ = suite_profile(args.suite, 'fixture', fuzz_seed=args.fuzz_seed)
                    self.assertEqual(profile['vars']['fuzz_seed'], expected)
                    self.assertEqual(profile['scenario_groups'], ['fuzz'])
                    self.assertEqual([case['name'] for case in profile['cases']], list(fuzz.CASE_NAMES))

    def test_route_inventory_discovers_new_controller_without_loading_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, 'src/langbot/pkg/api/http/controller/groups/fixtures')
            folder.mkdir(parents=True)
            (folder / 'items.py').write_text(
                "raise RuntimeError('inventory must not import a controller')\n"
                "@group.group_class('fixture', '/api/v1/fixture')\n"
                'class Group:\n'
                '    def initialize(self):\n'
                "        @self.route('/items', methods=['GET', 'POST'])\n"
                '        def items(): pass\n'
                "        @self.websocket('/stream')\n"
                '        def stream(): pass\n'
            )
            inventory = route_inventory({'contracts': []}, root=tmp)
            self.assertEqual(inventory['unresolved'], [])
            self.assertEqual(
                {r['route'] for r in inventory['routes']}, {'GET /api/v1/fixture/items', 'POST /api/v1/fixture/items'}
            )

    def test_final_evidence_counts_observed_errors_and_closed_core_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / 'gate/suite'
            directory.mkdir(parents=True)
            step = {'method': 'POST', 'path': '/fixture', 'status': 503}
            rows = [
                {'case': 'archives', 'http_steps': [step, step, {**step, 'status': 400}]},
                {'case': 'fields', 'sentinel_leaks': 1, 'http_steps': [{**step, 'status': 422}]},
            ]
            summary_path = directory / 'summary.json'
            summary_path.write_text(json.dumps({'passed': True, 'errors': [], 'cases': rows}))
            prefix = 'src/langbot/pkg/api/http/controller/groups/'
            routes = [
                {'route': 'GET /a', 'source': prefix + 'test.py:1'},
                {'route': 'GET /a', 'source': prefix + 'test.py:2'},
                {'route': 'POST /a', 'source': prefix + 'test.py:3'},
                {'route': 'GET /outside', 'source': 'src/langbot/other.py:4'},
            ]
            inventory = {'routes': routes, 'unresolved': [prefix + 'dynamic.py:6']}
            (directory / 'coverage.json').write_text(json.dumps({'route_inventory': inventory}))
            (root / 'core.log').write_text(f'first {SENTINEL}\nsecond {SENTINEL}\n')
            gate = {'passed': True}
            finish_evidence(root, 1729, gate)
            summary = json.loads(summary_path.read_text())
            self.assertFalse(gate['passed'])
            self.assertFalse(summary['passed'])
            self.assertEqual(summary['fuzz_seed'], 1729)
            self.assertEqual(summary['recorded_case_responses'], 4)
            self.assertEqual(summary['discovered_http_routes'], 2)
            self.assertEqual(summary['unresolved_route_declarations'], [prefix + 'dynamic.py:6'])
            self.assertEqual(summary['http_status_buckets'], {'archives': {'503': 2, '400': 1}, 'fields': {'422': 1}})
            self.assertEqual(summary['http_5xx_findings'], [step])
            self.assertEqual(summary['sentinel_leak_count'], 3)
            self.assertEqual(json.loads((root / 'gate/gate.json').read_text()), gate)
            self.assertEqual(json.loads((directory / 'expected-log-anomalies.json').read_text()), [])

    @unittest.skipUnless(importlib.util.find_spec('hypothesis'), 'Hypothesis is installed in the dev environment')
    def test_seed_replays_generated_inputs_and_archive_bytes(self):
        def generate(seed):
            return [(number, tuple(invalid_archives('fixture', sample))) for number, sample in examples(seed)]

        first = generate(357)
        self.assertTrue(first)
        self.assertEqual(first, generate(357))
        self.assertNotEqual(first, generate(358))
        self.assertEqual(len(dict(first[0][1])), 8)
        self.assertEqual(query_examples(357), query_examples(357))
        self.assertNotEqual(query_examples(357), query_examples(358))

    def suite(self):
        return SimpleNamespace(
            variables={
                'workspace_uuid': 'workspace',
                'mock_base_url': 'http://127.0.0.1:9',
                'embedding_model': 'emb',
                'fuzz_seed': 357,
            },
            secrets=[],
            env={'LANGBOT_QA_USER_TOKEN': 'user'},
            write=Mock(),
            timeout=lambda seconds: seconds,
        )

    def test_loopback_mcp_handshake_and_catalog(self):
        def rpc(method, params=None):
            body = {'jsonrpc': '2.0', 'method': method, 'params': params or {}}
            if method != 'notifications/initialized':
                body['id'] = 11
            conn.request('POST', '/mcp', json.dumps(body), headers)
            response = conn.getresponse()
            status, raw = response.status, response.read()
            if method == 'initialize':
                headers['Mcp-Session-Id'] = response.getheader('Mcp-Session-Id')
            self.assertEqual(response.getheader('Mcp-Session-Id'), headers['Mcp-Session-Id'])
            if 'id' not in body:
                self.assertEqual((status, raw), (202, b''))
                return
            obj = json.loads(raw)
            self.assertEqual((status, obj['jsonrpc'], obj['id']), (200, '2.0', 11))
            return obj['result']

        headers = {'Content-Type': 'application/json'}
        with loopback_mcp() as (url, methods):
            peer = urlsplit(url)
            self.assertEqual(peer.hostname, '127.0.0.1')
            conn = HTTPConnection(peer.hostname, peer.port, timeout=2)
            try:
                self.assertEqual(rpc('initialize', {'protocolVersion': '2025-03-26'})['protocolVersion'], '2025-03-26')
                self.assertTrue(headers['Mcp-Session-Id'])
                rpc('notifications/initialized')
                self.assertEqual(rpc('ping'), {})
                self.assertEqual(rpc('tools/list')['tools'][0]['name'], 'echo')
                self.assertEqual(
                    rpc('tools/call', {'name': 'echo', 'arguments': {'text': 'hello'}})['content'][0]['text'], 'hello'
                )
                uri = rpc('resources/list')['resources'][0]['uri']
                self.assertIn('uriTemplate', rpc('resources/templates/list')['resourceTemplates'][0])
                self.assertEqual(rpc('resources/read', {'uri': uri})['contents'][0]['text'], RESOURCE_TEXT)
                self.assertEqual(methods[-1], 'resources/read')
                conn.request('DELETE', '/mcp', headers=headers)
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                response.read()
            finally:
                conn.close()
        with self.assertRaises(OSError):
            HTTPConnection(peer.hostname, peer.port, timeout=2).connect()

    @unittest.skipUnless(importlib.util.find_spec('hypothesis'), 'State machine requires Hypothesis')
    def test_stateful_machine_keeps_and_removes_owned_resources(self):
        suite = self.suite()
        objects = {}
        starred = {'uuid': 'original'}
        extensions = {}
        files = {}
        created = []
        methods = ['initialize', 'tools/list', 'resources/read']

        def respond(_, method, url, *, data=None, headers=None):
            path = urlsplit(url).path
            body = json.loads(data) if data is not None else {}

            def ok(payload=None):
                return 200, {}, json.dumps({'code': 0, 'data': payload}).encode()

            if path.endswith('/_/starred'):
                if method == 'PUT':
                    starred.update(body)
                return ok(starred)
            if path.endswith('/_/metadata') or path in ('/api/v1/knowledge/engines', '/api/v1/knowledge/parsers'):
                return ok({})
            for kind, (collection, _, identity) in COLLECTIONS.items():
                if path == collection or (kind == 'pipeline' and path.endswith('/copy')):
                    if path.endswith('/copy'):
                        body = {'name': objects[path.removesuffix('/copy')]['name'] + ' (Copy)'}
                    self.assertEqual(method, 'POST')
                    uid = body['name'] if identity == 'name' else str(len(created) + 1)
                    item = {**body, identity: uid}
                    if kind == 'skill':
                        item['revision'] = 'old'
                    if kind == 'key':
                        item.update(key='fixture-key', status='active')
                    objects[f'{collection}/{uid}'] = item
                    created.append(kind)
                    return ok({kind: item} if kind in ('key', 'skill', 'webhook') else {'uuid': uid})
            if path.endswith('/extensions'):
                if method == 'PUT':
                    extensions.update(body)
                return ok(extensions)
            if path.endswith('/runs'):
                return ok({'items': []})
            if path.endswith('/files/notes.txt'):
                if method == 'PUT':
                    files[path] = body
                return ok(files[path])
            if path.endswith('/files'):
                if path.startswith(SKILLS):
                    return ok({'entries': [{'path': 'notes.txt'}]})
                return ok({'files': []})
            if path.endswith('/retrieve'):
                if body['retrieval_settings'].get('top_k', 1) == 0 or isinstance(
                    body['retrieval_settings']['filters'], list
                ):
                    return 400, {}, b'{"code":-1}'
                return ok({'results': []})
            if path.endswith('/preview'):
                return ok(objects[path.removesuffix('/preview')])
            if path.endswith('/package'):
                content = files[path.removesuffix('/package') + '/files/notes.txt']['content']
                return 200, {}, package([('notes.txt', content.encode())])
            if path not in objects:
                return 404, {}, b'{"code":-1}'
            item = objects[path]
            kind = next(k for k, (c, _, _) in COLLECTIONS.items() if path.startswith(c + '/'))
            if method == 'PUT':
                item.update(body)
                if kind != 'skill':
                    return ok()
            elif method == 'DELETE':
                if kind == 'key':
                    item.update(status='revoked', secret_available=False)
                    item.pop('key')
                else:
                    del objects[path]
                return ok()
            visible = dict(item)
            if kind == 'key':
                visible.pop('key', None)
                visible['secret_available'] = False
            if kind == 'provider':
                self.assertIn('include_secret=false', url)
                visible.pop('api_keys')
            return ok({kind: visible})

        with (
            patch.object(fuzz_oracle, 'raw_request', side_effect=respond),
            patch.object(fuzz, 'loopback_mcp', return_value=nullcontext(('http://127.0.0.1:9', methods))),
            patch.object(fuzz, 'exercise_mcp'),
        ):
            row = {'case': 'fuzz.stateful_lifecycle'}
            fuzz.run_case(suite, {'scenario': row['case'], 'expect': 'OK'}, row)
        self.assertEqual(set(created), set(COLLECTIONS))
        self.assertGreaterEqual(row['stateful_steps_executed'], 20)
        self.assertEqual(row['assertions']['input_contract'], 'passed')
        self.assertEqual(starred['uuid'], 'original')
        self.assertTrue(all(v.get('status') == 'revoked' for v in objects.values()))
        self.assertGreater(len(suite._expected_log_anomalies), 10)

    def test_monitoring_queries_check_csv_and_rejection_statuses(self):
        suite = self.suite()

        def respond(_, method, url, **kwargs):
            path = urlsplit(url)
            route = path.path.removeprefix('/api/v1/monitoring/')
            args = parse_qs(path.query)
            if route == 'export':
                return 200, {'content-type': 'text/csv'}, b'id,timestamp,bot_id,bot_name\n'
            if route == 'sessions/reset-context':
                return (404 if 'bot_id' in json.loads(kwargs['data']) else 400), {}, b'{"code":-1}'
            if route.endswith('/details'):
                return 404, {}, b'{"code":-1}'
            if route.startswith('executions/'):
                return 200, {}, b'{"code":404}'
            if 'status' in args or (route == 'overview' and 'botId' not in args):
                return (500 if args.get('startTime') == ['not-an-iso-timestamp'] else 400), {}, b'{"code":-1}'
            payload = {
                'items': [],
                'found': False,
                'summary': {},
                'totalCount': {},
                'total_messages': 0,
                route.replace('-', '_'): [],
                'total': 0,
                'limit': max(1, int(args.get('limit', [1])[0])),
                'offset': int(args.get('offset', [0])[0]),
            }
            return 200, {}, json.dumps({'code': 0, 'data': payload}).encode()

        with (
            patch.object(fuzz_oracle, 'raw_request', side_effect=respond),
            patch.object(fuzz, 'query_examples', return_value=[]),
        ):
            row = {'case': 'fuzz.monitoring_queries'}
            with self.assertRaisesRegex(ValueError, 'unexpected responses'):
                fuzz.run_case(suite, {'scenario': row['case'], 'expect': 'OK'}, row)
        self.assertGreaterEqual(row['monitoring_endpoints_probed'], 12)
        exports = [step['path'] for step in row['http_steps'] if '/export?' in step['path']]
        self.assertCountEqual([parse_qs(urlsplit(path).query)['format'][0] for path in exports], ['json', 'csv'])
        self.assertEqual(len(suite._expected_log_anomalies), 5)
        self.assertTrue(all('500' not in r['pattern'] for r in suite._expected_log_anomalies))

    def test_workspace_embed_verifies_widget_and_restores_owned_state(self):
        suite = self.suite()
        language = 'en_US'
        removed = []
        created = {}
        invitations = []

        def respond(_, method, url, *, data=None, headers=None):
            nonlocal language
            path = urlsplit(url).path
            body = json.loads(data) if data is not None else {}
            if path.endswith('/current/language'):
                if method == 'PUT':
                    if body['language'] == 'fuzz-invalid':
                        return 400, {}, b'{"code":"invalid_language"}'
                    language = body['language']
                result = {'language': language, 'supported_languages': ['en_US', 'ja_JP']}
            elif path == '/api/v1/operations':
                params = parse_qs(urlsplit(url).query)
                domain = params['domain'][0]
                items = [{'domain': domain, 'id': domain + '.list'}]
                if params.get('q') == ['x']:
                    items = []
                return 200, {}, json.dumps({'operations': items}).encode()
            elif path.endswith('/operations/artifact.publication.get'):
                target = PIPELINES + '/' + body['producer_id']
                if target in removed:
                    return 404, {}, b'{"code":"resource_not_found"}'
                self.assertIn(target, created)
                result = {**body, 'enabled': False, 'revision': None}
            elif path.endswith('/operations/nonexistent-id') or path in removed:
                return 404, {}, b'{"code":"not_found"}'
            elif path in (PIPELINES, '/api/v1/platform/bots'):
                created[path + '/owned'] = body
                result = {'uuid': 'owned'}
            elif path in created:
                if method == 'DELETE':
                    removed.append(path)
                elif method == 'PUT':
                    created[path].update(body)
                result = {}
            elif path.endswith('/embed/logo'):
                return 200, {}, b'RIFF1234WEBP'
            elif path == '/api/v1/embed/owned/widget.js':
                if created['/api/v1/platform/bots/owned']['adapter'] != 'web_page_bot':
                    return 404, {}, b''
                return 200, {}, widget
            elif path == '/api/v1/embed/owned/messages/person':
                result = {'messages': []}
            elif path == '/api/v1/embed/owned/reset/person':
                result = {'message': 'reset'}
            elif path == '/api/v1/embed/owned/feedback':
                return 400, {}, b'{"code":-1}'
            elif path == '/api/v1/embed/owned/turnstile/verify':
                result = {'token': 'fixture.dummy'}
            elif path.startswith('/api/v1/embed/'):
                return 404, {}, b'{"code":-1}'
            elif path.endswith('/invitations'):
                if method == 'POST':
                    invitations.append(
                        {
                            'uuid': 'invite',
                            'normalized_email': body['email'],
                            'role': body['role'],
                            'status': 'pending',
                            'expires_at': '2099-01-01T00:00:00',
                        }
                    )
                    result = {'invitation': invitations[0], 'token': 'test-only', 'delivery': {'status': 'link_only'}}
                else:
                    result = {'invitations': invitations}
            elif path == '/api/v1/invitations/inspect':
                email = invitations[0]['normalized_email']
                result = {
                    'invitation': {
                        'masked_email': f'{email[0]}***@{email.partition("@")[2]}',
                        **{key: invitations[0][key] for key in ('role', 'status', 'expires_at')},
                    },
                    'workspace': {'name': 'Test Workspace', 'slug': 'test-workspace'},
                }
            elif path.endswith('/invitations/invite'):
                invitations.clear()
                result = {'invitation': {'status': 'revoked'}}
            else:
                responses = {
                    'workspaces': {'workspaces': [{'uuid': 'workspace'}]},
                    'bootstrap': {'workspaces': [{'workspace': {'uuid': 'workspace'}}]},
                    'current': {'workspace': {'uuid': 'workspace'}, 'message_quota': {}},
                    'message-quota': {},
                    'sandbox': {},
                    'members': {'members': ['owner']},
                    'info': {
                        'invitation_delivery': {
                            'enabled': delivery_enabled,
                            'provider': 'smtp' if delivery_enabled else None,
                        }
                    },
                    'tasks': {'tasks': []},
                    'status': {'needed': False},
                    'metadata': {'configs': ['ai']},
                }
                result = responses[path.rsplit('/', 1)[-1]]
            return 200, {}, json.dumps({'code': 0, 'data': result}).encode()

        for widget, delivery_enabled in ((b'wrong bot in widget', True), (b'owned', False)):
            created.clear()
            removed.clear()
            row = {'case': 'fuzz.workspace_embed_ops'}
            with (
                self.subTest(widget=widget),
                patch.object(fuzz, 'query_examples', return_value=[(1, 1, 'x')]),
                patch.object(fuzz_oracle, 'raw_request', side_effect=respond),
            ):
                case = {'scenario': row['case'], 'expect': 'OK'}
                if widget == b'owned':
                    fuzz.run_case(suite, case, row)
                    self.assertGreaterEqual(row['workspace_embed_probed'], 12)
                else:
                    with self.assertRaisesRegex(ValueError, 'Widget did not embed'):
                        fuzz.run_case(suite, case, row)
                self.assertEqual(language, 'en_US')
                self.assertEqual(removed, ['/api/v1/platform/bots/owned', PIPELINES + '/owned'])
                self.assertEqual(invitations, [])
                issued = any(
                    step['method'] == 'POST' and step['path'].endswith('/invitations') for step in row['http_steps']
                )
                self.assertEqual(issued, not delivery_enabled)
