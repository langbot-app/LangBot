"""Challenge plugin lifecycle task verdicts and worker cleanup evidence."""

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.entrypoints.log_scan import blocking_anomalies, gate_summary, scan
from tools.entrypoints.regression_ci import suite_profile
from tools.regression.regression_local_cases import DEFAULT_GROUPS
from tools.regression.evidence import declare_expected_log_anomaly
from tools.regression.regression_plugin_lifecycle import (
    CASE_NAMES,
    PLUGIN_READY_TIMEOUT_SECONDS,
    PLUGIN_TASK_TIMEOUT_SECONDS,
    confirm_permissions,
    failed_generation_safe,
    run_case,
    wait_task,
    wait_plugin_ready,
    workers_stopped,
)
from tools.entrypoints.regression_suite import validate


class PluginLifecycleTests(unittest.TestCase):
    def run_recovery_case(
        self,
        *,
        scenario='plugin_upgrade_recovery',
        upgrade_version='0.0.1',
        state_config_marker=None,
        upload_error=None,
    ):
        state = {'version': '0.0.1', 'pid': 101, 'deleted': False}
        suite = SimpleNamespace(
            variables={'workspace_uuid': 'workspace'},
            env={'LANGBOT_QA_USER_TOKEN': 'private-token'},
            secrets=[],
            timeout=lambda seconds: seconds,
            write=Mock(),
        )
        row = {}

        def bind(path):
            base = path.split('?', 1)[0]
            prefix = '/api/v1/plugins/regression-qa/'
            if base.startswith(prefix) and not base.endswith(('/page-api', '/config')):
                state['path'] = base
                state['name'] = base.rsplit('/', 1)[1]

        def plugin_info():
            return {
                'enabled': True,
                'status': 'initialized',
                'manifest': {
                    'manifest': {
                        'metadata': {
                            'author': 'regression-qa',
                            'name': state['name'],
                            'version': state['version'],
                        }
                    }
                },
            }

        def fake_api(_suite, method, path, body=None, headers=None):
            bind(path)
            if method == 'GET' and path == state['path']:
                if state['deleted']:
                    return 404, {'code': -1}
                return 200, {'code': 0, 'data': {'plugin': plugin_info()}}
            raise AssertionError((method, path, body, headers))

        def fake_request(_suite, _row, method, path, body=None, expected=200, headers=None, check_name=None):
            bind(path)
            if path == state['path'] and expected == 404:
                return {}
            if method == 'GET' and path == '/api/v1/plugins':
                return {'plugins': [] if state['deleted'] else [plugin_info()]}
            if method == 'POST' and path == state['path'] + '/page-api':
                token = (body.get('body') or {}).get('token') or state['token']
                return {
                    'version': state['version'],
                    'token': token,
                    'config': {'marker': state_config_marker or token},
                    'pid': state['pid'],
                }
            if method == 'PUT' and path == state['path'] + '/config':
                state['token'] = body['marker']
                return {}
            if method == 'DELETE' and path == state['path'] + '?delete_data=true':
                state['deleted'] = True
                return {'task_id': 7}
            if method == 'GET' and path == '/api/v1/system/tasks/7':
                return {'id': 7, 'status': 'succeeded'}
            raise AssertionError((method, path, body, expected, headers, check_name))

        def fake_upload(_suite, _row, _content, label, *, expected='succeeded', permissions_path=None):
            row.setdefault('assertions', {})[label + '_upload'] = 'passed'
            row['assertions'][label + '_task'] = 'passed'
            if expected == 'failed':
                row['assertions'][label + '_error'] = 'passed'
            if label in {'broken_upgrade', 'upgrade_v2'}:
                if upload_error:
                    raise upload_error
                state['version'] = upgrade_version if label == 'broken_upgrade' else '0.0.2'
                state['pid'] = 202
            elif label == 'recovered_v3':
                state['version'] = '0.0.3'
                state['pid'] = 303
            else:
                state['version'] = '0.0.1'

        def fake_cleanup(_suite, cleanup_row, assertion, action):
            try:
                action()
            except Exception:
                cleanup_row.setdefault('assertions', {})[assertion] = 'failed'
                raise
            cleanup_row.setdefault('assertions', {})[assertion] = 'passed'

        state['name'] = 'fixture'
        state['path'] = None
        state['token'] = None
        stopped = Mock()
        with (
            patch('tools.regression.regression_plugin_lifecycle.api', side_effect=fake_api),
            patch('tools.regression.regression_plugin_lifecycle.request', side_effect=fake_request),
            patch('tools.regression.regression_plugin_lifecycle.package', return_value=b'package'),
            patch('tools.regression.regression_plugin_lifecycle.upload', side_effect=fake_upload),
            patch('tools.regression.regression_plugin_lifecycle.cleanup', side_effect=fake_cleanup),
            patch('tools.regression.regression_plugin_lifecycle.journal'),
            patch('tools.regression.regression_plugin_lifecycle.workers_stopped', stopped),
            patch(
                'tools.regression.regression_plugin_lifecycle.process_identity',
                side_effect=lambda pid: f'start-{pid}',
            ),
        ):
            try:
                outcome = run_case(
                    suite,
                    {'scenario': scenario, 'expect': 'PLUGIN_LIFECYCLE_OK'},
                    row,
                )
            except Exception as exc:
                return None, row, stopped, exc
        return outcome, row, stopped, None

    def test_failed_generation_cannot_pass_by_http_status_alone(self):
        path = '/api/v1/plugins/regression-qa/probe'

        def plugin(version, status):
            return (
                200,
                {
                    'code': 0,
                    'data': {
                        'plugin': {
                            'status': status,
                            'manifest': {
                                'manifest': {
                                    'metadata': {'author': 'regression-qa', 'name': 'probe', 'version': version},
                                }
                            },
                        }
                    },
                },
            )

        for responses in (
            [(404, {'code': 0})],
            [plugin('0.0.2', 'initialized')],
            [plugin('0.0.9', 'mounted')],
            [plugin('0.0.2', 'mounted'), (200, {'code': 0, 'data': {}})],
            [plugin('0.0.2', 'mounted'), (500, {'code': 0})],
        ):
            row = {}
            with (
                self.subTest(responses=responses),
                patch('tools.regression.regression_plugin_lifecycle.api', side_effect=responses),
            ):
                with self.assertRaises(ValueError):
                    failed_generation_safe(None, row, path, Mock())
                self.assertEqual(row['assertions']['failed_generation_safe'], 'failed')

        for responses in (
            [(404, {'code': -1})],
            [plugin('0.0.2', 'mounted'), (400, {'code': -1})],
        ):
            row, verify_good = {}, Mock()
            with (
                self.subTest(responses=responses),
                patch('tools.regression.regression_plugin_lifecycle.api', side_effect=responses),
            ):
                failed_generation_safe(None, row, path, verify_good)
                self.assertEqual(row['assertions']['failed_generation_safe'], 'passed')
                verify_good.assert_not_called()

        for state_error in (None, ValueError('Restored plugin lost configuration or stored data')):
            row, verify_good = {}, Mock(side_effect=state_error)
            with (
                self.subTest(state_error=state_error),
                patch('tools.regression.regression_plugin_lifecycle.api', return_value=plugin('0.0.1', 'initialized')),
            ):
                if state_error:
                    with self.assertRaisesRegex(ValueError, 'lost configuration'):
                        failed_generation_safe(None, row, path, verify_good)
                    self.assertEqual(row['assertions']['failed_generation_safe'], 'failed')
                else:
                    failed_generation_safe(None, row, path, verify_good)
                    self.assertEqual(row['assertions']['failed_generation_safe'], 'passed')
                verify_good.assert_called_once_with()

    def test_job_is_opt_in_and_does_not_expand_daily(self):
        profile, _ = suite_profile('plugin-lifecycle', 'run')
        validate(profile)
        self.assertEqual(len(profile['cases']), len(CASE_NAMES))
        self.assertIn('plugin_upgrade_recovery', {case['name'] for case in profile['cases']})
        self.assertEqual(profile['resources'], [])
        self.assertNotIn('plugin-lifecycle', DEFAULT_GROUPS)
        for name in ('smoke', 'daily'):
            existing, _ = suite_profile(name, 'run')
            self.assertFalse(any(c.get('scenario', '').startswith('plugin_') for c in existing['cases']))

    def test_upgrade_recovery_runs_real_failed_upgrade_and_checks_rollback_state(self):
        outcome, row, stopped, error = self.run_recovery_case()
        self.assertIsNone(error)
        self.assertEqual(outcome['result'], 'PLUGIN_LIFECYCLE_OK')
        self.assertEqual(len(row['expected_log_anomalies']), 3)
        plugin_declaration, runtime_declaration, eof_declaration = row['expected_log_anomalies']
        self.assertIn('regression-qa/lifecycle-', plugin_declaration['pattern'])
        self.assertLess(plugin_declaration['not_before'], plugin_declaration['not_after'])
        self.assertEqual(plugin_declaration['max_count'], 8)
        self.assertEqual(
            runtime_declaration['pattern'],
            'runtime|RUNTIME.IO|receive||Error receiving message: Connection closed',
        )
        self.assertEqual(runtime_declaration['case'], 'plugin_upgrade_recovery')
        self.assertEqual(runtime_declaration['max_count'], 8)
        self.assertEqual(runtime_declaration['not_before'], plugin_declaration['not_before'])
        self.assertEqual(runtime_declaration['not_after'], plugin_declaration['not_after'])
        self.assertEqual(
            eof_declaration['pattern'],
            'runtime|RUNTIME.IO|receive||Error receiving message: 标准输出流意外关闭。',
        )
        self.assertEqual(eof_declaration['case'], 'plugin_upgrade_recovery')
        self.assertEqual(eof_declaration['max_count'], 8)
        self.assertEqual(eof_declaration['not_before'], plugin_declaration['not_before'])
        self.assertEqual(eof_declaration['not_after'], plugin_declaration['not_after'])
        for check_name in (
            'broken_upgrade_task',
            'broken_upgrade_error',
            'after_failed_upgrade_identity',
            'after_failed_upgrade_unique',
            'after_failed_upgrade_state',
            'after_failed_upgrade_old_workers_stopped',
            'plugin_cleanup',
        ):
            self.assertEqual(row['assertions'][check_name], 'passed')
        self.assertEqual(stopped.call_args_list[1].args[1], {'101': 'start-101'})

    def test_broken_plugin_runtime_anomalies_are_windowed_for_both_crash_cases(self):
        fingerprints = {
            'connection': 'runtime|RUNTIME.IO|receive||Error receiving message: Connection closed',
            'eof': 'runtime|RUNTIME.IO|receive||Error receiving message: 标准输出流意外关闭。',
        }

        for scenario in ('plugin_failed_activation', 'plugin_upgrade_recovery'):
            with self.subTest(scenario=scenario):
                outcome, row, _stopped, error = self.run_recovery_case(scenario=scenario)
                self.assertIsNone(error)
                self.assertEqual(outcome['result'], 'PLUGIN_LIFECYCLE_OK')
                rules = row['expected_log_anomalies']
                runtime_rules = {rule['pattern']: rule for rule in rules if rule['pattern'].startswith('runtime|')}
                self.assertEqual(set(runtime_rules), set(fingerprints.values()))

                inside = datetime.fromisoformat(rules[0]['not_before']) + timedelta(microseconds=1)
                outside = datetime.fromisoformat(rules[0]['not_after']) + timedelta(microseconds=1)

                def line(timestamp, message):
                    return (
                        f'[{timestamp.isoformat()}] ERROR [RUNTIME.IO] receive (io.py:1) '
                        f'[1][MainThread/task][ws=test][-] {message}'
                    )

                with tempfile.TemporaryDirectory() as folder:
                    log_file = Path(folder) / 'runtime.log'
                    log_file.write_text(
                        '\n'.join(
                            (
                                line(inside, 'Error receiving message: Connection closed'),
                                line(inside, 'Error receiving message: 标准输出流意外关闭。'),
                                line(outside, 'Error receiving message: 标准输出流意外关闭。'),
                            )
                        ),
                        encoding='utf-8',
                    )
                    report = scan([(log_file, 'runtime')], [], [], rules)

                self.assertEqual(gate_summary(report)['blocking_count'], 1)
                self.assertEqual(len(blocking_anomalies(report)), 1)
                self.assertEqual(blocking_anomalies(report)[0]['fingerprint'], fingerprints['eof'])

    def test_normal_upgrade_does_not_declare_expected_anomaly(self):
        outcome, row, _stopped, error = self.run_recovery_case(scenario='plugin_upgrade')
        self.assertIsNone(error)
        self.assertEqual(outcome['result'], 'PLUGIN_LIFECYCLE_OK')
        self.assertNotIn('expected_log_anomalies', row)

    def test_expected_anomaly_declaration_rejects_unbounded_or_wildcard_rules(self):
        suite = SimpleNamespace(write=Mock())
        row = {'case': 'plugin-failure'}
        valid = {
            'pattern': 'plugin:regression-qa/one|PLUGIN.regression-qa/one|add_line|RuntimeError|RuntimeError: deliberate',
            'max_count': 8,
            'case': 'plugin-failure',
            'reason': 'The lifecycle fixture deliberately fails.',
            'not_before': '2026-11-28T14:15:00+00:00',
            'not_after': '2026-11-28T14:16:00+00:00',
        }
        invalid = [
            {'pattern': '**'},
            {'pattern': 'plugin:*|PLUGIN.foo|add_line|RuntimeError|message'},
            {'pattern': 'plugin:regression-qa/one|PLUGIN.regression-qa/one|add_line|RuntimeError|*'},
            {'not_before': None},
            {'not_after': None},
            {'case': None},
        ]
        for changes in invalid:
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    declare_expected_log_anomaly(suite, row, **(valid | changes))

    def test_upgrade_recovery_rejects_successful_or_corrupt_rollback_and_still_cleans(self):
        for options, message in (
            ({'upgrade_version': '0.0.2'}, 'Plugin generation differs'),
            ({'state_config_marker': 'wrong'}, 'Plugin call lost version'),
            ({'upload_error': ValueError('upgrade transport failed')}, 'upgrade transport failed'),
        ):
            with self.subTest(options=options):
                outcome, row, _stopped, error = self.run_recovery_case(**options)
                self.assertIsNone(outcome)
                self.assertIsInstance(error, ValueError)
                self.assertIn(message, str(error))
                self.assertEqual(row['assertions']['plugin_cleanup'], 'passed')

    def test_upgrade_task_budget_covers_plugin_ready_timeout(self):
        self.assertGreaterEqual(PLUGIN_TASK_TIMEOUT_SECONDS, 2 * PLUGIN_READY_TIMEOUT_SECONDS)
        observed = []
        suite = SimpleNamespace(timeout=lambda seconds: observed.append(seconds) or 0)
        with patch('tools.regression.regression_plugin_lifecycle.request', return_value={'id': 7, 'status': 'running'}):
            with self.assertRaisesRegex(TimeoutError, 'did not finish'):
                wait_task(suite, {}, 7, 'succeeded', 'broken_upgrade')
        self.assertEqual(observed, [PLUGIN_TASK_TIMEOUT_SECONDS])

    def test_expected_failure_requires_a_failed_task_not_http_success(self):
        suite = SimpleNamespace(timeout=lambda seconds: seconds)
        for task in (
            {'id': 7, 'status': 'succeeded'},
            {'id': 7, 'status': 'cancelled'},
            {'id': 7, 'status': 'failed', 'error': None},
            {'id': 8, 'status': 'failed', 'error': {'type': 'task_failed'}},
        ):
            with (
                self.subTest(task=task),
                patch('tools.regression.regression_plugin_lifecycle.request', return_value=task),
            ):
                with self.assertRaises(ValueError):
                    wait_task(suite, {}, 7, 'failed', 'broken_upgrade')
        row = {}
        task = {'id': 7, 'status': 'failed', 'error': {'type': 'task_failed'}}
        with patch('tools.regression.regression_plugin_lifecycle.request', return_value=task):
            wait_task(suite, row, 7, 'failed', 'broken_upgrade')
        self.assertEqual(row['assertions']['broken_upgrade_task'], 'passed')
        self.assertEqual(row['plugin_tasks'][0]['status'], 'failed')

    def test_live_worker_is_a_cleanup_failure_but_reused_pid_is_not(self):
        suite = SimpleNamespace(timeout=lambda seconds: 0)
        with patch('tools.regression.regression_plugin_lifecycle.process_identity', return_value='same-start'):
            with self.assertRaisesRegex(ValueError, 'worker remains'):
                workers_stopped(suite, {'100': 'same-start'})
        for identity in (None, 'new-start'):
            with patch('tools.regression.regression_plugin_lifecycle.process_identity', return_value=identity):
                workers_stopped(suite, {'100': 'same-start'})

    def test_unfinished_task_cannot_be_accepted(self):
        suite = SimpleNamespace(timeout=lambda seconds: 0)
        with patch(
            'tools.regression.regression_plugin_lifecycle.request', Mock(return_value={'id': 7, 'status': 'running'})
        ):
            with self.assertRaisesRegex(TimeoutError, 'did not finish'):
                wait_task(suite, {}, 7, 'succeeded', 'install')

    def test_completed_install_confirms_pending_permissions(self):
        suite = SimpleNamespace(timeout=lambda seconds: seconds, write=Mock())
        row = {'case': 'install_with_confirmation'}
        task = {'id': 7, 'status': 'succeeded', 'pending_permission_confirmation': True}
        permission_state = {
            'permissions': [
                {'category': 'workspace_operations', 'id': 'stats.basic'},
                {'category': 'capabilities', 'id': 'bot.message.send'},
            ]
        }
        confirmed = {'enabled': True, 'pending_confirmation': False}
        with (
            patch(
                'tools.regression.regression_plugin_lifecycle.request',
                side_effect=[task, permission_state, confirmed],
            ) as request_mock,
            patch(
                'tools.regression.regression_plugin_lifecycle.api',
                side_effect=[
                    (404, {'code': -1}),
                    (200, {'code': 0, 'data': {'plugin': {'status': 'mounted', 'enabled': True}}}),
                    (200, {'code': 0, 'data': {'plugin': {'status': 'initialized', 'enabled': True}}}),
                ],
            ) as api_mock,
        ):
            wait_task(
                suite,
                row,
                7,
                'succeeded',
                'install_v1',
                permissions_path='/api/v1/plugins/regression-qa/probe/permissions',
            )
        self.assertEqual(
            request_mock.call_args_list[1].args[2:4], ('GET', '/api/v1/plugins/regression-qa/probe/permissions')
        )
        self.assertEqual(
            request_mock.call_args_list[2].args[2:4], ('PUT', '/api/v1/plugins/regression-qa/probe/permissions')
        )
        self.assertEqual(
            request_mock.call_args_list[2].args[4],
            {
                'workspace_operations': ['stats.basic'],
                'capabilities': ['bot.message.send'],
                'confirm': True,
            },
        )
        self.assertEqual(row['assertions']['install_v1_permission_confirmation'], 'passed')
        self.assertEqual(row['assertions']['install_v1_permission_ready'], 'passed')
        self.assertEqual(api_mock.call_count, 3)

    def test_permission_confirmation_waits_through_startup_window(self):
        suite = SimpleNamespace(timeout=lambda seconds: seconds, write=Mock())
        row = {'case': 'permission_readiness'}
        with patch(
            'tools.regression.regression_plugin_lifecycle.api',
            side_effect=[
                (404, {'code': -1}),
                (200, {'code': 0, 'data': {'plugin': {'status': 'mounted', 'enabled': True}}}),
                (200, {'code': 0, 'data': {'plugin': {'status': 'initialized', 'enabled': True}}}),
            ],
        ) as api_mock:
            wait_plugin_ready(suite, row, '/api/v1/plugins/regression-qa/probe', 'install_v1')
        self.assertEqual(api_mock.call_count, 3)
        (rule,) = row['expected_log_anomalies']
        self.assertEqual(rule['pattern'], 'core|CORE.HTTP|access||GET /api/v1/plugins/regression-qa/probe 404')
        self.assertEqual(rule['max_count'], 1)
        self.assertEqual(row['assertions']['install_v1_permission_ready'], 'passed')

    def test_permission_confirmation_runs_readiness_before_returning(self):
        suite = SimpleNamespace(timeout=lambda seconds: seconds)
        row = {}
        events = []

        def fake_request(_suite, _row, method, path, body=None, **_kwargs):
            events.append(('request', method, path))
            if method == 'GET':
                return {'permissions': []}
            return {'enabled': True, 'pending_confirmation': False}

        def fake_ready(*_args):
            events.append(('ready',))

        with (
            patch('tools.regression.regression_plugin_lifecycle.request', side_effect=fake_request),
            patch('tools.regression.regression_plugin_lifecycle.wait_plugin_ready', side_effect=fake_ready),
        ):
            confirm_permissions(suite, row, '/api/v1/plugins/regression-qa/probe/permissions', 'install_v1')
        self.assertEqual(
            events,
            [
                ('request', 'GET', '/api/v1/plugins/regression-qa/probe/permissions'),
                ('request', 'PUT', '/api/v1/plugins/regression-qa/probe/permissions'),
                ('ready',),
            ],
        )

    def test_pending_permission_error_propagates_for_cleanup(self):
        suite = SimpleNamespace(timeout=lambda seconds: seconds)
        row = {}
        with (
            patch(
                'tools.regression.regression_plugin_lifecycle.request',
                side_effect=[
                    {'id': 7, 'status': 'succeeded', 'pending_permission_confirmation': True},
                    ValueError('permission confirmation failed'),
                ],
            ),
            self.assertRaisesRegex(ValueError, 'permission confirmation failed'),
        ):
            wait_task(
                suite,
                row,
                7,
                'succeeded',
                'install_v1',
                permissions_path='/api/v1/plugins/regression-qa/probe/permissions',
            )


if __name__ == '__main__':
    unittest.main()
