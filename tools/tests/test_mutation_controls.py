"""The pilot must distinguish a detected fault, a survivor and missing evidence."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from tools.base.log_scan import blocking_anomalies, scan
from tools.capabilities import mutation_controls as controls
from tools.ci_core_tests import ROOT, invariant_plan, suggest
from tools.runners.mutation_controls import clean_log_rules, main, report
from tools.verify_junit import verify_report


class SelectionTests(unittest.TestCase):
    def test_pilot_inventory_and_change_selection(self):
        rules, daily = invariant_plan()
        expected = {
            *{f'{area}-{n:02d}' for area in ('LA', 'RAG', 'SCH', 'MSG') for n in range(1, 6)},
            'CORE-01',
            'CORE-02',
            'CORE-03',
            'VDB-01',
            'VDB-02',
            'MSG-06',
            'MSG-07',
        }
        self.assertEqual(set(rules), expected)
        self.assertEqual(
            {c['id'] for c in daily},
            set(
                'L06 L07 L08 L09 L10 L11 R02 R03 R09 R10 R11 R12 R13 S01 S02 S04 S07 P03 P04 P06 P08 P09 '
                'C01 C02 C03 C04 V01 V02 V03 V04 P10 P11 P12 P13'.split()
            ),
        )
        for key, rule in rules.items():
            self.assertTrue(all(rule[field] for field in ('owner', 'rule', 'also_check', 'paths', 'tests')), key)
        for c in daily:
            self.assertIn(c['test'].split('[')[0], rules[c['invariant']]['tests'])
        for path, selected in [
            ('src/langbot/pkg/platform/schedule_conversation.py', {'S01', 'S07'}),
            ('src/langbot/pkg/agent/runner/platform_tools.py', {'S07'}),
            ('plugins/Runner/LocalAgent/pkg/model_calling.py', {'L06', 'L07'}),
            ('plugins/KnowledgeEngine/LangRAG/components/knowledge_engine/strategies/qa.py', {'R10'}),
            ('tests/unit_tests/platform/test_telegram_eba_adapter.py', {'P04'}),
            ('src/langbot/pkg/core/taskmgr.py', {'C01'}),
            ('src/langbot/pkg/vector/vdbs/valkey_search.py', {'V01'}),
            ('src/langbot/pkg/platform/adapters/discord/adapter.py', {'P04', 'P08', 'P10'}),
            ('sdk/src/langbot_plugin/api/entities/builtin/provider/message.py', {'L06', 'L07', 'P04', 'R02', 'S01'}),
            (
                'tools/contracts/mutation_controls.json',
                {'L06', 'L07', 'R02', 'R10', 'S01', 'S07', 'P04', 'P08', 'C01', 'V01', 'P10'},
            ),
            ('docs/en/intro.mdx', set()),
        ]:
            with self.subTest(path):
                affected, chosen = invariant_plan([path])
                self.assertEqual({c['id'] for c in chosen}, selected)
                plan = suggest([path])
                self.assertEqual(plan['invariants'], affected)
                self.assertEqual(
                    sum('mutation_controls' in row['command'] for row in plan['commands']), int(bool(selected))
                )

    def test_unrelated_change_has_no_controls_and_no_execution_claim(self):
        out = io.StringIO()
        with (
            patch('tools.runners.mutation_controls.changed_paths', return_value=['docs/en/intro.mdx']),
            redirect_stdout(out),
        ):
            self.assertEqual(main(['--base', 'main', '--list']), 0)
        self.assertEqual(json.loads(out.getvalue()), {'invariants': {}, 'controls': []})

    def test_invalid_ids_are_never_a_successful_empty_run(self):
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            for ids in ('', 'S01,S01', 'L06,unknown'):
                self.assertEqual(main(['--only', ids, '--list']), 2)

    def test_ci_keeps_observation_out_of_the_required_verdict(self):
        workflows = ROOT / '.github/workflows'
        daily = yaml.safe_load((workflows / 'daily-endurance.yml').read_text())['jobs']
        self.assertNotIn('effectiveness', daily['verdict']['needs'])
        self.assertIn('user-journeys', daily['verdict']['needs'])
        journeys = yaml.safe_load((ROOT / daily['user-journeys']['uses']).read_text())['jobs']
        pilot = yaml.safe_load((ROOT / journeys['effectiveness']['uses']).read_text())
        self.assertIn('pull_request', pilot[True])
        self.assertNotIn('pull_request_target', pilot[True])
        job = pilot['jobs']['observe']
        self.assertTrue(job['continue-on-error'])
        shell = '\n'.join(step.get('run', '') for step in job['steps'])
        for part in (
            '--base',
            '--daily',
            '--only',
            '--explore rotate',
            'tools/verify_junit.py',
            'tools.runners.log_scan',
        ):
            self.assertIn(part, shell)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.control = dict(
            id='S01',
            invariant='SCH-02',
            pr=True,
            source='src/example.py',
            function='answer',
            original='return True',
            fault='return False',
            test='tests/test_a.py::test_answer',
            symptom='wrong final answer',
        )
        for folder in ('src', 'tests'):
            (self.root / folder).mkdir()
        (self.root / 'tests/test_a.py').touch()
        (self.root / 'pytest.ini').touch()
        self.target = self.root / self.control['source']
        self.target.write_text('def answer():\n    return True\n\ndef other():\n    return True\n')

    def test_anchor_is_unique_scoped_and_semantic(self):
        _, _, variant = controls.prepare(self.control, self.root)
        self.assertIn('def other():\n    return True', variant)
        for change in (
            {'function': 'gone'},
            {'original': 'return 123'},
            {'fault': 'return (True)'},
            {'test': 'tests/test_a.py'},
        ):
            with self.subTest(change), self.assertRaises(ValueError):
                controls.prepare({**self.control, **change}, self.root)
        self.target.write_text('def answer():\n    return True\n    return True\n')
        with self.assertRaisesRegex(ValueError, 'anchor'):
            controls.prepare(self.control, self.root)

    def test_exploration_is_reproducible_and_excludes_fixed_and_out_of_scope_lines(self):
        self.target.write_text(
            'def answer(ok):\n    if not ok:\n        return False\n    if ok:\n        return True\n'
        )
        control = {**self.control, 'explore_from': 'if ok:'}
        with patch.object(controls, 'ROOT', self.root):
            a = controls.explore([control], 'SCH', 'test', 12)
            b = controls.explore([control], 'SCH', 'test', 12)
            self.assertEqual(a, b)
            self.assertEqual([item['line'] for item in a], [4])
            self.assertIsNone(a[0]['symptom'])
            with self.assertRaisesRegex(ValueError, 'boundary'):
                controls.explore([{**control, 'explore_from': 'removed'}], 'SCH', 'test', 12)

    def test_only_the_expected_assertion_on_the_private_source_counts(self):
        xml = self.root / 'out.xml'
        receipt = self.root / 'loaded.json'
        test = self.control['test']

        def check(body, code=1, **changes):
            xml.write_text(f'<testsuite><testcase name="test_answer">{body}</testcase></testsuite>')
            data = dict(
                tests=[test], executed=[test], modules=['example'], source=str(self.target), sha256='h', incomplete=[]
            )
            receipt.write_text(json.dumps({**data, **changes}))
            return controls.verdict(
                xml, receipt, target=self.target, digest='h', test=test, symptom=self.control['symptom'], code=code
            )

        failure = '<failure message="AssertionError: wrong final answer"/>'
        self.assertEqual(check(failure), 'EXPECTED_FAILURE')
        self.assertEqual(check('', 0), 'PASS')
        for bad in (
            '<error/>',
            '<skipped/>',
            '<failure message="AssertionError: unrelated"/>',
            '<failure message="TypeError: wrong final answer"/>',
            '<failure message="RuntimeError: AssertionError: wrong final answer"/>',
            '',
        ):
            self.assertNotEqual(check(bad), 'EXPECTED_FAILURE')
        for change in (
            {'modules': []},
            {'tests': []},
            {'executed': []},
            {'tests': [test, test]},
            {'source': 'original.py'},
            {'incomplete': [test]},
            {'sha256': 'other'},
            {'code': 2},
        ):
            self.assertEqual(check(failure, **change), 'INCOMPLETE')

    def test_restoration_and_incomplete_runs(self):
        original = self.target.read_text()
        for i, (stages, expected) in enumerate(
            [
                (['PASS', 'EXPECTED_FAILURE', 'PASS'], 'KILLED'),
                (['PASS', 'PASS', 'PASS'], 'SURVIVED'),
                (['PASS', 'TIMEOUT', 'PASS'], 'TIMEOUT'),
                (['PASS', 'EXPECTED_FAILURE', 'INCOMPLETE'], 'RESTORE_FAILED'),
                (['UNEXPECTED_FAILURE'], 'BASELINE_FAILED'),
            ]
        ):
            observations = []

            def run(work, target, *args):
                observations.append(target.read_text())
                self.assertNotEqual(target, self.target)
                return {'status': stages[len(observations) - 1]}

            dest = self.root / str(i)
            dest.mkdir()
            with patch.object(controls, 'ROOT', self.root), patch.object(controls, '_stage', run):
                row = controls.replay(self.control, dest, 5)
            self.assertEqual(row['status'], expected)
            self.assertEqual(self.target.read_text(), original)
            self.assertEqual(observations[0], original)
            if len(stages) == 3:
                self.assertIn('return False', observations[1])
                self.assertEqual(observations[2], original)

    def test_primary_provider_trace_is_bounded_to_one_per_clean_stage_and_test(self):
        _, catalog = invariant_plan()
        control = next(c for c in catalog if c['id'] == 'L06')
        rules = clean_log_rules([control, dict(control, id='X-example'), self.control])
        trace = 'Traceback (most recent call last):\nRuntimeError: no visible response\n'
        log = self.root / 'test.log'

        def blocking(label, content=trace):
            log.write_text(content)
            return blocking_anomalies(scan([(log, label)], rules, []))

        for allowed in ('L06-baseline', 'L06-restored', 'X-example-baseline'):
            self.assertFalse(blocking(allowed))
            self.assertTrue(blocking(allowed, trace * 2))
            self.assertTrue(blocking(allowed, trace.replace('no visible response', 'unexpected')))
        self.assertTrue(blocking('S01-baseline'))
        self.assertTrue(blocking('L06-fault'))

    def test_only_the_supervisor_is_green_on_a_confirmed_fault(self):
        with redirect_stdout(io.StringIO()):
            for status in ('KILLED', 'SURVIVED', 'INCOMPLETE', 'TIMEOUT'):
                row = dict(self.control, status=status, runs=[])
                rc = report(self.root, [row], sha='example', elapsed=1, seed=None)
                if status == 'KILLED':
                    self.assertEqual(rc, 0)
                    self.assertEqual(verify_report(self.root / 'supervisor.xml'), 1)
                else:
                    self.assertEqual(rc, 1)
                    with self.assertRaises(ValueError):
                        verify_report(self.root / 'supervisor.xml')
