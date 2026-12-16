"""Exercise the Daily gate with independent requests, counters and workflow fixtures."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from tools.capabilities.endurance_baseline import compare_endurance

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = yaml.safe_load((REPO / '.github/workflows/daily-endurance.yml').read_text())['jobs']
PHASE = dict(
    name='mixed-pressure', duration_seconds=900, rps=6, workers=20, groups=24, members_per_group=3, cooldown_seconds=90
)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == '.jsonl':
        path.write_text(''.join(json.dumps(row) + '\n' for row in data))
    else:
        path.write_text(json.dumps(data))


def prepare(root, identity, *, count=180, elapsed=910, latency=5, gc=1, peak=100, recovery=100, late=False):
    gate = root / 'gate'
    suite = gate / 'suite'
    directory = suite / 'mixed-pressure'
    write(root / 'plugins/manifest.json', {'plugins': [{'id': 'LangBot/LocalAgent', 'version': '1.0'}]})
    write(gate / 'gate.json', dict(suite='endurance', passed=True, database_backend='postgresql', box_backend='docker'))
    write(gate / 'mixed.json', dict(passed=True))
    write(gate / 'run-manifest.json', dict(run_id=identity, completeness='complete'))
    write(suite / 'summary.json', dict(passed=True, performance_mode='observe', phases=[dict(name=PHASE['name'])]))
    write(
        suite / 'workload.json',
        dict(
            verified_runs=True,
            phases=[PHASE],
            observer_host=dict(machine='x86_64', name='test', cpus=4),
            oracle_sha256={'oracle': 'contract'},
            mock_scenarios_sha256='stimulus',
            timing_contract='v1',
            cases=['chat', 'box', 'rag_chat'],
            resources=['mock'],
        ),
    )
    write(
        directory / 'summary.json',
        dict(
            requests=count,
            successful_requests=count,
            verified_runs=count,
            runner_requests=count,
            request_limit=None,
            planned_requests=5400,
            delivery_ratio=count / 5400,
            ledger_closeout={'matched': True},
            verification_enabled=True,
            groups=dict(configured=24, members_per_group=3),
            cooldown_seconds=90,
            workers=20,
            target_rps=6,
            duration_requested_seconds=900,
            load_elapsed_seconds=elapsed,
            # Deliberately identical summaries. The gate must read raw receipts.
            cases={'chat': {'p95_seconds': 1}},
            achieved_rps=6,
        ),
    )
    write(
        directory / 'requests.jsonl',
        [
            dict(
                run={'run_id': f'{identity}-{i}'},
                status='ok',
                case=('chat', 'box', 'rag_chat')[i % 3],
                elapsed=(600 if late else 900) * i / count,
                seconds=latency if i % 3 == 1 else 2,
            )
            for i in range(count)
        ],
    )
    samples = []
    for t in range(0, int(elapsed) + 90, 5):
        health = (
            {} if gc is None else {f'body.resources.gc.process.gen{gen}.duration_ms_total': t * gc for gen in range(3)}
        )
        rss = peak if t < elapsed else recovery
        samples.append(
            dict(
                phase='load' if t < elapsed else 'cooldown',
                elapsed=t,
                health={'core': health},
                targets={name: {'rss_bytes': rss} for name in ('core', 'runtime', 'box')},
            )
        )
    write(directory / 'resources.jsonl', samples)


class DailyBaselineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.before, self.after = self.temp / 'old', self.temp / 'new'
        self.phase = self.after / 'gate/suite/mixed-pressure'
        self.profile = self.temp / 'profile.json'
        write(self.profile, {'phases': [PHASE]})
        prepare(self.before, 'old')
        prepare(self.after, 'new')

    def compare(self, *, hosted=False):
        return compare_endurance(self.before, self.after, backend='postgresql', profile=self.profile, hosted=hosted)

    def test_observe_cannot_hide_delivery_throughput_tail_memory_gc_or_sustained_regressions(self):
        self.assertTrue(self.compare()['passed'])
        self.assertIn('target RPS', ' '.join(self.compare()['warnings']))
        for mutation, metric in [
            ({'count': 150}, 'delivery_ratio'),
            ({'elapsed': 1100}, 'success_rps'),
            ({'latency': 7}, 'box/http_p95_s'),
            ({'peak': 112}, 'core/peak_rss_bytes'),
            ({'recovery': 115}, 'runtime/cooldown_rss_bytes'),
            ({'gc': 1.2}, 'core/gc_ms_per_ok'),
            ({'late': True}, 'second_half_dispatch_rps'),
        ]:
            with self.subTest(metric=metric):
                prepare(self.after, 'new', **mutation)
                result = self.compare()
                self.assertEqual(result['status'], 'REGRESSION', result)
                self.assertEqual(result['metrics'][f'mixed-pressure/{metric}']['status'], 'REGRESSION')

    def test_only_legacy_baseline_may_lack_gc(self):
        prepare(self.before, 'old', gc=None)
        result = self.compare()
        self.assertTrue(result['passed'], result)
        self.assertIn('GC comparison unavailable', ' '.join(result['warnings']))
        prepare(self.after, 'new', latency=9)
        self.assertEqual(self.compare()['status'], 'REGRESSION')
        prepare(self.after, 'new', gc=None)
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')
        prepare(self.before, 'old')
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')

    def test_counter_resets_and_partial_baselines_are_incomplete(self):
        for root in [self.before, self.after]:
            path = root / 'gate/suite/mixed-pressure/resources.jsonl'
            original = path.read_text()
            samples = [json.loads(line) for line in original.splitlines()]
            samples[20]['health']['core']['body.resources.gc.process.gen2.duration_ms_total'] = 0
            write(path, samples)
            self.assertEqual(self.compare()['status'], 'INCOMPLETE')
            del samples[20]['health']['core']['body.resources.gc.process.gen2.duration_ms_total']
            write(path, samples)
            self.assertEqual(self.compare()['status'], 'INCOMPLETE')
            path.write_text(original)

    def test_missing_baseline_duplicate_run_insufficient_samples_and_changed_contract(self):
        prepare(self.after, 'old')
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')
        prepare(self.after, 'new', count=87)
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')
        prepare(self.after, 'new')
        path = self.after / 'gate/suite/workload.json'
        workload = json.loads(path.read_text())
        workload['observer_host']['name'] = 'other'
        write(path, workload)
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')
        self.assertTrue(self.compare(hosted=True)['passed'])
        workload['observer_host']['cpus'] = 16
        write(path, workload)
        result = self.compare(hosted=True)
        self.assertEqual(result['status'], 'INCOMPLETE')
        self.assertIn('observer_host', result['missing'][0])
        workload['observer_host']['cpus'] = 4
        workload['mock_scenarios_sha256'] = 'changed'
        write(path, workload)
        self.assertEqual(self.compare(hosted=True)['status'], 'INCOMPLETE')
        workload['oracle_sha256'] = {'oracle': 'changed'}
        write(path, workload)
        write(self.after / 'plugins/manifest.json', {'plugins': [{'id': 'LangBot/LocalAgent', 'version': '1.1'}]})
        result = self.compare(hosted=True)
        self.assertEqual(result['status'], 'INCOMPLETE')
        self.assertIn('mock_scenarios_sha256, oracle_sha256, plugins', result['missing'][0])
        prepare(self.after, 'new')
        self.before.rename(self.temp / 'away')
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')

    def test_bad_ledger_tampered_counts_and_receipts_do_not_pass(self):
        path = self.phase / 'summary.json'
        original = json.loads(path.read_text())
        for mutation in [
            dict(verified_runs=179),
            dict(ledger_closeout={'matched': False}),
            dict(load_elapsed_seconds=899),
            dict(delivery_ratio=1),
            dict(target_rps=2),
            dict(groups={'configured': 1}),
            dict(load_elapsed_seconds=955),
        ]:
            write(path, {**original, **mutation})
            self.assertEqual(self.compare()['status'], 'INCOMPLETE')
        write(path, original)
        path = self.phase / 'requests.jsonl'
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for bad in [dict(status='failed'), dict(run=rows[1]['run']), dict(seconds=0), dict(seconds=999)]:
            write(path, [{**rows[0], **bad}, *rows[1:]])
            self.assertEqual(self.compare()['status'], 'INCOMPLETE')

    def test_incomplete_manifest_or_failed_business_gate_cannot_be_a_baseline(self):
        for name, changes in [
            ('run-manifest.json', dict(completeness='incomplete')),
            ('mixed.json', dict(passed=False)),
            ('gate.json', dict(database_backend='sqlite')),
        ]:
            prepare(self.before, 'old')
            path = self.before / 'gate' / name
            write(path, {**json.loads(path.read_text()), **changes})
            self.assertEqual(self.compare()['status'], 'INCOMPLETE')

    def test_cli_resolves_extracted_daily_layout_and_nonzero_verdict(self):
        report = self.temp / 'result.json'
        command = [
            sys.executable,
            '-m',
            'tools.runners.endurance_baseline',
            str(self.before),
            str(self.after),
            '--backend',
            'postgresql',
            '--profile',
            str(self.profile),
            '--output',
            str(report),
        ]
        self.after.rename(self.temp / 'staging')
        dest = self.after / 'daily-pg/mixed/run'
        dest.parent.mkdir(parents=True)
        (self.temp / 'staging').rename(dest)
        result = subprocess.run(command, cwd=REPO, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        (dest / 'gate/suite/mixed-pressure/resources.jsonl').unlink()
        result = subprocess.run(command, cwd=REPO, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(report.read_text())['status'], 'INCOMPLETE')

    def test_workflow_requires_both_reports_and_propagates_failure(self):
        job = WORKFLOW['coverage']
        self.assertIn('coverage', WORKFLOW['verdict']['needs'])
        self.assertEqual(job['permissions']['actions'], 'read')
        self.assertIn("github.event_name == 'schedule'", job['env']['COMPARE_NIGHTLY'])
        step = next(s for s in job['steps'] if s.get('name') == 'Gate mixed load against the previous Daily')
        self.assertNotIn('continue-on-error', step)
        env = dict(os.environ, WORKLOAD='all', PYTHONPATH=str(REPO), GITHUB_STEP_SUMMARY=str(self.temp / 'summary.md'))
        proc = subprocess.run(['bash', '-c', step['run']], env=env, cwd=self.temp, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        for name in ('sqlite', 'postgresql'):
            report = self.temp / f'.qa/performance/{name}.json'
            self.assertEqual(json.loads(report.read_text())['status'], 'INCOMPLETE')

    def test_workflow_selects_an_earlier_scheduled_attempt_and_cannot_pin_itself(self):
        steps = WORKFLOW['coverage']['steps']
        step = next(s for s in steps if s.get('name') == 'Download scheduled Daily baseline')
        gh = self.temp / 'gh'
        gh.write_text(
            '#!/bin/bash\n'
            'echo "$@" >> calls\n'
            'if [[ "$3" == */jobs* ]]; then\n'
            '  cat passed-jobs\n'
            'elif [[ "$2" == --paginate ]]; then\n'
            '  for n in 49 48 40; do printf "daily-%s-1\\ndaily-pg-%s-2\\ndaily-pg-%s-1\\n" "$n" "$n" "$n"; done\n'
            'elif [[ "$1" == api ]]; then\n'
            '  for n in 51 50 49 48 40; do\n'
            '    conclusion=failure\n'
            '    if [[ "$n" == 48 || "$n" == 50 || "$n" == 51 ]]; then conclusion=success; fi\n'
            '    printf "%s\\t2\\t%040d\\t%s\\n" "$n" "$n" "$conclusion"\n'
            '  done\n'
            'fi\n'
        )
        gh.chmod(0o700)
        env = dict(
            os.environ,
            PATH=f'{self.temp}{os.pathsep}{os.environ["PATH"]}',
            GITHUB_RUN_ID='50',
            GITHUB_REPOSITORY='org/project',
            GITHUB_SHA='a' * 40,
            DEFAULT_BRANCH='master',
            WORKLOAD='all',
            GITHUB_STEP_SUMMARY=str(self.temp / 'summary.md'),
        )
        sqlite = WORKFLOW['endurance']['name']
        pg = WORKFLOW['postgres-endurance']['name']
        gate = WORKFLOW['coverage']['name']
        legacy = 'Daily blackbox contract coverage dashboard'
        for passed, pin, chosen in [
            ([sqlite, pg, legacy], '', '49'),
            ([sqlite, pg, gate], '', '49'),
            ([sqlite, pg], '', '48'),
            ([sqlite, gate], '', '48'),
            ([pg, gate], '', '48'),
            ([], '40', '40'),
            ([], '50', None),
            ([], '$(false)', None),
        ]:
            with self.subTest(passed=passed, pin=pin):
                (self.temp / 'passed-jobs').write_text('\n'.join(passed) + '\n')
                calls = self.temp / 'calls'
                calls.write_text('')
                run = subprocess.run(
                    ['bash', '-c', step['run']],
                    cwd=self.temp,
                    env={**env, 'BASELINE_PIN': pin},
                    capture_output=True,
                    text=True,
                )
                query, *downloads = calls.read_text().splitlines()
                self.assertIn('branch=master', query)
                self.assertIn('event=schedule', query)
                self.assertIn('status=completed', query)
                if not pin:
                    self.assertIn('runs/49/jobs?per_page=100&filter=latest', downloads.pop(0))
                if chosen is None:
                    self.assertNotEqual(run.returncode, 0)
                    self.assertEqual(downloads, [])
                    continue
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(len(downloads), 3)
                self.assertIn(f'runs/{chosen}/artifacts', downloads[0])
                self.assertIn(f'daily-pg-{chosen}-2', downloads[1])
                self.assertIn(f'daily-{chosen}-1', downloads[2])
