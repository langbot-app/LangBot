"""Exercise the Daily gate with independent requests, counters and workflow fixtures."""

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from tools.capabilities.endurance_baseline import compare_endurance
from tools.capabilities.report import _mixed_phase_metrics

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
            oracle_sha256={'oracle': 'a' * 64},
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
                time=1000 + t,
                elapsed=t,
                health={'core': health},
                targets={name: {'rss_bytes': rss, 'pid': 7, 'start_ticks': 42} for name in ('core', 'runtime', 'box')},
            )
        )
    write(directory / 'resources.jsonl', samples)


def box_samples(root, values):
    path = root / 'gate/suite/mixed-pressure/box-rss.jsonl'
    rows = [
        dict(time=1000 + t, pid=7, start_ticks=42, rss_bytes=rss, root_rss_bytes=70, processes=2)
        for t, rss in enumerate(values)
    ]
    write(path, rows)
    return path, rows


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

    def test_automatic_series_start_preserves_strict_and_incomplete_verdicts(self):
        def automatic():
            return compare_endurance(
                self.before, self.after, backend='postgresql', profile=self.profile, allow_series_start=True
            )

        path = self.after / 'gate/suite/workload.json'
        old = json.loads(path.read_text())
        changed = dict(old, oracle_sha256={'oracle': 'b' * 64})
        write(path, changed)
        write(self.after / 'plugins/manifest.json', {'plugins': [{'id': 'LangBot/LocalAgent', 'version': '1.1'}]})
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')
        result = automatic()
        self.assertEqual(result['status'], 'BASELINE_ONLY')
        self.assertFalse(result['passed'])
        self.assertEqual(result['changed_fields'], ['oracle_sha256', 'plugins'])
        self.assertEqual(result['metrics'], {})
        step = next(
            s for s in WORKFLOW['coverage']['steps'] if s.get('name') == 'Gate mixed load against the previous Daily'
        )
        flag = step['env']['ALLOW_SERIES_START']
        self.assertIn("github.event_name == 'schedule'", flag)
        self.assertIn('!vars.DAILY_PERFORMANCE_BASELINE_RUN_ID', flag)
        for mismatch in (
            {'mock_scenarios_sha256': 'other'},
            {'extra': None},
            {'oracle_sha256': {'other': 'b' * 64}},
            {'oracle_sha256': {'oracle': 'truncated'}},
        ):
            write(path, changed | mismatch)
            self.assertEqual(automatic()['status'], 'INCOMPLETE')
        write(path, changed)
        write(self.after / 'plugins/manifest.json', {'plugins': [{'id': 'other', 'version': '1.1'}]})
        self.assertEqual(automatic()['status'], 'INCOMPLETE')
        prepare(self.after, 'new', latency=14)
        self.assertEqual(automatic()['status'], 'REGRESSION')
        write(path, changed)
        (self.phase / 'resources.jsonl').unlink()
        self.assertEqual(automatic()['status'], 'INCOMPLETE')

    def nightly_model_resources(self):
        from tools.capabilities.analysis import workload_contract
        from tools.runners.ci_scenarios import suite_profile

        # Use the actual expanded CI resources, including the mock embedding model.
        profile, path = suite_profile('endurance', 'nightly')
        for resource in profile['resources']:
            if resource.get('type') == 'embedding':
                resource['body']['name'] = 'mock-embedding'
        current = workload_contract(profile, path)['resources']
        # Reconstruct only the historical fixture shared by #3929 and #4170.
        legacy = copy.deepcopy(current)
        for resource in legacy:
            if resource['id'] in {'chat_model', 'box_model', 'rag_model'}:
                self.assertNotIn('abilities', resource['body'])
                resource['body']['abilities'] = ['func_call']
        return legacy, current

    def test_reviewed_model_transition_is_directional_and_strict_by_default(self):
        previous, current = self.nightly_model_resources()
        partial = copy.deepcopy(current)
        next(r for r in partial if r['id'] == 'chat_model')['body']['abilities'] = ['func_call']
        self.check_transition(previous, current, ['LocalAgent', 'LangRAG'], '#4170', partial)

    def test_reviewed_parser_transition_is_directional_and_strict_by_default(self):
        current, _ = self.nightly_model_resources()
        previous = copy.deepcopy(current)
        for resource in previous:
            if resource['kind'] == 'pipeline':
                resource['body']['extensions_preferences']['plugins'].append(
                    {'author': 'langbot-team', 'name': 'GeneralParsers'}
                )
            if resource['id'] == 'knowledge_base':
                document = resource['documents'][0]
                document['parser_plugin_id'] = 'langbot-team/GeneralParsers'
                document['file']['sha256'] = 'e6b3b2917e725238befea389d6b32d9dbd69abbabef07bc882bda7256da96043'

        self.check_transition(previous, current, ['LocalAgent', 'LangRAG', 'GeneralParsers'], '#3929', previous)

    def check_transition(self, previous, current, previous_plugins, reference, partial):
        def install(root, resources, plugins):
            target = root / 'gate/suite/workload.json'
            write(target, json.loads(target.read_text()) | {'resources': resources})
            write(
                root / 'plugins/manifest.json',
                {'plugins': [{'id': f'langbot-team/{name}', 'version': '1.0'} for name in plugins]},
            )

        plugins = ['LocalAgent', 'LangRAG']
        install(self.before, previous, previous_plugins)
        install(self.after, current, plugins)

        def scheduled(before=self.before, after=self.after):
            return compare_endurance(before, after, backend='postgresql', profile=self.profile, allow_series_start=True)

        strict = self.compare()
        self.assertEqual(strict['status'], 'INCOMPLETE')
        self.assertNotEqual(strict['resource_keys']['baseline'], strict['resource_keys']['candidate'])
        result = scheduled()
        self.assertEqual(result['status'], 'BASELINE_ONLY')
        self.assertFalse(result['passed'])
        self.assertEqual(result['metrics'], {})
        fields = ['plugins', 'resources'] if plugins != previous_plugins else ['resources']
        self.assertEqual(result['changed_fields'], fields)
        self.assertIn(reference, result['migration'])
        self.assertEqual(scheduled(self.after, self.before)['status'], 'INCOMPLETE')

        for resources, enabled in (
            (partial, plugins),
            (current, [*plugins, 'Unknown']),
            (current, [*plugins, 'LangRAG']),
            (current[:-1], plugins),
            (list(reversed(current)), plugins),
        ):
            with self.subTest(enabled=enabled, count=len(resources)):
                install(self.after, resources, enabled)
                self.assertEqual(scheduled()['status'], 'INCOMPLETE')

        install(self.after, current, plugins)
        path = self.after / 'gate/suite/workload.json'
        contract = json.loads(path.read_text())
        for field in ('mock_scenarios_sha256', 'timing_contract', 'cases', 'thresholds', 'resource_limits', 'unknown'):
            with self.subTest(field=field):
                write(path, contract | {field: 'unexpected change'})
                self.assertEqual(scheduled()['status'], 'INCOMPLETE')
        write(path, contract)
        # A matching migration cannot rescue broken evidence on either side.
        for root in (self.before, self.after):
            samples = root / 'gate/suite/mixed-pressure/resources.jsonl'
            saved = samples.read_bytes()
            samples.unlink()
            self.assertEqual(scheduled()['status'], 'INCOMPLETE')
            samples.write_bytes(saved)

        # Once both sides have migrated, slow requests must count as regressions again.
        install(self.before, current, plugins)
        self.assertEqual(scheduled()['status'], 'PASS')
        prepare(self.after, 'new', latency=14)
        install(self.after, current, plugins)
        self.assertEqual(scheduled()['status'], 'REGRESSION')

    def test_series_start_requires_sustained_dispatch_on_both_sides(self):
        for directory in (self.before, self.after):
            with self.subTest(directory=directory):
                prepare(self.before, 'old')
                prepare(self.after, 'new')
                write(self.after / 'plugins/manifest.json', {'plugins': [{'id': 'LangBot/LocalAgent', 'version': '2'}]})
                path = directory / 'gate/suite/mixed-pressure/requests.jsonl'
                rows = [json.loads(line) for line in path.read_text().splitlines()]
                for row in rows:
                    row['elapsed'] /= 2
                write(path, rows)
                result = compare_endurance(
                    self.before, self.after, backend='postgresql', profile=self.profile, allow_series_start=True
                )
                self.assertEqual(result['status'], 'INCOMPLETE')
                self.assertIn('second_half_dispatch_rps', result['missing'][0])

    def test_opensandbox_never_uses_a_docker_or_missing_provider_baseline(self):
        def compare():
            return compare_endurance(
                self.before, self.after, backend='postgresql', box_backend='opensandbox', profile=self.profile
            )['status']

        for root in (self.after, self.before):
            path = root / 'gate/gate.json'
            write(path, {**json.loads(path.read_text()), 'box_backend': 'opensandbox'})
            self.assertEqual(compare(), 'INCOMPLETE')
            write(root / 'opensandbox.json', {'database': 'postgresql', 'peak_sampled_sandboxes': 3})
            if root == self.after:
                self.assertEqual(compare(), 'INCOMPLETE')
        self.assertEqual(compare(), 'PASS')
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')

    def box_load(self, root, *, requests=60, children=1, child_rss=30, root_rss=70, recovery=100):
        prepare(root, root.name, count=requests * 3)
        rss = root_rss + children * child_rss
        path, rows = box_samples(root, [rss] * 910)
        for row in rows:
            row.update(root_rss_bytes=root_rss, processes=children + 1)
        write(path, rows)
        resources = path.with_name('resources.jsonl')
        coarse = [json.loads(line) for line in resources.read_text().splitlines()]
        for row in coarse:
            if row['phase'] == 'load':
                row['targets']['box'].update(processes=float(children + 1), rss_bytes=rss)
            else:
                row['targets']['box']['rss_bytes'] = recovery
        write(resources, coarse)
        return path, rows, resources, coarse

    def test_more_verified_box_work_explains_overlap_but_preserves_capacity_warning(self):
        self.box_load(self.before)
        self.box_load(self.after, requests=120, children=2)
        result = self.compare()
        self.assertTrue(result['passed'], result)
        gate = result['box_rss_gate']['mixed-pressure']
        self.assertEqual(gate['candidate']['requests'], 120)
        self.assertEqual(gate['allowance_per_child_bytes'], 30)
        for field in ('peak_rss_bytes', 'max_30s_rss_bytes'):
            raw = result['metrics'][f'mixed-pressure/box/{field}']
            self.assertEqual((raw['before'], raw['after'], raw['status']), (100, 130, 'WARN'))
            self.assertEqual(result['metrics'][f'mixed-pressure/box/adjusted_{field}']['after'], 100)
        self.assertIn('concurrent children', ' '.join(result['warnings']))

    def test_extra_children_at_exact_cost_limit_do_not_compound_with_throughput(self):
        self.box_load(self.before, requests=120, children=2, root_rss=100)
        self.box_load(self.after, requests=360, children=6, root_rss=100, child_rss=33)
        result = self.compare()
        self.assertTrue(result['passed'], result['regressions'])
        for key in ('adjusted_peak_rss_bytes', 'adjusted_max_30s_rss_bytes'):
            self.assertAlmostEqual(result['metrics'][f'mixed-pressure/box/{key}']['after'], 166)
        self.box_load(self.after, requests=360, children=6, root_rss=100, child_rss=34)
        result = self.compare()
        self.assertEqual(result['metrics']['mixed-pressure/box/child_median_rss_bytes']['status'], 'REGRESSION')

    def test_higher_throughput_cannot_hide_root_child_cooldown_or_unexplained_growth(self):
        self.box_load(self.before)
        for changes, field in [
            ({'root_rss': 78}, 'root_peak_rss_bytes'),
            ({'child_rss': 34}, 'child_median_rss_bytes'),
            ({'recovery': 111}, 'cooldown_rss_bytes'),
            ({'child_rss': 40}, 'adjusted_peak_rss_bytes'),
            ({'children': 3}, 'peak_rss_bytes'),
        ]:
            with self.subTest(changes=changes):
                self.box_load(self.after, **({'requests': 120, 'children': 2} | changes))
                result = self.compare()
                self.assertEqual(result['status'], 'REGRESSION')
                self.assertEqual(result['metrics'][f'mixed-pressure/box/{field}']['status'], 'REGRESSION')
                if field == 'adjusted_peak_rss_bytes':
                    self.assertEqual(result['metrics']['mixed-pressure/box/peak_rss_bytes']['status'], 'REGRESSION')

    def test_overlap_at_the_busiest_point_cannot_cover_a_second_expensive_peak(self):
        self.box_load(self.before)
        _, _, path, rows = self.box_load(self.after, requests=120, children=2)
        rows[10]['targets']['box'].update(processes=2, rss_bytes=115)
        write(path, rows)
        result = self.compare()
        self.assertEqual(result['status'], 'REGRESSION')
        self.assertEqual(result['metrics']['mixed-pressure/box/adjusted_peak_rss_bytes']['after'], 115)

    def test_sustained_overlap_discount_is_bounded_by_verified_box_rate(self):
        self.box_load(self.before)
        path, rows, _, _ = self.box_load(self.after, requests=61)
        for row in rows[105:135]:
            row.update(processes=3, rss_bytes=130)
        write(path, rows)
        result = self.compare()
        self.assertEqual(result['status'], 'REGRESSION')
        self.assertAlmostEqual(result['metrics']['mixed-pressure/box/adjusted_max_30s_rss_bytes']['after'], 129.5)

    def test_no_credit_for_unverified_overlap_or_sparse_children(self):
        self.box_load(self.before)
        path, rows, coarse_path, coarse = self.box_load(self.after, requests=120, children=2)
        coarse[10]['targets']['box'].pop('processes')
        write(coarse_path, coarse)
        self.assertEqual(self.compare()['metrics']['mixed-pressure/box/peak_rss_bytes']['status'], 'REGRESSION')
        for row in rows[29:]:
            row.update(processes=1, rss_bytes=70)
        write(path, rows)
        self.assertEqual(self.compare()['box_rss_gate']['mixed-pressure']['allowance_per_child_bytes'], 0)
        path.unlink()
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')
        (self.before / 'gate/suite/mixed-pressure/box-rss.jsonl').unlink()
        self.assertEqual(self.compare()['status'], 'REGRESSION')

    def test_same_rate_or_extra_non_box_work_does_not_earn_credit(self):
        self.box_load(self.before)
        path, _, _, _ = self.box_load(self.after, requests=120, children=2)
        ledger = path.with_name('requests.jsonl')
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
        for row in rows[180:]:
            if row['case'] == 'box':
                row['case'] = 'chat'
        write(ledger, rows)
        result = self.compare()
        self.assertEqual(result['status'], 'REGRESSION')
        self.assertEqual(result['box_rss_gate']['mixed-pressure']['candidate']['requests'], 60)
        self.assertEqual(result['box_rss_gate']['mixed-pressure']['allowance_per_child_bytes'], 0)

    def test_coarse_process_count_cannot_claim_more_overlap_than_live_samples(self):
        self.box_load(self.before)
        _, _, path, rows = self.box_load(self.after, requests=120)
        rows[10]['targets']['box'].update(processes=5, rss_bytes=130)
        write(path, rows)
        result = self.compare()
        self.assertEqual(result['metrics']['mixed-pressure/box/peak_rss_bytes']['status'], 'REGRESSION')

    def test_root_window_exact_limit_is_not_rounded_into_a_failure(self):
        for directory, pattern in [(self.before, [1018, 1030] * 15), (self.after, [1126] * 18 + [1127] * 12)]:
            path, rows = box_samples(directory, [1] * 910)
            for i, row in enumerate(rows):
                root = pattern[i % 30]
                row.update(root_rss_bytes=root, rss_bytes=root + 30)
            write(path, rows)
        self.assertTrue(self.compare()['passed'])
        rows[0].update(root_rss_bytes=1127, rss_bytes=1157)
        write(path, rows)
        self.assertEqual(self.compare()['metrics']['mixed-pressure/box/root_30s_rss_bytes']['status'], 'REGRESSION')

    def test_new_series_rejects_broken_candidate_observations(self):
        self.box_load(self.before)
        self.box_load(self.after)
        write(self.after / 'plugins/manifest.json', {'plugins': [{'id': 'LangBot/LocalAgent', 'version': '2'}]})
        box_samples(self.after, [100] * 29)
        result = compare_endurance(
            self.before, self.after, backend='postgresql', profile=self.profile, allow_series_start=True
        )
        self.assertEqual(result['status'], 'INCOMPLETE')

    def test_box_shadow_first_run_and_rolling_window_exclude_startup_and_cooldown(self):
        # A 30 s plateau straddles the boundary between two disjoint windows.
        path, rows = box_samples(self.after, [100] * 105 + [120] * 30 + [100] * 775 + [999] * 90)
        write(path, [dict(rows[0], time=999, rss_bytes=999), *rows])
        result = self.compare()
        self.assertTrue(result['passed'])
        shadow = result['box_rss_shadow']
        self.assertFalse(shadow['enforced'])
        self.assertEqual(shadow['status'], 'NO_BASELINE')
        sample = shadow['phases']['mixed-pressure']['candidate']
        self.assertEqual((sample['max_30s_mean_bytes'], sample['samples']), (120, 910))
        self.assertEqual((sample['peak_elapsed_seconds'], sample['peak_processes']), (105, 2))
        self.assertEqual(sample['window_end_seconds'], 134)
        box_samples(self.before, [100] * 910)
        paired = self.compare()
        self.assertEqual(paired['box_rss_shadow']['status'], 'REGRESSION')
        self.assertEqual(paired['status'], 'REGRESSION')
        self.assertEqual(paired['metrics']['mixed-pressure/box/max_30s_rss_bytes']['status'], 'REGRESSION')
        self.assertEqual(paired['metrics']['mixed-pressure/box/peak_rss_bytes']['status'], 'OK')

    def test_box_shadow_preserves_legacy_spike_failure_and_cooldown(self):
        box_samples(self.before, [100] * 910)
        # A single 400 sample brings the mean to exactly 110. The limit is strictly greater than 10%.
        box_samples(self.after, [100] * 60 + [400] + [100] * 849)
        result = self.compare()
        self.assertTrue(result['passed'])
        self.assertEqual(result['box_rss_shadow']['status'], 'WARN')
        self.assertEqual(result['box_rss_shadow']['phases']['mixed-pressure']['sampled_peak_change_ratio'], 3)
        path = self.phase / 'resources.jsonl'
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[12]['targets']['box']['rss_bytes'] = 400
        write(path, rows)
        result = self.compare()
        self.assertEqual(result['status'], 'REGRESSION')
        self.assertEqual(result['box_rss_shadow']['status'], 'WARN')
        self.assertEqual(result['box_rss_shadow']['phases']['mixed-pressure']['sustained_change_ratio'], 0.10)
        for row in rows:
            if row['phase'] == 'cooldown':
                row['targets']['box']['rss_bytes'] = 115
        write(path, rows)
        result = self.compare()
        self.assertEqual(result['status'], 'REGRESSION')
        self.assertEqual(result['box_rss_shadow']['status'], 'REGRESSION')

    def test_box_shadow_never_fills_gaps_or_mixes_processes(self):
        box_samples(self.before, [100] * 910)
        path, rows = box_samples(self.after, [100] * 910)
        self.assertEqual(self.compare()['box_rss_shadow']['status'], 'PASS')
        for bad in [
            rows[:29],
            rows[2:],
            rows[:-2],
            rows[:50] + rows[51:],
            rows[:50] + rows[49:],
            [*rows[:50], dict(rows[50], start_ticks=43), *rows[51:]],
            [*rows[:50], dict(rows[50], error='private value'), *rows[51:]],
            [*rows[:50], dict(rows[50], rss_bytes=float('inf')), *rows[51:]],
        ]:
            write(path, bad)
            result = self.compare()
            self.assertEqual(result['box_rss_shadow']['status'], 'INCOMPLETE')
            self.assertEqual(result['status'], 'INCOMPLETE')
            self.assertNotIn('private value', json.dumps(result, allow_nan=False))
        path.write_text('not json')
        self.assertEqual(self.compare()['box_rss_shadow']['status'], 'INCOMPLETE')
        path.unlink()
        self.assertEqual(self.compare()['box_rss_shadow']['status'], 'INCOMPLETE')

    def test_box_shadow_incomplete_reference_is_distinct_from_first_use(self):
        box_samples(self.after, [100] * 910)
        box_samples(self.before, [100] * 29)
        result = self.compare()
        self.assertEqual(result['status'], 'INCOMPLETE')
        item = result['box_rss_shadow']['phases']['mixed-pressure']
        self.assertEqual(item['status'], 'INCOMPLETE')
        self.assertIn('baseline', item['reason'])
        self.assertEqual(item['candidate']['samples'], 910)

    def test_box_shadow_uses_only_complete_windows_and_one_process_identity(self):
        from tools.capabilities.box_rss_shadow import InvalidSample, measure_box_rss

        summary = self.phase / 'summary.json'
        for seconds in (29, 30, 31):
            write(summary, {'load_elapsed_seconds': seconds})
            box_samples(self.after, [100] * (seconds - 1) + [130])
            if seconds < 30:
                with self.assertRaises(InvalidSample):
                    measure_box_rss(self.phase)
            else:
                self.assertEqual(measure_box_rss(self.phase)['max_30s_mean_bytes'], 101)
        reference = self.phase / 'resources.jsonl'
        rows = [json.loads(line) for line in reference.read_text().splitlines()]
        rows[1]['targets']['box']['pid'] += 1
        write(reference, rows)
        with self.assertRaisesRegex(InvalidSample, 'process changed'):
            measure_box_rss(self.phase)

    def test_daily_observations_show_both_measurements_without_a_comparable_run(self):
        phase = {'name': 'mixed-pressure'}
        label = 'Box highest 30 s mean RSS (MiB, shadow)'
        self.assertNotIn(label, _mixed_phase_metrics(self.phase.parent, phase))
        path, _ = box_samples(self.after, [100 * 2**20] * 909 + [130 * 2**20])
        metrics = _mixed_phase_metrics(self.phase.parent, phase)
        self.assertIn('Box 3 s peak RSS (MiB)', metrics)
        self.assertEqual(metrics['Box 1 s peak RSS (MiB)'], '130.00')
        self.assertEqual(metrics[label], '101.00')
        path.write_text('{')
        self.assertEqual(_mixed_phase_metrics(self.phase.parent, phase)['Box RSS shadow evidence'], 'INCOMPLETE')

    def test_box_shadow_cannot_override_an_incompatible_workload(self):
        for root in (self.before, self.after):
            box_samples(root, [100] * 910)
        path = self.phase.parent / 'workload.json'
        write(path, {**json.loads(path.read_text()), 'mock_scenarios_sha256': 'different'})
        result = self.compare()
        self.assertEqual(result['status'], 'INCOMPLETE')
        self.assertEqual(result['box_rss_shadow']['status'], 'INCOMPLETE')
        self.assertFalse(result['box_rss_shadow']['phases'])

    def test_box_shadow_anchors_identity_when_a_child_exits_during_legacy_cpu_sampling(self):
        for root in (self.before, self.after):
            box_samples(root, [100] * 910)
        path = self.phase / 'resources.jsonl'
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for i in (0, 10):
            rows[i]['targets']['box'] = {'rss_bytes': 100}
        write(path, rows)
        self.assertEqual(self.compare()['box_rss_shadow']['status'], 'PASS')
        for change in ({'pid': 7}, {'pid': 8, 'start_ticks': 42}):
            rows[10]['targets']['box'] = dict(rss_bytes=100, **change)
            write(path, rows)
            self.assertEqual(self.compare()['box_rss_shadow']['status'], 'INCOMPLETE')
        for row in rows:
            row['targets']['box'] = {'rss_bytes': 100}
        write(path, rows)
        self.assertEqual(self.compare()['box_rss_shadow']['status'], 'INCOMPLETE')
        self.assertEqual(self.compare()['status'], 'INCOMPLETE')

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
        box_samples(self.before, [100] * 910)
        box_samples(self.after, [121] * 910)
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
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn('Box load gate', result.stdout)
        self.assertIn('shadow only · REGRESSION', result.stdout)
        self.assertIn('+21.0%', result.stdout)
        self.assertEqual(json.loads(report.read_text())['box_rss_shadow']['status'], 'REGRESSION')
        write(dest / 'plugins/manifest.json', {'plugins': [{'id': 'LangBot/LocalAgent', 'version': '2'}]})
        result = subprocess.run([*command, '--allow-series-start'], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn('::warning::', result.stderr)
        self.assertIn('BASELINE_ONLY', result.stdout)
        self.assertFalse(json.loads(report.read_text())['passed'])
        prepare(dest, 'new')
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

    def test_first_opensandbox_reference_requires_success_even_without_prior_comparison(self):
        job = WORKFLOW['coverage']
        step = next(s for s in job['steps'] if s.get('name') == 'Gate mixed load against the previous Daily')
        self.assertIn('needs.opensandbox.result', step['env']['OPENSANDBOX_RESULT'])
        baseline = self.temp / '.qa/baseline'
        baseline.mkdir(parents=True)
        (baseline / 'artifacts.txt').write_text('opensandbox-diagnostics-sqlite-42-1\n')
        env = dict(
            os.environ,
            WORKLOAD='all',
            COMPARE_OPENSANDBOX='true',
            ALLOW_SERIES_START='true',
            GITHUB_STEP_SUMMARY=str(self.temp / 'summary.md'),
        )
        # Isolate the workflow decision with two successful Docker reports.
        script = 'python() { echo "$*"; }\n' + step['run']
        for outcome in ('success', 'failure', 'cancelled', 'skipped'):
            with self.subTest(outcome=outcome):
                Path(env['GITHUB_STEP_SUMMARY']).write_text('')
                run = subprocess.run(
                    ['bash', '-c', script],
                    cwd=self.temp,
                    env={**env, 'OPENSANDBOX_RESULT': outcome},
                    capture_output=True,
                )
                summary = Path(env['GITHUB_STEP_SUMMARY']).read_text()
                self.assertEqual(summary.count('--allow-series-start'), 2)
                self.assertNotIn('--box-backend opensandbox', summary)
                self.assertEqual(run.returncode, 0 if outcome == 'success' else 1, run.stderr)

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

    def test_workflow_retries_only_transient_reads_and_discards_partial_results(self):
        step = next(s for s in WORKFLOW['coverage']['steps'] if s.get('name') == 'Download scheduled Daily baseline')
        gh = self.temp / 'gh'
        gh.write_text(
            """#!/bin/bash
set -eu
case "$*" in
  *'/jobs?'*) kind=jobs ;;
  *'/artifacts?'*) kind=artifacts ;;
  'api '*) kind=runs ;;
  'run download '*) kind=download ;;
  *) exit 99 ;;
esac
echo "$kind" >> calls
# Emulate a large response failing after the first page. Retrying
# the original page size keeps failing at the same point.
if [[ "$MODE" == recover && ( "$kind" == jobs || "$kind" == artifacts ) ]]; then
  [[ "$2" == --paginate ]] || exit 90
  echo "$3" >> pages
  if [[ "$3" == *per_page=100* ]]; then
    echo corrupt-page
    echo "gh: Server Error (HTTP 502)" >&2
    exit 1
  fi
  touch "$kind.once"
fi
if [[ "$MODE" != recover || ! -e "$kind.once" ]]; then
  touch "$kind.once"
  if [[ "$kind" == download ]]; then
    echo partial > "${!#}/partial"
  else
    echo corrupt-page
  fi
  echo "gh: Server Error (HTTP $STATUS)" >&2
  exit 1
fi
case "$kind" in
  runs) printf '49\\t2\\t%040d\\tfailure\\n' 49 ;;
  jobs) cat passed-jobs ;;
  artifacts) printf 'daily-pg-49-1\\n' ;;
  download) echo ok > "${!#}/complete" ;;
esac
"""
        )
        gh.chmod(0o700)
        passed_jobs = '\n'.join(WORKFLOW[name]['name'] for name in ('endurance', 'postgres-endurance', 'coverage'))
        for mode, status, attempts in [('deny', 403, 1), ('exhaust', 502, 3), ('recover', 502, 2)]:
            with self.subTest(mode=mode):
                root = self.temp / mode
                root.mkdir()
                (root / 'passed-jobs').write_text(passed_jobs)
                env = dict(
                    os.environ,
                    PATH=f'{self.temp}{os.pathsep}{os.environ["PATH"]}',
                    GITHUB_REPOSITORY='org/project',
                    GITHUB_RUN_ID='50',
                    GITHUB_SHA='a' * 40,
                    DEFAULT_BRANCH='master',
                    BASELINE_PIN='',
                    WORKLOAD='pg',
                    COMPARE_OPENSANDBOX='false',
                    GITHUB_STEP_SUMMARY=str(root / 'summary.md'),
                    MODE=mode,
                    STATUS=str(status),
                )
                proc = subprocess.run(
                    ['bash', '-c', 'sleep() { :; }\n' + step['run']], cwd=root, env=env, capture_output=True, text=True
                )
                calls = (root / 'calls').read_text().splitlines()
                baseline = root / '.qa/baseline'
                self.assertIn(f'HTTP {status}', proc.stderr)
                if mode != 'recover':
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(calls, ['runs'] * attempts)
                    self.assertFalse((baseline / 'runs.tsv').exists())
                    continue
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(
                    calls, [kind for kind in ('runs', 'jobs', 'artifacts', 'download') for _ in range(attempts)]
                )
                self.assertEqual((baseline / 'pg/complete').read_text().strip(), 'ok')
                self.assertEqual(
                    (root / 'pages').read_text().splitlines(),
                    [
                        f'repos/org/project/actions/runs/49/{endpoint}?per_page={size}{suffix}'
                        for endpoint, suffix in [('jobs', '&filter=latest'), ('artifacts', '')]
                        for size in (100, 30)
                    ],
                )
                self.assertFalse((baseline / 'pg/partial').exists())
                for name in ('runs.tsv', 'passed-jobs.txt', 'artifacts.txt'):
                    self.assertNotIn('corrupt-page', (baseline / name).read_text())
