"""Unit tests for log_scan hard-gate exit codes, allowlist, and workflow wiring."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from tools.entrypoints import log_scan


ROOT = Path(__file__).resolve().parents[2]
INFO_LINE = (
    '[2026-11-28 14:15:15.582985+00:00] INFO  [CORE.APP] start (app.py:10) [100][MainThread/Task-1][ws=-][-] Ready'
)
WARN_LINE = (
    '[2026-11-28 14:15:15.582985+00:00] WARN  [CORE.PIPELINE] finish_query (monitoring_helper.py:336) '
    '[100][MainThread/query-1][ws=test][Y-abc] Terminal monitoring write failed (attempt 1): TimeoutError()'
)
ERROR_LINE = (
    '[2026-11-28 14:15:15.582985+00:00] ERROR [CORE.PIPELINE] query (mgr.py:312) '
    '[100][MainThread/job][ws=test][Y-abc] RuntimeError: unhandled failure'
)
FATAL_LINE = (
    '[2026-11-28 14:15:15.582985+00:00] CRITICAL [CORE.APP] boot (app.py:99) '
    '[100][MainThread/job][ws=-][-] fatal boot crash'
)
HTTP_500_LINE = (
    '[2026-11-28 14:15:15.582985+00:00] INFO  [CORE.HTTP] access (logging.py:89) '
    '[100][MainThread/Task-1][ws=test][Y-abc] 127.0.0.1:35196 GET /api/v1/pipelines/123 1.1 500 12 34'
)
EMPTY_EXC_LINE = (
    '[2026-11-28 14:15:15.582985+00:00] ERROR [CORE.PIPELINE] finish_query (monitoring_helper.py:336) '
    '[100][MainThread/query-1][ws=test][Y-abc] Terminal monitoring write failed (attempt 1): '
)
BARE_TRACEBACK = '\n'.join(
    [
        INFO_LINE,
        'Traceback (most recent call last):',
        '  File "core.py", line 42, in run',
        '    raise RuntimeError("boom")',
        'RuntimeError: boom',
    ]
)
LOGGED_TRACEBACK = '\n'.join(
    [
        ERROR_LINE,
        '\tTraceback (most recent call last):',
        '\t  File "mgr.py", line 312, in query',
        '\tRuntimeError: unhandled failure',
    ]
)


class LogScanHardGateTests(unittest.TestCase):
    def _run_main(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = log_scan.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_missing_input_logs_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            allow = root / 'allow.yaml'
            allow.write_text('[]\n', encoding='utf-8')
            argv = [
                '--input',
                str(root / 'does-not-exist-*.log'),
                '--allowlist',
                str(allow),
                '--output',
                str(root / 'out'),
            ]
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
                log_scan.main(argv)
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn('no input logs matched', stderr.getvalue())

            proc = subprocess.run(
                [sys.executable, '-m', 'tools.entrypoints.log_scan', *argv],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn('no input logs matched', proc.stderr)

    def test_directory_match_does_not_count_as_input_log(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fake_log_dir = root / 'core.log'
            fake_log_dir.mkdir()
            allow = root / 'allow.yaml'
            allow.write_text('[]\n', encoding='utf-8')
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
                log_scan.main(
                    [
                        '--input',
                        str(root / '*.log'),
                        '--allowlist',
                        str(allow),
                        '--output',
                        str(root / 'out'),
                    ]
                )
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn('no input logs matched', stderr.getvalue())

    def test_missing_allowlist_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            log_file = root / 'core.log'
            log_file.write_text(INFO_LINE + '\n', encoding='utf-8')
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
                log_scan.main(
                    [
                        '--input',
                        str(log_file),
                        '--allowlist',
                        str(root / 'missing.yaml'),
                        '--output',
                        str(root / 'out'),
                    ]
                )
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn('allowlist file not found', stderr.getvalue())

    def test_blocking_anomalies_fail_by_default_and_write_reports(self):
        cases = [
            ('error', ERROR_LINE),
            ('fatal', FATAL_LINE),
            ('bare_traceback', BARE_TRACEBACK),
            ('logged_traceback', LOGGED_TRACEBACK),
            ('http_5xx', HTTP_500_LINE),
            ('empty_exception_message', EMPTY_EXC_LINE),
        ]
        for label, content in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                log_file = root / 'core.log'
                log_file.write_text(content + '\n', encoding='utf-8')
                allow = root / 'allow.yaml'
                allow.write_text('[]\n', encoding='utf-8')
                out = root / 'out'
                rc, _, err = self._run_main(['--input', str(log_file), '--allowlist', str(allow), '--output', str(out)])
                self.assertEqual(rc, 1)
                self.assertIn('log_scan: FAIL', err)
                report = json.loads((out / 'log-anomalies.json').read_text(encoding='utf-8'))
                self.assertFalse(report['gate']['passed'])
                self.assertEqual(report['gate']['mode'], 'default')
                self.assertGreaterEqual(report['gate']['blocking_count'], 1)
                md = (out / 'log-anomalies.md').read_text(encoding='utf-8')
                self.assertIn('Gate: **FAIL**', md)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            log_file = root / 'core.log'
            log_file.write_text(BARE_TRACEBACK + '\n', encoding='utf-8')
            allow = root / 'allow.yaml'
            allow.write_text('[]\n', encoding='utf-8')
            proc = subprocess.run(
                [
                    sys.executable,
                    '-m',
                    'tools.entrypoints.log_scan',
                    '--input',
                    str(log_file),
                    '--allowlist',
                    str(allow),
                    '--output',
                    str(root / 'out'),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn('log_scan: FAIL', proc.stderr)
            self.assertIn('[traceback]', proc.stderr)

    def test_allowlisted_error_respects_max_count(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            log_file = root / 'core.log'
            allow = root / 'allow.yaml'
            allow.write_text(
                yaml.safe_dump(
                    [
                        {
                            'pattern': 'core|CORE.PIPELINE|query|RuntimeError|RuntimeError: unhandled failure',
                            'reason': 'Controlled unit test fixture.',
                            'max_count': 1,
                        }
                    ]
                ),
                encoding='utf-8',
            )
            log_file.write_text(ERROR_LINE + '\n', encoding='utf-8')
            rc_ok, out_ok, _ = self._run_main(
                ['--input', str(log_file), '--allowlist', str(allow), '--output', str(root / 'ok')]
            )
            self.assertEqual(rc_ok, 0)
            self.assertIn('log_scan: PASS', out_ok)

            log_file.write_text(ERROR_LINE + '\n' + ERROR_LINE + '\n', encoding='utf-8')
            rc_fail, _, err_fail = self._run_main(
                ['--input', str(log_file), '--allowlist', str(allow), '--output', str(root / 'fail')]
            )
            self.assertEqual(rc_fail, 1)
            self.assertIn('log_scan: FAIL', err_fail)

    def test_warn_and_unparsed_ratio_pass_by_default_and_fail_in_strict_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            log_file = root / 'core.log'
            log_file.write_text(WARN_LINE + '\nunparsed banner line\n', encoding='utf-8')
            allow = root / 'allow.yaml'
            allow.write_text('[]\n', encoding='utf-8')

            rc_default, out_default, _ = self._run_main(
                ['--input', str(log_file), '--allowlist', str(allow), '--output', str(root / 'default')]
            )
            self.assertEqual(rc_default, 0)
            self.assertIn('log_scan: PASS', out_default)
            default_report = json.loads((root / 'default/log-anomalies.json').read_text(encoding='utf-8'))
            self.assertTrue(default_report['gate']['passed'])
            self.assertEqual(default_report['gate']['blocking_count'], 0)
            self.assertEqual(default_report['gate']['total_anomalies'], 2)

            rc_strict, _, err_strict = self._run_main(
                [
                    '--input',
                    str(log_file),
                    '--allowlist',
                    str(allow),
                    '--output',
                    str(root / 'strict'),
                    '--strict',
                ]
            )
            self.assertEqual(rc_strict, 1)
            self.assertIn('log_scan: FAIL', err_strict)
            strict_report = json.loads((root / 'strict/log-anomalies.json').read_text(encoding='utf-8'))
            self.assertFalse(strict_report['gate']['passed'])
            self.assertEqual(strict_report['gate']['mode'], 'strict')
            self.assertEqual(strict_report['gate']['blocking_count'], 2)

    def test_clean_log_passes_in_strict_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            log_file = root / 'core.log'
            log_file.write_text(INFO_LINE + '\n', encoding='utf-8')
            allow = root / 'allow.yaml'
            allow.write_text('[]\n', encoding='utf-8')
            rc, out, _ = self._run_main(
                ['--input', str(log_file), '--allowlist', str(allow), '--output', str(root / 'out'), '--strict']
            )
            self.assertEqual(rc, 0)
            self.assertIn('log_scan: PASS', out)

    def test_checked_in_allowlist_is_valid_and_guards_persistence_negative_case(self):
        allowlist_path = ROOT / 'tools/log_scan_allowlist.yaml'
        rules = yaml.safe_load(allowlist_path.read_text(encoding='utf-8'))
        self.assertIsInstance(rules, list)
        self.assertGreater(len(rules), 0)
        for rule in rules:
            self.assertIsInstance(rule, dict)
            self.assertTrue(isinstance(rule.get('pattern'), str) and rule['pattern'].strip())
            self.assertTrue(isinstance(rule.get('reason'), str) and rule['reason'].strip())
            self.assertIsInstance(rule.get('max_count'), int)
            self.assertGreater(rule['max_count'], 0)
            self.assertNotIn('Terminal monitoring write failed', rule['pattern'])

        expected_persistence_tb = '\n'.join(
            [
                '[2026-11-28 14:16:29.864766+00:00] ERROR [CORE.PLUGIN] call_tool (handler.py:2133) '
                '[8906][MainThread/Task-375][ws=c7e68f32-3529-541e-96e5-26395e38663d][Y-9bad43c5ed256775] '
                'Failed to execute tool register_skill BoxValidationError: '
                'Skill draft path must be a normalized absolute path under /workspace',
                '\tTraceback (most recent call last):',
                '\tlangbot_plugin.box.errors.BoxValidationError: '
                'Skill draft path must be a normalized absolute path under /workspace',
            ]
        )
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            log_file = root / 'langbot.stdout.log'
            log_file.write_text(INFO_LINE + '\n' + expected_persistence_tb + '\n', encoding='utf-8')
            rc_once, _, _ = self._run_main(
                [
                    '--input',
                    str(log_file),
                    '--service-map',
                    'langbot.stdout.log=core',
                    '--allowlist',
                    str(allowlist_path),
                    '--output',
                    str(root / 'once'),
                ]
            )
            self.assertEqual(rc_once, 0)

            log_file.write_text(
                INFO_LINE + '\n' + expected_persistence_tb + '\n' + expected_persistence_tb + '\n',
                encoding='utf-8',
            )
            rc_twice, _, _ = self._run_main(
                [
                    '--input',
                    str(log_file),
                    '--service-map',
                    'langbot.stdout.log=core',
                    '--allowlist',
                    str(allowlist_path),
                    '--output',
                    str(root / 'twice'),
                ]
            )
            self.assertEqual(rc_twice, 1)

    def test_persistence_acceptance_workflow_enforces_hard_log_scan_gate(self):
        workflow_path = ROOT / '.github/workflows/persistence-acceptance.yml'
        workflow = yaml.safe_load(workflow_path.read_text(encoding='utf-8'))
        steps = workflow['jobs']['persistence-runtime']['steps']
        scan_step = next(step for step in steps if step.get('name') == 'Scan persistence service logs')
        self.assertFalse(scan_step.get('continue-on-error', False))
        self.assertIn('tools.entrypoints.log_scan', scan_step['run'])
        self.assertIn('exit "$status"', scan_step['run'])
        upload_step = next(step for step in steps if step.get('name') == 'Upload persistence and Runtime evidence')
        self.assertIn('skill-network-processes/**/langbot.*.log', upload_step['with']['path'])

    def _make_uv_python_wrapper(self, bindir):
        uv_stub = bindir / 'uv'
        uv_stub.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "run" ] && [ "$2" = "--no-sync" ] && [ "$3" = "python" ]; then\n'
            '  shift 3\n'
            f'  exec "{sys.executable}" "$@"\n'
            'fi\n'
            'echo "Unexpected uv invocation: $*" >&2\n'
            'exit 2\n',
            encoding='utf-8',
        )
        uv_stub.chmod(0o700)

    def test_core_smoke_workflow_enforces_hard_log_scan_gate_and_nonempty_logs(self):
        workflow_path = ROOT / '.github/workflows/core-smoke.yml'
        workflow = yaml.safe_load(workflow_path.read_text(encoding='utf-8'))
        steps = workflow['jobs']['smoke']['steps']
        names = [step.get('name') for step in steps]
        scan_idx = names.index('Scan service logs')
        self.assertGreater(scan_idx, names.index('Prepare real services and run smoke with plugin scenarios'))
        self.assertLess(scan_idx, names.index('Preserve verdicts and resource samples'))
        scan_step = steps[scan_idx]
        self.assertFalse(scan_step.get('continue-on-error', False))
        self.assertIn('tools.entrypoints.log_scan', scan_step['run'])
        upload_step = next(step for step in steps if step.get('name') == 'Preserve verdicts and resource samples')
        self.assertIn('.qa/core-smoke/log-anomalies.*', upload_step['with']['path'])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            self._make_uv_python_wrapper(bindir)
            (root / 'tools').symlink_to(ROOT / 'tools')
            out = root / '.qa/core-smoke'
            out.mkdir(parents=True)
            summary = root / 'summary.md'
            env = {
                **os.environ,
                'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                'PYTHONPATH': str(ROOT),
                'GITHUB_STEP_SUMMARY': str(summary),
            }

            empty_proc = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertNotEqual(empty_proc.returncode, 0)
            self.assertIn('Expected non-empty service log missing', empty_proc.stderr)

            for name in ('core.log', 'runtime.log', 'box.log'):
                (out / name).write_text(INFO_LINE + '\n', encoding='utf-8')
            ok_proc = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
            self.assertIn('Gate: **PASS**', summary.read_text(encoding='utf-8'))

            summary.write_text('', encoding='utf-8')
            (out / 'core.log').write_text(INFO_LINE + '\n' + ERROR_LINE + '\n', encoding='utf-8')
            fail_proc = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(fail_proc.returncode, 1)
            self.assertIn('Gate: **FAIL**', summary.read_text(encoding='utf-8'))

    def test_fault_allowlist_extends_base_rules_and_bounds_fault_signatures(self):
        base_path = ROOT / 'tools/log_scan_allowlist.yaml'
        fault_path = ROOT / 'tools/log_scan_fault_allowlist.yaml'
        base_rules = yaml.safe_load(base_path.read_text(encoding='utf-8'))
        fault_rules = yaml.safe_load(fault_path.read_text(encoding='utf-8'))
        self.assertIsInstance(fault_rules, list)
        self.assertGreater(len(fault_rules), len(base_rules))
        for rule in fault_rules:
            self.assertIsInstance(rule, dict)
            self.assertTrue(isinstance(rule.get('pattern'), str) and rule['pattern'].strip())
            self.assertTrue(isinstance(rule.get('reason'), str) and rule['reason'].strip())
            self.assertIsInstance(rule.get('max_count'), int)
            self.assertGreater(rule['max_count'], 0)
            self.assertNotIn('Terminal monitoring write failed', rule['pattern'])

        base_patterns = {rule['pattern'] for rule in base_rules}
        fault_patterns = {rule['pattern'] for rule in fault_rules}
        self.assertTrue(base_patterns <= fault_patterns)

        fault_only_lines = [
            (
                'core.log',
                '[2026-11-28 19:35:48.181282+00:00] ERROR [CORE.AGENT] invoke (invoker.py:93) '
                '[63309][MainThread/query-1][ws=test][Y-abc] Runner plugin:langbot-team/LocalAgent/default unexpected error: '
                'langbot_plugin.entities.io.errors.ConnectionClosedError: Connection closed',
                1,
            ),
            (
                'core.log',
                '[2026-11-28 19:35:48.204706+00:00] ERROR [CORE.PIPELINE] _check_output (pipelinemgr.py:341) '
                '[63309][MainThread/query-1][ws=test][Y-abc] Agent runner plugin:langbot-team/LocalAgent/default execution failed: Connection closed',
                1,
            ),
            (
                'core.log',
                '[2026-11-28 19:35:48.194985+00:00] ERROR [CORE.PIPELINE] handle (chat.py:267) '
                '[63309][MainThread/query-1][ws=test][Y-abc] Conversation(1) Request Failed: '
                'langbot.pkg.agent.runner.errors.RunnerExecutionError: Agent runner plugin:langbot-team/LocalAgent/default execution failed: Connection closed',
                1,
            ),
            (
                'core.log',
                '[2026-11-28 19:35:46.609792+00:00] ERROR [CORE.API] handler_error (group.py:340) '
                '[63309][MainThread/Task-70][ws=test][Y-abc] Unhandled HTTP error '
                'request_id=503ee655-c098-49e6-8f98-11106cff29ea method=GET path=/api/v1/plugins '
                'langbot.pkg.plugin.errors.PluginRuntimeNotConnectedError: Plugin runtime is not connected',
                2,
            ),
            (
                'core.log',
                '[2026-11-28 19:35:46.610720+00:00] ERROR [CORE.HTTP] access (logging.py:89) '
                '[63309][MainThread/Task-70][ws=test][Y-abc] 127.0.0.1:35018 GET /api/v1/plugins 1.1 500 108 6153',
                2,
            ),
            (
                'runtime.log',
                '[2026-11-28 19:35:48.176558+00:00] ERROR [RUNTIME.IO] receive (stdio.py:300) '
                '[62650][MainThread/Task-238][ws=test][Y-abc] Error receiving message: 标准输出流意外关闭。',
                5,
            ),
            (
                'core.log',
                '\n'.join(
                    [
                        '[2026-11-28 19:37:35.821179+00:00] ERROR [CORE.PLUGIN] call_tool (handler.py:2133) '
                        '[63309][MainThread/Task-13828][ws=test][Y-abc] Failed to execute tool read ValueError: Path escapes the workspace boundary.',
                        '\tTraceback (most recent call last):',
                        '\tValueError: Path escapes the workspace boundary.',
                    ]
                ),
                1,
            ),
        ]
        for filename, entry, max_count in fault_only_lines:
            with self.subTest(filename=filename, max_count=max_count), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                log_file = root / filename
                log_file.write_text(INFO_LINE + '\n' + entry + '\n', encoding='utf-8')
                rc_strict, _, _ = self._run_main(
                    ['--input', str(log_file), '--allowlist', str(base_path), '--output', str(root / 'strict')]
                )
                self.assertEqual(rc_strict, 1)

                log_file.write_text(INFO_LINE + '\n' + '\n'.join([entry] * max_count) + '\n', encoding='utf-8')
                rc_bounded, _, _ = self._run_main(
                    ['--input', str(log_file), '--allowlist', str(fault_path), '--output', str(root / 'bounded')]
                )
                self.assertEqual(rc_bounded, 0)

                log_file.write_text(INFO_LINE + '\n' + '\n'.join([entry] * (max_count + 1)) + '\n', encoding='utf-8')
                rc_over, _, _ = self._run_main(
                    ['--input', str(log_file), '--allowlist', str(fault_path), '--output', str(root / 'over')]
                )
                self.assertEqual(rc_over, 1)

    def test_daily_endurance_workflow_enforces_hard_log_scan_gate_and_isolates_fault_allowlist(self):
        workflow_path = ROOT / '.github/workflows/daily-endurance.yml'
        workflow = yaml.safe_load(workflow_path.read_text(encoding='utf-8'))
        steps = workflow['jobs']['endurance']['steps']
        scan_step = next(step for step in steps if step.get('name') == 'Scan service logs')
        self.assertFalse(scan_step.get('continue-on-error', False))
        self.assertIn('tools.entrypoints.log_scan', scan_step['run'])
        self.assertIn('tools/log_scan_allowlist.yaml', scan_step['run'])
        self.assertIn('tools/log_scan_fault_allowlist.yaml', scan_step['run'])

        fault_disconnect_line = (
            '[2026-11-28 19:35:48.204706+00:00] ERROR [CORE.PIPELINE] _check_output (pipelinemgr.py:341) '
            '[63309][MainThread/query-1][ws=test][Y-abc] Agent runner plugin:langbot-team/LocalAgent/default execution failed: Connection closed'
        )

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            self._make_uv_python_wrapper(bindir)
            (root / 'tools').symlink_to(ROOT / 'tools')
            for lane in ('mixed', 'contracts', 'faults'):
                run_dir = root / '.qa/daily' / lane / 'run'
                run_dir.mkdir(parents=True)
                for name in ('core.log', 'runtime.log', 'box.log'):
                    (run_dir / name).write_text(INFO_LINE + '\n', encoding='utf-8')
            (root / '.qa/daily/faults/run/core.log').write_text(
                INFO_LINE + '\n' + fault_disconnect_line + '\n', encoding='utf-8'
            )
            summary = root / 'summary.md'
            env = {
                **os.environ,
                'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                'PYTHONPATH': str(ROOT),
                'WORKLOAD': 'all',
                'GITHUB_STEP_SUMMARY': str(summary),
            }

            ok_proc = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
            summary_text = summary.read_text(encoding='utf-8')
            for lane in ('mixed', 'contracts', 'faults'):
                self.assertIn(f'### Service logs ({lane})', summary_text)
                self.assertTrue((root / '.qa/daily' / lane / 'run/log-anomalies.json').is_file())

            summary.write_text('', encoding='utf-8')
            (root / '.qa/daily/contracts/run/core.log').write_text(
                INFO_LINE + '\n' + fault_disconnect_line + '\n', encoding='utf-8'
            )
            contracts_fail = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(contracts_fail.returncode, 1)
            contracts_summary = summary.read_text(encoding='utf-8')
            self.assertIn('### Service logs (contracts)', contracts_summary)
            self.assertIn('Gate: **FAIL**', contracts_summary)

            (root / '.qa/daily/contracts/run/core.log').write_text(INFO_LINE + '\n', encoding='utf-8')
            summary.write_text('', encoding='utf-8')
            (root / '.qa/daily/faults/run/core.log').write_text(INFO_LINE + '\n' + ERROR_LINE + '\n', encoding='utf-8')
            faults_fail = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(faults_fail.returncode, 1)
            self.assertIn('Gate: **FAIL**', summary.read_text(encoding='utf-8'))

    def test_plugin_lifecycle_allowlist_inherits_base_rules_and_covers_expected_groups(self):
        base_path = ROOT / 'tools/log_scan_allowlist.yaml'
        lifecycle_path = ROOT / 'tools/log_scan_plugin_lifecycle_allowlist.yaml'
        base_rules = yaml.safe_load(base_path.read_text(encoding='utf-8'))
        lifecycle_rules = yaml.safe_load(lifecycle_path.read_text(encoding='utf-8'))
        self.assertEqual(lifecycle_rules[: len(base_rules)], base_rules)
        self.assertGreater(len(lifecycle_rules), len(base_rules))

        plugin_init = (
            '[2026-11-28 19:35:46.000000+00:00] ERROR [PLUGIN.regression-qa/lifecycle-{name}] add_line '
            '(plugin.py:1) [100][MainThread/job][ws=test][Y-abc] Unhandled exception ActionCallError: '
            'ActionCallError: RuntimeError: QA deliberate initialization failure'
        )
        plugin_eof = (
            '[2026-11-28 19:35:47.000000+00:00] ERROR [PLUGIN.regression-qa/lifecycle-{name}] add_line '
            '(stdio.py:1) [100][MainThread/job][ws=test][Y-abc] Error receiving message: 标准输出流已关闭。'
        )
        runtime_closed = (
            '[2026-11-28 19:35:48.000000+00:00] ERROR [RUNTIME.IO] receive (stdio.py:1) '
            '[100][MainThread/job][ws=test][Y-abc] Error receiving message: Connection closed'
        )
        runtime_read = (
            '[2026-11-28 19:35:49.000000+00:00] ERROR [RUNTIME.IO] receive (stdio.py:1) '
            '[100][MainThread/job][ws=test][Y-abc] Error receiving message: Unexpected error in reading'
        )

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            core_log = root / 'core.log'
            runtime_log = root / 'runtime.log'
            plugin_log = root / 'plugin.log'
            core_log.write_text(INFO_LINE + '\n', encoding='utf-8')
            runtime_log.write_text(
                INFO_LINE + '\n' + '\n'.join([runtime_closed] * 16 + [runtime_read] * 16) + '\n',
                encoding='utf-8',
            )
            plugin_lines = []
            for name in ('a', 'b'):
                plugin_lines.extend([plugin_init.format(name=name)] * 15)
                plugin_lines.extend([plugin_eof.format(name=name)] * 6)
            plugin_log.write_text(INFO_LINE + '\n' + '\n'.join(plugin_lines) + '\n', encoding='utf-8')
            rc, _, stderr = self._run_main(
                [
                    '--input',
                    str(core_log),
                    str(runtime_log),
                    str(plugin_log),
                    '--allowlist',
                    str(lifecycle_path),
                    '--output',
                    str(root / 'out'),
                ]
            )
            self.assertEqual(rc, 0, stderr)
            report = json.loads((root / 'out/log-anomalies.json').read_text(encoding='utf-8'))
            self.assertEqual(report['gate']['blocking_count'], 0)
            self.assertEqual(report['anomalies'], [])

    def test_plugin_lifecycle_allowlist_rejects_unrelated_signatures_and_overages(self):
        lifecycle_path = ROOT / 'tools/log_scan_plugin_lifecycle_allowlist.yaml'
        cases = [
            (
                'plugin.log',
                '[2026-11-28 19:35:46.000000+00:00] ERROR [PLUGIN.regression-qa/other] add_line '
                '(plugin.py:1) [100][MainThread/job][ws=test][Y-abc] Unhandled exception ActionCallError: '
                'ActionCallError: RuntimeError: QA deliberate initialization failure',
            ),
            (
                'core.log',
                '[2026-11-28 19:35:46.000000+00:00] ERROR [CORE.API] handler_error (group.py:1) '
                '[100][MainThread/job][ws=test][Y-abc] Unhandled HTTP error request_id=abc method=GET '
                'path=/api/v1/plugins PluginRuntimeNotConnectedError: Plugin runtime is not connected',
            ),
            (
                'core.log',
                '[2026-11-28 19:35:46.000000+00:00] ERROR [CORE.RUNTIME] done (handler.py:1) '
                '[100][MainThread/job][ws=test][Y-abc] Future exception was never retrieved',
            ),
        ]
        for filename, line in cases:
            with self.subTest(case=line), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                log_file = root / filename
                log_file.write_text(INFO_LINE + '\n' + line + '\n', encoding='utf-8')
                rc, _, stderr = self._run_main(
                    [
                        '--input',
                        str(log_file),
                        '--allowlist',
                        str(lifecycle_path),
                        '--output',
                        str(root / 'out'),
                    ]
                )
                self.assertEqual(rc, 1, stderr)

        overage = (
            '[2026-11-28 19:35:49.000000+00:00] ERROR [RUNTIME.IO] receive (stdio.py:1) '
            '[100][MainThread/job][ws=test][Y-abc] Error receiving message: Unexpected error in reading'
        )
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            log_file = root / 'runtime.log'
            log_file.write_text(INFO_LINE + '\n' + '\n'.join([overage] * 17) + '\n', encoding='utf-8')
            rc, _, stderr = self._run_main(
                [
                    '--input',
                    str(log_file),
                    '--allowlist',
                    str(lifecycle_path),
                    '--output',
                    str(root / 'out'),
                ]
            )
            self.assertEqual(rc, 1, stderr)


if __name__ == '__main__':
    unittest.main()
