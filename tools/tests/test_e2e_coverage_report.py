import ast
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from tools.regression import ci_runner as regression_ci
from tools.regression import env as regression_env
from tools.regression.e2e_coverage_report import (
    analyze_storage_boundaries,
    build_report,
    merge_coverage_json,
    render_markdown,
    _file_stats,
)
from tools.entrypoints.regression_ci import main as regression_main
from tools.regression.ci_runner import _finish_e2e_coverage, _write_e2e_coverage_config


ROOT = Path(__file__).resolve().parents[2]


class E2ECoverageReportTests(unittest.TestCase):
    def test_merge_deduplicates_lines_and_uses_conservative_fallback_branch_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payloads = []
            for executed, covered_branches in [([1, 2], 1), ([2, 3], 1)]:
                path = root / f'{len(payloads)}.json'
                path.write_text(
                    json.dumps(
                        {
                            'files': {
                                '/checkout/src/langbot/pkg/sample.py': {
                                    'executed_lines': executed,
                                    'missing_lines': [4],
                                    'summary': {
                                        'num_statements': 4,
                                        'covered_branches': covered_branches,
                                        'num_branches': 2,
                                    },
                                }
                            }
                        }
                    )
                )
                payloads.append(path)
            merged = merge_coverage_json(payloads)['src/langbot/pkg/sample.py']
            self.assertEqual(merged['executed_lines'], [1, 2, 3])
            self.assertEqual(merged['missing_lines'], [4])
            self.assertEqual(merged['covered_branches'], 1)

    def test_merge_deduplicates_real_branch_arcs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = []
            for executed, missing in [([[1, 2]], [[1, 3]]), ([[1, 3]], [[1, 2]])]:
                path = root / f'{len(reports)}.json'
                path.write_text(
                    json.dumps(
                        {
                            'files': {
                                'src/langbot/pkg/sample.py': {
                                    'executed_lines': [1],
                                    'missing_lines': [],
                                    'executed_branches': executed,
                                    'missing_branches': missing,
                                    'summary': {'num_branches': 2, 'covered_branches': 1},
                                }
                            }
                        }
                    )
                )
                reports.append(path)
            merged = merge_coverage_json(reports)['src/langbot/pkg/sample.py']
            self.assertEqual(merged['executed_branches'], [[1, 2], [1, 3]])
            self.assertEqual(merged['missing_branches'], [])
            self.assertEqual(merged['covered_branches'], 2)

    def test_valid_input_cannot_mask_a_broken_second_lane(self):
        with tempfile.TemporaryDirectory() as directory:
            valid = Path(directory) / 'valid.json'
            valid.write_text(json.dumps({'files': {'src/langbot/a.py': {'executed_lines': [1], 'missing_lines': []}}}))
            broken = Path(directory) / 'broken.json'
            for content in (
                '{',
                '{}',
                '{"files":{"other.py":{}}}',
                '{"files":{"src/langbot/a.py":{}}}',
                '{"files":{"src/langbot/a.py":{"executed_lines":["invalid"],"missing_lines":[]}}}',
            ):
                with self.subTest(content=content):
                    broken.write_text(content)
                    with self.assertRaisesRegex(ValueError, 'broken.json'):
                        merge_coverage_json([valid, broken])

    def test_storage_boundary_uses_exact_line_and_ast_function_range(self):
        source = 'src/langbot/pkg/core/app.py'
        tree = compile((ROOT / source).read_text(), source, 'exec', ast.PyCF_ONLY_AST)
        function = next(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
        lines = [node.lineno for node in ast.walk(function) if isinstance(node, ast.stmt) and node is not function]
        data = {
            source: {
                'BOUNDARY': {
                    'id': 'S-test',
                    'line': lines[0],
                    'symbol': function.name,
                    'coverage_tier': 'partial',
                    'refactor_admitted': False,
                    'notes': '',
                }
            }
        }
        records = {
            source: {
                'executed_lines': [lines[0]],
                'missing_lines': lines[1:],
            }
        }
        result = analyze_storage_boundaries(data, records)[0]
        self.assertTrue(result['e2e_line_hit'])
        self.assertEqual(result['classification'], 'e2e_partial')
        self.assertGreater(result['function_statements'], 1)

    def test_function_coverage_excludes_definition_and_docstring_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'sample.py'
            source.write_text(
                'def never_called():\n'
                '    return 1\n\n'
                'def called_with_docstring():\n'
                '    """Coverage does not count this string."""\n'
                '    return 2\n'
            )
            records = {
                str(source): {
                    'executed_lines': [6],
                    'missing_lines': [2],
                }
            }
            stats = _file_stats(source, records)
            by_name = {item['name']: item for item in stats['functions']}
            self.assertEqual(by_name['never_called']['coverage_percent'], 0.0)
            self.assertEqual(by_name['called_with_docstring']['coverage_percent'], 100.0)

    def test_module_import_boundary_uses_file_scope(self):
        source = 'src/langbot/pkg/api/http/controller/group.py'
        data = {
            source: {
                'BOUNDARY': {
                    'id': 'S-import',
                    'line': 8,
                    'symbol': 'sqlalchemy.exc',
                    'coverage_tier': 'partial',
                    'refactor_admitted': False,
                    'notes': '',
                }
            }
        }
        result = analyze_storage_boundaries(
            data,
            {source: {'executed_lines': [8], 'missing_lines': [9]}},
        )[0]
        self.assertEqual(result['scope'], 'module')
        self.assertEqual(result['classification'], 'e2e_partial')

    def test_build_report_contains_storage_and_reverse_dependency_sections(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            coverage = root / 'coverage.json'
            coverage.write_text(
                json.dumps({'files': {'src/langbot/example.py': {'executed_lines': [], 'missing_lines': []}}})
            )
            graph = root / 'graph.json'
            graph.write_text(
                json.dumps(
                    {
                        'modules': {
                            'core': {
                                'legacy_upward_depends_on': ['api'],
                                'legacy_upward_readiness': {'api': {'coverage_tier': 'none'}},
                            }
                        }
                    }
                )
            )
            storage = root / 'storage.json'
            storage.write_text(json.dumps({}))
            report = build_report([coverage], graph, storage)
            self.assertEqual(len(report['legacy_upward_dependencies']), 1)
            self.assertEqual(report['core']['statements'], 0)

    def test_markdown_escapes_table_delimiters_and_uses_report_heading(self):
        report = {
            'coverage_json': ['coverage.json'],
            'core': {
                'covered_statements': 1,
                'statements': 1,
                'coverage_percent': 100.0,
                'covered_branches': 1,
                'branches': 1,
                'branch_coverage_percent': 100.0,
            },
            'storage_boundaries': [
                {
                    'id': 'S|1',
                    'file': 'src/langbot/a|b.py',
                    'line': 1,
                    'symbol': 'f|g',
                    'classification': 'e2e_covered',
                    'function_coverage_percent': 100.0,
                    'refactor_admitted': False,
                }
            ],
            'legacy_upward_dependencies': [],
            'priorities': [],
        }
        markdown = render_markdown(report)
        self.assertTrue(markdown.startswith('## E2E Core coverage report'))
        self.assertIn('S\\|1', markdown)
        self.assertIn('a\\|b.py', markdown)


class E2ECoverageProcessTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('coverage'), 'coverage.py is installed with the dev environment')
    def test_sigterm_writes_data_that_combine_and_json_can_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'worker.py'
            ready = root / 'ready'
            source.write_text(
                'import pathlib\n'
                'import time\n'
                f'pathlib.Path({str(ready)!r}).write_text("ready\\n")\n'
                'while True:\n'
                '    time.sleep(0.05)\n'
            )
            config = root / '.coveragerc'
            config.write_text(
                '[run]\nbranch = True\nparallel = True\nsigterm = True\n'
                f'source = {root}\ndata_file = {root / ".coverage-e2e"}\n'
            )
            process = subprocess.Popen(
                [sys.executable, '-m', 'coverage', 'run', f'--rcfile={config}', str(source)],
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 10
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            if not ready.exists():
                self.fail(self._process_output(process, 'worker did not become ready'))
            subprocess.run(['kill', '-TERM', str(process.pid)], check=True)
            return_code = process.wait(timeout=10)
            stdout, stderr = process.communicate()
            self.assertEqual(return_code, -signal.SIGTERM, f'stdout={stdout}\nstderr={stderr}')
            combine = subprocess.run(
                [sys.executable, '-m', 'coverage', 'combine', str(root)],
                capture_output=True,
                text=True,
                env=dict(os.environ, COVERAGE_RCFILE=str(config)),
            )
            self.assertEqual(combine.returncode, 0, combine.stderr)
            output = root / 'coverage.json'
            rendered = subprocess.run(
                [sys.executable, '-m', 'coverage', 'json', '-o', str(output)],
                capture_output=True,
                text=True,
                env=dict(os.environ, COVERAGE_RCFILE=str(config)),
            )
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            self.assertTrue(any(name.endswith('/worker.py') for name in json.loads(output.read_text())['files']))

    @staticmethod
    def _process_output(process, message):
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
        stdout, stderr = process.communicate(timeout=1)
        return f'{message}\nstdout={stdout}\nstderr={stderr}'

    @unittest.skipUnless(importlib.util.find_spec('coverage'), 'coverage.py is installed with the dev environment')
    def test_custom_sigterm_handler_flushes_coverage_before_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ready = root / 'ready'
            stopped = root / 'stopped'
            source = root / 'boot.py'
            source.write_text(
                'import pathlib\n'
                'import signal\n'
                'import sys\n'
                'import time\n'
                f'ready = pathlib.Path({str(ready)!r})\n'
                f'stopped = pathlib.Path({str(stopped)!r})\n'
                'def stop(signum, frame):\n'
                '    stopped.write_text("stopped\\n")\n'
                '    raise SystemExit(0)\n'
                'signal.signal(signal.SIGTERM, stop)\n'
                'ready.write_text("ready\\n")\n'
                'while True:\n'
                '    time.sleep(0.05)\n'
            )
            config = root / '.coveragerc'
            config.write_text(
                '[run]\nbranch = True\nparallel = True\nsigterm = True\n'
                f'source = {root}\ndata_file = {root / ".coverage-e2e"}\n'
            )
            process = subprocess.Popen(
                [sys.executable, '-m', 'coverage', 'run', f'--rcfile={config}', str(source)],
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 10
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            if not ready.exists():
                self.fail(self._process_output(process, 'boot did not become ready'))
            subprocess.run(['kill', '-TERM', str(process.pid)], check=True)
            return_code = process.wait(timeout=10)
            stdout, stderr = process.communicate()
            self.assertEqual(return_code, 0, f'stdout={stdout}\nstderr={stderr}')
            self.assertTrue(stopped.exists())
            self.assertTrue(list(root.glob('.coverage-e2e.*')))

    @unittest.skipUnless(importlib.util.find_spec('coverage'), 'coverage.py is installed with the dev environment')
    def test_state_combines_core_restarts_and_one_shot_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / 'run'
            (root / 'tools').symlink_to(ROOT / 'tools')
            package = root / 'src/langbot'
            package.mkdir(parents=True)
            (package / '__init__.py').touch()
            (root / 'main.py').write_text('import langbot.probe\n')
            (package / 'probe.py').write_text(
                'from pathlib import Path\n'
                'import time\n'
                'if Path("first").exists():\n'
                '    Path("second").touch()\n'
                'else:\n'
                '    Path("first").touch()\n'
                'time.sleep(60)\n'
            )

            def launch(command, **options):
                if str(root / 'main.py') not in command:
                    command = [sys.executable, '-c', 'pass']
                return subprocess.Popen(command, **options)

            def wait_for(marker):
                deadline = time.monotonic() + 10
                while not (output / '.private' / marker).exists():
                    self.assertLess(time.monotonic(), deadline, f'Core did not write {marker}')
                    time.sleep(0.02)

            (package / '__main__.py').write_text('import sys\nassert sys.argv[1:] == ["migrate", "--cloud"]\n')

            def state_checks(profile, profile_path, suite_dir, env, restart_owned, *, python_command):
                subprocess.run([*python_command, '-m', 'langbot', 'migrate', '--cloud'], env=env, cwd=root, check=True)
                wait_for('first')
                restart = restart_owned('core')
                self.assertNotEqual(restart['old_pid'], restart['new_pid'])
                wait_for('second')
                suite_dir.mkdir(parents=True)
                return {'passed': True}

            argv = [
                'regression_ci',
                '--suite',
                'state',
                '--collect-coverage',
                '--output',
                str(output),
                '--lbctl',
                'unused',
            ]
            with (
                patch.object(regression_ci, 'ROOT', root),
                patch.object(regression_ci, 'subprocess', wraps=subprocess) as commands,
                patch.object(regression_env, 'subprocess', commands),
                patch.object(regression_ci, 'owned_box_containers', return_value=[]),
                patch.object(regression_ci, 'prepare_published_plugins', return_value={'plugins': []}),
                patch.object(regression_ci, 'ready'),
                patch.object(regression_ci, 'Suite') as suite,
                patch.object(regression_ci, 'api', return_value=(200, {'code': 0, 'data': {'token': 'test'}})),
                patch.object(regression_ci, 'write_report', return_value={'evidence_errors': []}),
                patch('tools.regression.regression_state.run_state_checks', side_effect=state_checks),
                patch.object(sys, 'argv', argv),
                self.assertRaises(SystemExit) as exit_status,
            ):
                commands.STDOUT = subprocess.STDOUT
                commands.check_output.return_value = ''
                commands.Popen.side_effect = launch
                suite.return_value.call.return_value = {'workspace_uuid': 'test', 'plugins': []}
                regression_main()
            self.assertEqual(exit_status.exception.code, 0)
            files = json.loads((output / 'gate/e2e-coverage.json').read_text())['files']
            probe = next(record for name, record in files.items() if name.endswith('langbot/probe.py'))
            self.assertTrue({4, 6}.issubset(probe['executed_lines']))
            cli = next(record for name, record in files.items() if name.endswith('langbot/__main__.py'))
            self.assertIn(2, cli['executed_lines'])

    def test_finish_e2e_coverage_records_no_data_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / '.coveragerc'
            config.write_text('[run]\n')
            (root / 'gate').mkdir()
            (root / 'gate/gate.json').write_text(json.dumps({'passed': True}))
            failed = SimpleNamespace(returncode=1, stdout='', stderr='No data')
            with patch('tools.regression.ci_runner.subprocess.run', return_value=failed):
                errors = _finish_e2e_coverage(root, config)
            self.assertTrue(errors)
            self.assertTrue((root / 'gate/e2e-coverage-errors.json').exists())
            self.assertFalse(json.loads((root / 'gate/gate.json').read_text())['passed'])


class E2EWorkflowTests(unittest.TestCase):
    def test_endurance_job_only_collects_core_coverage_for_contracts(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/daily-endurance.yml').read_text())
        run = next(
            step['run']
            for step in workflow['jobs']['endurance']['steps']
            if step.get('name') == 'Run daily mixed load, contracts, and fault drills'
        )
        self.assertEqual(run.count('--collect-coverage'), 1)
        marker = 'if [[ "$WORKLOAD" == all'
        starts = [index for index in range(len(run)) if run.startswith(marker, index)]
        contracts = run[starts[1] : starts[2]]
        self.assertIn('--collect-coverage', contracts)
        mixed = run[: starts[1]]
        self.assertNotIn('--collect-coverage', mixed)

    def test_regression_ci_flag_is_opt_in_and_writes_required_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = _write_e2e_coverage_config(root)
            text = config.read_text()
            self.assertIn('branch = True', text)
            self.assertIn('parallel = True', text)
            self.assertIn('sigterm = True', text)
            self.assertIn(f'source = {ROOT / "src/langbot"}', text)
            self.assertIn(f'data_file = {root / ".coverage-e2e"}', text)
            base = ['regression_ci', '--lbctl', 'unused', '--output', str(root / 'run')]
            for extra, expected in [([], False), (['--collect-coverage'], True)]:
                with (
                    patch('sys.argv', [*base, *extra]),
                    patch('tools.regression.ci_runner.run', return_value={'passed': True}) as run,
                    patch('builtins.print'),
                    self.assertRaises(SystemExit) as result,
                ):
                    regression_main()
                self.assertEqual(result.exception.code, 0)
                self.assertEqual(run.call_args.args[0].collect_coverage, expected)


if __name__ == '__main__':
    unittest.main()
