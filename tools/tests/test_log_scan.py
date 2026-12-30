import json
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.base.log_scan import classify, scan
from tools.base.service_logs import records


OLD = '[11-22 19:29:28.964] (worker) app.py (42) - [WARNING] : '
NEW = '[2026-11-23 13:50:27.954099+08:00] ERROR [CORE.PIPELINE] query (mgr.py:312) [2785][MainThread/job][ws=test][Y-abc] '
HTTP = '[2026-11-22 19:24:39 +0000] [2785] [INFO] 127.0.0.1:35196 GET '


class LogScanTests(unittest.TestCase):
    def test_records(self):
        old, unified, warning = records(
            [
                '\x1b[33m' + OLD + 'retry\x1b[0m',
                NEW + 'TimeoutError: query expired',
                '\tTraceback (most recent call last):',
                '\tTimeoutError: query expired',
                '/venv/api.py:149: InsecureKeyLengthWarning: short key',
                '  return encode()',
            ],
            'runtime',
        )
        self.assertEqual((old.level, old.file, old.line, old.msg), ('WARN', 'app.py', 42, 'retry'))
        self.assertEqual((old.log_line, unified.log_line, warning.log_line), (1, 2, 5))
        self.assertEqual(
            (unified.service, unified.module, unified.func, unified.trace, unified.exc_type),
            ('core', 'CORE.PIPELINE', 'query', 'Y-abc', 'TimeoutError'),
        )
        self.assertEqual(len(unified.continuation), 2)
        self.assertEqual(classify(unified)[0], 'traceback')
        self.assertEqual(
            (warning.exc_type, warning.file, warning.line, warning.continuation),
            ('InsecureKeyLengthWarning', 'api.py', 149, ['  return encode()']),
        )

    def test_startup_output_and_litellm_diagnostics(self):
        source = (Path(__file__).parents[2] / 'src/langbot/__main__.py').read_text(encoding='utf-8')
        banner = (source.split('asciiart = r"""')[1].split('"""')[0] + '\n').splitlines()
        lines = banner + [
            'apply env override to config: env_key: API__PORT',
            'LangBot edition: community',
            'LangBot edition: community failed',
            '11:20:52 - LiteLLM:WARNING: get_model_cost_map.py:395 - connection reset',
            '11:20:53 - LiteLLM:ERROR: api.py:5 - unavailable',
        ]
        parsed = list(records(lines, 'langbot.stdout'))
        self.assertEqual(len(parsed), len(lines))
        self.assertTrue(all(r.level == 'INFO' for r in parsed[:-3]))
        self.assertEqual([r.level for r in parsed[-3:]], ['', 'WARN', 'ERROR'])
        self.assertEqual(classify(parsed[-2])[0], 'warn')
        self.assertEqual(classify(parsed[-1])[0], 'error')
        banner[2] = 'unexpected failure'
        self.assertFalse(any(r.level for r in records(banner, 'langbot.stdout')))

    def test_litellm_help_does_not_hide_provider_errors(self):
        lines = [
            NEW + 'provider failed',
            '',
            'Give Feedback / Get Help: https://github.com/BerriAI/litellm/issues/new',
            "LiteLLM.Info: If you need to debug this error, use `litellm.turn_on_debug()'.",
            '',
        ]
        parsed = list(records(lines, 'langbot.stdout'))
        self.assertEqual(classify(parsed[0])[0], 'error')
        self.assertEqual([r.level for r in parsed[1:]], ['INFO'] * 4)
        lines[3] = NEW + 'unexpected failure'
        parsed = list(records(lines, 'langbot.stdout'))
        self.assertEqual(classify(parsed[3])[0], 'error')
        self.assertEqual(parsed[3].log_line, 4)

    def test_mixed_log(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'langbot.log.wf'
            path.write_text(
                '\n'.join(
                    [
                        NEW + 'failed token=hidden Authorization: Bearer hidden2',
                        'Traceback (most recent call last):',
                        '  File "core.py", line 123',
                        '    raise ValueError()',
                        'ValueError: bad input',
                        HTTP + '/bots/123?api_key=hidden 1.1 500 12 34',
                        HTTP + '/bots/456 1.1 502 34 56',
                        HTTP + '/other 1.1 403 0 0',
                        OLD + 'Terminal monitoring write failed (attempt 1): ',
                        'unknown banner',
                    ]
                )
            )
            report = scan([(path, 'core')], [], [])
        anomalies = {item['kind']: item for item in report['anomalies']}
        self.assertEqual(
            set(anomalies), {'error', 'traceback', 'empty_exception_message', 'http_5xx', 'warn', 'unparsed_ratio'}
        )
        self.assertEqual(anomalies['http_5xx']['count'], 2)
        self.assertIn('ValueError', anomalies['traceback']['fingerprint'])
        self.assertEqual(anomalies['traceback']['first_ts'], '2026-11-23 13:50:27.954099+08:00')
        self.assertTrue(anomalies['traceback']['sample'].endswith('ValueError: bad input'))
        self.assertEqual(report['services']['core'], {'lines': 10, 'unparsed': 1})
        self.assertNotIn('hidden', json.dumps(report))

    def test_baseline_of_allowlisted_warnings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'box.log'
            path.write_text((OLD + 'retry 1\n') * 31)
            files = [(path, 'box')]
            rules = [{'pattern': 'box|app.py|||retry #', 'max_count': 31}]
            report = scan(files, rules, [])
            self.assertFalse(report['anomalies'])
            (fingerprint,) = report['warn_counts']
            baselines = [{fingerprint: value} for value in (1, 10, 40)]
            (group,) = scan(files, rules, baselines)['anomalies']
            self.assertEqual((group['kind'], group['count'], group['baseline_median']), ('warn_growth', 31, 10))
            path.write_text((OLD + 'retry 2\n') * 30)
            self.assertFalse(scan(files, rules, baselines)['anomalies'])

    def test_empty_allowlist(self):
        from tools.runners.log_scan import main

        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            logs = tmp_path / 'runtime.log'
            logs.write_text(OLD + 'warning')
            rules = tmp_path / 'allow.yaml'
            rules.touch()
            with patch(
                'sys.argv', ['log_scan', '--input', str(logs), '--allowlist', str(rules), '--output', str(tmp_path)]
            ):
                main()
            report = json.loads((tmp_path / 'log-anomalies.json').read_text())
        self.assertEqual(report['anomalies'][0]['kind'], 'warn')


class LineFindingsTests(unittest.TestCase):
    def test_standalone_cli_window_retains_original_lines_and_continuations(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from tools.runners.log_scan import main

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'back end.log'
            path.write_text(
                '\n'.join(
                    (
                        '[11-23 13:49:00.000] app.py (1) - [ERROR] : old error',
                        NEW + 'Query failed',
                        '\tTraceback (most recent call last):',
                        '\tTypeError: unexpected input',
                        '[11-23 13:50:28.000] app.py (1) - [INFO] : api_key=sk-fixture-secret',
                        '[2026-11-23 05:50:29 +0000] [2785] [INFO] 127.0.0.1 GET /healthz 1.1 503 0 0',
                        '[11-23 13:51:00.000] app.py (1) - [ERROR] : later error',
                    )
                )
            )
            output = StringIO()
            with redirect_stdout(output):
                code = main(
                    [
                        '--input',
                        str(path),
                        '--findings-json',
                        '--since',
                        '2026-11-23T13:50:27+08:00',
                        '--until',
                        '2026-11-23T13:50:29+08:00',
                    ]
                )
        self.assertEqual(code, 0)
        self.assertNotIn('sk-fixture-secret', output.getvalue())
        report = json.loads(output.getvalue())
        self.assertEqual(report['ranges'], [[2, 6]])
        self.assertEqual(report['timestamped_line_count'], 5)
        self.assertEqual(
            {(row['line'], row['kind']) for row in report['findings']},
            {(2, 'python_traceback'), (3, 'python_traceback'), (4, 'type_error'), (5, 'secret_leak'), (6, 'http_5xx')},
        )

    def test_plain_stdin_uses_tail_when_no_timestamps_are_available(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from tools.runners.log_scan import main

        output = StringIO()
        with (
            patch('sys.stdin', StringIO('ERROR earlier\nUnclosed client session\n')),
            redirect_stdout(output),
        ):
            code = main(['--input', '-', '--findings-json', '--since', '2026-11-23T10:00:00Z', '--tail-lines', '2'])
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['ranges'], [[2, 3]])
        self.assertEqual(report['timestamped_line_count'], 0)
        self.assertEqual([(row['line'], row['kind']) for row in report['findings']], [(2, 'unclosed_client_session')])

    def test_findings_json_runs_without_pyyaml(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / 'backend.log'
            log_path.write_text('2026-12-02 12:00:00 ERROR unhandled boom\n', encoding='utf-8')
            code = (
                'import sys; sys.modules["yaml"] = None; '
                'from tools.runners.log_scan import main; '
                f'raise SystemExit(main(["--input", {str(log_path)!r}, "--findings-json"]))'
            )
            proc = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True)
            payload = json.loads(proc.stdout)
            self.assertEqual(len(payload['findings']), 1)
