"""Daily cases are mandatory when selected. Skips and missing evidence are not passes."""

import json
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from xml.etree import ElementTree as ET

import yaml


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / '.github/workflows'
HISTORY = runpy.run_path(str(ROOT / 'scripts/gates/check_regression_history.py'))


def workflow(name):
    return yaml.safe_load((WORKFLOWS / (name + '.yml')).read_text())


class DailyJourneyTests(unittest.TestCase):
    def test_no_additional_pr_workers(self):
        jobs = workflow('daily-endurance')['jobs']
        for job in ('user-journeys', 'agent-team', 'real-clock-soak', 'external-runners-protocol'):
            self.assertIn(job, jobs['verdict']['needs'])
            triggers = yaml.safe_load((ROOT / jobs[job]['uses']).read_text())[True]
            self.assertEqual(set(triggers), {'workflow_call', 'workflow_dispatch'})
        self.assertIn("github.event_name == 'schedule'", jobs['real-clock-soak']['if'])
        self.assertNotIn('inputs.extended_load', jobs['real-clock-soak']['if'])
        self.assertFalse(
            workflow('daily-endurance')[True]['workflow_dispatch']['inputs']['include_long_soak']['default']
        )

    def test_public_and_database_journeys_reuse_daily_workers(self):
        daily = workflow('daily-endurance')['jobs']
        core = workflow('run-tests')
        self.assertTrue(daily['core-matrix']['with']['daily_public'])
        self.assertFalse(core[True]['workflow_call']['inputs']['daily_public']['default'])
        for job, suite, condition in (
            (core['jobs']['e2e'], 'daily_public', 'inputs.daily_public'),
            (
                workflow('test-migrations')['jobs']['test-migrations-postgres'],
                'daily_postgres',
                "github.event_name != 'pull_request'",
            ),
        ):
            (step,) = [s for s in job['steps'] if '--required-suite ' + suite in s.get('run', '')]
            self.assertIn(condition, step['if'])
            self.assertIn('!cancelled()', step['if'])
            ready = 'built' if suite == 'daily_public' else 'pg_ready'
            self.assertIn(f"steps.{ready}.outcome == 'success'", step['if'])
            self.assertIn(ready, [s.get('id') for s in job['steps'][: job['steps'].index(step)]])
            self.assertIn('tools/verify_junit.py', step['run'])
            self.assertNotIn('continue-on-error', step)

    def test_valkey_pull_falls_back_to_the_same_digest_and_fails_closed(self):
        steps = workflow('daily-journeys')['jobs']['valkey']['steps']
        pull = next(step for step in steps if step.get('id') == 'bundle')
        self.assertNotIn('continue-on-error', pull)
        stub = """
        timeout() { shift; "$@"; }
        docker() {
            [[ "$1" == pull ]] || return 2
            echo "$2" >> pulls
            [[ "$2" == "$AVAILABLE"/* ]]
        }
        """
        for available in ('ghcr.io', 'public.ecr.aws', 'neither'):
            with self.subTest(available=available), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / 'out'
                result = subprocess.run(
                    ['bash', '-ec', stub + pull['run']],
                    env={**os.environ, 'AVAILABLE': available, 'GITHUB_OUTPUT': str(output)},
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                )
                pulls = (Path(tmp) / 'pulls').read_text().splitlines()
                self.assertEqual(len(pulls), 1 if available == 'ghcr.io' else 2)
                self.assertRegex(pulls[0], r'^ghcr\.io/valkey-io/valkey-bundle:9\.1\.0@sha256:[0-9a-f]{64}$')
                if len(pulls) == 2:
                    self.assertEqual(pulls[1], 'public.ecr.aws/valkey/' + pulls[0].split('/')[-1])
                if available == 'neither':
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(output.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(output.read_text().strip(), 'image=' + pulls[-1])

    def test_valkey_index_checks_cannot_skip_the_server(self):
        job = workflow('daily-journeys')['jobs']['valkey']
        self.assertNotIn('services', job)
        (check,) = [s for s in job['steps'] if 'test_valkey_search.py' in s.get('run', '')]
        self.assertNotIn('continue-on-error', check)
        self.assertEqual(check['env']['VALKEY_IMAGE'], '${{ steps.bundle.outputs.image }}')
        self.assertIn('docker network create --internal', check['run'])
        self.assertIn('docker create --pull never --network "$network" "$VALKEY_IMAGE"', check['run'])
        self.assertNotRegex(check['run'], r'\s(-p|-P|--publish|--publish-all)(\s|=)')
        self.assertIn('trap cleanup EXIT', check['run'])
        self.assertIn('valkey-cli INFO modules', check['run'])
        self.assertIn('TEST_VALKEY_URL="valkey://${host:?', check['run'])
        self.assertIn('xfail_strict=true', check['run'])
        self.assertIn('tools/verify_junit.py valkey.xml', check['run'])

    def test_browser_journeys_are_isolated_and_report_every_feature(self):
        job = workflow('daily-journeys')['jobs']['browser']
        steps = job['steps']
        commands = '\n'.join(step.get('run', '') for step in steps)
        self.assertIn('playwright install --with-deps chromium', commands)
        self.assertIn('pnpm build', commands)
        self.assertIn('core/previous-*/*.log', commands)
        self.assertIn('scripts.gates.check_browser_journeys', commands)
        self.assertIn('--coverage .qa/browser/browser-coverage.json', commands)
        self.assertIn('--expected-anomalies .qa/browser/expected-log-anomalies.jsonl', commands)
        details = next(step for step in steps if '--blocked-logs' in step.get('run', ''))
        self.assertIn("steps.browser_logs.outcome == 'failure'", details['if'])
        self.assertIn('GITHUB_STEP_SUMMARY', details['run'])
        self.assertEqual(
            steps[-1]['with']['path'].splitlines(), ['.qa/browser/results/*.json', '.qa/browser/browser-coverage.json']
        )
        self.assertFalse(any(s.get('continue-on-error') for s in steps))
        catalog = json.loads((ROOT / 'tests/daily/browser_cases.json').read_text())
        self.assertEqual(
            set(catalog),
            {
                'assistant',
                'bot',
                'console',
                'dispatch',
                'extensions',
                'knowledge',
                'workspace',
                'media',
                'models',
                'pluginpages',
                'editors',
                'sequences',
                'migration',
                'dismissal',
                'commands',
                'devices',
                'authenticator',
                'sandbox',
                'spaceinit',
                'connected',
                'accounts',
                'registration',
                'platform',
                'catalog',
                'chatmigration',
                'discovery',
                'restore',
                'sharing',
                'survey',
            },
        )
        specs = {p.name for p in (ROOT / 'web/tests/daily').glob('*.spec.ts')}
        self.assertEqual(specs, {name + '.spec.ts' for name in catalog} | {'public-journeys.spec.ts'})
        for group, names in catalog.items():
            self.assertTrue(names)
            self.assertEqual(len(names), len(set(names)))
            self.assertTrue((ROOT / 'web/tests/daily' / (group + '.spec.ts')).is_file())

    def test_pr_browser_reuses_the_build_and_keeps_diagnostics_private(self):
        jobs = workflow('run-tests')['jobs']
        self.assertEqual(jobs['plan']['outputs']['browser_groups'], '${{ steps.plan.outputs.browser_groups }}')
        steps = jobs['e2e']['steps']
        selected = next(s for s in steps if s.get('id') == 'browser_pr')
        for condition in (
            "github.event_name == 'pull_request'",
            "matrix.lane == 'browser'",
            "steps.built.outcome == 'success'",
        ):
            self.assertIn(condition, selected['if'])
        self.assertIn('tests/daily/test_browser_journeys.py --required-suite browser_pr', selected['run'])
        self.assertIn('--groups "$PR_BROWSER_GROUPS" --nodes', selected['run'])
        self.assertIn('pytest "${targets[@]}"', selected['run'])
        self.assertIn('tools/verify_junit.py .qa/browser/journeys.xml', selected['run'])
        checks = [s for s in steps if 'steps.browser_pr.outcome' in s.get('if', '')]
        commands = '\n'.join(s.get('run', '') for s in checks)
        self.assertIn('check_browser_journeys .qa/browser/results --pr', commands)
        receipts = next(s for s in checks if '--junit .qa/browser/journeys.xml' in s.get('run', ''))
        for step in (selected, receipts):
            self.assertEqual(step['env']['PR_BROWSER_GROUPS'], '${{ needs.plan.outputs.browser_groups }}')
            self.assertIn('${PR_BROWSER_GROUPS:?', step['run'])
        self.assertIn('tools.runners.log_scan', commands)
        self.assertIn('core/previous-*/*.log', commands)
        self.assertFalse(any(s.get('continue-on-error') for s in [selected, *checks]))
        (upload,) = [s for s in checks if 'uses' in s]
        self.assertIn('--coverage .qa/browser/browser-coverage.json', commands)
        self.assertEqual(
            upload['with']['path'].splitlines(), ['.qa/browser/results/*.json', '.qa/browser/browser-coverage.json']
        )

    def test_pr_browser_plan_rejects_empty_duplicate_and_unapproved_groups(self):
        select = runpy.run_path(str(ROOT / 'scripts/gates/check_browser_journeys.py'))['pr_groups']
        allowed = ('dispatch', 'knowledge', 'models')
        self.assertEqual(select('"all"', allowed), allowed)
        self.assertEqual(select('["dispatch","models"]', allowed), ['dispatch', 'models'])
        for invalid in ('', '[]', 'null', '{}', '"dispatch"', '["console"]', '["models","models"]', '[["models"]]'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                select(invalid, allowed)

    def test_pr_browser_junit_must_match_the_selected_wrappers(self):
        verify = runpy.run_path(str(ROOT / 'scripts/gates/check_browser_journeys.py'))['check_junit_groups']
        selected = ['dispatch', 'models']
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder) / 'journeys.xml'
            for names in ([], ['models'], ['models', 'models'], ['knowledge', 'models'], list(reversed(selected))):
                with self.subTest(names=names):
                    suite = ET.Element('testsuite')
                    for name in names:
                        ET.SubElement(
                            suite,
                            'testcase',
                            classname='tests.daily.test_browser_journeys',
                            name=f'test_browser_roundtrip[{name}]',
                        )
                    ET.ElementTree(suite).write(report)
                    if sorted(names) == selected:
                        verify(report, selected)
                    else:
                        with self.assertRaises(ValueError):
                            verify(report, selected)

    def test_browser_log_origins_follow_the_aggregate_gate_without_exposing_messages(self):
        from tools.base.log_scan import scan

        explain = runpy.run_path(str(ROOT / 'scripts/gates/check_browser_journeys.py'))['explain_log_failures']
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            case = work / 'test_browser_workspace0'
            core = case / 'core'
            previous = core / 'previous-0'
            previous.mkdir(parents=True)
            (case / 'feature').write_text('workspace')
            (work / 'test_browser_workspacecurrent').symlink_to(case, target_is_directory=True)
            logs = [d / 'langbot.stdout.log' for d in (previous, core)]
            for log in logs:
                log.write_text('[2026-12-22 03:12:01] [1] [ERROR] private user content\n')
            # This error is allowed once, but not once in every generation.
            report = scan([(log, log.stem) for log in logs], [{'pattern': '*', 'max_count': 1}], [])
            output = StringIO()
            with redirect_stdout(output):
                explain(work, report, {'workspace'})
            summary = output.getvalue()
            for generation in (0, 1):
                self.assertEqual(summary.count(f'| workspace | Core {generation} | 1 | error | 1 |'), 1)
            self.assertIn('03:12:01', summary)
            self.assertNotIn('private user content', summary)
            self.assertNotIn(folder, summary)

    def test_generated_browser_actions_are_deterministic_bounded_and_valid(self):
        from tests.daily.browser_sequences import plan

        for invalid in (True, -1, 2**63, '1', None):
            with self.assertRaises(ValueError):
                plan(invalid)
        self.assertNotEqual(plan(1), plan(2))
        for seed in [*range(100), 2**63 - 1]:
            actions = plan(seed)
            self.assertEqual(actions, plan(seed))
            for tab in (0, 1):
                edits = [op for index, op in actions['edits'] if index == tab]
                self.assertCountEqual(edits, ['draft', 'rename', 'cancel'] * 2 + ['save', 'reload'])
                turns = [op for index, op in actions['messages'] if index == tab]
                self.assertCountEqual(turns, ['send'] * 3 + ['reset', 'reload', 'reload'])
                self.assertLess(turns.index('send'), turns.index('reset'))
            size = 1
            for index, op in actions['copies']:
                self.assertIn(index, range(size))
                if op == 'delete':
                    self.assertNotEqual(index, 0)
                    size -= 1
                elif op == 'copy':
                    size += 1
            self.assertEqual(size, 2)

    def test_browser_sequence_receipt_must_match_its_seed_and_all_actions(self):
        from tests.daily.browser_sequences import expected_steps, plan

        check = runpy.run_path(str(ROOT / 'scripts/gates/check_browser_journeys.py'))['check']
        steps = expected_steps(plan(101))
        self.assertEqual(len(steps), 37)
        receipt = {
            'passed': True,
            'seed': 101,
            'cases': [{'name': 'cycle', 'status': 'passed'}],
            'restarts': [{'mode': 'restart', 'exit_code': 0, 'termination': 'stopped', 'runner_reply': True}],
        }
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            directory = Path(folder)

            def verify(items):
                (directory / 'sequences.json').write_text(json.dumps(dict(receipt, steps=items)))
                check(directory, {'sequences': ['cycle']})

            verify(steps)
            for bad in ([], steps[:-1], steps + steps[:1], steps[::-1], expected_steps(plan(102))):
                with self.assertRaises(ValueError):
                    verify(bad)

    def test_required_browser_routes_must_succeed_in_the_owning_group(self):
        check = runpy.run_path(str(ROOT / 'scripts/gates/check_browser_journeys.py'))['check']
        routes = json.loads((ROOT / 'tests/daily/browser_routes.json').read_text())
        catalog = json.loads((ROOT / 'tests/daily/browser_cases.json').read_text())
        self.assertTrue(routes)
        self.assertLessEqual(routes.keys(), catalog.keys())
        for expected in routes.values():
            self.assertTrue(expected)
            self.assertEqual(len(set(expected)), len(expected))

        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            directory = Path(folder)
            required = {'commands': ['retry'], 'bot': ['read']}
            route = 'POST /api/v1/bots/<bot_uuid>/platform-commands/sync'

            def record(group, http):
                evidence = {
                    'passed': True,
                    'cases': [{'name': required[group][0], 'status': 'passed', 'http': http}],
                    'restarts': [{'mode': 'restart', 'exit_code': 0, 'termination': 'stopped', 'runner_reply': True}],
                }
                (directory / f'{group}.json').write_text(json.dumps(evidence))

            record('bot', {route: [200]})
            record('commands', {route: [400, 204]})
            check(directory, required)
            for http in ({}, {route: [400]}, {route.replace('POST', 'GET'): [200]}):
                record('commands', http)
                with self.assertRaisesRegex(ValueError, 'Missing browser 2xx responses.*platform-commands/sync'):
                    check(directory, required)

    def test_browser_votes_require_every_case_restart_and_receiver(self):
        check = runpy.run_path(str(ROOT / 'scripts/gates/check_browser_journeys.py'))['check']
        catalog = {'console': ['save', 'read']}
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with self.assertRaises(ValueError):
                check(directory, catalog)
            for fault in (
                'none',
                'duplicate',
                'skip',
                'receiver',
                'missing',
                'crash',
                'reply',
                'forced',
                'terminated',
                'bad_status',
                'bad_crash',
                'false_code',
            ):
                with self.subTest(fault=fault):
                    cases = [{'name': name, 'status': 'passed'} for name in catalog['console']]
                    if fault == 'duplicate':
                        cases[0] = cases[1]
                    if fault == 'skip':
                        cases[1]['status'] = 'skipped'
                    restarts = [
                        {
                            'mode': 'restart',
                            'exit_code': {'forced': -9, 'terminated': -15, 'false_code': False}.get(fault, 0),
                            'termination': 'forced' if fault == 'bad_status' else 'stopped',
                            'runner_reply': fault != 'reply',
                        },
                        {
                            'mode': 'crash',
                            'exit_code': 0 if fault == 'crash' else -9,
                            'termination': 'stopped' if fault == 'bad_crash' else 'crash',
                            'runner_reply': True,
                        },
                    ]
                    evidence = {
                        'cases': cases,
                        'passed': fault != 'receiver',
                        'restarts': restarts[:-1] if fault == 'missing' else restarts,
                    }
                    (directory / 'console.json').write_text(json.dumps(evidence))
                    if fault == 'none':
                        check(directory, catalog)
                    else:
                        with self.assertRaises(ValueError):
                            check(directory, catalog)

    def test_semantic_suite_keeps_a_replay_seed_and_requires_its_report(self):
        steps = workflow('daily-journeys')['jobs']['journeys']['steps']
        semantic = next(step for step in steps if '--required-suite daily_semantic' in step.get('run', ''))
        self.assertEqual(semantic['env']['SEMANTIC_SEED'], '${{ github.run_id }}')
        self.assertIn('--hypothesis-seed="$SEMANTIC_SEED"', semantic['run'])
        self.assertIn('.qa/journeys/semantic-seed.txt', semantic['run'])
        self.assertIn('tests/daily/semantic', semantic['run'])
        self.assertFalse(semantic.get('continue-on-error'))
        verify = next(step for step in steps if 'tools/verify_junit.py' in step.get('run', ''))
        self.assertIn('.qa/journeys/semantic.xml', semantic['run'])
        self.assertIn('.qa/journeys/semantic.xml', verify['run'])
        self.assertNotIn('daily_semantic', (WORKFLOWS / 'run-tests.yml').read_text())

    def test_im_probes_publish_replayable_daily_findings(self):
        steps = workflow('daily-journeys')['jobs']['journeys']['steps']
        (probe,) = [s for s in steps if 'tests.daily.semantic.im_boundaries' in s.get('run', '')]
        self.assertEqual(probe['env']['SEMANTIC_SEED'], '${{ github.run_id }}')
        self.assertIn('--seed "$SEMANTIC_SEED"', probe['run'])
        self.assertIn('--output .qa/journeys/im-boundaries.json', probe['run'])
        self.assertIn('GITHUB_STEP_SUMMARY', probe['run'])
        self.assertIn('pipefail', probe['run'])
        self.assertFalse(probe.get('continue-on-error'))
        self.assertNotIn('im_boundaries', (WORKFLOWS / 'run-tests.yml').read_text())

    def test_required_contracts_and_diagnostics(self):
        for filename, job, suites in (
            ('daily-agent-team', 'team', ('agent_team_journey',)),
            ('daily-journeys', 'journeys', ('daily_journey', 'historical_escapes', 'daily_semantic')),
            ('daily-journeys', 'lifecycle', ()),
            ('daily-journeys', 'browser', ('daily_browser',)),
        ):
            steps = workflow(filename)['jobs'][job]['steps']
            commands = '\n'.join(step.get('run', '') for step in steps)
            for suite in suites:
                self.assertIn('--required-suite ' + suite, commands)
            self.assertIn('tools/verify_junit.py', commands)
            self.assertIn('tools.runners.log_scan', commands)
            self.assertTrue(any(step.get('uses', '').startswith('actions/upload-artifact@') for step in steps))

    def test_history_has_16_distinct_reports_and_daily_owners(self):
        expected = {
            '2582',
            '2707',
            '2712',
            '2720',
            '2814',
            '2850',
            '2890',
            '2999',
            '3021',
            '3060',
            '3274',
            '3351',
            '3435',
            '3517',
            '3702',
            '3728',
        }
        required = HISTORY['REQUIRED']
        self.assertEqual(set().union(*required.values()), expected)
        self.assertEqual(sum(map(len, required.values())), len(expected))
        for group, filename in [
            ('core', 'run-tests'),
            ('local-agent', 'plugins-runner-tests'),
            ('runner', 'plugins-runner-tests'),
            ('browser', 'frontend-tests'),
            ('protocol', 'external-runner-protocol'),
        ]:
            steps = [
                s
                for job in workflow(filename)['jobs'].values()
                for s in job['steps']
                if 'check_regression_history.py ' + group + ' ' in s.get('run', '')
            ]
            self.assertEqual(len(steps), 1)
            self.assertIn("github.event_name == 'schedule'", steps[0]['if'])

    def test_absent_duplicate_and_nonpassing_cases_block_their_issue(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'results.xml'
            for group, issues in HISTORY['REQUIRED'].items():
                for outcome in ('ok', 'absent', 'duplicate', 'skipped', 'failure', 'error'):
                    with self.subTest(group=group, outcome=outcome):
                        report = ET.Element('testsuite')
                        for names in issues.values():
                            for name in names:
                                case = ET.SubElement(report, 'testcase', name=name)
                            if outcome == 'absent':
                                report.remove(case)
                            elif outcome == 'duplicate':
                                ET.SubElement(report, 'testcase', name=case.get('name'))
                            elif outcome != 'ok':
                                ET.SubElement(case, outcome)
                        ET.ElementTree(report).write(path)
                        verdict = HISTORY['evaluate'](group, path)
                        self.assertEqual(
                            {key for key, v in verdict.items() if v}, set() if outcome == 'ok' else set(issues)
                        )

    def test_performance_status_is_distinct_from_execution(self):
        steps = workflow('daily-endurance')['jobs']['coverage']['steps']
        command = next(s['run'] for s in steps if s.get('id') == 'performance')
        for pair, expected in [
            (['PASS', 'PASS'], 'PASS'),
            (['PASS', 'BASELINE_ONLY'], 'BASELINE_ONLY'),
            (['PASS'], 'INCOMPLETE'),
            (['REGRESSION', 'INCOMPLETE'], 'REGRESSION'),
            (['PASS', 'other'], 'INCOMPLETE'),
        ]:
            with self.subTest(pair=pair), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                directory = root / '.qa/performance'
                directory.mkdir(parents=True)
                for backend, status in zip(['sqlite', 'postgresql'], pair):
                    (directory / (backend + '.json')).write_text(json.dumps({'status': status}))
                output = root / 'output'
                subprocess.run(
                    ['bash', '-ec', command],
                    cwd=root,
                    check=True,
                    env={
                        **os.environ,
                        'GITHUB_OUTPUT': str(output),
                        'COMPARE_OPENSANDBOX': 'false',
                        'COMPARE_NIGHTLY': 'true',
                    },
                )
                self.assertEqual(output.read_text().strip(), 'status=' + expected)
