"""Exercise the daily workflow's published verdict, including incomplete runs."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import yaml

from tools.runners import ci_engine as regression_ci
from tools.base import env as regression_env
from tools.runners.regression_ci import main
from tools.runners.ci_engine import _remove_box_container, merge_restart_log_anomalies
from tools.runners.ci_scenarios import (
    SUITE_BUDGETS,
    apply_thread_drift_allowance,
    merge_skill_exec_scenarios,
    mixed_scenarios,
    skill_exec_scenarios,
    state_pgvector_config,
    suite_profile,
)
from tools.base.env import ROOT, stop_owned_process
from tools.capabilities.coverage import load_catalog
from tools.runners.suite_engine import validate


class OwnedProcessTeardownTests(unittest.TestCase):
    def test_shutdown_failure_still_reaps_other_services_and_closes_logs(self):
        owned = regression_env.OwnedProcesses(ROOT, ROOT, {}, stop_timeout=5)
        runtime, core, log = Mock(), Mock(), Mock()
        owned.processes.extend([runtime, core])
        owned.logs.append(log)
        error = subprocess.TimeoutExpired(['core'], 5)
        with patch.object(regression_env, 'stop_owned_process', side_effect=[error, True]) as stop:
            with self.assertRaises(subprocess.TimeoutExpired) as raised:
                owned.close()
        self.assertIs(raised.exception, error)
        self.assertEqual(stop.call_args_list, [call(core, 5), call(runtime, 5)])
        log.close.assert_called_once_with()

    def test_graceful_stop_terminates_leader_before_group_cleanup(self):
        process = Mock(pid=1234)
        process.poll.return_value = None

        with patch('tools.base.env.os.killpg') as killpg:
            self.assertTrue(stop_owned_process(process, timeout=5))

        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=5)
        killpg.assert_has_calls([call(1234, signal.SIGTERM), call(1234, signal.SIGKILL)])

    def test_timeout_escalates_to_sigkill(self):
        process = Mock(pid=1234)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired(['service'], 15), 0]

        with patch('tools.base.env.os.killpg') as killpg:
            self.assertFalse(stop_owned_process(process, timeout=15))

        process.terminate.assert_called_once_with()
        process.wait.assert_has_calls([call(timeout=15), call(timeout=5)])
        killpg.assert_called_once_with(1234, signal.SIGKILL)

    def test_crash_kills_the_owned_group_without_requesting_graceful_shutdown(self):
        process = Mock(pid=1234)
        with patch('tools.base.env.os.killpg') as killpg:
            self.assertFalse(stop_owned_process(process, timeout=15, abrupt=True))

        process.terminate.assert_not_called()
        killpg.assert_called_once_with(1234, signal.SIGKILL)
        process.wait.assert_called_once_with(timeout=5)

    def test_group_cleanup_runs_only_after_owner_exit(self):
        process = Mock(pid=1234)
        process.poll.return_value = None
        events = []
        process.terminate.side_effect = lambda: events.append('terminate')
        process.wait.side_effect = lambda timeout: events.append('reaped')

        def group_signal(pid, sig):
            self.assertEqual(pid, process.pid)
            events.append(sig)
            if sig == 0:
                raise ProcessLookupError

        with patch('tools.base.env.os.killpg', side_effect=group_signal):
            stop_owned_process(process, timeout=15, group_grace=5)
        self.assertEqual(events, ['terminate', 'reaped', signal.SIGTERM, 0])

    def test_windows_stop_does_not_signal_process_groups(self):
        with patch('tools.base.env.os.name', 'nt'), patch('tools.base.env.os.killpg', create=True) as killpg:
            for abrupt in (False, True):
                process = Mock(pid=1234)
                process.poll.return_value = None
                stop_owned_process(process, timeout=15, abrupt=abrupt)
                self.assertEqual(process.kill.called, abrupt)
                self.assertEqual(process.terminate.called, not abrupt)
                process.wait.assert_called_once_with(timeout=5 if abrupt else 15)
            killpg.assert_not_called()

    def test_windows_timeout_kills_the_leader(self):
        process = Mock(pid=1234)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired(['service'], 15), 0]
        with patch('tools.base.env.os.name', 'nt'), patch('tools.base.env.os.killpg', create=True) as killpg:
            self.assertFalse(stop_owned_process(process, timeout=15))
        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()
        killpg.assert_not_called()

    def test_missing_process_group_is_ignored_after_leader_exit(self):
        process = Mock(pid=1234)
        process.poll.return_value = 0

        with patch('tools.base.env.os.killpg', side_effect=ProcessLookupError) as killpg:
            stop_owned_process(process, timeout=5)

        process.terminate.assert_not_called()
        killpg.assert_called_once_with(1234, signal.SIGTERM)


class PipelinePermissionProfileTests(unittest.TestCase):
    def test_smoke_explicitly_preserves_empty_workspace_operation_grants(self):
        profile, _ = suite_profile('smoke', 'permissions-test')
        pipelines = [resource for resource in profile['resources'] if resource['kind'] == 'pipeline']
        self.assertTrue(pipelines)
        for pipeline in pipelines:
            preferences = pipeline['body']['extensions_preferences']
            self.assertEqual(preferences['workspace_operations'], [])
            self.assertFalse(preferences['enable_all_plugins'])


class CIProfileTest(unittest.TestCase):
    def test_state_pgvector_backend_is_scoped_to_postgresql_state(self):
        for database_url, suite in ((None, 'state'), ('postgresql+asyncpg://user@host/db', 'endurance')):
            with self.subTest(database_url=database_url, suite=suite):
                config = {'vdb': {'use': 'chroma'}}
                self.assertIs(state_pgvector_config(config, database_url, suite), config)
                self.assertEqual(config['vdb'], {'use': 'chroma'})
        config = {'vdb': {'use': 'chroma', 'pgvector': {'index_type': 'hnsw'}}}
        state_pgvector_config(config, 'postgresql+asyncpg://user@host/db', 'state')
        self.assertEqual(config['vdb']['use'], 'pgvector')
        self.assertTrue(config['vdb']['pgvector']['use_business_database'])
        self.assertEqual(config['vdb']['pgvector']['index_type'], 'hnsw')
        self.assertEqual(
            config['vdb']['pgvector']['allowed_dimensions'],
            [384, 512, 768, 1024, 1536, 2048, 3072],
        )

    def test_skill_exec_scenarios_merge_and_fail_closed_on_collision(self):
        merged = skill_exec_scenarios()
        self.assertIn('mock-skill-exec', merged)
        self.assertIn('mock-chat', merged)
        with self.assertRaises(ValueError):
            merge_skill_exec_scenarios({'mock-chat': {}}, {'mock-chat': {}})

    def test_merge_restart_log_anomalies_preserves_both_evidence_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            restart = Path(folder) / 'restart-checks'
            suite = Path(folder) / 'gate/suite'
            restart.mkdir()
            suite.mkdir(parents=True)
            restart_path = restart / 'expected-log-anomalies.json'
            suite_path = suite / restart_path.name
            suite_rules = [{'case': 'suite', 'max_count': 2}]
            restart_rules = [{'case': 'first restart'}, {'case': 'second restart'}]
            suite_path.write_text(json.dumps(suite_rules))
            merge_restart_log_anomalies(restart, suite)
            self.assertEqual(json.loads(suite_path.read_text()), suite_rules)
            restart_path.write_text(json.dumps(restart_rules))
            merge_restart_log_anomalies(restart, suite)
            self.assertEqual(json.loads(suite_path.read_text()), restart_rules + suite_rules)
            fresh_suite = Path(folder) / 'new-gate/suite'
            merge_restart_log_anomalies(restart, fresh_suite)
            self.assertEqual(json.loads((fresh_suite / restart_path.name).read_text()), restart_rules)
            self.assertEqual(json.loads(restart_path.read_text()), restart_rules)

    def test_run_finalizes_restart_evidence_on_success_and_failure(self):
        for failure, bad_evidence in (
            (None, False),
            ('restart', False),
            ('suite', False),
            ('suite', True),
            (None, True),
        ):
            with self.subTest(failure=failure, bad_evidence=bad_evidence), tempfile.TemporaryDirectory() as folder:
                root = Path(folder) / 'run'
                suite = root / 'gate/suite'
                filename = 'expected-log-anomalies.json'
                restart_rule, suite_rule = {'case': 'restart'}, {'case': 'suite'}
                run_error = RuntimeError(f'{failure} interrupted')

                def restart_checks(_profile, _path, restart, _env, _restart_owned):
                    restart.mkdir()
                    (restart / filename).write_text(json.dumps([restart_rule]))
                    if failure == 'restart':
                        raise run_error
                    return {'passed': True}

                def supervise(*_args):
                    suite.mkdir(parents=True)
                    (suite / filename).write_text(json.dumps({} if bad_evidence else [suite_rule]))
                    if failure == 'suite':
                        raise run_error
                    return {'passed': True}

                argv = [
                    'regression_ci',
                    '--output',
                    str(root),
                    '--lbctl',
                    'lbctl',
                    '--restart-services',
                    '--suite',
                    'scenarios',
                    '--scenario-groups',
                    '--plugins',
                    str(ROOT / 'plugins'),
                    '--box-backend',
                    'host',
                    '--plugin-wheelhouse',
                    folder,
                ]
                (Path(folder) / 'fixture.whl').touch()
                with (
                    patch('sys.argv', argv),
                    patch.object(regression_ci, 'host_environment', return_value={}),
                    patch.object(regression_ci, 'prepare_source_plugins', return_value={'plugins': []}),
                    patch.object(regression_ci, 'package_marketplace', return_value=nullcontext('http://localhost')),
                    patch.object(subprocess, 'Popen', return_value=Mock(pid=123)),
                    patch.object(regression_env, 'stop_owned_process') as stop,
                    patch.object(regression_ci, 'ready'),
                    patch.object(regression_ci.Suite, 'call', return_value={'workspace_uuid': 'ws'}),
                    patch.object(regression_ci, 'api', return_value=(200, {'code': 0, 'data': {'token': 'test'}})),
                    patch.object(regression_ci, 'install_plugins'),
                    patch('tools.runners.restart_checks.run_restart_checks', side_effect=restart_checks),
                    patch.object(regression_ci, 'supervise', side_effect=supervise),
                    patch.object(regression_ci, 'write_report', return_value={'evidence_errors': []}),
                    patch('builtins.print'),
                ):
                    if failure:
                        with self.assertRaises(RuntimeError) as raised:
                            main()
                        self.assertIs(raised.exception, run_error)
                        if bad_evidence:
                            self.assertIn('must contain a list', ' '.join(run_error.__notes__))
                    elif bad_evidence:
                        with self.assertRaisesRegex(ValueError, 'must contain a list'):
                            main()
                    else:
                        with self.assertRaises(SystemExit) as exited:
                            main()
                        self.assertEqual(exited.exception.code, 0)
                self.assertEqual(stop.call_count, 4)
                if not bad_evidence:
                    expected = [restart_rule] if failure == 'restart' else [restart_rule, suite_rule]
                    self.assertEqual(json.loads((suite / filename).read_text()), expected)

    def test_box_cleanup_is_bounded(self):
        with patch('tools.runners.ci_engine.subprocess.run') as cleanup_run:
            cleanup_run.side_effect = subprocess.TimeoutExpired(['docker', 'rm', '-f', 'box'], 15)
            self.assertEqual(_remove_box_container('box'), 'timed out removing container')
            self.assertEqual(cleanup_run.call_count, 2)

    def test_endurance_load_settings_preserve_business_resources_and_oracles(self):
        original, _ = suite_profile('endurance', 'original')
        settings = {
            'phases': [{**original['phases'][0], 'name': 'soak', 'duration_seconds': 1200, 'rps': 3}],
            'thresholds': {'min_rps_ratio': 0.8, 'max_p95_seconds': {'chat': 8}},
            'performance_mode': 'gate',
        }
        profile, _ = suite_profile('endurance', 'custom', load_settings=settings)
        self.assertEqual(profile['phases'], settings['phases'])
        self.assertEqual(profile['thresholds'], settings['thresholds'])
        self.assertEqual(profile['performance_mode'], 'gate')
        for field in ('resources', 'cases', 'plugins', 'verification', 'coverage_suite', 'resource_limits'):
            self.assertEqual(profile[field], original[field])
        self.assertEqual(profile['cleanup'], 'always')
        with self.assertRaisesRegex(ValueError, 'requires --suite endurance'):
            suite_profile('smoke', 'invalid', load_settings=settings)

    def test_load_settings_reuse_validation_and_reject_unrelated_overrides(self):
        for settings, message in [
            ([], 'non-empty object'),
            ({}, 'non-empty object'),
            ({'vars': {'api_key': 'replacement'}}, 'Unsupported load profile fields'),
            ({'cases': []}, 'Unsupported load profile fields'),
            ({'phases': []}, 'phases must be a non-empty array'),
            ({'thresholds': {'min_rps_ratio': 2}}, 'min_rps_ratio must be <= 1'),
            ({'performance_mode': 'ignored'}, 'performance_mode must be gate or observe'),
            ({'box_command_delay_seconds': True}, 'box_command_delay_seconds must be a finite number'),
            ({'box_command_delay_seconds': []}, 'box_command_delay_seconds must be a finite number'),
            ({'box_command_delay_seconds': float('inf')}, 'box_command_delay_seconds must be a finite number'),
            ({'box_command_delay_seconds': float('nan')}, 'box_command_delay_seconds must be a finite number'),
            ({'box_command_delay_seconds': -1}, 'box_command_delay_seconds must be >= 0'),
        ]:
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, message):
                suite_profile('endurance', 'invalid', load_settings=settings)

    def test_mixed_box_duration_is_applied_without_changing_suite_schema(self):
        original, _ = suite_profile('endurance', 'original')
        for delay in (0, 4, 0.25):
            with self.subTest(delay=delay):
                profile, _ = suite_profile('endurance', 'custom', load_settings={'box_command_delay_seconds': delay})
                self.assertEqual(profile, original)
                scenarios = mixed_scenarios(delay)
                commands = [
                    call['arguments']['command']
                    for step in scenarios['mock-smoke-box']['steps']
                    for call in step.get('tool_calls', [])
                ]
                self.assertEqual(len(commands), 2)
                self.assertTrue(all(f'; sleep {delay}; ' in command for command in commands))
                self.assertTrue(all('LB_BOX_HOST=' in command for command in commands))
                self.assertEqual(scenarios['mock-chat']['delay_seconds'], 0.6)
        default = mixed_scenarios()
        self.assertEqual(default, mixed_scenarios(1))
        self.assertNotEqual(default, mixed_scenarios(4))

    def test_cli_load_settings_and_budget_are_validated_before_environment_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings_path = root / 'load.json'
            settings = {'performance_mode': 'gate'}
            settings_path.write_text(json.dumps(settings))
            base = ['regression_ci', '--lbctl', 'unused', '--output', str(root / 'run')]
            with (
                patch(
                    'sys.argv',
                    [*base, '--suite', 'endurance', '--load-profile', str(settings_path), '--budget-seconds', '1800'],
                ),
                patch('tools.runners.ci_engine.run', return_value={'passed': True}) as run,
                patch('builtins.print'),
                self.assertRaises(SystemExit) as result,
            ):
                main()
            self.assertEqual(result.exception.code, 0)
            self.assertEqual(run.call_args.args[0].load_settings, settings)
            self.assertEqual(run.call_args.args[0].budget_seconds, 1800)
            for extra in (
                ['--suite', 'smoke', '--load-profile', str(settings_path)],
                ['--suite', 'smoke', '--budget-seconds', '1800'],
                ['--suite', 'endurance', '--budget-seconds', '0'],
                ['--suite', 'endurance', '--load-profile', str(settings_path), '--mixload-profile', str(settings_path)],
                ['--suite', 'endurance', '--load-profile', str(root / 'missing.json')],
            ):
                with (
                    self.subTest(extra=extra),
                    patch('sys.argv', [*base, *extra]),
                    patch('tools.runners.ci_engine.run') as run,
                    patch('sys.stderr'),
                    self.assertRaises(SystemExit) as result,
                ):
                    main()
                self.assertEqual(result.exception.code, 2)
                run.assert_not_called()
            self.assertFalse((root / 'run').exists())

    def test_thread_drift_allowance_is_explicit_endurance_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = ['regression_ci', '--lbctl', 'unused', '--output', str(root / 'run')]
            with (
                patch(
                    'sys.argv',
                    [*base, '--suite', 'endurance', '--thread-drift-allowance', '16'],
                ),
                patch('tools.runners.ci_engine.run', return_value={'passed': True}) as run,
                patch('builtins.print'),
                self.assertRaises(SystemExit) as result,
            ):
                main()
            self.assertEqual(result.exception.code, 0)
            self.assertEqual(run.call_args.args[0].thread_drift_allowance, 16)
            for extra in (
                ['--suite', 'smoke', '--thread-drift-allowance', '16'],
                ['--suite', 'endurance', '--thread-drift-allowance', '-1'],
                ['--suite', 'endurance', '--thread-drift-allowance', 'nan'],
                ['--suite', 'endurance', '--thread-drift-allowance', 'inf'],
            ):
                with (
                    self.subTest(extra=extra),
                    patch('sys.argv', [*base, *extra]),
                    patch('tools.runners.ci_engine.run') as run,
                    patch('sys.stderr'),
                    self.assertRaises(SystemExit) as result,
                ):
                    main()
                self.assertEqual(result.exception.code, 2)
                run.assert_not_called()

    def test_thread_drift_allowance_updates_every_resource_target(self):
        profile, _ = suite_profile('endurance', 'thread-targets')
        apply_thread_drift_allowance(profile, 16)
        for target in ('core', 'runtime', 'box'):
            self.assertEqual(profile['resource_limits']['targets'][target]['threads'], 16)

    def test_local_groups_are_explicit_and_smoke_rejects_them(self):
        profile, _ = suite_profile('daily', 'test-run', ['resources'])
        self.assertEqual(profile['scenario_groups'], ['resources'])
        self.assertIn('auth_revocation', {case['name'] for case in profile['cases']})
        with tempfile.TemporaryDirectory() as directory:
            process = subprocess.run(
                [
                    sys.executable,
                    '-m',
                    'tools.runners.regression_ci',
                    '--suite',
                    'smoke',
                    '--scenario-groups',
                    'resources',
                    '--lbctl',
                    'unused',
                    '--output',
                    str(Path(directory) / 'not-created'),
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(process.returncode, 2)
            self.assertIn('require --suite scenarios or --suite daily', process.stderr)
            self.assertFalse((Path(directory) / 'not-created').exists())

    def test_suite_selection_uses_shared_cases_and_one_daily_budget(self):
        for name in ('smoke', 'scenarios', 'daily', 'endurance'):
            with self.subTest(suite=name):
                profile, path = suite_profile(name, 'test-run')
                profile['observe'] = {
                    'health': {'core': 'http://localhost/healthz'},
                    'pids': {'core': 1, 'runtime': 2, 'box': 3},
                    'box_data_root': '/tmp/test-box',
                }
                validate(profile)
                self.assertTrue(path.exists())
                self.assertEqual(profile['cleanup'], 'always')
                self.assertEqual(profile['performance_mode'], 'observe')
                if name == 'smoke':
                    self.assertEqual(profile['smoke']['group_turns'], 2)
                    self.assertEqual(SUITE_BUDGETS[name], 60)
                elif name in ('scenarios', 'daily'):
                    self.assertEqual(len(profile['cases']), 46)
                    self.assertEqual(profile['coverage_suite'], 'scenarios')
                    self.assertEqual(profile['smoke']['group_turns'], 3)
                else:
                    self.assertEqual([phase['groups'] for phase in profile['phases']], [8, 16])
                    self.assertEqual(
                        sum(phase['duration_seconds'] + phase['cooldown_seconds'] for phase in profile['phases']), 570
                    )
                self.assertEqual('execution' in profile, name == 'daily')
        daily, _ = suite_profile('daily', 'test-run')
        self.assertEqual(daily['execution'], {'total_seconds': 1800, 'drain_seconds': 120, 'cooldown_seconds': 60})
        endurance, _ = suite_profile('endurance', 'test-run')
        self.assertEqual(daily['resource_limits']['warmup_seconds'], 180)
        self.assertEqual(daily['resource_limits']['targets'], endurance['resource_limits']['targets'])
        self.assertEqual(daily['resource_limits']['containers'], endurance['resource_limits']['containers'])

    def test_daily_reuses_boxes_per_pipeline_and_separates_runs(self):
        def keys(name, run_id):
            profile, _ = suite_profile(name, run_id)
            return {
                resource['id']: runner['box-session-id-template']
                for resource in profile['resources']
                if resource['kind'] == 'pipeline'
                for runner in resource['body']['config']['ai']['runner_config'].values()
                if runner.get('box-enabled')
            }

        first, second = keys('daily', 'run-a'), keys('daily', 'run-b')
        self.assertTrue(first)
        self.assertEqual(len(set(first.values())), len(first))
        self.assertFalse(set(first.values()) & set(second.values()))
        self.assertEqual(first, keys('daily', 'run-a'))
        self.assertTrue(all(value == '{launcher_type}_{launcher_id}' for value in keys('scenarios', 'run-a').values()))


def run_report(mode, directory, *options):
    return subprocess.run(
        [sys.executable, '-m', 'tools.runners.regression_report', mode, str(directory), *options],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
    )


class DailySummaryTest(unittest.TestCase):
    def mixed_report(self, root, phases):
        (root / 'gate/suite').mkdir(parents=True, exist_ok=True)
        (root / 'gate/gate.json').write_text(json.dumps({'passed': True, 'mixed': {}}))
        (root / 'gate/mixed.json').write_text(json.dumps({'passed': True}))
        (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True, 'phases': phases}))
        result = run_report('daily', root)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return result.stdout

    def test_mixed_report_separates_unsent_and_outcomes_and_handles_older_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            phase = {
                'name': 'expanded',
                'planned_requests': 20,
                'requests': 10,
                'successful_requests': 7,
                'status': {'ok': 7, 'failed': 2, 'unknown': 1},
                'target_rps': 4,
                'achieved_rps': 1,
                'drain_seconds': 2,
                'http_concurrency': {'peak_in_flight': 9},
                'schedule_lag_p95_seconds': 0.25,
                'delivery_ratio': 0.5,
                'cases': {'chat': {'p95_seconds': 1.25}},
                'health_samples': 3,
            }
            samples = root / 'gate/suite/expanded/resources.jsonl'
            samples.parent.mkdir(parents=True)
            samples.write_text(
                ''.join(
                    json.dumps({'phase': stage, 'elapsed': t, 'targets': {'core': {'cpu_seconds': cpu}}}) + '\n'
                    for stage, t, cpu in [('load', 1, 10), ('load', 5, 17), ('cooldown', 8, 100)]
                )
            )
            report = self.mixed_report(root, [phase, {'name': 'older', 'requests': 5, 'status': {}, 'cases': None}])
            self.assertIn('| Observation | expanded | older |', report)
            self.assertIn('| Sent | 10 | 5 |', report)
            for label, value in {
                'Planned': 20,
                'Unsent': 10,
                'Peak HTTP requests in flight': 9,
                'Schedule lag P95 (s)': '0.25',
                'Successful': 7,
                'Failed': 2,
                'Unknown': 1,
                'Target RPS': '4.00',
                'Successful RPS': '1.00',
                'Drain (s)': '2.00',
                'Sent / planned': '50.00%',
                'chat success P95 (s)': '1.25',
                'Core sample span (s)': '4.00 (legacy)',
                'Avg Core CPU (cores)': '1.75',
                'Est. Core CPU (ms/success)': 1000,
            }.items():
                self.assertIn(f'| {label} | {value} | n/a |', report)

    def test_mixed_cpu_requires_continuous_samples_but_does_not_change_acceptance(self):
        def sample(t, cpu, **changes):
            core = {'pid': 42, 'start_ticks': 100, 'cpu_seconds': cpu, **changes}
            return json.dumps({'phase': 'load', 'elapsed': t, 'targets': {'core': core}})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            samples = root / 'gate/suite/test/resources.jsonl'
            samples.parent.mkdir(parents=True)
            phase = {'name': 'test', 'successful_requests': 2, 'health_samples': 3}
            first, last = sample(0, 10), sample(6, 19)
            for reason, middle in {
                'complete': sample(3, 13),
                'zero successes': sample(3, 13),
                'restart': sample(3, 13, pid=43),
                'PID reuse': sample(3, 13, start_ticks=101),
                'rollback': sample(3, 9),
                'missing CPU': sample(3, None),
                'non-finite CPU': sample(3, float('inf')),
                'untagged': json.dumps({'phase': 'load', 'elapsed': 3, 'targets': {'core': {'cpu_seconds': 13}}}),
                'missing row': None,
                'clock stalled': sample(0, 13),
                'truncated': '{',
            }.items():
                with self.subTest(reason=reason):
                    samples.write_text('\n'.join(row for row in (first, middle, last) if row))
                    summary = {**phase, 'successful_requests': 0} if reason == 'zero successes' else phase
                    report = self.mixed_report(root, [summary])
                    cores = '1.50' if reason in ('complete', 'zero successes') else 'n/a'
                    cost = '4500' if reason == 'complete' else 'n/a'
                    self.assertIn(f'| Avg Core CPU (cores) | {cores} |', report)
                    self.assertIn(f'| Est. Core CPU (ms/success) | {cost} |', report)

    def test_summary_reports_observations_without_hiding_outer_failures(self):
        suite = {
            'passed': True,
            'outcome': 'PASS',
            'errors': [],
            'first_pass_complete': True,
            'cycles': [{'complete': True}],
            'requests': 86,
            'ledger_closeout': {'matched': True},
            'observations': {'successful_requests_per_second': 1.0, 'step_p95_seconds': {'chat': 0.5}},
        }
        for gate, actual_suite, expected in [
            ({'passed': True}, suite, 'Daily regression: PASS'),
            ({'passed': False, 'infrastructure_error': 'teardown failed'}, suite, 'teardown failed'),
            ({'passed': False, 'infrastructure_error': 'published plugin install failed'}, None, 'not confirmed'),
            ({'passed': False, 'timed_out': True}, suite, '1860-second outer process guard'),
            ({'passed': False, 'coverage_errors': ['missing access records']}, suite, 'missing access records'),
            ({'passed': False}, {**suite, 'passed': False, 'outcome': 'INCOMPLETE'}, 'Daily regression: INCOMPLETE'),
            (None, None, 'Missing verdict'),
        ]:
            with self.subTest(gate=gate), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                target = root / '.qa/daily'
                (target / 'plugins').mkdir(parents=True)
                (target / 'plugins/manifest.json').write_text(
                    json.dumps({'plugins': [{'id': 'langbot-team/LocalAgent', 'version': '1.2.3'}]})
                )
                if gate is not None:
                    (target / 'gate/suite').mkdir(parents=True)
                    (target / 'gate/gate.json').write_text(json.dumps(gate))
                    if actual_suite is not None:
                        (target / 'gate/suite/summary.json').write_text(json.dumps(actual_suite))
                result = run_report('daily', target, '--sha', 'core-revision')
                self.assertEqual(result.returncode, 0 if gate and gate.get('passed') else 1)
                text = result.stdout
                self.assertIn(expected, text)
                self.assertIn('langbot-team/LocalAgent@1.2.3', text)
                self.assertIn('not confirmed', text)
                if gate and gate.get('passed'):
                    self.assertIn('Final ledger reconciliation: True', text)
                    self.assertIn('1.000 RPS', text)
                else:
                    self.assertNotIn('Daily regression: PASS', text)

    def test_api_summary_reports_both_modes_and_keeps_failures_visible(self):
        suite = {'passed': True, 'requests': 14, 'status': {'passed': 14}, 'elapsed_seconds': 7.3}
        daily = {'passed': True, 'api_fixed_only': False, 'api_seed': 123}
        cases = [
            (False, daily, suite, 'success', True, 'Daily API contracts: PASS'),
            (
                False,
                {'passed': True, 'api_seed': 123, 'case_order': ['fixed_api_skills', 'shuffled_api_skills']},
                suite,
                'success',
                True,
                'Daily API contracts: PASS',
            ),
            (False, {'passed': True}, suite, 'success', False, 'verdict does not match'),
            (True, {'passed': True, 'api_fixed_only': True}, suite, 'success', True, 'PR API contracts: PASS'),
            (True, daily, suite, 'success', False, 'verdict does not match the requested run mode'),
            (False, daily, suite, 'failure', False, 'API runner step: failure'),
            (False, daily, None, 'success', False, 'Missing verdict'),
            (
                False,
                {'passed': False, 'infrastructure_error': 'plugin installation failed'},
                None,
                'failure',
                False,
                'plugin installation failed',
            ),
            (False, {'passed': False, 'timed_out': True}, suite, 'failure', False, '600-second outer process guard'),
            (
                False,
                {'passed': False, 'resource_errors': ['sampling failed']},
                suite,
                'failure',
                False,
                'sampling failed',
            ),
            (
                False,
                {'passed': False, 'coverage_errors': ['missing evidence']},
                suite,
                'failure',
                False,
                'missing evidence',
            ),
            (
                False,
                {'passed': False},
                {'passed': False, 'errors': ['MCP mode persisted']},
                'failure',
                False,
                'MCP mode persisted',
            ),
            (False, None, None, 'skipped', False, 'Missing verdict'),
        ]
        for fixed_only, gate, actual_suite, outcome, passed, expected in cases:
            with (
                self.subTest(fixed_only=fixed_only, gate=gate, outcome=outcome),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                target = root / '.qa/api/gate/suite'
                target.mkdir(parents=True)
                if gate is not None:
                    (target.parent / 'gate.json').write_text(json.dumps(gate))
                if actual_suite is not None:
                    (target / 'summary.json').write_text(json.dumps(actual_suite))
                result = run_report(
                    'api-fixed' if fixed_only else 'api-daily', target.parent.parent, '--step-outcome', outcome
                )
                self.assertEqual(result.returncode, 0 if passed else 1, result.stderr)
                text = result.stdout
                self.assertIn(expected, text)
                self.assertIn('not reported', text)
                if fixed_only:
                    self.assertNotIn('Shuffle seed', text)
                else:
                    seed = (gate or {}).get('api_seed', 'not reported')
                    self.assertIn(f'Shuffle seed: `{seed}`', text)
                if not passed:
                    self.assertIn('FAIL / incomplete', text)

    def test_manifest_incompleteness_and_interrupted_actions_fail_report(self):
        for manifest, expected in (
            ({}, 'missing'),
            (
                {'completeness': 'incomplete', 'trace_index': {'unindexed_records': 2, 'global_observations': 1}},
                'incomplete',
            ),
            ({'completeness': 'interrupted'}, 'interrupted'),
            (
                {
                    'completeness': 'complete',
                    'actions': {'interrupted': 1},
                    'trace_index': {'unindexed_records': 0, 'global_observations': 3},
                },
                'interrupted action',
            ),
        ):
            with self.subTest(manifest=manifest), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'gate/suite').mkdir(parents=True)
                (root / 'gate/gate.json').write_text(json.dumps({'passed': True}))
                (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True}))
                (root / 'gate/run-manifest.json').write_text(json.dumps(manifest))
                result = run_report('core-smoke', root)
                self.assertEqual(result.returncode, 1)
                self.assertIn('manifest completeness:', result.stdout)
                self.assertIn('unindexed_records:', result.stdout)
                self.assertIn('global_observations:', result.stdout)
                self.assertIn(expected, result.stdout)

    def test_manifest_with_null_nested_fields_fails_without_crashing(self):
        for manifest, expected in (
            ({'completeness': 'complete', 'actions': None}, 'actions` must be an object'),
            ({'completeness': 'complete', 'trace_index': None}, 'trace_index` must be an object'),
            ({'completeness': 'complete', 'actions': []}, 'actions` must be an object'),
        ):
            with self.subTest(manifest=manifest), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'gate/suite').mkdir(parents=True)
                (root / 'gate/gate.json').write_text(json.dumps({'passed': True}))
                (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True}))
                (root / 'gate/run-manifest.json').write_text(json.dumps(manifest))
                result = run_report('core-smoke', root)
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected, result.stdout)

    def test_manifest_failure_blocks_daily_incomplete_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'gate/suite').mkdir(parents=True)
            (root / 'gate/gate.json').write_text(json.dumps({'passed': True}))
            (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': False, 'outcome': 'INCOMPLETE'}))
            (root / 'gate/run-manifest.json').write_text(json.dumps({'completeness': 'interrupted'}))
            result = run_report('daily', root)
            self.assertEqual(result.returncode, 1)
            self.assertIn('Daily regression: FAIL / incomplete', result.stdout)

    def test_report_rejects_a_different_recorded_suite(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'gate/suite').mkdir(parents=True)
            (root / 'gate/gate.json').write_text(json.dumps({'passed': True, 'api_fixed_only': True}))
            (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True}))
            for mode in ('daily', 'core-smoke'):
                with self.subTest(mode=mode):
                    result = run_report(mode, root)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn('does not match report mode', result.stdout)

    def test_old_core_smoke_is_not_a_legacy_daily_run(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'gate/suite').mkdir(parents=True)
            (root / 'gate/gate.json').write_text(json.dumps({'passed': True, 'budget_seconds': 300}))
            (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True}))
            result = run_report('daily', root)
            self.assertEqual(result.returncode, 1)
            self.assertIn('Recorded execution budget 300s', result.stdout)

    def test_core_summary_records_preparation_failure_and_selected_plugins(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / '.qa/core-smoke'
            (target / 'plugins').mkdir(parents=True)
            (target / 'gate').mkdir()
            (target / 'plugins/manifest.json').write_text(
                json.dumps({'plugins': [{'id': 'langbot-team/LocalAgent', 'version': '1.2.3'}]})
            )
            (target / 'gate/gate.json').write_text(
                json.dumps({'passed': False, 'infrastructure_error': 'incompatible'})
            )
            result = run_report('core-smoke', target)
            self.assertEqual(result.returncode, 1)
            text = result.stdout
            self.assertIn('Core smoke: FAIL', text)
            self.assertIn('Preparation or teardown failed', text)
            self.assertIn('langbot-team/LocalAgent@1.2.3', text)
            self.assertIn('not confirmed', text)


class MixedScheduleTest(unittest.TestCase):
    def test_nightly_pressure_keeps_baselines_then_revisits_the_same_groups(self):
        original, _ = suite_profile('endurance', 'original')
        settings = json.loads((ROOT / 'tools/profiles/nightly-pressure.json').read_text())
        profile, _ = suite_profile('endurance', 'nightly', load_settings=settings)
        self.assertEqual(profile['performance_mode'], 'observe')
        self.assertEqual(profile['resource_limits'], original['resource_limits'])
        self.assertEqual(profile['phases'][:2], original['phases'])
        baseline, expanded, pressure, recovery = profile['phases']
        for key in ('rps', 'duration_seconds', 'workers', 'groups'):
            self.assertGreater(pressure[key], expanded[key])
            self.assertEqual(recovery[key], baseline[key])
        # Retired Box groups need the idle TTL, a reaper cycle and cleanup before the quiet window.
        idle = pressure['cooldown_seconds'] + recovery['duration_seconds'] + recovery['cooldown_seconds']
        self.assertGreaterEqual(idle, 300 + 30 + 30 + 30)
        self.assertEqual(sum(p['duration_seconds'] + p['cooldown_seconds'] for p in profile['phases']), 1860)
        self.assertEqual(sum(p['rps'] * p['duration_seconds'] for p in profile['phases']), 7320)

    def test_scheduled_mixed_runs_use_the_same_extended_profile_on_both_databases(self):
        workflow = self.workflow()
        self.assertIs(workflow[True]['workflow_dispatch']['inputs']['extended_load']['default'], False)
        for name in ('endurance', 'postgres-endurance'):
            job = workflow['jobs'][name]
            step = next(s for s in job['steps'] if s.get('id') == 'execute')
            lane = 'daily' if name == 'endurance' else 'daily-pg'
            paths = [s.get('with', {}).get('path', '') for s in job['steps'] if 'upload-artifact' in s.get('uses', '')]
            self.assertIn(f'.qa/{lane}/mixed/run/gate/suite/*/box-rss.jsonl', '\n'.join(paths))
            self.assertEqual(
                step['env']['EXTENDED_LOAD'], "${{ github.event_name == 'schedule' || inputs.extended_load }}"
            )
            self.assertGreater(job['timeout-minutes'] * 60, 2400 + SUITE_BUDGETS['scenarios'] * 2)
            for extended in ('true', 'false'):
                with self.subTest(job=name, extended=extended), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    script = 'uv() { echo "${LANGBOT_QA_BOX_RSS_SHADOW:-off} $@" >> calls; }\n' + step['run']
                    env = dict(os.environ, WORKLOAD='all', EXTENDED_LOAD=extended)
                    subprocess.run(['bash', '-ec', script], cwd=root, env=env, check=True)
                    calls = [line.split() for line in (root / 'calls').read_text().splitlines()]
                    self.assertIn('endurance', calls[0])
                    self.assertEqual(len(calls), 3 if name == 'endurance' else 2)
                    for call in calls:
                        selected = 'endurance' in call and extended == 'true'
                        self.assertEqual(call[0], extended if 'endurance' in call else 'off')
                        self.assertEqual('--load-profile' in call, selected)
                        self.assertEqual('--budget-seconds' in call, selected)
                        if selected:
                            self.assertEqual(
                                call[call.index('--load-profile') + 1], 'tools/profiles/nightly-pressure.json'
                            )
                            self.assertEqual(call[call.index('--budget-seconds') + 1], '2400')

    def workflow(self):
        path = Path(__file__).resolve().parents[2] / '.github/workflows/daily-endurance.yml'
        return yaml.safe_load(path.read_text())

    def commands(self):
        steps = self.workflow()['jobs']['endurance']['steps']
        return {step.get('name'): step.get('run') for step in steps}

    def test_daily_schedule_and_dispatch_run_three_isolated_lanes_without_collision(self):
        workflow = self.workflow()
        inputs = workflow[True]['workflow_dispatch']['inputs']
        workload_input = inputs['workload']
        self.assertEqual(workload_input['default'], 'all')
        self.assertEqual(workload_input['options'], ['all', 'both', 'mixed', 'contracts', 'faults'])
        self.assertEqual(inputs['scenario_groups']['default'], 'resources lifecycle plugins')
        self.assertNotIn('faults', inputs['scenario_groups']['default'].split())
        job_env = workflow['jobs']['endurance']['env']
        self.assertEqual(job_env['WORKLOAD'], "${{ github.event_name == 'schedule' && 'all' || inputs.workload }}")
        self.assertEqual(
            job_env['SCENARIO_GROUPS'],
            "${{ github.event_name == 'schedule' && 'resources lifecycle plugins' || inputs.scenario_groups }}",
        )

        command = self.commands()['Run daily mixed load, contracts, and fault drills']
        for event, requested, expected_lanes in [
            ('schedule', 'all', ['mixed', 'contracts', 'faults']),
            ('workflow_dispatch', 'all', ['mixed', 'contracts', 'faults']),
            ('workflow_dispatch', 'both', ['mixed', 'contracts', 'faults']),
            ('workflow_dispatch', 'mixed', ['mixed']),
            ('workflow_dispatch', 'contracts', ['contracts']),
            ('workflow_dispatch', 'faults', ['faults']),
        ]:
            with self.subTest(event=event, requested=requested), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                bindir = root / 'bin'
                bindir.mkdir()
                uv_stub = bindir / 'uv'
                uv_stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CALLS"\n')
                uv_stub.chmod(0o700)
                subprocess.run(
                    ['bash', '-e', '-c', command],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    env={
                        **os.environ,
                        'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                        'GITHUB_EVENT_NAME': event,
                        'WORKLOAD': requested,
                        'TEST_CALLS': str(root / 'calls.txt'),
                        'LBCTL_BIN': '/usr/local/bin/lbctl',
                        'SCENARIO_GROUPS': 'resources lifecycle plugins',
                        'EXTRA_PLUGINS': 'misc/EssentialCommands misc/FAQManager',
                        'RESTART_SERVICES': 'true',
                    },
                )
                calls = [line.split() for line in (root / 'calls.txt').read_text().splitlines()]
                self.assertEqual(len(calls), len(expected_lanes))
                outputs = [args[args.index('--output') + 1] for args in calls]
                self.assertEqual(len(set(outputs)), len(outputs))
                self.assertEqual(outputs, [f'.qa/daily/{lane}/run' for lane in expected_lanes])
                self.assertEqual((root / '.qa/daily-workload.txt').read_text().strip(), requested)
                calls_by_lane = dict(zip(expected_lanes, calls))
                if 'mixed' in calls_by_lane:
                    mixed_call = calls_by_lane['mixed']
                    self.assertEqual(mixed_call[mixed_call.index('--suite') + 1], 'endurance')
                    self.assertNotIn('--scenario-groups', mixed_call)
                    self.assertNotIn('--restart-services', mixed_call)
                    self.assertEqual((root / '.qa/daily/mixed/daily-workload.txt').read_text().strip(), 'mixed')
                    self.assertEqual((root / '.qa/daily/mixed/step-outcome.txt').read_text().strip(), 'success')
                if 'contracts' in calls_by_lane:
                    contracts_call = calls_by_lane['contracts']
                    self.assertEqual(contracts_call[contracts_call.index('--suite') + 1], 'scenarios')
                    self.assertIn('--scenario-groups', contracts_call)
                    self.assertNotIn('faults', contracts_call)
                    self.assertNotIn('--restart-services', contracts_call)
                    self.assertIn('--extra-plugins', contracts_call)
                    self.assertEqual((root / '.qa/daily/contracts/daily-workload.txt').read_text().strip(), 'contracts')
                    self.assertEqual((root / '.qa/daily/contracts/step-outcome.txt').read_text().strip(), 'success')
                if 'faults' in calls_by_lane:
                    faults_call = calls_by_lane['faults']
                    self.assertEqual(faults_call[faults_call.index('--suite') + 1], 'scenarios')
                    self.assertEqual(
                        faults_call[
                            faults_call.index('--scenario-groups') + 1 : faults_call.index('--restart-services')
                        ],
                        ['faults'],
                    )
                    self.assertIn('--restart-services', faults_call)
                    self.assertNotIn('--extra-plugins', faults_call)
                    self.assertEqual((root / '.qa/daily/faults/daily-workload.txt').read_text().strip(), 'faults')
                    self.assertEqual((root / '.qa/daily/faults/step-outcome.txt').read_text().strip(), 'success')

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            uv_stub = bindir / 'uv'
            uv_stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CALLS"\n')
            uv_stub.chmod(0o700)
            rejected = subprocess.run(
                ['bash', '-e', '-c', command],
                cwd=root,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                    'WORKLOAD': 'contracts',
                    'TEST_CALLS': str(root / 'calls.txt'),
                    'LBCTL_BIN': '/usr/local/bin/lbctl',
                    'SCENARIO_GROUPS': 'faults resources',
                    'EXTRA_PLUGINS': 'misc/EssentialCommands',
                    'RESTART_SERVICES': 'true',
                },
            )
            self.assertEqual(rejected.returncode, 2)
            self.assertIn('contracts lane excludes faults', rejected.stderr)
            self.assertFalse((root / 'calls.txt').exists())

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            uv_stub = bindir / 'uv'
            uv_stub.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CALLS"\ncase "$*" in *endurance*) exit 1 ;; esac\n'
            )
            uv_stub.chmod(0o700)
            result = subprocess.run(
                ['bash', '-e', '-c', command],
                cwd=root,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                    'WORKLOAD': 'all',
                    'TEST_CALLS': str(root / 'calls.txt'),
                    'LBCTL_BIN': '/usr/local/bin/lbctl',
                    'SCENARIO_GROUPS': 'resources lifecycle plugins',
                    'EXTRA_PLUGINS': 'misc/EssentialCommands misc/FAQManager',
                    'RESTART_SERVICES': 'true',
                },
            )
            self.assertEqual(result.returncode, 1)
            calls = (root / 'calls.txt').read_text().splitlines()
            self.assertEqual(len(calls), 3)
            self.assertEqual((root / '.qa/daily/mixed/step-outcome.txt').read_text().strip(), 'failure')
            self.assertEqual((root / '.qa/daily/contracts/step-outcome.txt').read_text().strip(), 'success')
            self.assertEqual((root / '.qa/daily/faults/step-outcome.txt').read_text().strip(), 'success')

    def test_daily_coverage_dashboard_publishes_p0_p1_p2_progress_and_rejects_missing_lane(self):
        repo_root = Path(__file__).resolve().parents[2]
        command = self.commands()['Publish blackbox contract coverage dashboard']
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            python_link = bindir / 'python'
            python_link.symlink_to(sys.executable)

            mixed_suite = root / '.qa/daily/mixed/run/gate/suite'
            (mixed_suite / 'steady').mkdir(parents=True)
            (mixed_suite / 'profile.json').write_text(
                json.dumps({'coverage_suite': 'endurance', 'phases': [{'name': 'steady'}], 'cases': [{'name': 'chat'}]})
            )
            (mixed_suite / 'steady/requests.jsonl').write_text(
                json.dumps({'case': 'chat', 'status': 'passed', 'turn': 2, 'assertions': {'response': 'passed'}}) + '\n'
            )
            (root / '.qa/daily/mixed/run/core.log').write_text(
                '[2026-11-28 00:00:00+00:00] INFO  [CORE.HTTP] access (logging.py:1) [1][t][ws=w][y] '
                '127.0.0.1:1 GET /api/v1/plugins 1.1 200 1 1\n'
            )

            contracts_suite = root / '.qa/daily/contracts/run/gate/suite'
            contracts_suite.mkdir(parents=True)
            (contracts_suite / 'profile.json').write_text(
                json.dumps({'coverage_suite': 'scenarios', 'smoke': {}, 'cases': [{'name': 'identity'}]})
            )
            (contracts_suite / 'cases.json').write_text(
                json.dumps([{'case': 'identity', 'status': 'passed', 'assertions': {'response': 'passed'}}])
            )
            (root / '.qa/daily/contracts/run/core.log').write_text(
                '[2026-11-28 00:00:00+00:00] INFO  [CORE.HTTP] access (logging.py:1) [1][t][ws=w][y] '
                '127.0.0.1:1 GET /api/v1/plugins 1.1 200 1 1\n'
            )

            faults_suite = root / '.qa/daily/faults/run/gate/suite'
            faults_suite.mkdir(parents=True)
            (faults_suite / 'profile.json').write_text(
                json.dumps({'coverage_suite': 'scenarios', 'smoke': {}, 'cases': [{'name': 'tools.path_escape'}]})
            )
            (faults_suite / 'cases.json').write_text(
                json.dumps(
                    [
                        {
                            'case': 'tools.path_escape',
                            'status': 'passed',
                            'assertions': {
                                'run_status': 'passed',
                                'path_rejected': 'passed',
                                'no_file_content': 'passed',
                            },
                        }
                    ]
                )
            )
            restart_checks = root / '.qa/daily/faults/run/restart-checks'
            restart_checks.mkdir(parents=True)
            (restart_checks / 'profile.json').write_text(
                json.dumps(
                    {
                        'coverage_suite': 'scenarios',
                        'smoke': {},
                        'cases': [{'name': 'runtime_restart_recovery'}],
                    }
                )
            )
            (restart_checks / 'cases.json').write_text(
                json.dumps(
                    [
                        {
                            'case': 'runtime_restart_recovery',
                            'status': 'passed',
                            'assertions': {
                                'process_replaced': 'passed',
                                'no_false_success': 'passed',
                                'interrupted_terminal': 'passed',
                                'response_after_restart': 'passed',
                            },
                        }
                    ]
                )
            )
            (root / '.qa/daily/faults/run/core.log').write_text(
                '[2026-11-28 00:00:00+00:00] INFO  [CORE.HTTP] access (logging.py:1) [1][t][ws=w][y] '
                '127.0.0.1:1 GET /api/v1/plugins 1.1 200 1 1\n'
            )

            summary = root / 'summary.md'
            env = {
                **os.environ,
                'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                'PYTHONPATH': str(repo_root),
                'WORKLOAD': 'all',
                'GITHUB_STEP_SUMMARY': str(summary),
            }
            result = subprocess.run(['bash', '-e', '-c', command], cwd=root, capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            summary_text = summary.read_text()
            self.assertIn('## Blackbox progress by priority', summary_text)
            self.assertIn('| P0 |', summary_text)
            self.assertIn('| P1 |', summary_text)
            self.assertIn('| P2 |', summary_text)
            coverage = json.loads((root / '.qa/daily/coverage/coverage.json').read_text())
            contracts_by_id = {item['id']: item['status'] for item in coverage['contracts']}
            self.assertEqual(contracts_by_id.get('runtime.restart_recovery'), 'passed')
            self.assertEqual(contracts_by_id.get('tools.path_escape'), 'passed')

            (faults_suite / 'profile.json').unlink()
            missing_result = subprocess.run(
                ['bash', '-e', '-c', command],
                cwd=root,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(missing_result.returncode, 1)
            self.assertIn('Missing suite coverage evidence for lane(s): faults', missing_result.stderr)

    def test_mixed_summary_requires_its_independent_execution_evidence(self):
        for mixed in (None, {'passed': False, 'outcome': 'INCOMPLETE'}, {'passed': True, 'outcome': 'PASS'}):
            with self.subTest(mixed=mixed), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                target = root / '.qa/daily/gate/suite'
                target.mkdir(parents=True)
                (root / '.qa/daily-workload.txt').write_text('mixed\n')
                (target / 'summary.json').write_text(json.dumps({'passed': True, 'phases': []}))
                (target.parent / 'gate.json').write_text(json.dumps({'passed': True}))
                if mixed is not None:
                    (target.parent / 'mixed.json').write_text(json.dumps(mixed))
                result = run_report('daily', target.parent.parent)
                passed = bool(mixed and mixed['passed'])
                self.assertEqual(result.returncode, 0 if passed else 1)
                self.assertEqual('Daily regression: PASS' in result.stdout, passed)

    def test_mixed_timeout_report_uses_the_recorded_execution_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'gate/suite').mkdir(parents=True)
            (root / 'gate/suite/profile.json').write_text(json.dumps({'coverage_suite': 'endurance'}))
            (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': False}))
            (root / 'gate/gate.json').write_text(
                json.dumps({'passed': False, 'timed_out': True, 'budget_seconds': 1200.0})
            )
            (root / 'gate/mixed.json').write_text(json.dumps({'passed': True}))
            report = run_report('daily', root)
            self.assertEqual(report.returncode, 1)
            self.assertIn('Configured execution guard: 1200 seconds', report.stdout)
            self.assertIn('1200-second outer process guard', report.stdout)

    def test_workload_marker_cannot_hide_missing_mixed_evidence(self):
        for marker in ('contracts', 'faults'):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as folder:
                root = Path(folder) / 'daily'
                (root / 'gate/suite').mkdir(parents=True)
                (root.parent / 'daily-workload.txt').write_text(marker + '\n')
                (root / 'gate/gate.json').write_text(json.dumps({'passed': True, 'mixed': {'passed': True}}))
                (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True}))
                result = run_report('daily', root)
                self.assertEqual(result.returncode, 1)
                self.assertIn("conflicts with recorded 'mixed' run", result.stdout)

    def test_faults_workload_marker_reports_fault_lane_and_300s_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'faults' / 'run'
            (root / 'gate/suite').mkdir(parents=True)
            (root.parent / 'daily-workload.txt').write_text('faults\n')
            (root / 'gate/suite/profile.json').write_text(json.dumps({'coverage_suite': 'scenarios'}))
            (root / 'gate/gate.json').write_text(
                json.dumps({'passed': True, 'scenario_groups': ['faults'], 'budget_seconds': 300})
            )
            (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True}))
            result = run_report('daily', root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('Daily regression: PASS', result.stdout)
            self.assertIn('Workload: `faults`. Configured execution guard: 300 seconds.', result.stdout)

    def test_required_daily_jobs_fail_for_cancel_skip_missing_and_failure(self):
        path = Path(__file__).resolve().parents[2] / '.github/workflows/daily-endurance.yml'
        jobs = yaml.safe_load(path.read_text())['jobs']
        verdict = jobs['verdict']
        self.assertEqual(set(verdict['needs']), jobs.keys() - {'verdict'})
        daily = dict.fromkeys(verdict['needs'], 'success')
        manual = {**daily, 'dify-cloud': 'skipped', 'real-clock-soak': 'skipped'}
        persistence = jobs['persistence-runtime']
        self.assertEqual(persistence['uses'], './.github/workflows/persistence-acceptance.yml')
        self.assertEqual(persistence['if'], "inputs.validation_scope != 'opensandbox_only'")
        matrix = {name for name, job in jobs.items() if "inputs.validation_scope == 'full'" in job.get('if', '')}
        workload_only = {**manual, **dict.fromkeys(matrix, 'skipped')}
        commands = [
            (True, True, daily, 0),
            (True, False, manual, 0),
            (True, True, {**manual, 'dify-cloud': 'success'}, 0, False, False),
            (True, False, {**manual, 'real-clock-soak': 'success'}, 0, False, True),
            *[
                (True, True, {**daily, job: status}, 1)
                for job in ('user-journeys', 'agent-team', 'real-clock-soak')
                for status in ('failure', 'skipped', 'cancelled')
            ],
            (True, True, {**daily, 'real-clock-soak': 'success'}, 1, False, False),
            (False, False, workload_only, 0),
            (False, False, {**workload_only, 'persistence-runtime': 'skipped'}, 1),
            (False, False, {**workload_only, 'external-runners-protocol': 'skipped'}, 1),
            (False, False, {**workload_only, 'fuzz-contracts': 'failure'}, 1),
            (False, False, {**workload_only, 'postgres-endurance': 'skipped'}, 1),
            (False, False, {**workload_only, 'postgres-endurance': 'failure'}, 1),
            (True, True, {**daily, 'remote-runner-files': 'skipped'}, 1),
            (True, True, {**daily, 'workflow-stack': 'failure'}, 1),
            (True, True, {name: state for name, state in daily.items() if name != 'migrations'}, 1),
            *[(True, True, {**daily, 'migrations': state}, 1) for state in ('failure', 'skipped', 'cancelled')],
        ]
        isolated = {**dict.fromkeys(daily, 'skipped'), 'opensandbox': 'success'}
        commands += [
            (False, False, isolated, 0, True),
            (False, False, {**isolated, 'opensandbox': 'skipped'}, 1, True),
            (False, False, {**isolated, 'postgres-endurance': 'success'}, 1, True),
            (True, False, {**manual, 'opensandbox': 'failure'}, 1, False),
        ]
        for full, dify, results, expected, *isolated_mode in commands:
            with self.subTest(full=full, dify=dify, migrations=results.get('migrations')):
                with tempfile.TemporaryDirectory() as folder:
                    summary = Path(folder) / 'summary.md'
                    result = subprocess.run(
                        ['bash', '-e', '-c', verdict['steps'][0]['run']],
                        capture_output=True,
                        env={
                            **os.environ,
                            'PATH': str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'],
                            'FULL_MATRIX': str(full).lower(),
                            'OSB_ONLY': str(bool(isolated_mode and isolated_mode[0])).lower(),
                            'LONG_SOAK': str(isolated_mode[1] if len(isolated_mode) > 1 else dify).lower(),
                            'LIVE_DIFY': str(dify).lower(),
                            'JOB_RESULTS': json.dumps({name: {'result': value} for name, value in results.items()}),
                            'GITHUB_STEP_SUMMARY': str(summary),
                            'GITHUB_SHA': 'candidate',
                        },
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertIn('migrations', summary.read_text())

    def test_state_isolation_workloads_report_matching_budgets_and_reject_conflicts(self):
        for suite_name, expected_budget in (
            ('state', 300),
            ('isolation', 300),
            ('cli', 180),
            ('plugin-lifecycle', 600),
            ('fuzz', 600),
        ):
            with self.subTest(suite=suite_name), tempfile.TemporaryDirectory() as folder:
                self.assertEqual(SUITE_BUDGETS[suite_name], expected_budget)
                root = Path(folder) / suite_name / 'run'
                (root / 'gate/suite').mkdir(parents=True)
                (root.parent / 'daily-workload.txt').write_text(suite_name + '\n')
                (root / 'gate/suite/profile.json').write_text(json.dumps({'coverage_suite': suite_name}))
                (root / 'gate/gate.json').write_text(json.dumps({'passed': True, 'budget_seconds': expected_budget}))
                (root / 'gate/suite/summary.json').write_text(json.dumps({'passed': True}))
                result = run_report('daily', root)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('Daily regression: PASS', result.stdout)
                self.assertIn(
                    f'Workload: `{suite_name}`. Configured execution guard: {expected_budget} seconds.',
                    result.stdout,
                )

                wrong = 'cli' if suite_name != 'cli' else 'state'
                (root.parent / 'daily-workload.txt').write_text(wrong + '\n')
                conflict = run_report('daily', root)
                self.assertEqual(conflict.returncode, 1)
                self.assertIn(f"conflicts with recorded '{suite_name}' run", conflict.stdout)

    def test_state_isolation_job_isolates_outputs_allowlists_and_excludes_pr_ci(self):
        repo_root = Path(__file__).resolve().parents[2]
        workflow = self.workflow()
        self.assertEqual(set(workflow[True].keys()), {'schedule', 'workflow_dispatch'})
        for pr_workflow in ('.github/workflows/run-tests.yml', '.github/workflows/core-smoke.yml'):
            text = (repo_root / pr_workflow).read_text(encoding='utf-8')
            for suite_name in ('state', 'isolation', 'cli', 'plugin-lifecycle', 'fuzz'):
                self.assertNotIn(f'--suite {suite_name}', text)

        jobs = workflow['jobs']
        job = jobs['state-isolation-contracts']
        self.assertNotIn('needs', job)
        self.assertEqual(job['env']['SPACE__DISABLE_TELEMETRY'], 'true')
        steps = {step.get('name'): step for step in job['steps']}
        upload = steps['Preserve state, isolation, CLI, and plugin-lifecycle evidence']
        self.assertEqual(upload['with']['name'], 'daily-state-isolation-${{ github.run_id }}-${{ github.run_attempt }}')

        execute_cmd = steps['Run daily state, isolation, CLI, and plugin-lifecycle suites']['run']
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            uv_stub = bindir / 'uv'
            uv_stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CALLS"\n')
            uv_stub.chmod(0o700)
            subprocess.run(
                ['bash', '-e', '-c', execute_cmd],
                cwd=root,
                check=True,
                capture_output=True,
                env={
                    **os.environ,
                    'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                    'TEST_CALLS': str(root / 'calls.txt'),
                    'LBCTL_BIN': '/usr/local/bin/lbctl',
                },
            )
            calls = [line.split() for line in (root / 'calls.txt').read_text().splitlines()]
            expected_suites = ['state', 'isolation', 'cli', 'plugin-lifecycle']
            self.assertEqual(len(calls), len(expected_suites))
            self.assertEqual([args[args.index('--suite') + 1] for args in calls], expected_suites)
            outputs = [args[args.index('--output') + 1] for args in calls]
            self.assertEqual(len(set(outputs)), len(expected_suites))
            self.assertEqual(outputs, [f'.qa/daily-state-isolation/{name}/run' for name in expected_suites])
            for args in calls:
                self.assertIn('--collect-coverage', args)
                self.assertNotIn('--scenario-groups', args)
                self.assertNotIn('--restart-services', args)
            for name in expected_suites:
                self.assertEqual(
                    (root / f'.qa/daily-state-isolation/{name}/daily-workload.txt').read_text().strip(), name
                )
                self.assertEqual(
                    (root / f'.qa/daily-state-isolation/{name}/step-outcome.txt').read_text().strip(), 'success'
                )

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            uv_stub = bindir / 'uv'
            uv_stub.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CALLS"\ncase "$*" in *"--suite state"*) exit 1 ;; esac\n'
            )
            uv_stub.chmod(0o700)
            failed = subprocess.run(
                ['bash', '-e', '-c', execute_cmd],
                cwd=root,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                    'TEST_CALLS': str(root / 'calls.txt'),
                    'LBCTL_BIN': '/usr/local/bin/lbctl',
                },
            )
            self.assertEqual(failed.returncode, 1)
            self.assertEqual(len((root / 'calls.txt').read_text().splitlines()), len(expected_suites))
            self.assertEqual((root / '.qa/daily-state-isolation/state/step-outcome.txt').read_text().strip(), 'failure')
            for name in ('isolation', 'cli', 'plugin-lifecycle'):
                self.assertEqual(
                    (root / f'.qa/daily-state-isolation/{name}/step-outcome.txt').read_text().strip(), 'success'
                )

        scan_step = steps['Scan service logs']
        self.assertFalse(scan_step.get('continue-on-error', False))
        self.assertIn('tools/log_scan_allowlist.yaml', scan_step['run'])
        self.assertIn('tools/log_scan_fault_allowlist.yaml', scan_step['run'])

        info_line = (
            '[2026-11-29 00:00:00.000000+00:00] INFO  [CORE.HTTP] access (logging.py:89) '
            '[1][MainThread/Task-1][ws=test][Y-abc] 127.0.0.1:1 GET /api/v1/plugins 1.1 200 10 1'
        )
        restart_disconnect_line = (
            '[2026-11-29 00:00:01.000000+00:00] ERROR [CORE.API] handler_error (group.py:340) '
            '[1][MainThread/Task-2][ws=test][Y-abc] Unhandled HTTP error '
            'request_id=503ee655-c098-49e6-8f98-11106cff29ea method=GET path=/api/v1/plugins '
            'langbot.pkg.plugin.errors.PluginRuntimeNotConnectedError: Plugin runtime is not connected'
        )
        unallowlisted_error = (
            '[2026-11-29 00:00:02.000000+00:00] ERROR [CORE.APP] boom (app.py:1) '
            '[1][MainThread/Task-3][ws=test][Y-abc] Unexpected unallowlisted failure'
        )

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            uv_wrapper = bindir / 'uv'
            uv_wrapper.write_text(
                f'#!/bin/sh\nif [ "$1" = "run" ] && [ "$2" = "--no-sync" ] && [ "$3" = "python" ]; then\n'
                f'  shift 3\n  exec "{sys.executable}" "$@"\nfi\nexit 2\n',
                encoding='utf-8',
            )
            uv_wrapper.chmod(0o700)
            (root / 'tools').symlink_to(repo_root / 'tools')
            for suite_name in expected_suites:
                run_dir = root / '.qa/daily-state-isolation' / suite_name / 'run'
                run_dir.mkdir(parents=True)
                for log_name in ('core.log', 'runtime.log', 'box.log'):
                    (run_dir / log_name).write_text(info_line + '\n', encoding='utf-8')
            (root / '.qa/daily-state-isolation/state/run/core.log').write_text(
                info_line + '\n' + restart_disconnect_line + '\n', encoding='utf-8'
            )
            summary = root / 'summary.md'
            env = {
                **os.environ,
                'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                'PYTHONPATH': str(repo_root),
                'GITHUB_STEP_SUMMARY': str(summary),
            }
            ok_proc = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)

            for strict_suite in ('isolation', 'cli', 'plugin-lifecycle'):
                with self.subTest(strict_suite=strict_suite):
                    log_path = root / '.qa/daily-state-isolation' / strict_suite / 'run/core.log'
                    log_path.write_text(info_line + '\n' + restart_disconnect_line + '\n', encoding='utf-8')
                    fail_proc = subprocess.run(
                        ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
                    )
                    self.assertEqual(fail_proc.returncode, 1)
                    log_path.write_text(info_line + '\n', encoding='utf-8')

            (root / '.qa/daily-state-isolation/state/run/core.log').write_text(
                info_line + '\n' + unallowlisted_error + '\n', encoding='utf-8'
            )
            state_fail = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(state_fail.returncode, 1)

    def test_unified_daily_coverage_job_covers_all_48_p0_contracts_and_fails_closed(self):
        repo_root = Path(__file__).resolve().parents[2]
        jobs = self.workflow()['jobs']
        coverage_job = jobs['coverage']
        self.assertEqual(
            coverage_job['needs'],
            [
                'endurance',
                'api-contracts',
                'state-isolation-contracts',
                'fuzz-contracts',
                'postgres-endurance',
                'opensandbox',
            ],
        )
        steps = {step.get('name'): step for step in coverage_job['steps']}
        self.assertEqual(
            steps['Download daily endurance artifacts']['with']['name'],
            'daily-${{ github.run_id }}-${{ github.run_attempt }}',
        )
        self.assertEqual(
            steps['Download daily API artifacts']['with']['name'],
            'daily-api-${{ github.run_id }}-${{ github.run_attempt }}',
        )
        self.assertEqual(
            steps['Download daily state and isolation artifacts']['with']['name'],
            'daily-state-isolation-${{ github.run_id }}-${{ github.run_attempt }}',
        )
        self.assertEqual(
            steps['Download daily fuzz artifacts']['with'],
            {'name': 'daily-fuzz-${{ github.run_id }}-${{ github.run_attempt }}', 'path': '.qa/artifacts/fuzz'},
        )
        self.assertEqual(
            steps['Download daily PostgreSQL artifacts']['with']['name'],
            'daily-pg-${{ github.run_id }}-${{ github.run_attempt }}',
        )
        self.assertEqual(
            steps['Preserve unified blackbox coverage dashboard']['with']['name'],
            'daily-coverage-${{ github.run_id }}-${{ github.run_attempt }}',
        )

        catalog = load_catalog()
        bindings_map = {}
        for contract in catalog['contracts']:
            for binding in contract['bindings']:
                bindings_map.setdefault((binding['profile'], binding['case']), []).append((contract['id'], binding))

        def make_rows(csuite, cases):
            rows = []
            for case_name in cases:
                entries = bindings_map.get((csuite, case_name), [])
                combos = set()
                all_checks = {}
                contract_ids = set()
                for cid, binding in entries:
                    contract_ids.add(cid)
                    for chk in binding['checks']:
                        all_checks[chk] = 'passed'
                    combos.add((binding.get('group_index'), binding.get('turn', binding.get('min_turn', 0))))
                if not combos:
                    combos.add((None, 0))
                if csuite == 'api':
                    rows.append(
                        {
                            'case': case_name,
                            'status': 'passed',
                            'assertions': all_checks,
                            'contract_ids': sorted(contract_ids),
                        }
                    )
                else:
                    for gi, turn in sorted(combos, key=lambda x: (-1 if x[0] is None else x[0], x[1])):
                        row = {'case': case_name, 'status': 'passed', 'assertions': dict(all_checks)}
                        if gi is not None:
                            row['group_index'] = gi
                        if turn:
                            row['turn'] = turn
                        rows.append(row)
            return rows

        access_line = (
            '[2026-11-29 00:00:00+00:00] INFO  [CORE.HTTP] access (logging.py:1) [1][t][ws=w][y] '
            '127.0.0.1:1 GET /api/v1/plugins 1.1 200 1 1\n'
        )
        aggregate_cmd = steps['Aggregate unified daily blackbox coverage dashboard']['run']

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            (bindir / 'python').symlink_to(sys.executable)

            # Run the real aggregation entrypoints against the same tiny source tree as the coverage inputs.
            shutil.copytree(repo_root / 'tools', root / 'tools', ignore=shutil.ignore_patterns('__pycache__', 'tests'))
            (root / 'scripts/gates').mkdir(parents=True)
            (root / 'scripts/gates/module_graph.json').write_text('{"modules": {}}')
            (root / 'scripts/gates/storage_boundaries_readiness.json').write_text('{}')
            source = root / 'src/langbot/a.py'
            source.parent.mkdir(parents=True)
            source.write_text('value = 1\n')

            suite_specs = [
                (root / '.qa/artifacts/daily/daily/mixed/run', 'endurance', (), 'sqlite'),
                (
                    root / '.qa/artifacts/daily/daily/contracts/run',
                    'scenarios',
                    ['resources', 'lifecycle', 'plugins'],
                    'sqlite',
                ),
                (root / '.qa/artifacts/daily/daily/faults/run', 'scenarios', ['faults'], 'sqlite'),
                (root / '.qa/artifacts/api', 'api', (), 'sqlite'),
                (root / '.qa/artifacts/state-isolation/state/run', 'state', (), 'sqlite'),
                (root / '.qa/artifacts/state-isolation/isolation/run', 'isolation', (), 'sqlite'),
                (root / '.qa/artifacts/state-isolation/.qa/daily-state-isolation/cli/run', 'cli', (), 'sqlite'),
                (root / '.qa/artifacts/fuzz/run', 'fuzz', (), 'sqlite'),
                (root / '.qa/artifacts/state-isolation/plugin-lifecycle/run', 'plugin-lifecycle', (), 'sqlite'),
                (root / '.qa/artifacts/pg/mixed/run', 'endurance', (), 'postgresql'),
                (root / '.qa/artifacts/pg/state/run', 'state', (), 'postgresql'),
            ]
            for run_root, sname, groups, backend in suite_specs:
                prof, _ = suite_profile(sname, 'test-run', groups=groups, api_seed=1, api_fixed_only=False)
                prof['database_backend'] = backend
                if backend == 'postgresql':
                    prof['vars']['core_db_url'] = '[REDACTED]'
                suite_dir = run_root / 'gate/suite'
                suite_dir.mkdir(parents=True)
                (suite_dir / 'profile.json').write_text(json.dumps(prof))
                if sname != 'endurance' and 'faults' not in groups:
                    (run_root / 'gate/e2e-coverage.json').write_text(
                        json.dumps({'files': {'src/langbot/a.py': {'executed_lines': [1], 'missing_lines': []}}})
                    )
                rows = make_rows(prof['coverage_suite'], [case['name'] for case in prof['cases']])
                if 'smoke' in prof:
                    (suite_dir / 'cases.json').write_text(json.dumps(rows))
                else:
                    for phase in prof['phases']:
                        phase_dir = suite_dir / phase['name']
                        phase_dir.mkdir(parents=True)
                        (phase_dir / 'requests.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
                (run_root / 'core.log').write_text(access_line)

            restart_dir = root / '.qa/artifacts/daily/daily/faults/run/restart-checks'
            restart_dir.mkdir(parents=True)
            restart_cases = ['runtime_restart_recovery', 'core_restart_history']
            (restart_dir / 'profile.json').write_text(
                json.dumps(
                    {
                        'coverage_suite': 'scenarios',
                        'database_backend': 'sqlite',
                        'smoke': {},
                        'cases': [{'name': name} for name in restart_cases],
                    }
                )
            )
            (restart_dir / 'cases.json').write_text(json.dumps(make_rows('scenarios', restart_cases)))

            summary = root / 'summary.md'
            env = {
                **os.environ,
                'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                'PYTHONPATH': str(repo_root),
                'WORKLOAD': 'all',
                'RESTART_SERVICES': 'true',
                'GITHUB_STEP_SUMMARY': str(summary),
            }
            ok = subprocess.run(['bash', '-e', '-c', aggregate_cmd], cwd=root, capture_output=True, text=True, env=env)
            self.assertEqual(ok.returncode, 0, ok.stderr)

            coverage = json.loads((root / '.qa/daily-coverage/coverage.json').read_text())
            self.assertEqual(coverage['evidence_errors'], [])
            self.assertEqual(coverage['unclassified_cases'], [])
            self.assertEqual(coverage['priorities']['P0']['total'], 48)
            self.assertEqual(coverage['priorities']['P0']['passed'], 48)
            self.assertEqual(coverage['priorities']['P0']['status']['not_run'], 0)
            self.assertEqual(coverage['priorities']['P1']['status']['missing_test'], 0)
            self.assertEqual(coverage['priorities']['P1']['status']['not_run'], 0)
            self.assertEqual(coverage['priorities']['P2']['status']['missing_test'], 0)
            self.assertEqual(coverage['priorities']['P2']['status']['not_run'], 2)
            self.assertTrue(coverage['priority_gate']['passed'])
            self.assertEqual(coverage['priority_gate']['passed_count'], 48)
            self.assertEqual(coverage['kinds']['blackbox']['status']['missing_test'], 0)
            not_run_blackbox = sorted(
                item['id']
                for item in coverage['contracts']
                if item['kind'] == 'blackbox' and item['status'] == 'not_run'
            )
            self.assertEqual(not_run_blackbox, ['platform.real_adapter', 'retrieval.semantic_embedding'])
            contracts_by_id = {item['id']: item['status'] for item in coverage['contracts']}
            self.assertEqual(contracts_by_id['persistence.postgres_parity'], 'passed')
            for area, expected_passed in (('api', 8), ('cli', 3), ('state', 5), ('isolation', 5), ('persistence', 5)):
                self.assertEqual(coverage['areas'][area]['passed'], expected_passed)
                self.assertEqual(coverage['areas'][area]['status']['not_run'], 0)
            summary_text = summary.read_text()
            self.assertIn('| P0 | 48/48 | 100.0% | 0 | 0 | 0 | 0 | 0 |', summary_text)
            self.assertIn('Required blackbox priorities: P0 — PASS (48/48).', summary_text)

            def core_inputs():
                report = json.loads((root / '.qa/daily-coverage/e2e-coverage-report.json').read_text())
                return report['coverage_json']

            self.assertIn('.qa/artifacts/fuzz/run/gate/e2e-coverage.json', core_inputs())
            self.assertEqual(len(core_inputs()), 8)
            self.assertIn('Coverage inputs: 8', summary_text)
            for workload in ('mixed', 'faults'):
                partial = subprocess.run(
                    ['bash', '-e', '-c', aggregate_cmd],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    env={**env, 'WORKLOAD': workload},
                )
                self.assertEqual(partial.returncode, 0, partial.stderr)
                self.assertEqual(len(core_inputs()), 7)
                self.assertFalse(any('/contracts/' in path for path in core_inputs()))

            gate = root / '.qa/artifacts/api/gate'

            def assert_collection_failure(reason):
                failed = subprocess.run(
                    ['bash', '-e', '-c', aggregate_cmd], cwd=root, capture_output=True, text=True, env=env
                )
                self.assertEqual(failed.returncode, 1)
                self.assertIn(f'api: {reason}', failed.stderr)

            errors = gate / 'e2e-coverage-errors.json'
            errors.write_text('["collection failed"]')
            assert_collection_failure(str(errors.relative_to(root)))
            errors.unlink()
            api_coverage = gate / 'e2e-coverage.json'
            saved_coverage = api_coverage.read_text()
            api_coverage.unlink()
            assert_collection_failure('missing')
            api_coverage.write_text(saved_coverage)

            api_profile = root / '.qa/artifacts/api/gate/suite/profile.json'
            saved_api_profile = api_profile.read_text()
            api_profile.unlink()
            missing_api = subprocess.run(
                ['bash', '-e', '-c', aggregate_cmd], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(missing_api.returncode, 1)
            self.assertIn('Missing suite coverage evidence for suite(s): api', missing_api.stderr)
            api_profile.write_text(saved_api_profile)

            for pg_lane in ('mixed', 'state'):
                with self.subTest(missing_pg_lane=pg_lane):
                    pg_profile = root / f'.qa/artifacts/pg/{pg_lane}/run/gate/suite/profile.json'
                    saved_pg_profile = pg_profile.read_text()
                    pg_profile.unlink()
                    missing_pg = subprocess.run(
                        ['bash', '-e', '-c', aggregate_cmd], cwd=root, capture_output=True, text=True, env=env
                    )
                    self.assertEqual(missing_pg.returncode, 1)
                    self.assertIn(f'Missing suite coverage evidence for suite(s): pg-{pg_lane}', missing_pg.stderr)
                    partial_coverage = json.loads((root / '.qa/daily-coverage/coverage.json').read_text())
                    partial_contracts = {item['id']: item['status'] for item in partial_coverage['contracts']}
                    self.assertEqual(partial_contracts['persistence.postgres_parity'], 'incomplete')
                    pg_profile.write_text(saved_pg_profile)

            restart_profile = restart_dir / 'profile.json'
            restart_profile.unlink()
            missing_restart = subprocess.run(
                ['bash', '-e', '-c', aggregate_cmd], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(missing_restart.returncode, 1)
            self.assertIn('Missing suite coverage evidence for suite(s): faults/restart-checks', missing_restart.stderr)

    def test_postgres_endurance_job_uses_pgvector_isolated_dbs_strict_log_scan_and_excludes_pr_ci(self):
        repo_root = Path(__file__).resolve().parents[2]
        workflow = self.workflow()
        self.assertEqual(set(workflow[True].keys()), {'schedule', 'workflow_dispatch'})
        for pr_workflow in ('.github/workflows/run-tests.yml', '.github/workflows/core-smoke.yml'):
            text = (repo_root / pr_workflow).read_text(encoding='utf-8')
            self.assertNotIn('--database-url', text)
            self.assertNotIn('daily-pg', text)

        job = workflow['jobs']['postgres-endurance']
        self.assertEqual(job['if'], "inputs.validation_scope != 'opensandbox_only'")
        self.assertNotIn('needs', job)
        self.assertEqual(job['timeout-minutes'], 60)
        self.assertEqual(job['env']['SPACE__DISABLE_TELEMETRY'], 'true')
        pg_service = job['services']['postgres']
        self.assertEqual(pg_service['image'], 'pgvector/pgvector:pg16')
        self.assertEqual(pg_service['ports'], ['127.0.0.1:5432:5432'])
        self.assertIn('pg_isready', pg_service['options'])
        self.assertTrue(pg_service['env'].get('POSTGRES_DB'))

        steps = {step.get('name'): step for step in job['steps']}
        prepare_cmd = steps['Prepare isolated PostgreSQL databases']['run']
        self.assertIn('CREATE DATABASE', prepare_cmd)
        self.assertIn('SHOW max_connections', prepare_cmd)

        upload = steps['Preserve PostgreSQL endurance and durable state evidence']
        self.assertEqual(upload['with']['name'], 'daily-pg-${{ github.run_id }}-${{ github.run_attempt }}')
        self.assertNotIn('.private', upload['with']['path'])

        execute_cmd = steps['Run daily PostgreSQL mixed load and durable state suites']['run']
        base_env = {
            **os.environ,
            'LBCTL_BIN': '/usr/local/bin/lbctl',
            'PG_USER': job['env']['PG_USER'],
            'PG_PASSWORD': job['env']['PG_PASSWORD'],
            'PG_MIXED_DB': job['env']['PG_MIXED_DB'],
            'PG_STATE_DB': job['env']['PG_STATE_DB'],
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            uv_stub = bindir / 'uv'
            uv_stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CALLS"\n')
            uv_stub.chmod(0o700)
            subprocess.run(
                ['bash', '-e', '-c', execute_cmd],
                cwd=root,
                check=True,
                capture_output=True,
                env={
                    **base_env,
                    'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                    'TEST_CALLS': str(root / 'calls.txt'),
                },
            )
            calls = [line.split() for line in (root / 'calls.txt').read_text().splitlines()]
            self.assertEqual(len(calls), 2)
            self.assertEqual([args[args.index('--suite') + 1] for args in calls], ['endurance', 'state'])
            self.assertNotIn('--collect-coverage', calls[0])
            self.assertIn('--collect-coverage', calls[1])
            db_urls = [args[args.index('--database-url') + 1] for args in calls]
            self.assertEqual(len(set(db_urls)), 2)
            self.assertTrue(db_urls[0].endswith('/' + job['env']['PG_MIXED_DB']))
            self.assertTrue(db_urls[1].endswith('/' + job['env']['PG_STATE_DB']))
            self.assertEqual(
                [args[args.index('--output') + 1] for args in calls],
                ['.qa/daily-pg/mixed/run', '.qa/daily-pg/state/run'],
            )
            self.assertEqual((root / '.qa/daily-pg/mixed/daily-workload.txt').read_text().strip(), 'mixed')
            self.assertEqual((root / '.qa/daily-pg/state/daily-workload.txt').read_text().strip(), 'state')
            self.assertEqual((root / '.qa/daily-pg/mixed/step-outcome.txt').read_text().strip(), 'success')
            self.assertEqual((root / '.qa/daily-pg/state/step-outcome.txt').read_text().strip(), 'success')

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            uv_stub = bindir / 'uv'
            uv_stub.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CALLS"\ncase "$*" in *"--suite endurance"*) exit 1 ;; esac\n'
            )
            uv_stub.chmod(0o700)
            failed = subprocess.run(
                ['bash', '-e', '-c', execute_cmd],
                cwd=root,
                capture_output=True,
                text=True,
                env={
                    **base_env,
                    'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                    'TEST_CALLS': str(root / 'calls.txt'),
                },
            )
            self.assertEqual(failed.returncode, 1)
            self.assertEqual(len((root / 'calls.txt').read_text().splitlines()), 2)
            self.assertEqual((root / '.qa/daily-pg/mixed/step-outcome.txt').read_text().strip(), 'failure')
            self.assertEqual((root / '.qa/daily-pg/state/step-outcome.txt').read_text().strip(), 'success')

        scan_step = steps['Scan service logs']
        self.assertFalse(scan_step.get('continue-on-error', False))
        self.assertIn('tools/log_scan_allowlist.yaml', scan_step['run'])
        self.assertIn('tools/log_scan_fault_allowlist.yaml', scan_step['run'])

        info_line = (
            '[2026-11-29 00:00:00.000000+00:00] INFO  [CORE.HTTP] access (logging.py:89) '
            '[1][MainThread/Task-1][ws=test][Y-abc] 127.0.0.1:1 GET /api/v1/plugins 1.1 200 10 1'
        )
        restart_disconnect_line = (
            '[2026-11-29 00:00:01.000000+00:00] ERROR [CORE.API] handler_error (group.py:340) '
            '[1][MainThread/Task-2][ws=test][Y-abc] Unhandled HTTP error '
            'request_id=503ee655-c098-49e6-8f98-11106cff29ea method=GET path=/api/v1/plugins '
            'langbot.pkg.plugin.errors.PluginRuntimeNotConnectedError: Plugin runtime is not connected'
        )
        unallowlisted_error = (
            '[2026-11-29 00:00:02.000000+00:00] ERROR [CORE.APP] boom (app.py:1) '
            '[1][MainThread/Task-3][ws=test][Y-abc] Unexpected unallowlisted failure'
        )

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bindir = root / 'bin'
            bindir.mkdir()
            uv_wrapper = bindir / 'uv'
            uv_wrapper.write_text(
                f'#!/bin/sh\nif [ "$1" = "run" ] && [ "$2" = "--no-sync" ] && [ "$3" = "python" ]; then\n'
                f'  shift 3\n  exec "{sys.executable}" "$@"\nfi\nexit 2\n',
                encoding='utf-8',
            )
            uv_wrapper.chmod(0o700)
            (root / 'tools').symlink_to(repo_root / 'tools')
            for lane in ('mixed', 'state'):
                run_dir = root / '.qa/daily-pg' / lane / 'run'
                run_dir.mkdir(parents=True)
                for log_name in ('core.log', 'runtime.log', 'box.log'):
                    (run_dir / log_name).write_text(info_line + '\n', encoding='utf-8')
            (root / '.qa/daily-pg/state/run/core.log').write_text(
                info_line + '\n' + restart_disconnect_line + '\n', encoding='utf-8'
            )
            summary = root / 'summary.md'
            env = {
                **os.environ,
                'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
                'PYTHONPATH': str(repo_root),
                'GITHUB_STEP_SUMMARY': str(summary),
            }
            ok_proc = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)

            # Non-fault mixed PG lane must enforce strict 0-blocking allowlist.
            (root / '.qa/daily-pg/mixed/run/core.log').write_text(
                info_line + '\n' + restart_disconnect_line + '\n', encoding='utf-8'
            )
            mixed_fail = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(mixed_fail.returncode, 1)
            (root / '.qa/daily-pg/mixed/run/core.log').write_text(info_line + '\n', encoding='utf-8')

            # Unallowlisted errors on state PG lane must also fail closed.
            (root / '.qa/daily-pg/state/run/core.log').write_text(
                info_line + '\n' + unallowlisted_error + '\n', encoding='utf-8'
            )
            state_fail = subprocess.run(
                ['bash', '-e', '-c', scan_step['run']], cwd=root, capture_output=True, text=True, env=env
            )
            self.assertEqual(state_fail.returncode, 1)


if __name__ == '__main__':
    unittest.main()
