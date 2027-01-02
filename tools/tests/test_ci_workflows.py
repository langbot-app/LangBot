"""Execute the CI shell commands that select and enforce source coverage."""

import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

from tools.ci_core_tests import FULL, build_plan, select_core_tests


ROOT = Path(__file__).resolve().parents[2]
JOBS = yaml.safe_load((ROOT / '.github/workflows/run-tests.yml').read_text())['jobs']


class CoverageWorkflowTests(unittest.TestCase):
    def test_box_regressions_require_the_runtime_dependencies_and_passing_reports(self):
        steps = JOBS['box-integration']['steps']
        setup = next(i for i, step in enumerate(steps) if 'uv sync' in step.get('run', ''))
        upload = next(s for s in steps if s.get('with', {}).get('name') == 'box-results')
        for suite in ('tools/tests/test_box_dst.py', 'tests/manual/sqlite_write_admission.py'):
            with self.subTest(suite=suite):
                command = next(s['run'] for s in steps[setup + 1 :] if suite in s.get('run', ''))
                self.assertIn('uv run --no-sync pytest', command)
                self.assertIn('tools/verify_junit.py', command)
                self.assertIn('--junitxml=', command)
                self.assertIn('box-lifecycle-', upload['with']['path'])

    def test_scheduled_fast_integration_delegates_sqlite_migrations_to_required_job(self):
        daily = yaml.safe_load((ROOT / '.github/workflows/daily-endurance.yml').read_text())['jobs']
        self.assertIn('migrations', daily['verdict']['needs'])
        self.assertEqual(daily['migrations']['if'], daily['core-matrix']['if'])
        workflow = yaml.safe_load((ROOT / daily['migrations']['uses']).read_text())
        sqlite = workflow['jobs']['test-migrations-sqlite']
        path = 'tests/integration/persistence/test_migrations.py'
        self.assertIn("github.event_name != 'pull_request'", sqlite['if'])
        runs = [s.get('run', '') for s in sqlite['steps']]
        self.assertTrue(any(path in line and '--junitxml=migrations-sqlite.xml' in line for line in runs))
        self.assertTrue(any('tools/verify_junit.py migrations-sqlite.xml' in line for line in runs))

    def test_sdk_nightly_endpoints_and_sunday_sweep_keep_standalone_invocations(self):
        daily = yaml.safe_load((ROOT / '.github/workflows/daily-endurance.yml').read_text())['jobs']
        for caller in ('core-matrix', 'sdk-matrix'):
            self.assertEqual(daily[caller]['with']['nightly_matrix'], "${{ github.event_name == 'schedule' }}")
        sdk = yaml.safe_load((ROOT / '.github/workflows/sdk-tests.yml').read_text())
        self.assertIs(sdk[True]['workflow_call']['inputs']['nightly_matrix']['default'], False)
        step = next(s for s in sdk['jobs']['scope']['steps'] if s.get('id') == 'matrix')
        self.assertEqual(step['env']['NIGHTLY_MATRIX'], '${{ inputs.nightly_matrix }}')
        all_versions = ['3.10', '3.11', '3.12', '3.13', '3.14']
        for day, nightly, full, expected in (
            (1, True, True, ['3.10', '3.14']),
            (7, True, True, all_versions),
            (3, False, True, all_versions),
            (7, False, False, ['3.12']),
        ):
            with self.subTest(day=day, nightly=nightly, full=full), tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / 'outputs'
                env = dict(
                    os.environ,
                    GITHUB_OUTPUT=str(output),
                    CHANGED_PATHS='[]',
                    NIGHTLY_MATRIX=json.dumps(nightly),
                    FULL=json.dumps(full),
                    WEEKDAY=str(day),
                )
                date = 'date() { [[ "$TZ" == Asia/Shanghai && "$1" == +%u ]] && echo "$WEEKDAY"; }\n'
                subprocess.run(['bash', '-ec', date + step['run']], env=env, check=True)
                values = dict(line.split('=', 1) for line in output.read_text().splitlines())
                self.assertEqual(json.loads(values['versions']), expected)

    def test_daily_and_manual_keep_four_versions_and_only_full_prs_shard(self):
        flags = ('CORE', 'CORE_FULL', 'SDK', 'COMPATIBILITY', 'PERSISTENCE', 'PERMISSIONS', 'BOX', 'FRONTEND')
        full = ['3.12', '3.11', '3.13', '3.14']
        for event, nightly, compatibility, expected in (
            ('schedule', True, True, ['3.14', '3.11', '3.12', '3.13']),
            ('workflow_dispatch', False, True, full),
            ('pull_request', False, True, full),
            ('pull_request', False, False, ['3.12']),
        ):
            env = {
                **dict.fromkeys(flags, 'true'),
                'GITHUB_EVENT_NAME': event,
                'NIGHTLY_MATRIX': json.dumps(nightly),
                'COMPATIBILITY': json.dumps(compatibility),
                'CHANGED_PATHS': '[]',
            }
            with self.subTest(event=event, expected=expected), patch.dict(os.environ, env):
                plan = build_plan()
                self.assertEqual(plan['python_versions'], expected)
                self.assertTrue(plan['full_unit'])
                self.assertTrue(plan['selection']['integration'])
                self.assertEqual(plan['integration_targets'], FULL[1])
                self.assertTrue(plan['runtime_contracts'])
                self.assertEqual(plan['selection']['unit-shards'], event == 'pull_request')
                self.assertFalse(plan['secondary_smoke'])
                self.assertEqual(set(plan['selection']), set(JOBS['coverage']['needs']) - {'plan'})
        for path, smoke in [('sdk/src/plugin.py', True), ('uv.lock', False), ('sdk/pyproject.toml', False)]:
            with (
                self.subTest(path=path),
                patch.dict(
                    os.environ,
                    {
                        **dict.fromkeys(flags, 'true'),
                        'GITHUB_EVENT_NAME': 'pull_request',
                        'CHANGED_PATHS': json.dumps([path]),
                    },
                ),
            ):
                self.assertEqual(build_plan()['secondary_smoke'], smoke)
        with patch.dict(
            os.environ,
            {
                **dict.fromkeys(flags, 'false'),
                'CORE': 'true',
                'GITHUB_EVENT_NAME': 'pull_request',
                'CHANGED_PATHS': '["src/langbot/pkg/platform/adapter.py"]',
            },
        ):
            focused = build_plan()
            self.assertFalse(focused['selection']['unit-shards'])
            self.assertEqual(focused['python_versions'], ['3.12'])
            self.assertIn('tests/unit_tests/platform', focused['unit_targets'])
        self.assertEqual(
            JOBS['plan']['outputs']['primary_python'], '${{ fromJSON(steps.plan.outputs.python_versions)[0] }}'
        )

    def test_full_daily_and_compatibility_pr_smoke_only_on_secondary_versions(self):
        command = next(step['run'] for step in JOBS['test']['steps'] if step.get('name') == 'Run unit + smoke tests')
        cases = [
            (event, version, primary, True, FULL[0])
            for event, primary in (('workflow_dispatch', '3.12'), ('schedule', '3.14'), ('pull_request', '3.12'))
            for version in ('3.11', '3.12', '3.13', '3.14')
            if event != 'pull_request' or version != primary
        ]
        cases.append(('pull_request', '3.12', '3.12', False, ['tests/smoke', 'tests/unit_tests/platform']))
        for event, version, primary, full, targets in cases:
            with (
                self.subTest(event=event, version=version, primary=primary),
                tempfile.TemporaryDirectory() as directory,
            ):
                capture = 'uv() { printf "%s\\n" "$*" >> commands.txt; }\n'
                subprocess.run(
                    ['bash', '-eo', 'pipefail', '-c', capture + command],
                    cwd=directory,
                    env={
                        **os.environ,
                        'PATH': str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'],
                        'UNIT_TARGETS': json.dumps(targets),
                        'GITHUB_EVENT_NAME': event,
                        'SECONDARY_SMOKE': json.dumps(event == 'pull_request' and full),
                        'FULL_UNIT': json.dumps(full),
                        'PYTHON_VERSION': version,
                        'PRIMARY_PYTHON': primary,
                    },
                    check=True,
                )
                commands = (Path(directory) / 'commands.txt').read_text().splitlines()
                self.assertEqual(len(commands), 1)
                args = shlex.split(commands[0])
                expected = ['tests/smoke'] if event == 'pull_request' and version != primary else targets
                if full and version == primary:
                    expected = [*targets, 'tests/integration/plugin/test_tombstone.py']
                self.assertEqual(args[3 : args.index('-m')], expected)
                if event == 'pull_request' and version != primary:
                    self.assertNotIn('tests/unit_tests', args)
                self.assertEqual('--cov=langbot' in args, full and version == primary)
                if full and version == primary:
                    self.assertTrue({'--cov-branch', '--cov-report=json', '--cov-report=xml'} <= set(args))

        steps = {step['name']: step for step in JOBS['test']['steps']}
        self.assertEqual(
            steps['Run unit + smoke tests']['env']['PRIMARY_PYTHON'], '${{ needs.plan.outputs.primary_python }}'
        )
        for name in (
            'Check line coverage threshold',
            'Report source coverage and complexity',
            'Upload source quality reports',
            'Upload coverage to Codecov',
        ):
            self.assertIn('matrix.python-version == needs.plan.outputs.primary_python', steps[name]['if'])

    def test_plan_selects_integration_only_for_nonempty_core_targets(self):
        classifier = runpy.run_path(str(ROOT / '.github/actions/classify-test-changes/classify.py'))
        storage = ['src/langbot/pkg/storage/content.py', 'tests/integration/storage/test_knowledge_image_storage.py']
        targets = [f'tests/integration/{area}' for area in ('api', 'persistence', 'plugin', 'skill', 'storage')]
        for paths, unit, expected in (
            (storage, True, targets),
            (['tests/unit_tests/storage/test_content_store.py'], True, []),
            (['web/src/app/home/schedules/page.tsx'], False, []),
        ):
            lanes = classifier['classify'](paths)
            flags = {key.upper(): json.dumps(key in lanes) for key in classifier['LANES']}
            with (
                self.subTest(paths=paths),
                patch.dict(os.environ, GITHUB_EVENT_NAME='pull_request', CHANGED_PATHS=json.dumps(paths), **flags),
            ):
                plan = build_plan()
                self.assertEqual(plan['selection']['test'], unit)
                self.assertEqual(plan['selection']['integration'], bool(expected))
                self.assertEqual(plan['integration_targets'], expected)

    def test_fast_integration_runs_once_in_parallel_with_unit_tests(self):
        job = JOBS['integration']
        self.assertEqual(job['needs'], 'plan')
        self.assertEqual(job['if'], "fromJSON(needs.plan.outputs.selection)['integration']")
        self.assertIn('integration', JOBS['coverage']['needs'])
        self.assertNotIn('integration', JOBS['test']['needs'])
        self.assertFalse(any('INTEGRATION_TARGETS' in step.get('env', {}) for step in JOBS['test']['steps']))
        self.assertFalse(job.get('continue-on-error'))
        steps = {step['name']: step for step in job['steps']}
        self.assertIn('Verify SDK provenance', steps)
        run = steps['Run fast integration tests']
        self.assertFalse(run.get('continue-on-error'))
        self.assertEqual(run['env']['INTEGRATION_TARGETS'], '${{ needs.plan.outputs.integration_targets }}')
        upload = steps['Upload integration test results']
        self.assertEqual(upload['if'], 'always()')
        self.assertEqual(upload['with']['name'], 'integration-results')
        self.assertEqual(upload['with']['path'], 'integration-results.xml')

        for event, selected in (
            ('pull_request', ['tests/integration/api', 'tests/integration/storage']),
            ('pull_request', FULL[1]),
            ('schedule', FULL[1]),
            ('pull_request', []),
        ):
            with self.subTest(event=event, selected=selected):
                result = subprocess.run(
                    ['bash', '-ec', 'uv() { printf "%s\\n" "$@"; }\n' + run['run']],
                    env={**os.environ, 'GITHUB_EVENT_NAME': event, 'INTEGRATION_TARGETS': json.dumps(selected)},
                    capture_output=True,
                    text=True,
                )
                if not selected:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(result.stdout)
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                args = result.stdout.splitlines()
                self.assertEqual(args[:3], ['run', '--no-sync', 'pytest'])
                self.assertEqual([arg for arg in args if arg.startswith('tests/')], selected)
                self.assertEqual(args[args.index('-m') + 1], 'not slow and not sdk_core')
                self.assertIn('--ignore=tests/integration/box', args)
                self.assertIn('--ignore=tests/integration/skill/test_runtime_artifact_cache.py', args)
                self.assertEqual(
                    '--ignore=tests/integration/persistence/test_migrations.py' in args, event == 'schedule'
                )
                self.assertIn('--junitxml=integration-results.xml', args)

    def test_independent_suites_keep_evidence_after_unit_failure(self):
        test = JOBS['test']
        steps = {step['name']: step for step in test['steps']}
        self.assertFalse(test['strategy']['fail-fast'])
        self.assertFalse(test.get('continue-on-error'))
        self.assertFalse(steps['Run unit + smoke tests'].get('continue-on-error'))
        self.assertEqual(steps['Verify SDK provenance']['id'], 'sdk')
        upload = steps['Upload Core test results']
        self.assertEqual(upload['if'], 'always()')
        self.assertIn('core-unit-results.xml', upload['with']['path'])
        for name in (
            'Run required security regressions',
            'Run required Core and SDK protocol contracts',
            'Run Runtime artifact transport',
        ):
            with self.subTest(step=name):
                step = steps[name]
                self.assertIn("!cancelled() && steps.sdk.outcome == 'success'", step['if'])
                self.assertFalse(step.get('continue-on-error'))
                report = step['run'].split('--junitxml=')[1].split()[0]
                self.assertIn(report, upload['with']['path'])
        security = steps['Run required security regressions']['run']
        self.assertIn('pytest tests/test_cwe94_debug_exec.py --required-suite security', security)

    def test_threshold_uses_line_coverage_and_rejects_missing_reports(self):
        command = next(
            step['run'] for step in JOBS['test']['steps'] if step.get('name') == 'Check line coverage threshold'
        )
        for covered, expected in ((18, 0), (17, 1), (None, 1)):
            with self.subTest(covered=covered), tempfile.TemporaryDirectory() as directory:
                if covered is not None:
                    # Combined branch percentage must not replace the 18% line threshold.
                    report = {'totals': {'covered_lines': covered, 'num_statements': 100, 'percent_covered': 0}}
                    (Path(directory) / 'coverage.json').write_text(json.dumps(report))
                result = subprocess.run(
                    ['bash', '-e', '-c', command],
                    cwd=directory,
                    env={**os.environ, 'PATH': str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH']},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_focused_routes_and_broad_fallback(self):
        targets, integration = select_core_tests(['src/langbot/pkg/command/callback.py'], False, ROOT)
        root_tests = {test.relative_to(ROOT).as_posix() for test in (ROOT / 'tests/unit_tests').glob('test_*.py')}
        self.assertEqual(
            set(targets),
            root_tests
            | {
                'tests/smoke',
                'tests/unit_tests/command',
                'tests/unit_tests/pipeline',
                'tests/unit_tests/agent/test_orchestrator_integration.py',
                'tests/unit_tests/platform/test_bot_command_routing.py',
                'tests/unit_tests/platform/test_platform_command_registration.py',
                'tests/unit_tests/platform/test_group_command_bypass.py',
                'tests/unit_tests/api/service/test_bot_group_commands_and_route_filters.py',
            },
        )
        self.assertEqual(integration, ['tests/integration/pipeline'])
        self.assertEqual(
            select_core_tests(['tests/integration/persistence/test_migrations_postgres.py'], False, ROOT),
            (['tests/smoke'], ['tests/integration/persistence']),
        )
        self.assertEqual(
            select_core_tests(['tests/integration/box/test_box_integration.py'], False, ROOT),
            (['tests/smoke'], []),
        )
        for paths in ([], ['src/langbot/new_boundary.py'], ['tests/integration/persistence/test_removed.py']):
            with self.subTest(paths=paths):
                self.assertEqual(select_core_tests(paths, False, ROOT), FULL)

    def test_source_changes_include_existing_root_level_regressions(self):
        for source, regression in (
            (
                'src/langbot/pkg/provider/modelmgr/requesters/litellmchat.py',
                'tests/unit_tests/test_speech_models_api.py',
            ),
            ('src/langbot/pkg/pipeline/preproc/preproc.py', 'tests/unit_tests/test_preproc.py'),
        ):
            with self.subTest(source=source):
                targets, _ = select_core_tests([source], False, ROOT)
                self.assertIn(regression, targets)
                self.assertNotEqual(targets, FULL[0])

    def test_process_snapshot_changes_exercise_the_soak_probe_consumer(self):
        classify = runpy.run_path(str(ROOT / '.github/actions/classify-test-changes/classify.py'))['classify']
        observations = 'tools/base/observations.py'
        probe = 'scripts/probes/cloud_runtime_soak.py'
        # The report change in #3542 also updated the tools tests, but missed the Core consumer.
        report_change = [
            observations,
            'tools/capabilities/report.py',
            'tools/docs/regression.md',
            'tools/tests/test_observations.py',
            'tools/tests/test_regression_ci.py',
        ]
        for paths in ([observations], [probe], report_change):
            with self.subTest(paths=paths):
                lanes = classify(paths)
                self.assertIn('core', lanes)
                full = bool({'core_full', 'compatibility'} & lanes)
                self.assertEqual(
                    select_core_tests(paths, full, ROOT),
                    (['tests/smoke', 'tests/unit_tests/utils/test_cloud_runtime_soak.py'], []),
                )
        self.assertEqual(select_core_tests([observations, 'uv.lock'], True, ROOT), FULL)

    def test_image_build_and_lightweight_packaging_have_separate_selection(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/core-packaging.yml').read_text())
        triggers = workflow[True]
        jobs = workflow['jobs']
        self.assertFalse(triggers['workflow_call']['inputs']['production_acceptance']['default'])
        self.assertTrue(triggers['workflow_dispatch']['inputs']['production_acceptance']['default'])
        self.assertIn("needs.changes.outputs.packaging == 'true'", jobs['artifacts']['if'])
        self.assertIn('!inputs.production_acceptance', jobs['artifacts']['if'])
        image = jobs['production-image']
        self.assertNotIn('needs', image)
        self.assertIn('inputs.production_acceptance', image['if'])
        self.assertIn("github.event_name == 'schedule'", image['if'])
        self.assertIn("github.event_name == 'workflow_dispatch'", image['if'])
        self.assertNotIn("'pull_request'", image['if'])
        steps = {step.get('name'): step for step in image['steps']}
        upgrade = steps['Run production image upgrade and replacement acceptance']
        self.assertEqual(upgrade['if'], 'inputs.production_acceptance')
        self.assertEqual(upgrade['env']['LANGBOT_IMAGE_PREVIOUS'], 'rockchin/langbot:v4.11.7')
        self.assertIn('--required-suite p0_image', upgrade['run'])
        self.assertIn('inputs.export_image', steps['Upload the production image for Linux acceptance']['if'])
        self.assertNotIn('if', steps['Upload image verification metadata'])

    def test_p0_image_covers_image_inputs_without_enabling_other_suites(self):
        select = runpy.run_path(str(ROOT / 'scripts/build/p0_acceptance_scope.py'))['select']
        for path in (
            'web/package.json',
            'web/pnpm-lock.yaml',
            '.github/actions/classify-test-changes/action.yml',
            '.github/actions/classify-test-changes/classify.py',
            'scripts/build/stamp_build_revision.py',
            'scripts/build/check_core_artifacts.py',
            'Dockerfile',
        ):
            with self.subTest(path=path):
                self.assertEqual(select([path]), {'image': True, 'permissions': False, 'persistence': False})
        for path in ('web/src/app/page.tsx', 'docs/index.mdx'):
            with self.subTest(path=path):
                self.assertEqual(select([path]), {'image': False, 'permissions': False, 'persistence': False})

    def test_generic_startup_e2e_leaves_opt_in_cases_to_separate_lanes(self):
        startup = next(step['run'] for step in JOBS['e2e']['steps'] if step.get('name') == 'Run E2E startup tests')
        command = shlex.split(startup)
        self.assertEqual(command[:7], ['uv', 'run', '--no-sync', 'python', '-m', 'tools.ci_startup', '$LANE'])
        self.assertEqual(command[7:10], ['tests/e2e', '-m', 'not local_agent and not p0_image'])
        self.assertIn('xfail_strict=true', command)
        self.assertIn('not test_historical_sdk_proxy_and_message_entities', command)

        paired = yaml.safe_load((ROOT / '.github/workflows/remote-runner-files.yml').read_text())
        steps = paired['jobs']['file-exchange']['steps']
        paired_step = next(s for s in steps if 'LANGBOT_TEST_LBCTL' in s.get('env', {}))
        self.assertIn('tests/e2e/test_lbctl_{runtime,knowledge}.py', paired_step['run'])
        self.assertIn('tests/e2e/test_runtime_file_delivery.py', paired_step['run'])
        journey = next(s for s in steps if 'test_agent_file_journey.py' in s.get('run', ''))
        self.assertIn('LANGBOT_TEST_LBCTL', journey['env'])
        self.assertIn('verify_junit.py', journey['run'])
        self.assertIn('log_scan', journey['run'])
        self.assertIn('test_runtime_turn_projection.py', journey['run'])
        restart = next(s for s in steps if 'test_workflow_agent_recovery.py' in s.get('run', ''))
        self.assertIn('LANGBOT_TEST_LBCTL', restart['env'])
        for token in ('LANGBOT_WORKFLOW_RECOVERY_LOGS', 'verify_junit.py', 'log_scan'):
            self.assertIn(token, restart['run'])
        self.assertIn('verify_junit.py', paired_step['run'])
        self.assertIn('log_scan', paired_step['run'])
        for module in (
            'test_agentic_rag_upgrade.py',
            'test_lbctl_runtime.py',
            'test_lbctl_knowledge.py',
            'test_runtime_file_delivery.py',
            'test_runner_public_files.py',
            'test_agent_file_journey.py',
            'test_workflow_agent_recovery.py',
            'test_runtime_turn_projection.py',
            'test_artifact_mixed_acceptance.py',
            'test_artifact_lifecycle_soak.py',
            'test_artifact_persistence.py',
        ):
            with self.subTest(module=module):
                self.assertIn(f'--ignore=tests/e2e/{module}', command)
        self.assertIn('python tools/verify_junit.py e2e-results.xml', startup)

    def test_public_runner_files_are_mandatory_in_the_daily_file_workflow(self):
        daily = yaml.safe_load((ROOT / '.github/workflows/daily-endurance.yml').read_text())['jobs']
        self.assertIn('remote-runner-files', daily['verdict']['needs'])
        workflow = yaml.safe_load((ROOT / daily['remote-runner-files']['uses']).read_text())
        case = 'tests/e2e/test_runner_public_files.py'
        for dependency in (case, 'tests/e2e/utils/public_file_runner.py', 'sdk/**', 'src/langbot/pkg/agent/runner/**'):
            self.assertIn(dependency, workflow[True]['pull_request']['paths'])
        step = next(s for s in workflow['jobs']['file-exchange']['steps'] if case in s.get('run', ''))
        self.assertNotIn('continue-on-error', step)
        self.assertNotIn('if', step)
        for token in ('--required-suite runner_files', '--junitxml=', 'verify_junit.py', 'log_scan'):
            self.assertIn(token, step['run'])

    def test_daily_file_exchange_checks_official_runner_sources(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/remote-runner-files.yml').read_text())
        steps = workflow['jobs']['file-exchange']['steps']
        step = next(s for s in steps if 'tests/test_dify_n8n_run_files.py' in s.get('run', ''))
        self.assertNotIn('continue-on-error', step)
        self.assertNotIn('if', step)
        tests, verification = step['run'].split('/tools/verify_junit.py')
        for path in (
            'tests/test_self_hosted_file_exchange.py',
            'tests/test_vendor_gateway_outputs.py',
            'tbox-agent/tests/test_file_exchange.py',
            'tests/test_acp_local_outputs.py',
            'tests/test_codex_local_outputs.py',
            'tests/test_claude_local_outputs.py',
            'dify-agent/tests/test_scheduled_input.py',
            'coze-agent/tests/test_error_responses.py',
        ):
            self.assertIn(path, tests)
        for report in ('services', 'coding', 'private', 'cleanup', 'tbox', 'dashscope'):
            self.assertIn(f'--junitxml="$out/{report}.xml"', tests)
            self.assertIn(f'"$out/{report}.xml"', verification)

    def test_installed_runner_protocols_are_daily_only(self):
        self.assertNotIn('scheduled-runner-delivery', JOBS)
        daily = yaml.safe_load((ROOT / '.github/workflows/daily-endurance.yml').read_text())['jobs']
        self.assertIn('external-runners-protocol', daily['verdict']['needs'])
        job = daily['external-runners-protocol']
        self.assertFalse(job.get('with', {}).get('scheduled_only', False))
        workflow = yaml.safe_load((ROOT / job['uses']).read_text())
        self.assertNotIn('pull_request', workflow[True])
        steps = workflow['jobs']['protocol']['steps']
        step = next(s for s in steps if s.get('name') == 'Run installed Runner protocols')
        module = 'tests/e2e/test_external_runners_protocol_e2e.py'
        for scheduled_only, target in [('true', module + '::test_scheduled_conversation'), ('false', module)]:
            with self.subTest(scheduled_only=scheduled_only):
                command = 'uv() { printf "%s\\n" "$@"; }\n' + step['run']
                args = subprocess.check_output(
                    ['bash', '-ec', command], env={**os.environ, 'SCHEDULED_ONLY': scheduled_only}, text=True
                ).splitlines()
                self.assertIn(target, args)
                self.assertEqual(args[args.index('--required-suite') + 1], 'external_runner_protocol')
                report = next(arg.split('=', 1)[1] for arg in args if arg.startswith('--junitxml='))
                self.assertTrue(any(f'tools/verify_junit.py {report}' in s.get('run', '') for s in steps))
        self.assertTrue(any('tools.runners.log_scan' in s.get('run', '') for s in steps))

    def test_runtime_contracts_only_run_for_the_affected_or_full_lane(self):
        flags = ('CORE', 'CORE_FULL', 'SDK', 'COMPATIBILITY', 'PERSISTENCE', 'PERMISSIONS', 'BOX', 'FRONTEND')
        routine = ['src/langbot/pkg/discover/discover.py']
        cases = [
            (routine, {'CORE'}, False),
            *[(routine, {'CORE', flag}, True) for flag in ('SDK', 'PERSISTENCE', 'PERMISSIONS', 'BOX')],
            (['.github/workflows/run-tests.yml'], set(flags), True),
            ([], set(flags), True),
        ]
        for paths, selected, expected in cases:
            with self.subTest(paths=paths, flags=selected), tempfile.NamedTemporaryFile() as output:
                subprocess.run(
                    [sys.executable, 'tools/ci_core_tests.py', 'plan'],
                    cwd=ROOT,
                    env={
                        **os.environ,
                        **{flag: json.dumps(flag in selected) for flag in flags},
                        'CHANGED_PATHS': json.dumps(paths),
                        'GITHUB_OUTPUT': output.name,
                    },
                    check=True,
                    capture_output=True,
                )
                results = dict(line.split('=', 1) for line in Path(output.name).read_text().splitlines())
                self.assertEqual(json.loads(results['runtime_contracts']), expected)
        for name in ('Run required Core and SDK protocol contracts', 'Run Runtime artifact transport'):
            with self.subTest(step=name):
                guard = next(step['if'] for step in JOBS['test']['steps'] if step.get('name') == name)
                self.assertIn('matrix.python-version == needs.plan.outputs.primary_python', guard)
                self.assertIn("needs.plan.outputs.runtime_contracts == 'true'", guard)

    def test_pr_api_contracts_use_core_selection_and_skip_daily_matrix(self):
        flags = ('CORE', 'CORE_FULL', 'SDK', 'COMPATIBILITY', 'PERSISTENCE', 'PERMISSIONS', 'BOX', 'FRONTEND')
        cases = [
            ('pull_request', ['src/langbot/pkg/api/http/controller/groups/skills.py'], {'CORE'}, True),
            ('pull_request', ['tools/capabilities/api_resources.py'], set(flags), True),
            ('pull_request', [], set(flags), True),
            ('pull_request', ['docs/index.mdx'], set(), False),
            ('schedule', [], set(flags), False),
            ('workflow_dispatch', [], set(flags), False),
        ]
        for event, paths, selected, expected in cases:
            with self.subTest(event=event, paths=paths), tempfile.NamedTemporaryFile() as output:
                subprocess.run(
                    [sys.executable, 'tools/ci_core_tests.py', 'plan'],
                    cwd=ROOT,
                    env={
                        **os.environ,
                        **{flag: json.dumps(flag in selected) for flag in flags},
                        'CHANGED_PATHS': json.dumps(paths),
                        'GITHUB_EVENT_NAME': event,
                        'GITHUB_OUTPUT': output.name,
                    },
                    check=True,
                    capture_output=True,
                )
                results = dict(line.split('=', 1) for line in Path(output.name).read_text().splitlines())
                self.assertEqual(json.loads(results['selection'])['api-contracts'], expected)

    def test_pr_and_daily_use_the_same_api_command_with_different_modes(self):
        daily_jobs = yaml.safe_load((ROOT / '.github/workflows/daily-endurance.yml').read_text())['jobs']
        pr = JOBS['api-contracts']
        self.assertEqual(pr['needs'], 'plan')
        self.assertIn("fromJSON(needs.plan.outputs.selection)['api-contracts']", pr['if'])
        pr_step = pr['steps'][-1]
        daily_step = daily_jobs['api-contracts']['steps'][-1]
        self.assertEqual(pr_step['uses'], daily_step['uses'])
        action = yaml.safe_load((ROOT / pr_step['uses'] / 'action.yml').read_text())
        command = next(step['run'] for step in action['runs']['steps'] if step.get('id') == 'execute')
        for caller, expected in (
            (pr_step, ['--api-fixed-only']),
            (daily_step, ['--api-seed', '1234', '--collect-coverage']),
        ):
            mode = caller.get('with', {}).get('fixed-only', action['inputs']['fixed-only']['default'])
            collect = caller.get('with', {}).get('collect-coverage', action['inputs']['collect-coverage']['default'])
            with self.subTest(mode=mode):
                result = subprocess.run(
                    ['bash', '-eo', 'pipefail', '-c', 'uv() { printf \'%s\\n\' "$@"; }\n' + command],
                    env={**os.environ, 'API_FIXED_ONLY': mode, 'COLLECT_COVERAGE': collect, 'GITHUB_RUN_ID': '1234'},
                    check=True,
                    capture_output=True,
                    text=True,
                )
                args = result.stdout.splitlines()
                suite = args.index('--suite')
                self.assertIn('tools.runners.regression_ci', args)
                self.assertEqual(args[suite + 1 : args.index('--lbctl')], ['api', *expected])

    def test_daily_fuzz_seed_and_standalone_coverage(self):
        jobs = yaml.safe_load((ROOT / '.github/workflows/daily-endurance.yml').read_text())['jobs']
        job = jobs['fuzz-contracts']
        self.assertNotIn('needs', job)
        command = next(step['run'] for step in job['steps'] if step.get('id') == 'execute')
        with tempfile.TemporaryDirectory() as directory:
            capture = 'uv() { printf "%s\\n" "$*" >> calls.txt; }\n'
            subprocess.run(
                ['bash', '-e', '-c', capture + command],
                cwd=directory,
                check=True,
                env={**os.environ, 'GITHUB_RUN_ID': '123456', 'LBCTL_BIN': 'lbctl'},
            )
            calls = [shlex.split(line) for line in (Path(directory) / 'calls.txt').read_text().splitlines()]
            root = Path(directory) / '.qa/daily-fuzz'
            self.assertEqual((root / 'daily-workload.txt').read_text(), 'fuzz\n')
            self.assertEqual((root / 'step-outcome.txt').read_text(), 'success\n')
            failed = subprocess.run(['bash', '-e', '-c', 'uv() { return 19; }\n' + command], cwd=directory)
            self.assertEqual(failed.returncode, 19)
            self.assertEqual((root / 'step-outcome.txt').read_text(), 'failure\n')
        seeded = [args for args in calls if '--fuzz-seed' in args]
        self.assertEqual(len(seeded), 1)
        args = seeded[0]
        self.assertEqual(args[args.index('--suite') + 1], 'fuzz')
        self.assertEqual(args[args.index('--fuzz-seed') + 1], '123456')
        self.assertIn('--collect-coverage', args)
        self.assertEqual(args[args.index('--output') + 1], '.qa/daily-fuzz/run')

        steps = {step.get('name'): step for step in job['steps']}
        upload = steps['Preserve fuzz verdicts, observations, and coverage']
        self.assertEqual(upload['with']['name'], 'daily-fuzz-${{ github.run_id }}-${{ github.run_attempt }}')
        self.assertIn('.qa/daily-fuzz/coverage/*', upload['with']['path'])
        self.assertEqual(upload['with']['retention-days'], 30)
        blackbox = steps['Publish blackbox contract coverage dashboard']
        self.assertEqual(blackbox['if'], 'always()')
        self.assertIn('--http-log .qa/daily-fuzz/run/core.log', blackbox['run'])
        core = steps['Publish E2E Core coverage report']
        self.assertEqual(core['if'], 'always()')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / '.qa/daily-fuzz'
            gate = root / 'run/gate'
            gate.mkdir(parents=True)
            (root / 'coverage').mkdir()
            (root / 'coverage/e2e-coverage-report.md').write_text('published')
            summary = Path(directory) / 'summary'

            def report():
                return subprocess.run(
                    ['bash', '-e', '-c', 'python() { return 0; }\n' + core['run']],
                    cwd=directory,
                    env={**os.environ, 'GITHUB_STEP_SUMMARY': str(summary)},
                    capture_output=True,
                ).returncode

            self.assertNotEqual(report(), 0)
            (gate / 'e2e-coverage.json').touch()
            self.assertNotEqual(report(), 0)
            (gate / 'e2e-coverage.json').write_text('{}')
            self.assertEqual(report(), 0)
            self.assertEqual(summary.read_text(), 'published')
            (gate / 'e2e-coverage-errors.json').write_text('[]')
            self.assertNotEqual(report(), 0)

    def test_summary_gate_matches_selected_jobs_and_fails_closed(self):
        command = next(
            step['run'] for step in JOBS['coverage']['steps'] if step.get('name') == 'Verify required test jobs'
        )
        jobs = set(JOBS['coverage']['needs']) - {'plan'}
        selection = {job: job in ('unit-shards', 'test', 'integration', 'api-contracts') for job in jobs}
        cases = [(None, 'success', True)]
        cases.extend(
            (job, status, False)
            for job in ('plan', 'unit-shards', 'test', 'integration', 'api-contracts')
            for status in ('failure', 'skipped', 'cancelled')
        )
        cases.extend(('postgres-contracts', status, False) for status in ('success', 'failure', 'cancelled'))
        for unsuccessful, status, expected in cases:
            with self.subTest(job=unsuccessful, status=status):
                needs = {job: {'result': 'success' if selection[job] else 'skipped'} for job in jobs}
                needs['plan'] = {'result': 'success', 'outputs': {'selection': json.dumps(selection)}}
                if unsuccessful:
                    needs[unsuccessful]['result'] = status
                with tempfile.NamedTemporaryFile() as summary:
                    result = subprocess.run(
                        ['bash', '-eo', 'pipefail', '-c', command],
                        cwd=ROOT,
                        env={**os.environ, 'NEEDS_JSON': json.dumps(needs), 'GITHUB_STEP_SUMMARY': summary.name},
                        capture_output=True,
                        text=True,
                    )
                self.assertEqual(result.returncode, 0 if expected else 1, result.stderr)

    def test_schedule_reason_producers_select_the_telemetry_contract(self):
        for source in ('schedule/engine.py', 'persistence/repositories/schedule.py', 'platform/schedule_delivery.py'):
            with self.subTest(source=source):
                targets, _ = select_core_tests([f'src/langbot/pkg/{source}'], False, ROOT)
                contract = Path('tests/unit_tests/telemetry/test_schedule_usage.py')
                self.assertTrue(any(contract.is_relative_to(target) for target in targets))

    def test_mapped_core_areas_avoid_full_fallback_while_foundations_stay_full(self):
        for source, expected_units, expected_integrations in (
            (
                'src/langbot/pkg/platform/adapters/whatsapp/adapter.py',
                {'tests/unit_tests/platform'},
                {'tests/integration/pipeline', 'tests/integration/platform'},
            ),
            (
                'src/langbot/pkg/plugin/handler.py',
                {'tests/unit_tests/plugin', 'tests/unit_tests/core'},
                {'tests/integration/plugin', 'tests/integration/pipeline'},
            ),
            (
                'src/langbot/pkg/message_policy/manager.py',
                {'tests/unit_tests/message_policy', 'tests/unit_tests/core'},
                {'tests/integration/persistence', 'tests/integration/pipeline'},
            ),
            (
                'src/langbot/pkg/skill/repository.py',
                {'tests/unit_tests/test_skill_repository.py', 'tests/unit_tests/core'},
                {'tests/integration/skill', 'tests/integration/plugin'},
            ),
            (
                'src/langbot/pkg/storage/content.py',
                {'tests/unit_tests/storage', 'tests/unit_tests/core'},
                {'tests/integration/storage', 'tests/integration/persistence'},
            ),
            (
                'src/langbot/pkg/workspace/mgr.py',
                {'tests/unit_tests/workspace', 'tests/unit_tests/cloud', 'tests/unit_tests/vector'},
                {'tests/integration/pipeline', 'tests/integration/plugin', 'tests/integration/vector'},
            ),
            (
                'src/langbot/pkg/alerts/render.py',
                {'tests/unit_tests/test_workspace_alerts.py', 'tests/unit_tests/cloud'},
                {'tests/integration/api'},
            ),
            (
                'src/langbot/pkg/notification/mgr.py',
                {'tests/unit_tests/workspace', 'tests/unit_tests/cloud', 'tests/unit_tests/core'},
                {'tests/integration/api'},
            ),
        ):
            with self.subTest(source=source):
                targets, integrations = select_core_tests([source], False, ROOT)
                self.assertTrue(expected_units <= set(targets), expected_units - set(targets))
                self.assertTrue(expected_integrations <= set(integrations), expected_integrations - set(integrations))
                self.assertNotEqual(targets, FULL[0])
        for foundation in (
            'src/langbot/pkg/i18n/messages.py',
            'src/langbot/pkg/persistence/mgr.py',
            'src/langbot/pkg/utils/httpclient.py',
            'src/langbot/pkg/core/app.py',
        ):
            with self.subTest(foundation=foundation):
                self.assertEqual(select_core_tests([foundation], False, ROOT), FULL)

    def test_local_agent_contracts_runs_in_parallel_with_e2e_and_is_gated(self):
        local_agent = JOBS['local-agent-contracts']
        self.assertEqual(local_agent['needs'], 'plan')
        self.assertIn("fromJSON(needs.plan.outputs.selection)['local-agent-contracts']", local_agent['if'])
        self.assertIn('local-agent-contracts', JOBS['coverage']['needs'])
        local_steps = [step.get('run', '') for step in local_agent['steps']]
        self.assertTrue(any('--required-suite local_agent' in run for run in local_steps))
        self.assertFalse(any('pnpm' in run for run in local_steps))
        e2e_steps = [step.get('run', '') for step in JOBS['e2e']['steps']]
        self.assertFalse(any('--required-suite local_agent' in run for run in e2e_steps))

        flags = ('CORE', 'CORE_FULL', 'SDK', 'COMPATIBILITY', 'PERSISTENCE', 'PERMISSIONS', 'BOX', 'FRONTEND')
        for paths, selected, expect_e2e, expect_local_agent in (
            (['web/src/app/page.tsx'], {'FRONTEND'}, True, False),
            (['src/langbot/pkg/box/service.py'], {'CORE', 'BOX', 'SDK', 'PERMISSIONS'}, True, True),
            (['src/langbot/pkg/discover/discover.py'], {'CORE'}, False, False),
            (['src/langbot/pkg/telemetry/heartbeat.py'], {'CORE'}, True, False),
            (['src/langbot/pkg/core/heartbeat.py'], {'CORE', 'SDK'}, True, True),
        ):
            with self.subTest(paths=paths), tempfile.NamedTemporaryFile() as output:
                subprocess.run(
                    [sys.executable, 'tools/ci_core_tests.py', 'plan'],
                    cwd=ROOT,
                    env={
                        **os.environ,
                        **{flag: json.dumps(flag in selected) for flag in flags},
                        'CHANGED_PATHS': json.dumps(paths),
                        'GITHUB_EVENT_NAME': 'pull_request',
                        'GITHUB_OUTPUT': output.name,
                    },
                    check=True,
                    capture_output=True,
                )
                results = dict(line.split('=', 1) for line in Path(output.name).read_text().splitlines())
                selection = json.loads(results['selection'])
                self.assertEqual(selection['e2e'], expect_e2e)
                self.assertEqual(selection['local-agent-contracts'], expect_local_agent)
                heartbeat = paths[0].endswith('/heartbeat.py')
                if heartbeat:
                    self.assertEqual(json.loads(results['startup_lanes'])[-2:], ['telemetry', 'permissions'])
                    self.assertTrue(selection['postgres-contracts'])

    def test_pr_workflows_protect_non_pr_runs_from_cancellation(self):
        for filename in ('run-tests.yml', 'core-smoke.yml'):
            with self.subTest(workflow=filename):
                workflow = yaml.safe_load((ROOT / '.github/workflows' / filename).read_text())
                concurrency = workflow['concurrency']
                self.assertEqual(concurrency['cancel-in-progress'], "${{ github.event_name == 'pull_request' }}")
                self.assertIn('github.event.pull_request.number || github.run_id', concurrency['group'])


if __name__ == '__main__':
    unittest.main()
