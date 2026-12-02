"""Challenge callback evidence and cleanup with real loopback HTTP receipts."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
import sqlite3
from contextlib import closing
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import tools.cases.lifecycle as lifecycle
from tools.runners import restart_checks
from tools.base.log_scan import blocking_anomalies, scan


RUNTIME_NOT_CONNECTED_LOGS = (
    (
        'ERROR [CORE.AGENT] invoke (invoker.py:93) [78075][MainThread/query-1][ws=test][Y-abc] '
        'Runner plugin:langbot-team/LocalAgent/default unexpected error: Traceback (most recent call last):   '
        'File "/build/src/langbot/pkg/agent/runner/invoker.py", line 57, in invoke     '
        'result_dict = await next_result                   ^^^^^^^^^^^^^^^^^   '
        'File "/build/src/langbot/pkg/agent/runner/invoker.py", line 118, in _next_with_deadline     '
        'return await asyncio.wait_for(asyncio.shield(next_result), timeout=remaining)   '
        'File "/build/src/langbot/pkg/agent/runner/invoker.py", line 94, in _runtime_handler     '
        'raise PluginRuntimeNotConnectedError("Plugin runtime is not connected") '
        'langbot.pkg.plugin.errors.PluginRuntimeNotConnectedError: Plugin runtime is not connected'
    ),
    (
        'ERROR [CORE.PIPELINE] _check_output (pipelinemgr.py:341) [78075][MainThread/query-1][ws=test][Y-abc] '
        'Agent runner plugin:langbot-team/LocalAgent/default execution failed: Plugin runtime is not connected'
    ),
    (
        'ERROR [CORE.PIPELINE] handle (chat.py:267) [78075][MainThread/query-1][ws=test][Y-abc] '
        'Conversation(1) Request Failed: Traceback (most recent call last):   '
        'File "/build/src/langbot/pkg/agent/runner/invoker.py", line 94, in _runtime_handler     '
        'raise PluginRuntimeNotConnectedError("Plugin runtime is not connected") '
        'langbot.pkg.plugin.errors.PluginRuntimeNotConnectedError: Plugin runtime is not connected  '
        'During handling of the above exception, another exception occurred:  '
        'Traceback (most recent call last):   '
        'File "/build/src/langbot/pkg/pipeline/chat.py", line 260, in handle     async for result in results:   '
        'langbot.pkg.agent.runner.errors.RunnerExecutionError: '
        'Agent runner plugin:langbot-team/LocalAgent/default execution failed: Plugin runtime is not connected'
    ),
)


class LifecycleTest(unittest.TestCase):
    def exercise(self, corruption=None, completed_error=None, return_details=False):
        suite = SimpleNamespace(
            variables={'chat_pipeline': 'fixture-pipeline'}, secrets=[], timeout=lambda limit: limit
        )
        case = {'scenario': 'callback_retry_identity'}
        row, settings, workers, receivers, errors = {'after_id': 0}, {}, [], [], []
        calls = []
        receiver_class = lifecycle.CallbackReceiver

        def receiver(secret):
            result = receiver_class(secret)
            receivers.append(result)
            return result

        def callback(body, message_id):
            payload = {
                'session_id': body['session_id'],
                'reply_to': message_id,
                'sequence': 1,
                'is_final': True,
                'message': [{'type': 'Plain', 'text': 'LANGBOT_CHAT_OK'}],
            }
            secret = settings['outbound_secret'] + ('wrong' if corruption == 'signature' else '')
            try:
                for attempt in range(2):
                    if corruption == 'body' and attempt:
                        payload['timestamp'] = 'changed by retry'
                    raw = json.dumps(payload).encode()
                    stamp = str(int(time.time()))
                    request = urllib.request.Request(
                        settings['callback_url'],
                        data=raw,
                        headers={
                            'Content-Type': 'application/json',
                            'X-LB-Timestamp': stamp,
                            'X-LB-Signature': lifecycle.signature(secret, raw, stamp),
                        },
                    )
                    try:
                        with urllib.request.urlopen(request, timeout=2) as response:
                            response.read()
                            return
                    except urllib.error.HTTPError as exc:
                        with exc:
                            exc.read()
                            if exc.code != 503:
                                return
                errors.append('Callback was never accepted')
            except Exception as exc:
                errors.append(str(exc))

        def api(_suite, method, path, body=None, headers=None):
            calls.append((method, path))
            if method == 'POST' and path == '/api/v1/platform/bots':
                settings.update(body['adapter_config'])
                self.assertEqual(body['event_bindings'][0]['target_uuid'], 'fixture-pipeline')
                return 200, {'code': 0, 'data': {'uuid': 'temporary-bot'}}
            if method == 'POST' and path == '/bots/temporary-bot':
                self.assertEqual(
                    headers['X-LB-Signature'],
                    lifecycle.signature(
                        settings['inbound_secret'], json.dumps(body).encode(), headers['X-LB-Timestamp']
                    ),
                )
                message_id = 'in-' + str(len(workers))
                worker = threading.Thread(target=callback, args=(body, message_id))
                workers.append(worker)
                worker.start()
                return 202, {'code': 0, 'data': {'accepted_message_id': message_id}}
            if method == 'DELETE' and path == '/api/v1/platform/bots/temporary-bot':
                return 200, {'code': 0}
            if method == 'GET' and path == '/api/v1/platform/bots/temporary-bot':
                return 404, {'code': -1}
            raise AssertionError((method, path))

        with (
            patch.object(lifecycle, 'api', side_effect=api),
            patch.object(lifecycle, 'CallbackReceiver', side_effect=receiver),
            patch.object(lifecycle, 'completed', side_effect=completed_error) as completed_mock,
        ):
            if completed_error is not None:
                expected_error = (
                    self.assertRaisesRegex(ValueError, 'duplicate terminal')
                    if isinstance(completed_error, ValueError)
                    else self.assertRaises(type(completed_error))
                )
                with expected_error:
                    lifecycle.run_case(suite, case, row)
                if isinstance(completed_error, ValueError):
                    self.assertEqual(row['assertions']['callback_ledger'], 'failed')
                else:
                    self.assertNotIn('callback_ledger', row['assertions'])
                self.assertEqual(row['assertions']['callback_cleanup'], 'passed')
            elif corruption is None:
                result = lifecycle.run_case(suite, case, row)
                self.assertEqual(result['result'], 'LANGBOT_CALLBACK_RETRY_OK')
                self.assertEqual([item['finals'] for item in result['deliveries']], [1, 1])
                self.assertEqual(
                    row['assertions'],
                    {
                        'callback_retry': 'passed',
                        'callback_followup': 'passed',
                        'callback_ledger': 'passed',
                        'callback_cleanup': 'passed',
                    },
                )
            else:
                with self.assertRaisesRegex(ValueError, 'signature|Retry changed'):
                    lifecycle.run_case(suite, case, row)
                self.assertEqual(row['assertions']['callback_retry'], 'failed')
                self.assertEqual(row['assertions']['callback_cleanup'], 'passed')
            if completed_error is None and corruption is None:
                self.assertEqual(completed_mock.call_count, 2)
                for completed_call in completed_mock.call_args_list:
                    self.assertIs(completed_call.args[0], suite)
                    self.assertIs(completed_call.args[1], row)
                    self.assertTrue(completed_call.args[2].startswith('qa-callback-'))
                    self.assertEqual(completed_call.args[3], 0)
        for worker in workers:
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
        self.assertFalse(errors, errors)
        self.assertIn(('DELETE', '/api/v1/platform/bots/temporary-bot'), calls)
        self.assertFalse(receivers[0].thread.is_alive())
        with socket.socket() as client:
            self.assertNotEqual(client.connect_ex(receivers[0].server.server_address), 0)
        if return_details:
            return receivers[0].records, row, completed_mock
        return receivers[0].records

    def test_retry_followup_and_cleanup_use_actual_http_receipts(self):
        receipts = self.exercise()
        self.assertEqual([item['status'] for item in receipts], [503, 200, 200])
        self.assertEqual(receipts[0]['body'], receipts[1]['body'])

    def test_ledger_failure_is_recorded_and_cleanup_still_runs(self):
        _receipts, row, completed_mock = self.exercise(
            completed_error=ValueError('duplicate terminal'), return_details=True
        )
        self.assertEqual(completed_mock.call_count, 1)
        self.assertEqual(row['assertions']['callback_ledger'], 'failed')
        self.assertEqual(row['assertions']['callback_cleanup'], 'passed')

    def test_ledger_observation_timeout_remains_unclassified_and_cleanup_runs(self):
        _receipts, row, completed_mock = self.exercise(
            completed_error=lifecycle.UnresolvedRun('No unique terminal AgentRun before the observation deadline'),
            return_details=True,
        )
        self.assertEqual(completed_mock.call_count, 1)
        self.assertNotIn('callback_ledger', row['assertions'])
        self.assertEqual(row['assertions']['callback_cleanup'], 'passed')

    def test_retry_after_headers_waits_for_the_first_flushed_receipt(self):
        receiver = lifecycle.CallbackReceiver('test-secret')
        first_paused, first_received, release_first = (threading.Event() for _ in range(3))
        second_attempted, second_status = (threading.Event() for _ in range(2))
        first_handler, second_acquired, responses, errors, workers = [], [], [], [], []

        class ObservedCondition(threading.Condition):
            def __enter__(self):
                if (
                    first_paused.is_set()
                    and threading.get_ident() != first_handler[0]
                    and not second_attempted.is_set()
                ):
                    acquired = self.acquire(False)
                    second_acquired.append(acquired)
                    second_attempted.set()
                    if acquired:
                        return self
                return super().__enter__()

        receiver.condition = ObservedCondition()
        handler_class = receiver.server.RequestHandlerClass
        send_response, end_headers = handler_class.send_response, handler_class.end_headers

        def observe_status(handler, status, *args):
            if not first_handler:
                first_handler.append(threading.get_ident())
            elif threading.get_ident() != first_handler[0]:
                second_status.set()
            return send_response(handler, status, *args)

        def pause_after_headers(handler):
            end_headers(handler)
            if threading.get_ident() == first_handler[0]:
                first_paused.set()
                if not release_first.wait(5):
                    raise TimeoutError('First callback response was not released')

        body = json.dumps(
            {
                'session_id': 'session',
                'reply_to': 'message',
                'sequence': 1,
                'is_final': True,
                'message': [{'type': 'Plain', 'text': 'LANGBOT_CHAT_OK'}],
            }
        ).encode()
        stamp = str(int(time.time()))

        def post(index):
            request = urllib.request.Request(
                receiver.url,
                data=body,
                headers={'X-LB-Timestamp': stamp, 'X-LB-Signature': lifecycle.signature('test-secret', body, stamp)},
            )
            try:
                try:
                    response = urllib.request.urlopen(request, timeout=5)
                except urllib.error.HTTPError as exc:
                    response = exc
                with response:
                    if index == 0:
                        first_received.set()
                    response.read()
                    responses.append((index, response.status))
            except Exception as exc:
                errors.append(exc)

        with (
            receiver,
            patch.object(handler_class, 'send_response', observe_status),
            patch.object(handler_class, 'end_headers', pause_after_headers),
        ):
            try:
                workers.append(threading.Thread(target=post, args=(0,)))
                workers[0].start()
                self.assertTrue(first_paused.wait(5))
                self.assertTrue(first_received.wait(5))
                self.assertEqual(receiver.records, [])
                workers.append(threading.Thread(target=post, args=(1,)))
                workers[1].start()
                self.assertTrue(second_attempted.wait(5))
                if second_acquired[0]:
                    self.assertTrue(second_status.wait(5))
            finally:
                release_first.set()
                for worker in workers:
                    worker.join(timeout=5)
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertFalse(errors, errors)
        self.assertEqual(sorted(responses), [(0, 503), (1, 200)])
        self.assertEqual([item['status'] for item in receiver.records], [503, 200])
        self.assertEqual(lifecycle.verify_delivery(receiver.records, 'session', retried=True)['finals'], 1)

    def test_modified_retry_cannot_pass_and_still_cleans_up(self):
        self.exercise('body')

    def test_invalid_callback_signature_cannot_pass_and_still_cleans_up(self):
        self.exercise('signature')

    def test_duplicate_final_is_not_a_successful_delivery(self):
        payload = {'session_id': 'session', 'sequence': 1, 'is_final': True, 'message': []}
        records = [{'status': 200, 'payload': payload, 'body': b'{}'}] * 2
        with self.assertRaisesRegex(ValueError, 'order changed'):
            lifecycle.verify_delivery(records, 'session', retried=False)

    def test_unknown_callback_result_survives_cleanup_failure(self):
        class NoDelivery:
            url = 'http://127.0.0.1:9/test-only'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def wait_final(self, *args):
                raise TimeoutError('callback outcome unknown')

        suite = SimpleNamespace(variables={'chat_pipeline': 'fixture'}, secrets=[], timeout=lambda limit: limit)
        row = {'after_id': 0}
        responses = [
            (200, {'code': 0, 'data': {'uuid': 'temporary-bot'}}),
            (202, {'code': 0, 'data': {'accepted_message_id': 'accepted'}}),
            (500, {'code': -1}),
        ]
        with (
            patch.object(lifecycle, 'CallbackReceiver', return_value=NoDelivery()),
            patch.object(lifecycle, 'api', side_effect=responses),
        ):
            with self.assertRaisesRegex(TimeoutError, 'callback outcome unknown'):
                lifecycle.run_case(suite, {'scenario': 'callback_retry_identity'}, row)
        self.assertEqual(row['assertions']['callback_cleanup'], 'failed')
        self.assertTrue(any('deletion failed' in error for error in row['cleanup_errors']))
        self.assertNotIn('callback_retry', row['assertions'])

    def test_restart_profile_reuses_fixture_resources_without_mutating_input(self):
        path = Path(__file__).resolve().parents[1] / 'profiles' / 'smoke.json'
        original = json.loads(path.read_text())
        original['execution'] = {'total_seconds': 1800, 'drain_seconds': 120, 'cooldown_seconds': 60}
        snapshot = json.dumps(original, sort_keys=True)
        profile = restart_checks.restart_profile(original)
        self.assertEqual(json.dumps(original, sort_keys=True), snapshot)
        self.assertNotIn('execution', profile)
        self.assertEqual(profile['coverage_suite'], 'scenarios')
        self.assertEqual(
            [case['name'] for case in profile['cases']], ['core_restart_history', 'runtime_restart_recovery']
        )
        self.assertEqual(len(profile['resources']), 7)

    def test_restart_preflight_records_real_ledger_rows_and_preserves_failed_history(self):
        from tools.runners.suite_engine import Suite

        for fail_history in (False, True):
            with self.subTest(fail_history=fail_history), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / 'runs.db'
                with closing(sqlite3.connect(path)) as connection, connection:
                    connection.execute(
                        'CREATE TABLE agent_run (id INTEGER PRIMARY KEY, run_id TEXT, workspace_id TEXT, '
                        'conversation_id TEXT, status TEXT, finished_at TEXT, status_reason TEXT)'
                    )
                profile_path = Path(__file__).resolve().parents[1] / 'profiles' / 'smoke.json'
                profile = json.loads(profile_path.read_text())
                profile['smoke']['ledger_db'] = str(path)
                release = threading.Event()
                restarts = []
                restart_times = {}

                def prepare(suite):
                    suite.variables.update(workspace_uuid='workspace', chat_bot='chat-bot', restart_slow_bot='slow-bot')
                    suite.journal()

                def group_request(case, session_id, _member, turn, _token, previous, _env, *, timeout):
                    is_slow = 'slow-bot' in case['http_group']['url']
                    if session_id.startswith('qa-runtime-recovered-'):
                        restart_times['recovery'] = datetime.now(timezone.utc)
                    with closing(sqlite3.connect(path)) as connection, connection:
                        count = connection.execute('SELECT COUNT(*) FROM agent_run').fetchone()[0]
                        run_id = f'run-{count}'
                        connection.execute(
                            'INSERT INTO agent_run(run_id,workspace_id,conversation_id,status,finished_at) VALUES(?,?,?,?,?)',
                            (
                                run_id,
                                'workspace',
                                'group_' + session_id,
                                'running' if is_slow else 'completed',
                                None if is_slow else 'done',
                            ),
                        )
                    if is_slow:
                        if not release.wait(2):
                            raise TimeoutError('Runtime restart was never invoked')
                        with closing(sqlite3.connect(path)) as connection, connection:
                            connection.execute(
                                "UPDATE agent_run SET status='failed',finished_at='done' WHERE run_id=?", (run_id,)
                            )
                        raise RuntimeError('Runtime disconnected')
                    if turn == 2:
                        self.assertNotEqual(previous, 'none')
                        if fail_history:
                            raise ValueError('history rejected after restart')
                    return {'data': {'session_id': session_id}}

                def restart(name, *, timeout):
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, 60)
                    restarts.append(name)
                    restart_times[name] = datetime.now(timezone.utc)
                    if name == 'runtime':
                        release.set()
                    return {'old_pid': 10, 'new_pid': 20}

                def public_api(_suite, method, resource, *, headers):
                    self.assertEqual(method, 'GET')
                    self.assertEqual(headers, {'Authorization': 'Bearer test-only-user-token'})
                    run_id = resource.split('/')[-1].split('?')[0]
                    with closing(sqlite3.connect(path)) as connection, connection:
                        status = connection.execute(
                            'SELECT status FROM agent_run WHERE run_id=?', (run_id,)
                        ).fetchone()[0]
                    return 200, {'code': 0, 'data': {'run': {'run_id': run_id, 'status': status}}}

                with (
                    patch.object(Suite, 'prepare', prepare),
                    patch.object(Suite, 'call', return_value={'workspace_uuid': 'workspace'}),
                    patch.object(restart_checks, 'group_request', side_effect=group_request),
                    patch.object(restart_checks, 'api', side_effect=public_api),
                ):
                    result = restart_checks.run_restart_checks(
                        profile,
                        profile_path,
                        root / 'preflight',
                        {'LANGBOT_QA_USER_TOKEN': 'test-only-user-token'},
                        restart,
                    )
                self.assertEqual(result['passed'], not fail_history, result)
                self.assertEqual(
                    json.loads((root / 'preflight/profile.json').read_text()), restart_checks.restart_profile(profile)
                )
                self.assertEqual(restarts, ['core'] if fail_history else ['core', 'runtime'])
                self.assertEqual(json.loads((root / 'preflight/owned.json').read_text())['resources'], [])
                if fail_history:
                    self.assertTrue(any('history rejected' in message for message in result['errors']))
                    self.assertEqual(result['cases'][0]['assertions']['history_after_restart'], 'failed')
                    self.assertFalse((root / 'preflight/expected-log-anomalies.json').exists())
                else:
                    self.assertEqual(result['cases'][1]['scenario_runs'][0]['expected_status'], 'failed')
                    self.assertTrue(result['ledger_closeout']['matched'])
                    self.assertEqual(sum(len(row['scenario_runs']) for row in result['cases']), 4)
                    rules = json.loads((root / 'preflight/expected-log-anomalies.json').read_text())
                    self.assertEqual(rules, result['cases'][1]['expected_log_anomalies'])
                    self.assertEqual(len(rules), 4)
                    self.assertEqual({rule['case'] for rule in rules}, {'runtime_restart_recovery'})
                    self.assertEqual({rule['max_count'] for rule in rules}, {1})
                    borders = {(rule['not_before'], rule['not_after']) for rule in rules}
                    self.assertEqual(len(borders), 1)
                    ((not_before, not_after),) = borders
                    start = datetime.fromisoformat(not_before)
                    end = datetime.fromisoformat(not_after)
                    self.assertLess(restart_times['core'], start)
                    self.assertLessEqual(start, restart_times['runtime'])
                    self.assertLessEqual(restart_times['runtime'], end)
                    self.assertLess(end, restart_times['recovery'])
                    self.check_restart_log_window(root / 'runtime.log', rules, start, restart_times['runtime'], end)
                    self.check_runtime_not_connected_window(
                        root / 'core.log', rules, start, restart_times['runtime'], end
                    )

    def check_restart_log_window(self, log, rules, start, inside, end):
        tick = timedelta(microseconds=1)
        for timestamps, matched in (
            ([start - tick], 0),
            ([inside], 1),
            ([end + tick], 0),
            ([inside, inside], 1),
        ):
            with self.subTest(timestamps=timestamps):
                log.write_text(
                    ''.join(
                        f'[{ts.isoformat()}] ERROR [PLUGIN.langbot-team/LocalAgent] add_line (log.py:1) '
                        '[1][worker][ws=test][] Agent run assembly failed AgentAPIException: '
                        'ConnectionClosedError: Connection closed by local runtime\n'
                        for ts in timestamps
                    )
                )
                report = scan([(log, 'runtime')], [], [], rules)
                self.assertEqual(sum(rule['matched_count'] for rule in report['expected_anomalies']), matched)
                errors = [(a['kind'], a['count']) for a in report['anomalies']]
                self.assertEqual(errors, [('error', 1)] if len(timestamps) > matched else [])

    def test_plugin_runtime_not_connected_anomalies_are_scoped_to_the_restart_window(self):
        start = datetime(2026, 12, 1, 19, 43, 40, tzinfo=timezone.utc)
        end = start + timedelta(seconds=10)
        inside = start + timedelta(seconds=2)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            suite = SimpleNamespace(
                output=output,
                write=lambda name, value: (output / name).write_text(json.dumps(value), encoding='utf-8'),
            )
            row = {'case': 'runtime_restart_recovery'}
            restart_checks.declare_restart_window_anomalies(suite, row, started=start, finished=end)
            rules = json.loads((output / 'expected-log-anomalies.json').read_text())
            self.assertEqual(rules, row['expected_log_anomalies'])
            self.assertEqual(len(rules), 4)
            self.assertEqual({rule['case'] for rule in rules}, {'runtime_restart_recovery'})
            self.assertEqual({rule['max_count'] for rule in rules}, {1})
            self.assertEqual({rule['not_before'] for rule in rules}, {start.isoformat()})
            self.assertEqual({rule['not_after'] for rule in rules}, {end.isoformat()})
            self.check_runtime_not_connected_window(output / 'core.log', rules, start, inside, end)

    def check_runtime_not_connected_window(self, log, rules, start, inside, end):
        tick = timedelta(microseconds=1)

        def scan_entries(entries):
            log.write_text(
                ''.join(f'[{timestamp.isoformat()}] {entry}\n' for timestamp, entry in entries), encoding='utf-8'
            )
            return scan([(log, 'core')], [], [], rules)

        report = scan_entries([(inside, entry) for entry in RUNTIME_NOT_CONNECTED_LOGS])
        self.assertEqual(sum(rule['matched_count'] for rule in report['expected_anomalies']), 3)
        self.assertEqual(blocking_anomalies(report), [])

        for index, entry in enumerate(RUNTIME_NOT_CONNECTED_LOGS):
            with self.subTest(entry=index, position='before'):
                self.assertEqual(len(blocking_anomalies(scan_entries([(start - tick, entry)]))), 1)
            with self.subTest(entry=index, position='after'):
                self.assertEqual(len(blocking_anomalies(scan_entries([(end + tick, entry)]))), 1)
            with self.subTest(entry=index, position='duplicate'):
                duplicate = blocking_anomalies(scan_entries([(inside, entry), (inside + tick, entry)]))
                self.assertEqual([(group['kind'], group['count']) for group in duplicate], [('error', 1)])

    def test_restart_missing_user_token_is_incomplete_before_preparation(self):
        from tools.runners.suite_engine import Suite

        path = Path(__file__).resolve().parents[1] / 'profiles' / 'smoke.json'
        profile = json.loads(path.read_text())
        with tempfile.TemporaryDirectory() as directory, patch.object(Suite, 'prepare') as prepare:
            result = restart_checks.run_restart_checks(profile, path, Path(directory) / 'preflight', {}, None)
        prepare.assert_not_called()
        self.assertFalse(result['passed'])
        self.assertEqual(result['outcome'], 'INCOMPLETE')
        self.assertTrue(any('LANGBOT_QA_USER_TOKEN' in error for error in result['errors']))


if __name__ == '__main__':
    unittest.main()
