"""Exercise the fuzz suite's CLI and evidence contracts without starting Core."""

import importlib.util
from contextlib import nullcontext
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.entrypoints import regression_ci
from tools.entrypoints.regression_coverage import route_inventory
from tools.regression import regression_fuzz as fuzz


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

    def test_discover_matrix_routes_covers_core_and_skips_destructive_endpoints(self):
        routes = fuzz.discover_matrix_routes()
        self.assertGreaterEqual(len(routes), 150)
        for _, template in routes:
            for skipped in fuzz.ROUTE_MATRIX_SKIP_SUBSTRINGS:
                self.assertNotIn(skipped, template)

    def test_migration_rejections_require_the_original_preview_and_preserved_edit(self):
        suite = SimpleNamespace(
            variables={'workspace_uuid': 'workspace', 'chat_model': 'model'},
            env={'LANGBOT_QA_USER_TOKEN': 'test-user'},
            secrets=[],
        )
        edited = {'description': 'Edited after migration preview', 'config': {'runner': 'legacy'}}
        execute = fuzz.PIPELINES + '/_/migration/execute'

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
                fixtures = [nullcontext((fuzz.PIPELINES + '/' + uid, uid)) for uid in ('edited', 'deleted')]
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
                    patch('tools.regression.regression_api_checks.api', side_effect=replies) as api,
                    patch('tools.regression.regression_storage_cases.expected_access'),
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
                self.assertEqual(api.call_args_list[-2].args[1:3], ('DELETE', fuzz.PIPELINES + '/deleted'))
                self.assertEqual(row['assertions']['deleted_preview_rejected'], 'passed')

    def test_fuzz_cli_passes_seed_to_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ['regression_ci', '--suite', 'fuzz', '--output', tmp + '/run', '--lbctl', 'lbctl']
            for extra, expected in (([], 20261201), (['--fuzz-seed', '927'], 927)):
                with self.subTest(seed=expected), patch.object(sys, 'argv', argv + extra):
                    with patch.object(regression_ci, 'run', return_value={'passed': True}) as run:
                        with self.assertRaises(SystemExit) as stopped:
                            regression_ci.main()
                    self.assertEqual(stopped.exception.code, 0)
                    args = run.call_args.args[0]
                    profile, _ = regression_ci.suite_profile(args.suite, 'fixture', fuzz_seed=args.fuzz_seed)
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
            (root / 'core.log').write_text(f'first {fuzz.SENTINEL}\nsecond {fuzz.SENTINEL}\n')
            gate = {'passed': True}
            fuzz.finish_evidence(root, 1729, gate)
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
            return [(number, tuple(fuzz.invalid_archives('fixture', sample))) for number, sample in fuzz.examples(seed)]

        first = generate(357)
        self.assertTrue(first)
        self.assertEqual(first, generate(357))
        self.assertNotEqual(first, generate(358))
        self.assertEqual(len(dict(first[0][1])), 8)
