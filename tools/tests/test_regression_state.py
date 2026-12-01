"""Challenge lifecycle retrieval oracles and keep the optional suite isolated."""

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.entrypoints.regression_ci import SUITE_BUDGETS, suite_profile
from tools.regression.regression_state import (
    document_absent,
    document_visible,
    monitor_run,
    pgvector_teardown,
    run_state_checks,
)
from tools.regression.regression_vector_skill_cases import pgvector_lifecycle
from tools.entrypoints.regression_suite import Suite, validate


class StateLifecycleTest(unittest.TestCase):
    def test_document_identity_and_content_are_both_required(self):
        document = {'engine_document_id': 'original-file'}
        original = {'metadata': {'file_id': 'original-file'}, 'content': [{'text': 'original-marker'}]}
        self.assertTrue(document_visible([original], document, 'original-marker'))
        self.assertFalse(document_visible([], document, 'original-marker'))
        for changed in (
            {'metadata': {'file_id': 'other-file'}, 'content': original['content']},
            {'metadata': original['metadata'], 'content': [{'text': 'other-marker'}]},
        ):
            with self.subTest(changed=changed):
                self.assertFalse(document_visible([changed], document, 'original-marker'))
                self.assertFalse(document_absent([changed], document, 'original-marker'))
        self.assertFalse(document_absent([original], document, 'original-marker'))
        self.assertTrue(document_absent([], document, 'original-marker'))

    def test_monitoring_recognizes_exact_completed_run_and_conversation(self):
        current = {'run_id': 'the-run', 'status': 'completed'}
        readable = {
            'source': 'agent',
            'run': current,
            'row': {'id': 'the-run', 'status': 'completed', 'conversation_id': 'group_session', 'finished_at_ms': 1234},
        }
        auth = {'Authorization': 'Bearer test-token'}
        with (
            patch('tools.regression.regression_state.user_headers', return_value=auth),
            patch('tools.regression.regression_state.request') as request,
        ):
            row = {}
            request.return_value = readable
            monitor_run(None, row, 'original', current, 'session')
            request.assert_called_once_with(
                None, row, 'GET', '/api/v1/monitoring/executions/agent/the-run?section=overview', headers=auth
            )
            self.assertEqual(row['assertions'], {'original_monitoring_readback': 'passed'})
            self.assertEqual(row['monitoring'][0]['conversation_id'], 'group_session')
            for location, key, changed in (
                ('run', 'run_id', 'neighbor-run'),
                ('run', 'status', 'running'),
                ('row', 'id', 'neighbor-run'),
                ('row', 'status', 'cancelled'),
                ('row', 'conversation_id', 'group_neighbor'),
                ('row', 'finished_at_ms', None),
            ):
                with self.subTest(location=location, key=key):
                    response = copy.deepcopy(readable)
                    response[location][key] = changed
                    request.return_value = response
                    rejected = {}
                    with self.assertRaises(ValueError):
                        monitor_run(None, rejected, 'wrong', current, 'session')
                    self.assertEqual(rejected['assertions'], {'wrong_monitoring_readback': 'failed'})
                    self.assertNotIn('monitoring', rejected)

    def test_state_profile_does_not_change_smoke_or_daily_cases(self):
        normal_profiles = ('smoke', 'daily')
        before = {name: suite_profile(name, 'test')[0] for name in normal_profiles}
        state, _ = suite_profile('state', 'state')
        validate(state)
        after = {name: suite_profile(name, 'test')[0] for name in normal_profiles}
        self.assertEqual(after, before)
        self.assertEqual([case['name'] for case in state['cases']], ['durable_state_lifecycle'])
        self.assertEqual(state['coverage_suite'], 'state')
        self.assertNotIn('execution', state)
        self.assertNotIn('scenario_groups', state)
        self.assertEqual(SUITE_BUDGETS['state'], 300)
        self.assertTrue(all(not resource.get('documents') for resource in state['resources']))
        for profile in after.values():
            self.assertNotIn('durable_state_lifecycle', {case['name'] for case in profile['cases']})


PGVECTOR_CHECKS = (
    'pgvector_kb_readback',
    'pgvector_files_indexed',
    'pgvector_dimension_bound',
    'pgvector_rows_persisted',
    'pgvector_vector_ranking',
    'pgvector_filter_exclusion',
    'pgvector_document_delete',
    'pgvector_kb_deleted',
    'pgvector_rows_cleared',
    'pgvector_teardown',
)


def _teardown_suite(root, workspace_uuid='ws-teardown'):
    profile = {'version': 1, 'cli': {'config': 'unused'}, 'cases': [{'name': 'teardown'}], 'cleanup': 'on-success'}
    suite = Suite(profile, root / 'profile.json', root)
    suite.variables['workspace_uuid'] = workspace_uuid
    return suite


def _database_profile():
    return {'vars': {'core_db_url': 'postgresql+asyncpg://user:secret@127.0.0.1:5432/langbot'}}


class PgvectorTeardownTest(unittest.TestCase):
    def test_zero_rows_pass_without_touching_a_passed_case(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch(
                'tools.regression.regression_state.pgvector_row_counts',
                return_value={'vectors': 0, 'knowledge_bases': 0, 'dimensions': []},
            ) as counts,
        ):
            suite = _teardown_suite(Path(folder))
            row = {'status': 'passed'}
            result = {'errors': [], 'incomplete': []}
            pgvector_teardown(suite, row, result, _database_profile())
        counts.assert_called_once()
        self.assertEqual(row['assertions'], {'pgvector_teardown': 'passed'})
        self.assertEqual(row['status'], 'passed')
        self.assertEqual(result['errors'], [])

    def test_leftover_rows_fail_the_assertion_and_the_case(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch(
                'tools.regression.regression_state.pgvector_row_counts',
                return_value={'vectors': 3, 'knowledge_bases': 1, 'dimensions': [3]},
            ),
        ):
            suite = _teardown_suite(Path(folder))
            row = {'status': 'passed'}
            result = {'errors': [], 'incomplete': []}
            pgvector_teardown(suite, row, result, _database_profile())
        self.assertEqual(row['assertions'], {'pgvector_teardown': 'failed'})
        self.assertEqual(row['status'], 'failed')
        self.assertFalse(result['incomplete'])
        self.assertIn('not fully removed', result['errors'][0])

    def test_timeout_is_incomplete_rather_than_a_hard_failure(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch(
                'tools.regression.regression_state.pgvector_row_counts',
                side_effect=TimeoutError('database timed out'),
            ),
        ):
            suite = _teardown_suite(Path(folder))
            row = {'status': 'passed'}
            result = {'errors': [], 'incomplete': []}
            pgvector_teardown(suite, row, result, _database_profile())
            suite.write('summary.json', result)
            suite.finish(result)
        self.assertEqual(row['assertions'], {'pgvector_teardown': 'failed'})
        self.assertEqual(row['status'], 'unknown')
        self.assertEqual(result['outcome'], 'INCOMPLETE')
        self.assertEqual(result['errors'], result['incomplete'])

    def test_dual_failure_preserves_the_primary_error_and_status(self):
        for primary_status in ('failed', 'unknown'):
            with (
                self.subTest(primary_status=primary_status),
                tempfile.TemporaryDirectory() as folder,
                patch(
                    'tools.regression.regression_state.pgvector_row_counts',
                    return_value={'vectors': 1, 'knowledge_bases': 0, 'dimensions': []},
                ),
            ):
                suite = _teardown_suite(Path(folder))
                row = {'status': primary_status, 'error': 'primary business failure'}
                result = {'errors': ['state lifecycle: primary business failure'], 'incomplete': []}
                pgvector_teardown(suite, row, result, _database_profile())
                suite.finish(result)
                self.assertEqual(row['error'], 'primary business failure')
                self.assertEqual(row['status'], primary_status)
                self.assertIn('state teardown:', result['errors'][-1])
                self.assertEqual(result['outcome'], 'FAIL')

    def test_run_state_checks_reports_the_pgvector_contract_as_passed(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch('tools.regression.regression_state._state_lifecycle') as lifecycle,
            patch(
                'tools.regression.regression_state.pgvector_row_counts',
                return_value={'vectors': 0, 'knowledge_bases': 0, 'dimensions': []},
            ),
        ):
            root = Path(folder)
            profile, _ = suite_profile('state', 'teardown-test')
            profile['database_backend'] = 'postgresql'
            profile['vars']['core_db_url'] = 'postgresql+asyncpg://user:secret@127.0.0.1:5432/langbot'
            profile_path = root / 'state.json'
            profile_path.write_text('{}')

            def lifecycle_body(suite, result, row, *_):
                suite.variables['workspace_uuid'] = 'ws-teardown'
                row['status'] = 'passed'
                row['assertions'] = {name: 'passed' for name in PGVECTOR_CHECKS if name != 'pgvector_teardown'}

            lifecycle.side_effect = lifecycle_body
            result = run_state_checks(profile, profile_path, root / 'gate' / 'suite', {}, lambda *args, **kwargs: {})
            coverage = json.loads((root / 'gate' / 'suite' / 'coverage.json').read_text())
            cases = json.loads((root / 'gate' / 'suite' / 'cases.json').read_text())
        lifecycle.assert_called_once()
        contract = next(item for item in coverage['contracts'] if item['id'] == 'retrieval.pgvector_lifecycle')
        self.assertEqual(contract['status'], 'passed')
        self.assertEqual(cases[0]['assertions']['pgvector_teardown'], 'passed')
        self.assertEqual(result['outcome'], 'PASS')

    def test_exhausted_budget_still_grants_cleanup_a_positive_window(self):
        observed = {}

        def cleanup(suite):
            observed['window'] = suite.timeout(30)
            return []

        with (
            tempfile.TemporaryDirectory() as folder,
            patch('tools.regression.regression_state._state_lifecycle') as lifecycle,
            patch('tools.entrypoints.regression_suite.Suite.cleanup', autospec=True, side_effect=cleanup),
        ):
            root = Path(folder)
            profile, _ = suite_profile('state', 'budget-test')
            profile_path = root / 'state.json'
            profile_path.write_text('{}')

            def lifecycle_body(suite, result, row, *_):
                suite.variables['workspace_uuid'] = 'ws-budget'
                suite.write('owned.json', {'workspace_uuid': 'ws-budget', 'resources': []})
                raise TimeoutError('state budget exhausted')

            lifecycle.side_effect = lifecycle_body
            result = run_state_checks(
                profile, profile_path, root / 'gate' / 'suite', {}, lambda *args, **kwargs: {}, budget=30
            )
        self.assertGreater(observed['window'], 0)
        self.assertEqual(result['outcome'], 'INCOMPLETE')
        self.assertEqual(result['cases'][0]['status'], 'unknown')
        self.assertEqual(result['errors'], result['incomplete'])


class _LifecycleSuite:
    def __init__(self, output):
        self.output = Path(output)
        self.variables = {'workspace_uuid': 'ws-1', 'embedding_provider': 'prov-1', 'embedding_model': 'model-1'}
        self.profile = _database_profile()
        self.secrets = []
        self.calls = []
        self.documents = []

    def timeout(self, maximum):
        return maximum

    def write(self, name, value):
        path = self.output / name
        path.write_text(json.dumps(value))
        return str(path)

    def call(self, args):
        self.calls.append(args)
        if args[:2] == ['knowledge-base', 'ingest']:
            index = len(self.documents)
            self.documents.append(
                {'uuid': f'doc-{index}', 'engine_document_id': f'engine-{index}', 'status': 'completed'}
            )
        return {}


class PgvectorLifecycleTest(unittest.TestCase):
    def _run(self, folder, *, cleared, fail_ingest=False):
        suite = _LifecycleSuite(folder)
        deleted, requests = set(), []
        state = {'name': None, 'kb_deleted': False}

        def request(_suite, _row, method, path, body=None, headers=None):
            requests.append((method, path))
            if path == '/api/v1/provider/providers/prov-1':
                return {'provider': {'base_url': 'http://127.0.0.1:8123/v1'}}
            if path == '/api/v1/provider/models/embedding/model-1':
                return {'model': {'provider_uuid': 'prov-1'}}
            if path == '/api/v1/knowledge/bases' and method == 'POST':
                state['name'] = body['name']
                return {'uuid': 'kb-1'}
            if path.endswith('/files') and method == 'GET':
                return {'files': [dict(item) for item in suite.documents if item['uuid'] not in deleted]}
            if path.endswith('/retrieve'):
                alive = [item for item in suite.documents if item['uuid'] not in deleted]
                wanted = (body or {}).get('retrieval_settings', {}).get('filters')
                selected = [item for item in alive if not wanted or item['engine_document_id'] == wanted['file_id']]
                texts = ['Orchid petals in the greenhouse', 'Basalt forms from volcanic lava']
                return {
                    'results': [
                        {
                            'metadata': {'file_id': item['engine_document_id']},
                            'content': [{'text': texts[int(item['uuid'].split('-')[1])]}],
                            'distance': 0.1 * index,
                        }
                        for index, item in enumerate(selected[:2])
                    ]
                }
            if method == 'DELETE' and '/files/' in path:
                deleted.add(path.rsplit('/', 1)[1])
                return {}
            if path == '/api/v1/knowledge/bases/kb-1' and method == 'DELETE':
                state['kb_deleted'] = True
                return {}
            if path == '/api/v1/knowledge/bases/kb-1':
                return {
                    'base': {
                        'uuid': 'kb-1',
                        'name': state['name'],
                        'knowledge_engine_plugin_id': 'langbot-team/LangRAG',
                        'retrieval_settings': {'search_type': 'vector'},
                        'embedding_dimension': 3,
                    }
                }
            raise AssertionError(f'unexpected request {method} {path}')

        def ingest(args):
            if fail_ingest:
                raise RuntimeError('ingest failed')
            return _LifecycleSuite.call(suite, args)

        suite.call = ingest
        row = {}
        counts = iter(
            [
                {'vectors': 4, 'knowledge_bases': 1, 'dimensions': [3]},
                cleared,
            ]
        )

        def execute():
            with (
                patch('tools.regression.regression_vector_skill_cases.request', side_effect=request),
                patch(
                    'tools.regression.regression_vector_skill_cases.api',
                    side_effect=lambda *args, **kwargs: (
                        (404, {'code': 40401}) if state['kb_deleted'] else (200, {'code': 0, 'data': {}})
                    ),
                ),
                patch('tools.regression.regression_vector_skill_cases.expected_access'),
                patch(
                    'tools.regression.regression_vector_skill_cases.pgvector_row_counts',
                    side_effect=lambda *args, **kwargs: next(counts),
                ),
            ):
                return pgvector_lifecycle(suite, row)

        return suite, row, requests, execute

    def test_leftover_rows_after_delete_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            _, row, _, run = self._run(folder, cleared={'vectors': 2, 'knowledge_bases': 1, 'dimensions': [3]})
            with self.assertRaises(ValueError):
                run()
        self.assertEqual(row['assertions']['pgvector_rows_cleared'], 'failed')

    def test_knowledge_base_is_deleted_when_ingestion_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            suite, row, requests, run = self._run(
                folder, cleared={'vectors': 0, 'knowledge_bases': 0, 'dimensions': []}, fail_ingest=True
            )
            with self.assertRaises(RuntimeError):
                run()
            self.assertIn(('DELETE', '/api/v1/knowledge/bases/kb-1'), requests)
            self.assertEqual(row.get('cleanup_errors', []), [])


if __name__ == '__main__':
    unittest.main()
