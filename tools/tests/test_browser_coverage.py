"""Browser reach is distinct from contract assertions and never contains concrete URLs."""

import json
from pathlib import Path
import tempfile
import unittest

from tools.capabilities.browser_coverage import (
    browser_inventory,
    checked_observation,
    render_browser,
    require_browser_titles,
    summarize_browser,
)


class BrowserCoverageTests(unittest.TestCase):
    def setUp(self):
        self.inventory = {
            'pages': ['/home', '/wizard'],
            'http': [{'route': method + ' /api/v1/items/<id>'} for method in ('GET', 'PUT', 'DELETE')],
            'unresolved': [],
            'unsupported': [],
        }
        self.row = {
            'name': 'read',
            'status': 'passed',
            'pages': ['/home'],
            'http': {'GET /api/v1/items/<id>': [200, 200, 304], 'PUT /api/v1/items/<id>': [409]},
            'unmatched': 1,
        }

    def test_unregistered_case_details_stay_private(self):
        require_browser_titles(['two', 'one'], ['one', 'two'])
        for titles in ([], ['one', 'one'], ['one', 'private@example.invalid']):
            with self.assertRaises(ValueError) as failure:
                require_browser_titles(titles, ['one', 'two'])
            self.assertNotIn('private@example.invalid', str(failure.exception))

    def test_repeated_calls_and_multiple_cases_count_each_method_once(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'items.json'
            receipt = {'passed': True, 'cases': [self.row, dict(self.row, name='again')]}
            path.write_text(json.dumps(receipt))
            report = summarize_browser(path.parent, {'items': ['read', 'again']}, self.inventory)
            self.assertEqual(report['totals']['observed_routes'], 2)
            self.assertEqual(report['totals']['routes_with_2xx'], 1)
            self.assertEqual(report['totals']['unmatched_responses'], 2)
            self.assertEqual(report['non_2xx_only'], ['PUT /api/v1/items/<id>'])
            self.assertEqual(report['unobserved_routes'], ['DELETE /api/v1/items/<id>'])
            self.assertEqual(report['unvisited_pages'], ['/wizard'])
            self.assertEqual(report['http']['GET /api/v1/items/<id>'][200], ['items/read', 'items/again'])
            self.assertIn('1/2', render_browser(report))
            for bad in (
                {'passed': False},
                {'cases': []},
                {'cases': [self.row, dict(self.row, name='again', status='skipped')]},
            ):
                path.write_text(json.dumps({**receipt, **bad}))
                with self.assertRaises(ValueError):
                    summarize_browser(path.parent, {'items': ['read', 'again']}, self.inventory)

    def test_export_requires_known_templates_and_valid_evidence(self):
        for bad in (
            {'pages': []},
            {'pages': ['/home?key=private']},
            {'http': {}},
            {'http': {'GET /api/v1/items/private': [200]}},
            {'http': {'GET /api/v1/items/<id>': []}},
            {'http': {'GET /api/v1/items/<id>': ['200']}},
            {'unmatched': -1},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                checked_observation({**self.row, **bad}, self.inventory)
        exported = checked_observation(dict(self.row, body='private'), self.inventory)
        self.assertNotIn('private', json.dumps(exported))

    def test_inventory_uses_the_web_router_and_only_declared_api_routes(self):
        inventory = browser_inventory()
        self.assertIn('/auth/launcher', inventory['pages'])
        self.assertNotIn('/', inventory['pages'])
        routes = [item['route'] for item in inventory['http']]
        self.assertIn('GET /api/v1/system/info', routes)
        self.assertTrue(all(' /api/v1/' in route for route in routes))
        self.assertEqual(len(routes), len(set(routes)))
