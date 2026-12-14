"""Endurance performance diagnostics must respect overlap and trace boundaries."""

from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.capabilities.performance import report
from tools.runners import regression_report


class TestPerformanceReport(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        phase = self.root / 'gate/suite/peak'
        phase.mkdir(parents=True)
        (phase / 'summary.json').write_text('{"planned_requests": 10}')
        req = dict(case='chat', status='ok', time=1, ledger_setup_seconds=0.1, token='PRIVATE')
        (phase / 'requests.jsonl').write_text(
            ''.join(json.dumps(dict(req, seconds=i, run={'run_id': f'internal-{i}'})) + '\n' for i in (1, 2))
            + '{"case":"chat","status":"failed"}\n'
        )
        self.path = self.root / 'perf/spans/spans-example.jsonl'
        self.path.parent.mkdir(parents=True)
        self.ids = [hashlib.blake2s(f'internal-{i}'.encode(), digest_size=16).hexdigest() for i in (1, 2)]

    def send(self, **overrides):
        row = dict(name='db.sql', role='core', trace_id='first', start_ns=1_100_000_000, duration_ns=100_000_000)
        row.update(overrides)
        with self.path.open('a') as stream:
            stream.write(json.dumps(row) + '\n')

    def first_delta(self, index, end_ms, model_start_ms=400):
        for name, role, start, end in (
            ('runner.prepare', 'core', 20, 100),
            ('runner.first_delta', 'core', 120, end_ms),
            ('agent.assemble', 'plugin', 140, 340),
            ('agent.first_delta', 'plugin', model_start_ms, 550),
        ):
            self.send(
                run_id=self.ids[index],
                name=name,
                role=role,
                start_ns=1_100_000_000 + start * 1_000_000,
                duration_ns=(end - start) * 1_000_000,
            )

    def diagnostic_exit(self):
        with (
            patch.object(sys, 'argv', ['regression_report', 'perf', str(self.root)]),
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as exit_status,
        ):
            regression_report.main()
        return exit_status.exception.code

    def test_first_delta_uses_dispatch_and_core_receipt_even_with_later_model_turns(self):
        self.first_delta(0, 600)
        self.first_delta(1, 850)
        self.send(run_id=self.ids[1], role='plugin', name='agent.first_delta', start_ns=2_000_000_000)
        result = report(self.root)
        phase = result['phases'][0]
        self.assertEqual((phase['failed'], phase['without_run']), (1, 1))
        case = result['cases'][0]
        self.assertEqual(case['first_delta_complete'], 2)
        self.assertEqual((case['first_delta_p50_ms'], case['first_delta_p95_ms']), (600, 850))
        runs = (self.root / 'perf/runs.jsonl').read_text().splitlines()
        self.assertEqual([json.loads(line)['first_delta_ms'] for line in runs], [600, 850])
        self.assertEqual(self.diagnostic_exit(), 0)
        with self.path.open('a') as stream:
            stream.write('{"incomplete":"span_limit"}\n')
        self.assertEqual(self.diagnostic_exit(), 1)
        self.assertIn('1 loss markers', (self.root / 'perf/summary.md').read_text())

    def test_order_and_http_window_are_required_even_if_all_runs_match(self):
        self.first_delta(0, 1100)
        self.first_delta(1, 850, model_start_ms=300)
        result = report(self.root)
        case = result['cases'][0]
        self.assertEqual((case['matched'], case['first_delta_complete']), (2, 0))
        self.assertIsNone(case['first_delta_p95_ms'])
        self.assertEqual(result['warnings']['missing_first_delta'], 2)
        self.assertEqual(self.diagnostic_exit(), 1)

    def test_waterfall_keeps_only_recorder_identifier_formats(self):
        links = dict(pid=22, trace_id='a' * 32, span_id='b' * 16, parent_span_id='c' * 16, rpc_id='d' * 16)
        self.send(run_id=self.ids[1], **links)
        self.send(run_id=self.ids[1], pid='PRIVATE', rpc_id='PRIVATE', span_id='PRIVATE')
        report(self.root)
        text = (self.root / 'perf/waterfall.json').read_text()
        spans = json.loads(text)['cases'][0]['spans']
        self.assertEqual({key: spans[0][key] for key in links}, links)
        self.assertNotIn('PRIVATE', text)

    def test_overlapping_intervals_and_nearest_rank(self):
        self.send(run_id=self.ids[0])
        self.send(start_ns=1_150_000_000)
        self.send(trace_id='second', run_id=self.ids[1], start_ns=1_000_000_000, duration_ns=140_000_000)
        summary = report(self.root)
        (case,) = summary['cases']
        self.assertEqual(summary['phases'][0]['success_ratio'], 0.2)
        self.assertEqual(summary['phases'][0]['sent'], 3)
        self.assertEqual(case['matched'], 2)
        self.assertEqual(case['p95_run'], self.ids[1])
        sql = case['stages']['core/db.sql']
        self.assertEqual((sql['calls'], sql['covered_p95_ms'], sql['call_p95_ms']), (3, 150, 140))
        waterfall = (self.root / 'perf/waterfall.json').read_text()
        self.assertEqual(json.loads(waterfall)['cases'][0]['spans'][0]['offset_ms'], -100)
        for item in (self.root / 'perf').glob('*.*'):
            self.assertNotIn('PRIVATE', item.read_text())
            self.assertNotIn('internal-', item.read_text())

    def test_shared_traces_never_merge_runs(self):
        self.send(run_id=self.ids[0])
        self.send(run_id=self.ids[1])
        self.send(name='unknown')
        result = report(self.root)
        self.assertEqual(result['warnings']['ambiguous_spans'], 1)
        self.assertNotIn('core/unknown', result['cases'][0]['stages'])

    def test_saved_ci_summary_survives_missing_raw_spans(self):
        self.send(run_id=self.ids[0])
        result = report(self.root)
        self.path.unlink()
        self.assertEqual(report(self.root), result)

    def test_unrelated_work_does_not_imply_coverage(self):
        self.send(
            run_id=self.ids[1], start_ns=9_000_000_000, name='monitoring.terminal', operation='retry', outcome='ok'
        )
        self.send(run_id=['bad'])
        result = report(self.root)
        self.assertEqual(result['cases'][0]['matched'], 0)
        self.assertEqual(result['cases'][0]['terminal_writes'], {'retry/ok': 1})
        self.assertEqual(result['warnings']['outside_http_window'], 1)
        self.assertEqual(result['warnings']['invalid_span'], 1)

    def test_missing_and_partial_evidence_are_visible(self):
        self.assertEqual(report(self.root)['warnings']['missing_spans'], 1)
        self.send(run_id=self.ids[0])
        with self.path.open('a') as stream:
            stream.write('{"incomplete":"span_limit"}\n{')
        warnings = report(self.root)['warnings']
        for key in ('incomplete_stream', 'invalid_span', 'unmatched_runs', 'missing_p95_sample'):
            self.assertEqual(warnings[key], 1)
        self.assertEqual(json.loads((self.root / 'perf/waterfall.json').read_text())['cases'][0]['spans'], [])
