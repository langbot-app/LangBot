"""The parallel Core jobs must account for every selected case exactly once."""

import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET

import yaml

from tools.ci_core_shards import SHARDS, TOMBSTONE, shard_for, verify_results


ROOT = Path(__file__).resolve().parents[2]


class CoreShardTests(unittest.TestCase):
    def test_workflow_requires_all_shards_and_combines_only_on_primary(self):
        jobs = yaml.safe_load((ROOT / '.github/workflows/run-tests.yml').read_text())['jobs']
        shards = jobs['unit-shards']
        self.assertEqual(shards['strategy']['matrix']['shard'], list(SHARDS))
        self.assertFalse(shards['strategy']['fail-fast'])
        self.assertIn('unit-shards', jobs['coverage']['needs'])
        self.assertIn('unit-shards', jobs['test']['needs'])
        self.assertIn('!cancelled()', jobs['test']['if'])
        self.assertEqual(shards['steps'][-1]['with']['if-no-files-found'], 'error')
        steps = {step['name']: step for step in jobs['test']['steps']}
        guard = steps['Verify Core shards and combine coverage']['if']
        self.assertEqual(guard, steps['Download Core shards']['if'])
        self.assertIn("fromJSON(needs.plan.outputs.selection)['unit-shards']", guard)
        self.assertIn('matrix.python-version == needs.plan.outputs.primary_python', guard)
        self.assertIn("!fromJSON(needs.plan.outputs.selection)['unit-shards']", steps['Run unit + smoke tests']['if'])
        self.assertIn(steps['Verify SDK provenance'], shards['steps'])

    def test_partition_routes_entire_modules_with_a_catch_all(self):
        for module in ('api', 'box'):
            self.assertEqual(shard_for(f'tests/unit_tests/{module}/test_one.py::test_me'), 'api')
        for module in ('agent', 'schedule'):
            self.assertEqual(shard_for(f'tests/unit_tests/{module}/test_one.py::test_me'), 'runner')
        for path in (TOMBSTONE, 'tests/smoke/test_one.py', 'tests/unit_tests/new/test_one.py'):
            self.assertEqual(shard_for(f'{path}::test_case[tests/unit_tests/api/]'), 'rest')

    def test_manifest_and_junit_disagreements_fail_even_with_equal_counts(self):
        cases = {
            'api': (
                'tests/unit_tests/api/test_a.py::TestA::test_x[a::b]',
                'tests.unit_tests.api.test_a.TestA',
                'test_x[a::b]',
            ),
            'runner': ('tests/unit_tests/agent/test_b.py::test_y', 'tests.unit_tests.agent.test_b', 'test_y'),
            'rest': ('tests/smoke/test_c.py::test_z', 'tests.smoke.test_c', 'test_z'),
        }
        for fault in ('none', 'missing', 'duplicate', 'drift', 'wrong_shard', 'wrong_case', 'failure', 'error'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                expected = sorted(case[0] for case in cases.values())
                if fault == 'missing':
                    expected.append('tests/unit_tests/api/test_d.py::test_missing')
                for name, (nodeid, classname, method) in cases.items():
                    part = root / f'core-shard-{name}'
                    part.mkdir()
                    collected = expected.copy()
                    finished = [nodeid]
                    xml = ET.Element('testsuites')
                    suite = ET.SubElement(xml, 'testsuite')
                    case = ET.SubElement(suite, 'testcase', classname=classname, name=method)
                    if name == 'api':
                        if fault == 'duplicate':
                            finished.append(nodeid)
                            suite.append(case)
                        elif fault == 'drift':
                            collected[0] += '_changed'
                        elif fault == 'wrong_shard':
                            finished = [cases['runner'][0]]
                        elif fault == 'wrong_case':
                            case.set('name', 'test_other')
                        elif fault in ('failure', 'error'):
                            ET.SubElement(case, fault)
                    (part / 'cases.json').write_text(json.dumps({'collected': collected, 'finished': finished}))
                    ET.ElementTree(xml).write(part / 'results.xml')
                if fault == 'none':
                    self.assertEqual(len(verify_results(root).findall('testsuite/testcase')), 3)
                else:
                    with self.assertRaises(ValueError):
                        verify_results(root)
