"""Check delayed duplicate runs and separate ledger setup from request latency."""

from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch, Mock
from uuid import uuid4

from tools.runners.regression_traffic import main
from tools.capabilities.traffic import sample_containers
from tools.base.ledger import reconcile_runs


class LoadLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / 'ledger.db'
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                CREATE TABLE agent_run (id INTEGER PRIMARY KEY, run_id TEXT, workspace_id TEXT,
                    conversation_id TEXT, status TEXT, status_reason TEXT, finished_at TEXT);
                CREATE TABLE agent_run_event (run_id TEXT, sequence INTEGER, type TEXT, data_json TEXT);
            """)

    def test_phase_closeout_catches_delayed_extra_and_unfinished_runs(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO agent_run VALUES (1,'expected','ws','group','completed','','now')")
            db.execute("INSERT INTO agent_run VALUES (2,'unrelated','other','group','completed','','now')")
        self.assertTrue(reconcile_runs(self.db, 'ws', 0, {'group'}, {'expected'})['matched'])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO agent_run VALUES (3,'late','ws','group','running','',NULL)")
        result = reconcile_runs(self.db, 'ws', 0, {'group'}, {'expected'})
        self.assertFalse(result['matched'])
        self.assertEqual(result['extra'], ['late'])
        self.assertEqual(result['not_completed'], ['late'])

    def test_cli_request_limit_is_exact_and_stops_unused_workers(self):
        cases = self.root / 'cases.json'
        cases.write_text(json.dumps([{'name': name, 'args': [name], 'expect': 'OK'} for name in ('first', 'second')]))
        for limit, rps, shared in ((1, 1, True), (41, 1000, True), (17, 1000, False)):
            calls = []
            lock = threading.Lock()

            def response(command, **_kwargs):
                with lock:
                    calls.append(command[-1])
                time.sleep(0.01)
                return SimpleNamespace(returncode=0, stdout='{"data":{"reply":"OK"}}', stderr='')

            output = self.root / f'limited-{limit}'
            argv = [
                'traffic',
                '--lbctl',
                'unused',
                '--config',
                'unused',
                '--cases',
                str(cases),
                '--output',
                str(output),
                '--duration',
                '20',
                '--rps',
                str(rps),
                '--workers',
                '8',
                '--cooldown',
                '0',
                '--max-requests',
                str(limit),
            ]
            if shared:
                argv.append('--shared-case-sequence')
            with (
                self.subTest(limit=limit, shared=shared),
                patch.object(sys, 'argv', argv),
                patch('tools.capabilities.traffic.subprocess.run', side_effect=response),
                redirect_stdout(io.StringIO()),
            ):
                main()
            summary = json.loads((output / 'summary.json').read_text())
            self.assertEqual(len(calls), limit)
            if shared:
                self.assertEqual(calls.count('first'), (limit + 1) // 2)
            self.assertEqual(summary['requests'], limit)
            self.assertEqual(summary['request_limit'], limit)
            self.assertEqual(summary['planned_requests'], limit)
            self.assertEqual(summary['delivery_ratio'], 1)
            self.assertLess(summary['load_elapsed_seconds'], 3)

    def test_cli_request_limit_fails_on_shortfall_or_unknown_outcome(self):
        cases = self.root / 'cases.json'
        cases.write_text(json.dumps([{'name': 'chat', 'args': ['chat'], 'expect': 'OK'}]))
        for unknown in (False, True):
            output = self.root / f'incomplete-{unknown}'
            argv = [
                'traffic',
                '--lbctl',
                'unused',
                '--config',
                'unused',
                '--cases',
                str(cases),
                '--output',
                str(output),
                '--duration',
                '0.05' if not unknown else '2',
                '--rps',
                '1' if not unknown else '1000',
                '--workers',
                '1',
                '--cooldown',
                '0',
                '--max-requests',
                '3',
            ]
            result = SimpleNamespace(
                returncode=int(unknown),
                stdout='{"error":{"type":"result_unknown"}}' if unknown else '{"data":{"reply":"OK"}}',
                stderr='',
            )
            with (
                self.subTest(unknown=unknown),
                patch.object(sys, 'argv', argv),
                patch('tools.capabilities.traffic.subprocess.run', return_value=result) as run,
                redirect_stdout(io.StringIO()),
                self.assertRaises(SystemExit) as caught,
            ):
                main()
            self.assertEqual(caught.exception.code, 1)
            summary = json.loads((output / 'summary.json').read_text())
            self.assertEqual(summary['requests'], 3 if unknown else 1)
            self.assertEqual(run.call_count, summary['requests'])
            self.assertEqual(summary['status'], {'unknown': 3} if unknown else {'ok': 1})

    def test_completed_request_past_fixed_count_deadline_is_still_failure(self):
        cases = self.root / 'cases.json'
        cases.write_text(json.dumps([{'name': 'chat', 'args': ['chat'], 'expect': 'OK'}]))
        output = self.root / 'late'
        argv = [
            'traffic',
            '--lbctl',
            'unused',
            '--config',
            'unused',
            '--cases',
            str(cases),
            '--output',
            str(output),
            '--duration',
            '0.05',
            '--rps',
            '1',
            '--workers',
            '1',
            '--cooldown',
            '0',
            '--max-requests',
            '1',
        ]

        def late_response(*_args, **_kwargs):
            time.sleep(0.12)
            return SimpleNamespace(returncode=0, stdout='{"data":{"reply":"OK"}}', stderr='')

        with (
            patch.object(sys, 'argv', argv),
            patch('tools.capabilities.traffic.subprocess.run', side_effect=late_response),
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as caught,
        ):
            main()
        self.assertEqual(caught.exception.code, 1)
        summary = json.loads((output / 'summary.json').read_text())
        self.assertEqual(summary['requests'], 1)
        self.assertEqual(summary['status'], {'ok': 1})
        self.assertGreater(summary['drain_seconds'], 0)

    def test_container_churn_recovers_once_but_other_collection_errors_fail(self):
        failed = SimpleNamespace(returncode=1, stdout='', stderr='Error response from daemon: No such container: old')
        success = SimpleNamespace(returncode=0, stdout='{"MemUsage":"1MiB / 1GiB","PIDs":"1"}\n', stderr='')
        run = Mock(side_effect=[failed, success])
        result = sample_containers([], '/owned', run, Mock(side_effect=[['old', 'live'], ['live']]))
        self.assertNotIn('container_error', result)
        self.assertEqual(result['container_churn']['removed'], ['old'])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0][-1], 'live')
        run = Mock(return_value=failed)
        result = sample_containers([], '/owned', run, Mock(return_value=['live']))
        self.assertIn('container_error', result)
        self.assertEqual(run.call_count, 1)
        run = Mock(return_value=failed)
        result = sample_containers([], '/owned', run, Mock(side_effect=[['old', 'live'], ['live']]))
        self.assertIn('container_error', result)
        self.assertEqual(run.call_count, 2)

    def test_verified_docker_commands_cannot_pass_with_an_empty_container_inventory(self):
        cases = self.root / 'cases.json'
        cases.write_text(json.dumps([{'name': 'box', 'args': ['pipeline', 'run'], 'expect': 'OK'}]))
        output = self.root / 'empty'
        argv = [
            'traffic',
            '--lbctl',
            'unused',
            '--config',
            'unused',
            '--cases',
            str(cases),
            '--output',
            str(output),
            '--duration',
            '10',
            '--workers',
            '1',
            '--max-requests',
            '1',
            '--cooldown',
            '0',
            '--box-data-root',
            str(self.root / 'workspaces'),
            '--ledger-db',
            str(self.db),
            '--workspace',
            'ws',
        ]
        response = SimpleNamespace(returncode=0, stdout='{"data":{"reply":"OK","session_id":"test"}}', stderr='')
        with (
            patch.object(sys, 'argv', argv),
            patch('tools.capabilities.traffic.sample_containers', return_value={'containers': []}),
            patch('tools.capabilities.traffic.subprocess.run', return_value=response),
            patch('tools.capabilities.traffic.completed_run', return_value={'run_id': 'ok'}),
            patch('tools.capabilities.traffic.check_run', return_value={'box_exec': {'backend': 'docker'}}),
            patch('tools.capabilities.traffic.reconcile_runs', return_value={'matched': True}),
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as caught,
        ):
            main()
        self.assertEqual(caught.exception.code, 1)
        summary = json.loads((output / 'summary.json').read_text())
        self.assertEqual(summary['status'], {'ok': 1})
        self.assertIn('running container evidence', summary['sampling_errors'][0])

    def test_container_churn_recovers_on_multiline_eof(self):
        eof_multi = SimpleNamespace(returncode=1, stdout='', stderr='EOF\nEOF\nEOF\nEOF\n')
        success = SimpleNamespace(returncode=0, stdout='{"MemUsage":"1MiB / 1GiB","PIDs":"1"}\n', stderr='')
        run = Mock(side_effect=[eof_multi, success])
        result = sample_containers([], '/owned', run, Mock(side_effect=[['a', 'b', 'c', 'd', 'live'], ['live']]))
        self.assertNotIn('container_error', result)
        self.assertEqual(result['container_churn']['removed'], ['a', 'b', 'c', 'd'])
        self.assertEqual(run.call_count, 2)

        mixed_err = SimpleNamespace(returncode=1, stdout='', stderr='EOF\npermission denied\n')
        run = Mock(return_value=mixed_err)
        result = sample_containers([], '/owned', run, Mock(side_effect=[['a', 'live'], ['live']]))
        self.assertIn('container_error', result)
        self.assertEqual(run.call_count, 1)

        run = Mock(return_value=eof_multi)
        result = sample_containers([], '/owned', run, Mock(return_value=['live']))
        self.assertIn('container_error', result)
        self.assertEqual(run.call_count, 1)

    def test_slow_ledger_snapshot_does_not_inflate_response_latency(self):
        connect = sqlite3.connect
        clock = [0]
        clock_lock = threading.Lock()

        def monotonic():
            with clock_lock:
                return clock[0]

        def advance(seconds):
            with clock_lock:
                clock[0] += seconds

        cases = self.root / 'cases.json'
        cases.write_text(
            json.dumps(
                [
                    {
                        'name': 'chat',
                        'expect': 'OK',
                        'http_group': {
                            'url': 'http://127.0.0.1:1/unused',
                            'message': 'hello',
                            'secret_env': 'TEST_GROUP_SECRET',
                        },
                    }
                ]
            )
        )

        def slow_connect(*args, **kwargs):
            advance(10)
            return connect(*args, **kwargs)

        def response(case, group, *_args):
            run_id = uuid4().hex
            with closing(connect(self.db)) as db, db:
                db.execute(
                    'INSERT INTO agent_run VALUES (NULL,?,?,?,?,?,?)',
                    (run_id, 'ws', 'group_' + group, 'completed', '', 'now'),
                )
                db.execute('INSERT INTO agent_run_event VALUES (?,1,?,?)', (run_id, 'run.completed', '{}'))
            advance(1)
            return {'data': {'session_id': group}}

        output = self.root / 'run'
        argv = [
            'traffic',
            '--lbctl',
            'unused',
            '--config',
            'unused',
            '--cases',
            str(cases),
            '--output',
            str(output),
            '--duration',
            '60',
            '--cooldown',
            '0',
            '--rps',
            '8',
            '--workers',
            '1',
            '--groups',
            '1',
            '--max-requests',
            '2',
            '--ledger-db',
            str(self.db),
            '--workspace',
            'ws',
        ]
        with (
            patch.object(sys, 'argv', argv),
            patch.dict('os.environ', {'TEST_GROUP_SECRET': 'test'}),
            patch(
                'tools.capabilities.traffic.time',
                SimpleNamespace(monotonic=monotonic, time=time.time),
            ),
            patch('tools.base.ledger.sqlite3.connect', side_effect=slow_connect),
            patch('tools.capabilities.traffic.group_request', side_effect=response),
            redirect_stdout(io.StringIO()),
        ):
            main()
        rows = [json.loads(line) for line in (output / 'requests.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual([row['ledger_setup_seconds'] for row in rows], [10, 10])
        self.assertEqual([row['seconds'] for row in rows], [1, 1])
        self.assertTrue(json.loads((output / 'summary.json').read_text())['ledger_closeout']['matched'])


if __name__ == '__main__':
    unittest.main()
