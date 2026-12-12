"""Single-case diagnosis must preserve the original fixtures and verdict boundaries."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

from tools.capabilities.report import diagnose, summarize
from tools.runners import ci_engine, regression_report
from tools.runners.ci_scenarios import select_case, suite_profile
from tools.runners.regression_ci import main


class RegressionSelectionTests(unittest.TestCase):
    def test_list_respects_groups_without_a_stack(self):
        output = StringIO()
        argv = ['regression_ci', '--suite', 'scenarios', '--scenario-groups', 'faults', '--list-cases']
        with patch('sys.argv', argv), redirect_stdout(output), patch.object(ci_engine, 'run') as run:
            main()
        run.assert_not_called()
        cases = {item['name']: item for item in json.loads(output.getvalue())['cases']}
        self.assertEqual(cases['fallback429']['group'], 'base')
        self.assertTrue(cases['execution.cancel_cleanup']['selectable'])
        self.assertNotIn('callback_retry_identity', cases)

    def test_invalid_or_dependent_selection_fails_before_setup(self):
        for options, hint in (
            (['--case', 'missing'], '--list-cases'),
            (['--suite', 'state', '--case', 'chat'], '--suite state'),
            (['--suite', 'scenarios', '--case', 'runtime_restart_recovery'], '--restart-services'),
            (['--suite', 'scenarios', '--case', 'chat', '--restart-services'], 'without case selection'),
            (['--suite', 'scenarios', '--scenario-groups', 'plugins', '--case', 'plugins.command_version'], 'chat Bot'),
        ):
            stderr = StringIO()
            with (
                self.subTest(options=options),
                patch('sys.argv', ['regression_ci', *options]),
                redirect_stderr(stderr),
                self.assertRaises(SystemExit) as exit_status,
            ):
                main()
            self.assertEqual(exit_status.exception.code, 2)
            self.assertIn(hint, stderr.getvalue())

    def test_fallback_keeps_original_assertions_and_transitive_dependencies(self):
        profile, _ = suite_profile('smoke', 'test')
        select_case(profile, 'fallback429')
        self.assertEqual([item['name'] for item in profile['cases']], ['fallback429'])
        self.assertEqual([row['status'] for row in profile['cases'][0]['mock_requests']], [429, 200])
        self.assertEqual(
            [item['id'] for item in profile['resources']],
            ['mock_provider', 'error429_model', 'chat_model', 'fallback429_pipeline'],
        )
        self.assertEqual(profile['cleanup'], 'always')

    def test_keep_group_turns_retrieval_controls_and_fault_recovery(self):
        for name, resources in (
            ('group_reset_isolation', {'chat_bot', 'chat_pipeline'}),
            ('rag_retrieve', {'knowledge_base', 'other_knowledge_base', 'embedding_model'}),
            ('execution.cancel_cleanup', {'fault_interrupt_model', 'fault_interrupt_check_model'}),
        ):
            with self.subTest(name=name):
                profile, _ = suite_profile('scenarios', 'test', ['faults'])
                select_case(profile, name)
                self.assertEqual([item['name'] for item in profile['cases']], [name])
                self.assertTrue(resources <= {item['id'] for item in profile['resources']})
                self.assertEqual(profile['smoke']['group_turns'], 3)
                self.assertEqual(profile['smoke']['groups_per_case'], 2)

    def test_failed_setup_still_identifies_the_diagnostic_run(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'run'
            argv = [
                'regression_ci',
                '--lbctl',
                'lbctl',
                '--output',
                str(output),
                '--case',
                'fallback429',
                '--collect-coverage',
                '--database-url',
                'postgresql://test@localhost/disposable',
            ]
            gate = output / 'gate'
            manifest = gate / 'run-manifest.json'
            verdict_path = gate / 'gate.json'

            def fail_after_gate(args):
                gate.mkdir(parents=True)
                verdict_path.write_text('{"passed": true}')
                manifest.write_text(json.dumps({'artifacts': [{'path': str(verdict_path), 'sha256': 'outdated'}]}))
                raise RuntimeError('setup failed')

            with (
                patch('sys.argv', argv),
                patch.object(ci_engine, 'run', side_effect=fail_after_gate) as run,
                self.assertRaisesRegex(RuntimeError, 'setup failed'),
            ):
                main()
            profile, _ = run.call_args.args[0].case_profile
            self.assertEqual(profile['vars']['selected_case'], 'fallback429')
            payload = verdict_path.read_bytes()
            artifact = json.loads(manifest.read_text())['artifacts'][0]
            self.assertEqual(artifact['sha256'], hashlib.sha256(payload).hexdigest())
            self.assertEqual(artifact['bytes'], len(payload))
            verdict = json.loads(payload)
            self.assertFalse(verdict['passed'])
            self.assertEqual(verdict['scope'], 'single_case')
            self.assertEqual(verdict['suite'], 'smoke')
            self.assertEqual(verdict['selected_case'], 'fallback429')
            report = diagnose(output)
            self.assertEqual(report['verdict'], 'blocked')
            self.assertIn('--collect-coverage', report['reproduce'])
            self.assertIn('LANGBOT_REGRESSION_DATABASE_URL:?', report['reproduce'])
            self.assertNotIn('postgresql://', json.dumps([verdict, report]))

    def test_selected_case_cannot_pass_for_a_complete_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            suite = root / 'gate/suite'
            suite.mkdir(parents=True)
            rows = [
                {'case': 'group_chat_history', 'status': 'passed', 'turn': turn, 'group_index': group}
                for turn in (1, 2)
                for group in (0, 1)
            ]
            gate = dict(passed=True, suite='smoke', scope='single_case', selected_case='group_chat_history', requests=4)
            payload = json.dumps(gate).encode()
            (suite.parent / 'gate.json').write_bytes(payload)
            manifest = suite.parent / 'run-manifest.json'
            digest = {'path': 'gate.json', 'sha256': hashlib.sha256(payload).hexdigest()}
            manifest.write_text(json.dumps(dict(completeness='complete', run_id='r', artifacts=[digest])))
            (suite / 'summary.json').write_text(json.dumps(dict(passed=True, first_pass_complete=True, cases=rows)))
            (suite / 'cases.json').write_text(json.dumps(rows[:-1]))
            self.assertEqual(diagnose(root)['verdict'], 'incomplete')
            (suite / 'cases.json').write_text(json.dumps(rows))
            self.assertEqual(diagnose(root)['verdict'], 'passed')
            argv = ['regression_report', 'diagnose', directory, '--step-outcome', 'cancelled']
            with (
                patch('sys.argv', argv),
                redirect_stdout(StringIO()) as output,
                self.assertRaises(SystemExit) as status,
            ):
                regression_report.main()
            self.assertEqual(status.exception.code, 1)
            self.assertEqual(json.loads(output.getvalue())['verdict'], 'incomplete')
            with redirect_stdout(StringIO()) as out:
                self.assertFalse(summarize('core-smoke', root))
            self.assertIn('Single-case diagnosis', out.getvalue())
            for artifacts in ([], [{'path': 'gate.json', 'sha256': 'outdated'}]):
                manifest.write_text(json.dumps(dict(completeness='complete', run_id='r', artifacts=artifacts)))
                self.assertEqual(diagnose(root)['verdict'], 'incomplete')

    def test_diagnose_reports_terminal_difference_and_only_the_relevant_case(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            suite = root / 'gate/suite'
            suite.mkdir(parents=True)
            gate = {
                'passed': False,
                'suite': 'scenarios',
                'box_backend': 'docker',
                'replay': {'lbctl': 'bin with space/lbctl', 'plugins': 'plugins', 'scenario_groups': ['faults']},
            }
            (suite.parent / 'gate.json').write_text(json.dumps(gate))
            case = {
                'case': 'execution.timeout_cleanup',
                'status': 'failed',
                'assertions': {'run_status': 'failed'},
                'scenario_runs': [{'expected_status': 'timeout', 'status': 'failed', 'run_id': 'r1'}],
                'error': 'unexpected terminal state',
                'output': {'private': 'do-not-include'},
            }
            (suite / 'cases.json').write_text(json.dumps([case]))
            report = diagnose(root)
            self.assertEqual(report['verdict'], 'failed')
            self.assertEqual(report['first_failure']['actual'], 'failed')
            self.assertEqual(report['first_failure']['expected'], 'timeout')
            self.assertNotIn('do-not-include', json.dumps(report))
            argv = shlex.split(report['reproduce'])
            self.assertEqual(argv[argv.index('--case') + 1], case['case'])
            self.assertEqual(argv[argv.index('--lbctl') + 1], 'bin with space/lbctl')
            self.assertEqual(argv[:3], ['env', '-u', 'LANGBOT_REGRESSION_DATABASE_URL'])
            del case['scenario_runs'][0]['status']
            (suite / 'cases.json').write_text(json.dumps([case]))
            self.assertNotIn('actual', diagnose(root)['first_failure'])

    def test_same_docker_account_fails_fast_and_releases_slot(self):
        import os

        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            with ci_engine._docker_slot():
                with self.assertRaisesRegex(RuntimeError, 'Docker regression busy'):
                    with ci_engine._docker_slot():
                        self.fail('second run entered the same slot')
            with ci_engine._docker_slot():
                pass
