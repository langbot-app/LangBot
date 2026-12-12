"""Single-case diagnosis must preserve the original fixtures and verdict boundaries."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.runners import ci_engine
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
            argv = ['regression_ci', '--lbctl', 'lbctl', '--output', str(output), '--case', 'fallback429']
            with (
                patch('sys.argv', argv),
                patch.object(ci_engine, 'run', side_effect=RuntimeError('setup failed')) as run,
                self.assertRaisesRegex(RuntimeError, 'setup failed'),
            ):
                main()
            profile, _ = run.call_args.args[0].case_profile
            self.assertEqual(profile['vars']['selected_case'], 'fallback429')
            verdict = json.loads((output / 'gate/gate.json').read_text())
            self.assertFalse(verdict['passed'])
            self.assertEqual(verdict['scope'], 'single_case')
            self.assertEqual(verdict['suite'], 'smoke')
            self.assertEqual(verdict['selected_case'], 'fallback429')

    def test_selected_case_cannot_pass_for_a_complete_suite(self):
        from tools.capabilities.report import diagnose, summarize

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            suite = root / 'gate/suite'
            suite.mkdir(parents=True)
            gate = {'passed': True, 'suite': 'smoke', 'scope': 'single_case', 'selected_case': 'chat'}
            (suite.parent / 'gate.json').write_text(json.dumps(gate))
            (suite.parent / 'run-manifest.json').write_text('{"completeness":"complete"}')
            (suite / 'summary.json').write_text('{"passed":true}')
            self.assertEqual(diagnose(root)['verdict'], 'incomplete')
            (suite / 'cases.json').write_text('[{"case":"chat","status":"passed"}]')
            self.assertEqual(diagnose(root)['verdict'], 'passed')
            with redirect_stdout(StringIO()) as out:
                self.assertFalse(summarize('core-smoke', root))
            self.assertIn('Single-case diagnosis', out.getvalue())
            (suite.parent / 'run-manifest.json').write_text(
                json.dumps(
                    {
                        'completeness': 'complete',
                        'artifacts': [{'path': 'gate.json', 'sha256': 'outdated'}],
                    }
                )
            )
            self.assertEqual(diagnose(root)['verdict'], 'incomplete')

    def test_diagnose_reports_terminal_difference_and_only_the_relevant_case(self):
        import shlex
        from tools.capabilities.report import diagnose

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

    def test_same_docker_account_fails_fast_and_releases_slot(self):
        import os

        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            with ci_engine._docker_slot():
                with self.assertRaisesRegex(RuntimeError, 'Docker regression busy'):
                    with ci_engine._docker_slot():
                        self.fail('second run entered the same slot')
            with ci_engine._docker_slot():
                pass
