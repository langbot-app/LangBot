"""Focused checks for profile validation, ownership and the CLI preparation sequence."""

import copy
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator

from tools.base.common import merge, resolve
from tools.capabilities.profile_schema import PROFILE_SCHEMA
from tools.cases.local import GROUPS
from tools.runners.regression_suite import main
from tools.runners.suite_engine import Suite, validate


FAKE_CLI = r"""
import json, os, sys
from pathlib import Path
args = sys.argv[5:]
root = Path(os.environ['LBCTL_TEST_ROOT'])
state_path = root / 'cli-state.json'
state = json.loads(state_path.read_text()) if state_path.exists() else {}
body = json.loads(Path(args[args.index('--file') + 1]).read_text()) if '--file' in args else {}
with (root / 'cli-calls.jsonl').open('a') as log:
    log.write(json.dumps({'args': args, 'body': body}) + '\n')
if args == ['whoami']:
    data = {'workspace_uuid': 'test-workspace'}
elif args[:2] == ['pipeline', 'run']:
    assert args[2] in state
    data = {'status': 'completed', 'reply': 'TEST_OK'}
elif args[1] == 'delete':
    del state[args[2]]
    state_path.write_text(json.dumps(state))
    data = {}
elif args[:2] == ['pipeline', 'get']:
    data = state[args[2]]
elif args[1] in ['create', 'apply']:
    uuid = body.get('uuid', f'created-{len(state)}')
    data = {'uuid': uuid, 'name': body.get('name', 'test'), 'description': '', 'config': body.get('config', {'ai': {'default': True}})}
    state[uuid] = data
    state_path.write_text(json.dumps(state))
else:
    raise RuntimeError(args)
print(json.dumps({'ok': True, 'data': data}))
"""


def profile():
    return {
        'version': 1,
        'cli': {'config': 'lbctl.yaml'},
        'cases': [{'name': 'chat', 'args': ['pipeline', 'run', 'existing'], 'expect': 'OK'}],
        'phases': [{'name': 'normal', 'duration_seconds': 1, 'rps': 2, 'workers': 4}],
        'observe': {'health': {'core': 'http://127.0.0.1:5300/healthz'}},
    }


class ProfileTests(unittest.TestCase):
    def test_profile_schema_is_valid(self):
        Draft202012Validator.check_schema(PROFILE_SCHEMA)
        group_names = PROFILE_SCHEMA['properties']['scenario_groups']['items']['enum']
        self.assertCountEqual(group_names, GROUPS)

    def test_checked_in_suite_profiles(self):
        directory = Path(__file__).resolve().parents[1] / 'profiles'
        schema = Draft202012Validator(PROFILE_SCHEMA)
        checked = set()
        for path in sorted(directory.glob('*.json')):
            current = json.loads(path.read_text())
            if 'cli' not in current:
                continue
            with self.subTest(profile=path.name):
                schema.validate(current)
                validate(current)
            checked.add(path.stem)
        self.assertTrue({'endurance', 'groups', 'normal', 'smoke'} <= checked)

    def test_schema_rejections_include_the_invalid_field(self):
        for patch_value, field in (
            ({'cli': []}, 'cli'),
            ({'cleanup': 'sometimes'}, 'cleanup'),
            ({'unknown': True}, 'unknown'),
            ({'phases': [dict(profile()['phases'][0], workers=4.0)]}, r'phases\[0\]\.workers'),
            ({'phases': [dict(profile()['phases'][0], unused=True)]}, 'unused'),
            (
                {
                    'resource_limits': {
                        'warmup_seconds': 1,
                        'window_seconds': 1,
                        'min_samples': 3,
                        'targets': {'core': {'rss_bytes': -1}},
                    }
                },
                r'resource_limits\.targets\.core\.rss_bytes',
            ),
        ):
            with self.subTest(patch=patch_value), self.assertRaisesRegex(ValueError, field):
                validate({**profile(), **patch_value})

    def test_execution_budget_requires_time_for_cases(self):
        current = profile()
        del current['phases']
        current['smoke'] = {'ledger_db': 'core.db'}
        current['execution'] = {'total_seconds': 3, 'drain_seconds': 1, 'cooldown_seconds': 2}
        Draft202012Validator(PROFILE_SCHEMA).validate(current)
        with self.assertRaisesRegex(ValueError, 'execution reserves must leave time'):
            validate(current)

    def test_created_bot_verification_failure_can_only_defer_bot_readback(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            suite = Suite(profile(), root / 'profile.json', root)
            response = {
                'data': {'operation': 'bot.create', 'uuid': 'owned-bot', 'bot': {'uuid': 'owned-bot'}},
                'error': {'type': 'verification_failed'},
            }
            result = subprocess.CompletedProcess([], 1, json.dumps(response), '')
            with patch('tools.runners.suite_engine.subprocess.run', return_value=result):
                with self.assertRaises(RuntimeError):
                    suite.call(['bot', 'create'], {'name': 'QA'})
                self.assertEqual(
                    suite.call(['bot', 'create'], {'name': 'QA'}, defer_bot_readback=True)['uuid'], 'owned-bot'
                )
                with self.assertRaises(RuntimeError):
                    suite.call(['pipeline', 'apply'], {}, defer_bot_readback=True)

    def test_group_bot_is_owned_before_raw_readback_and_warmed_before_load(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            current = profile()
            current['resources'] = [
                {
                    'id': 'chat_bot',
                    'kind': 'bot',
                    'body': {
                        'name': 'QA',
                        'adapter': 'http_bot',
                        'enable': True,
                        'adapter_config': {'inbound_secret': '${group_secret}'},
                        'event_bindings': [{'target_type': 'pipeline', 'target_uuid': 'pipeline-a'}],
                    },
                }
            ]
            current['cases'] = [
                {
                    'name': 'chat',
                    'expect': 'OK',
                    'http_group': {
                        'url': 'http://localhost/bots/${chat_bot}/sync',
                        'message': 'ai Test',
                        'secret_env': 'LANGBOT_QA_GROUP_SECRET',
                    },
                }
            ]
            current['phases'][0]['groups'] = 1
            validate(current)
            for correct_route in (False, True):
                suite = Suite(current, root / 'profile.json', root)

                def call(args, body=None, **kwargs):
                    if args == ['whoami']:
                        return {'workspace_uuid': 'workspace-a'}
                    if args == ['bot', 'create']:
                        self.assertTrue(kwargs['defer_bot_readback'])
                        return {'uuid': 'owned-bot'}
                    raise AssertionError(args)

                suite.call = call
                actual = copy.deepcopy(current['resources'][0]['body'])
                actual['adapter_config']['inbound_secret'] = '***'
                if not correct_route:
                    actual['event_bindings'][0]['target_uuid'] = 'wrong-pipeline'
                with (
                    patch.object(suite, 'read_bot', return_value=actual),
                    patch('tools.runners.suite_engine.group_request', return_value={'code': 0}) as warmup,
                ):
                    if correct_route:
                        suite.prepare()
                        warmup.assert_called_once()
                        self.assertNotIn(suite.variables['group_secret'], (root / 'resources.json').read_text())
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'Bot readback differs'):
                            suite.prepare()
                        warmup.assert_not_called()
                    self.assertEqual(
                        json.loads((root / 'owned.json').read_text())['resources'],
                        [{'kind': 'bot', 'uuid': 'owned-bot'}],
                    )

    def test_normal_profile_and_overrides_contract(self):
        validate(json.loads((Path(__file__).resolve().parents[1] / 'profiles' / 'normal.json').read_text()))
        bad = profile()
        current = copy.deepcopy(bad)
        current['phases'][0]['max_requests'] = 17
        validate(current)
        for field, value in [
            ('rps', float('nan')),
            ('workers', 33),
            ('duration_seconds', -1),
            ('max_requests', 0),
            ('max_requests', -1),
            ('max_requests', 1.5),
            ('max_requests', True),
        ]:
            with self.subTest(field=field):
                current = copy.deepcopy(bad)
                current['phases'][0][field] = value
                with self.assertRaises(ValueError):
                    validate(current)

    def test_missing_refs_and_existing_resource_overwrite_are_rejected(self):
        current = profile()
        current['cases'][0]['args'][-1] = '${missing}'
        with self.assertRaises(KeyError):
            validate(current)
        current = profile()
        current['resources'] = [{'id': 'pipeline', 'kind': 'pipeline', 'body': {'uuid': 'existing'}}]
        with self.assertRaisesRegex(ValueError, 'uuid is forbidden'):
            validate(current)

    def test_open_loop_phase_configuration_and_arrival_thresholds(self):
        current = profile()
        current['phases'][0].update(arrival_mode='open-loop', queue_capacity=8)
        current['thresholds'] = {'max_arrival_p95_seconds': {'chat': 2}}
        validate(current)
        current['phases'][0].update(
            drain_all=True,
            queue_capacity=0,
            sender_workers=256,
            drain_timeout_seconds=600,
        )
        validate(current)
        for patch_value in (
            {'arrival_mode': 'unknown'},
            {'arrival_mode': []},
            {'arrival_mode': {}},
            {'scenario_weights': [['chat', 1]]},
            {'queue_capacity': 0},
            {'queue_capacity': True},
            {'queue_capacity': 1.5},
            {'max_requests': 5},
            {'arrival_mode': 'paced'},
        ):
            with self.subTest(patch_value=patch_value):
                invalid = copy.deepcopy(current)
                invalid['phases'][0]['drain_all'] = False
                invalid['phases'][0].update(patch_value)
                with self.assertRaises(ValueError):
                    validate(invalid)
        for value in ({'unknown': 2}, {'chat': float('nan')}, {'chat': 0}, []):
            with self.subTest(value=value):
                invalid = copy.deepcopy(current)
                invalid['thresholds']['max_arrival_p95_seconds'] = value
                with self.assertRaises(ValueError):
                    validate(invalid)

    def test_box_rss_shadow_wraps_only_enabled_docker_phases_and_preserves_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for enabled, docker, traced in [
                (True, True, False),
                (False, True, False),
                (True, False, False),
                (True, True, True),
            ]:
                current = profile()
                current['observe']['pids'] = {'box': 1234}
                if docker:
                    current['observe']['box_data_root'] = str(root / 'box')
                env = {'LANGBOT_QA_BOX_RSS_SHADOW': str(enabled).lower()}
                if traced:
                    env['LANGBOT_PERF_DIR'] = 'trace'
                suite = Suite(current, root / 'profile.json', root, env=env)
                with (
                    patch('tools.runners.suite_engine.capture_box_rss') as capture,
                    patch('tools.runners.suite_engine.subprocess.run', side_effect=OSError('traffic failed')),
                    self.assertRaisesRegex(OSError, 'traffic failed'),
                ):
                    capture.return_value.__exit__.return_value = False
                    suite.run()
                if enabled and docker and not traced:
                    capture.assert_called_once_with(1234, suite.output / 'normal')
                    capture.return_value.__exit__.assert_called_once()
                else:
                    capture.assert_not_called()

    def test_open_loop_arguments_and_arrival_latency_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            current = profile()
            current['phases'][0].update(arrival_mode='open-loop', queue_capacity=7)
            current['thresholds'] = {'max_arrival_p95_seconds': {'chat': 1}}
            for latency, mode, expected_failure in ((0.5, 'gate', False), (2, 'gate', True), (2, 'observe', False)):
                current['performance_mode'] = mode
                suite = Suite(current, root / 'profile.json', root)

                def traffic(command, **kwargs):
                    self.assertEqual(command[command.index('--arrival-mode') + 1], 'open-loop')
                    self.assertEqual(command[command.index('--queue-capacity') + 1], '7')
                    target = Path(command[command.index('--output') + 1])
                    target.mkdir(exist_ok=True)
                    (target / 'summary.json').write_text(
                        json.dumps(
                            {
                                'successful_requests': 2,
                                'load_elapsed_seconds': 1,
                                'cases': {'chat': {'arrival_p95_seconds': latency}},
                            }
                        )
                    )
                    return subprocess.CompletedProcess(command, 0)

                with patch('tools.runners.suite_engine.subprocess.run', side_effect=traffic):
                    result = suite.run()
                self.assertEqual(bool(result['errors']), expected_failure)
                if expected_failure:
                    self.assertIn('arrival P95', result['errors'][0])

    def test_merge_keeps_defaults_but_replaces_lists(self):
        base = {'ai': {'enabled': True, 'models': ['old']}, 'output': {'x': 1}}
        actual = merge(base, {'ai': {'models': ['new']}})
        self.assertEqual(actual, {'ai': {'enabled': True, 'models': ['new']}, 'output': {'x': 1}})
        self.assertEqual(base['ai']['models'], ['old'])
        self.assertEqual(resolve(['${id}', {'id': '${id}'}], {'id': 'created'}), ['created', {'id': 'created'}])

    def test_ownership_recorded_before_configuration_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            current = profile()
            current['resources'] = [{'id': 'chat', 'kind': 'pipeline', 'body': {'name': 'QA', 'config': {'ai': {}}}}]
            suite = Suite(current, root / 'profile.json', root)
            calls = []

            def call(args, body=None):
                calls.append((args, body))
                if args == ['whoami']:
                    return {'workspace_uuid': 'workspace-a'}
                if args == ['pipeline', 'apply'] and 'uuid' not in body:
                    return {'uuid': 'owned-pipeline'}
                if args[:2] == ['pipeline', 'get']:
                    return {'uuid': 'owned-pipeline', 'name': 'QA', 'description': '', 'config': {'ai': {'old': 1}}}
                if args == ['pipeline', 'apply']:
                    raise RuntimeError('configuration failed')
                return {}

            suite.call = call
            with self.assertRaisesRegex(RuntimeError, 'configuration failed'):
                suite.prepare()
            self.assertEqual(
                json.loads((root / 'owned.json').read_text())['resources'],
                [{'kind': 'pipeline', 'uuid': 'owned-pipeline'}],
            )
            self.assertEqual(suite.cleanup(), [])
            self.assertEqual(calls[-1][0], ['pipeline', 'delete', 'owned-pipeline', '--yes'])
            self.assertEqual(json.loads((root / 'owned.json').read_text())['resources'], [])

    def test_cleanup_refuses_another_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'owned.json').write_text(json.dumps({'workspace_uuid': 'other', 'resources': []}))
            suite = Suite(profile(), root / 'profile.json', root)
            suite.call = lambda args: {'workspace_uuid': 'current'}
            with self.assertRaisesRegex(RuntimeError, 'Workspace differs'):
                suite.cleanup()

    def test_aborted_run_is_not_treated_as_successful_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / 'profile.json'
            config.write_text(json.dumps(profile()))
            for error_type in (KeyboardInterrupt, TypeError):
                output = root / error_type.__name__

                def interrupt(suite):
                    suite.variables['workspace_uuid'] = 'test-workspace'
                    suite.journal()
                    raise error_type

                argv = [
                    'tools.runners.regression_suite',
                    'run',
                    '--profile',
                    str(config),
                    '--output',
                    str(output),
                ]
                with (
                    patch.object(sys, 'argv', argv),
                    patch.object(Suite, 'prepare', interrupt),
                    patch.object(Suite, 'cleanup') as cleanup,
                    redirect_stdout(io.StringIO()),
                ):
                    with self.assertRaises(SystemExit if error_type is KeyboardInterrupt else TypeError):
                        main()
                    cleanup.assert_not_called()
                self.assertFalse(json.loads((output / 'summary.json').read_text())['passed'])

    def test_subprocess_phases_and_cleanup_with_controlled_cli(self):
        class Health(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = b'{"code":0}'
                self.send_response(200)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Health)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                cli = root / 'lbctl-test'
                cli.write_text(f'#!{sys.executable}\n' + FAKE_CLI)
                cli.chmod(0o700)
                current = profile()
                current['cli']['executable'] = str(cli)
                current['resources'] = [
                    {'id': 'provider', 'kind': 'provider', 'body': {'name': 'test'}},
                    {
                        'id': 'pipeline',
                        'kind': 'pipeline',
                        'body': {'name': 'test', 'config': {'ai': {'model': '${provider}'}}},
                    },
                ]
                current['cases'] = [
                    {'name': 'chat', 'args': ['pipeline', 'run', '${pipeline}'], 'expect': 'TEST_OK', 'weight': 2},
                    {'name': 'box', 'args': ['pipeline', 'run', '${pipeline}'], 'expect': 'TEST_OK', 'weight': 1},
                ]
                current['phases'] = [
                    {'name': name, 'duration_seconds': 0.5, 'rps': 12, 'workers': 3} for name in ('low', 'high')
                ]
                current['phases'][0]['max_requests'] = 3
                current['observe'] = {'health': {'core': f'http://127.0.0.1:{server.server_port}/healthz'}}
                current['cleanup'] = 'always'
                config = root / 'profile.json'
                command = [
                    sys.executable,
                    '-m',
                    'tools.runners.regression_suite',
                    'run',
                    '--profile',
                    str(config),
                ]
                environment = {**os.environ, 'LBCTL_TEST_ROOT': folder}
                for enforce_latency, mode, wrong_reply in (
                    (False, 'gate', False),
                    (True, 'gate', False),
                    (True, 'observe', False),
                    (True, 'observe', True),
                ):
                    current['performance_mode'] = mode
                    current['cases'][0]['expect'] = 'WRONG_RESULT' if wrong_reply else 'TEST_OK'
                    expected_failure = wrong_reply or (enforce_latency and mode == 'gate')
                    current['thresholds'] = {'max_p95_seconds': {'chat': 0.001}} if enforce_latency else {}
                    config.write_text(json.dumps(current))
                    output = root / f'{enforce_latency}-{mode}-{wrong_reply}'
                    result = subprocess.run(
                        [*command, '--output', str(output)], env=environment, capture_output=True, text=True, timeout=30
                    )
                    summary = json.loads((output / 'summary.json').read_text())
                    self.assertEqual(result.returncode, int(expected_failure), result.stdout + result.stderr)
                    self.assertEqual(summary['passed'], not expected_failure)
                    self.assertEqual(len(summary['phases']), 2)
                    for phase in summary['phases']:
                        self.assertGreater(phase['achieved_rps'], 0)
                        self.assertEqual(phase['health_failures'], 0)
                        self.assertGreaterEqual(phase['cases']['chat']['requests'], phase['cases']['box']['requests'])
                    self.assertEqual(summary['phases'][0]['request_limit'], 3)
                    self.assertEqual(summary['phases'][0]['requests'], 3)
                    self.assertIsNone(summary['phases'][1]['request_limit'])
                    self.assertEqual(json.loads((output / 'owned.json').read_text())['resources'], [])
                    self.assertEqual(json.loads((root / 'cli-state.json').read_text()), {})
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_validate_rejects_non_string_cli_executable_and_plugin_file(self):
        base = json.loads((Path(__file__).resolve().parents[1] / 'profiles' / 'smoke.json').read_text())
        for label, mutate in (
            ('bool_plugin_file', lambda p: p['plugins'].append({'source': 'local', 'file': True})),
            ('non_string_cli_executable', lambda p: p['cli'].__setitem__('executable', 123)),
        ):
            with self.subTest(case=label):
                bad = copy.deepcopy(base)
                bad.setdefault('plugins', [])
                mutate(bad)
                with self.assertRaises(ValueError):
                    validate(bad)


if __name__ == '__main__':
    unittest.main()
