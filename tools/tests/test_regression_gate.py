"""A gate must fail closed on timeout, missing verdict, and inner failure."""

import os
import json
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tools.capabilities.gate import supervise


class GateTest(unittest.TestCase):
    def test_success_records_elapsed_time_and_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            code = (
                'from pathlib import Path; import json; '
                f'p=Path({str(output / "suite")!r}); p.mkdir(); '
                '(p/"summary.json").write_text(json.dumps({"passed":True,"requests":1}))'
            )
            result = supervise([sys.executable, '-c', code], output, 5, {'test': os.getpid()})
            self.assertTrue(result['passed'])
            self.assertLess(result['elapsed_seconds'], 5)
            self.assertGreater(result['resource_peaks']['test']['rss_bytes'], 0)
            samples = [json.loads(line) for line in (output / 'resources.jsonl').read_text().splitlines()]
            self.assertTrue(samples)
            self.assertIn('system', samples[0])
            self.assertIn('memory', samples[0]['system'])
            observations = [json.loads(line) for line in (output / 'observations.jsonl').read_text().splitlines()]
            self.assertTrue(observations)
            self.assertEqual(observations[0]['source'], 'regression_gate')
            manifest = json.loads((output / 'run-manifest.json').read_text())
            self.assertEqual(manifest['completeness'], 'complete')
            self.assertEqual(manifest['trace_index']['traces'], 0)
            self.assertTrue((output / 'trace-index.json').is_file())

    def test_timeout_is_failed_without_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            result = supervise([sys.executable, '-c', 'import time; time.sleep(30)'], Path(directory) / 'gate', 0.1, {})
            self.assertFalse(result['passed'])
            self.assertTrue(result['timed_out'])
            self.assertLess(result['elapsed_seconds'], 2)

    def test_teardown_failure_overrides_successful_smoke_verdict(self):
        from tools.runners.regression_ci import main

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'ci'

            def fail_teardown(args):
                verdict = args.output / 'gate' / 'gate.json'
                verdict.parent.mkdir(parents=True)
                verdict.write_text(json.dumps({'passed': True}))
                raise RuntimeError('sandbox teardown failed')

            with (
                patch('tools.runners.ci_engine.run', side_effect=fail_teardown),
                patch.object(
                    sys,
                    'argv',
                    [
                        'tools.runners.regression_ci',
                        '--output',
                        str(output),
                        '--lbctl',
                        'unused',
                        '--plugins',
                        'unused',
                    ],
                ),
                self.assertRaises(RuntimeError),
            ):
                main()
            result = json.loads((output / 'gate/gate.json').read_text())
            self.assertFalse(result['passed'])
            self.assertIn('sandbox teardown failed', result['infrastructure_error'])

    def test_gate_requires_both_zero_process_exit_and_successful_business_verdict(self):
        for process_exit, suite_passed in ((23, True), (0, False)):
            with self.subTest(process_exit=process_exit, suite_passed=suite_passed):
                with tempfile.TemporaryDirectory() as directory:
                    output = Path(directory) / 'gate'
                    code = (
                        'from pathlib import Path; import json; '
                        f'p=Path({str(output / "suite")!r}); p.mkdir(); '
                        f'(p/"summary.json").write_text(json.dumps({{"passed": {suite_passed!r}, "requests": 7}})); '
                        f'raise SystemExit({process_exit})'
                    )

                    result = supervise([sys.executable, '-c', code], output, 5, {})
                    persisted = json.loads((output / 'gate.json').read_text())

                    self.assertFalse(result['passed'])
                    self.assertFalse(result['timed_out'])
                    self.assertEqual(result['exit_code'], process_exit)
                    self.assertEqual(result['requests'], 7)
                    self.assertEqual(persisted, result)

    def test_bad_summary_cannot_pass_or_prevent_gate_evidence(self):
        for payload in (b'{"passed":', b'["ok"]', b'\xff'):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / 'gate'
                code = (
                    'from pathlib import Path; '
                    f'p = Path({str(output / "suite")!r}); p.mkdir(); '
                    f'(p / "summary.json").write_bytes({payload!r})'
                )
                result = supervise([sys.executable, '-c', code], output, 5, {})
                self.assertFalse(result['passed'])
                self.assertEqual(result['exit_code'], 0)
                self.assertIn('summary.json', result['infrastructure_error'])
                self.assertEqual(json.loads((output / 'gate.json').read_text()), result)
                self.assertTrue((output / 'run-manifest.json').is_file())

    def test_zero_exit_without_business_verdict_is_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            result = supervise([sys.executable, '-c', 'pass'], Path(directory) / 'gate', 5, {})
            self.assertFalse(result['passed'])

    def test_gate_periodic_observations_are_classified_as_global_not_unindexed(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            code = (
                'import json, time; from pathlib import Path; '
                'time.sleep(0.15); '
                f'p=Path({str(output / "suite")!r}); p.mkdir(); '
                '(p/"summary.json").write_text(json.dumps({"passed":True,"requests":1}))'
            )
            result = supervise([sys.executable, '-c', code], output, 5, {})
            self.assertTrue(result['passed'])
            observations = [json.loads(line) for line in (output / 'observations.jsonl').read_text().splitlines()]
            self.assertTrue(observations)
            self.assertTrue(all(sample['scope'] == 'global' and sample['trace_id'] is None for sample in observations))
            index = json.loads((output / 'trace-index.json').read_text())
            self.assertEqual(index['global_observations'], len(observations))
            self.assertEqual(index['missing_trace_observations'], 0)
            self.assertEqual(index['unindexed_records'], 0)
            manifest = json.loads((output / 'run-manifest.json').read_text())
            self.assertEqual(manifest['completeness'], 'complete')
            self.assertEqual(manifest['trace_index']['global_observations'], len(observations))
            self.assertEqual(manifest['trace_index']['unindexed_records'], 0)

    def test_timeout_reconciles_child_inflight_actions_into_interrupted_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            actions_path = output / 'suite' / 'actions.jsonl'
            code = (
                'import time; from pathlib import Path; '
                'from tools.capabilities.observability_contract import ActionWriter; '
                f'w = ActionWriter(Path({str(actions_path)!r})); '
                'w.begin("suite_action", trace_id="Y-1111222233334444"); '
                'time.sleep(30)'
            )
            result = supervise([sys.executable, '-c', code], output, 0.35, {})
            self.assertFalse(result['passed'])
            self.assertTrue(result['timed_out'])
            records = [json.loads(line) for line in actions_path.read_text().splitlines()]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]['status'], 'interrupted')
            self.assertEqual(records[0]['trace_id'], 'Y-1111222233334444')
            self.assertEqual(records[0]['metadata']['interrupt_reason'], 'timeout')
            manifest = json.loads((output / 'run-manifest.json').read_text())
            self.assertEqual(manifest['completeness'], 'interrupted')
            self.assertEqual(manifest['interrupted_reason'], 'timeout')
            self.assertEqual(manifest['actions']['interrupted'], 1)
            self.assertEqual(manifest['trace_index']['traces'], 1)

    def test_child_sigkill_reconciles_inflight_actions_into_interrupted_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            actions_path = output / 'suite' / 'actions.jsonl'
            code = (
                'import os, signal; from pathlib import Path; '
                'from tools.capabilities.observability_contract import ActionWriter; '
                f'w = ActionWriter(Path({str(actions_path)!r})); '
                'w.begin("killed_action", trace_id="Y-9999888877776666"); '
                f'Path({str(output / "suite" / "summary.json")!r}).write_text("{{"); '
                'os.kill(os.getpid(), signal.SIGKILL)'
            )
            result = supervise([sys.executable, '-c', code], output, 5, {})
            self.assertFalse(result['passed'])
            self.assertEqual(result['exit_code'], -signal.SIGKILL)
            self.assertIn('summary.json', result['infrastructure_error'])
            self.assertEqual(json.loads((output / 'gate.json').read_text()), result)
            records = [json.loads(line) for line in actions_path.read_text().splitlines()]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]['status'], 'interrupted')
            self.assertEqual(records[0]['trace_id'], 'Y-9999888877776666')
            self.assertEqual(records[0]['metadata']['interrupt_reason'], 'sigkill')
            manifest = json.loads((output / 'run-manifest.json').read_text())
            self.assertEqual(manifest['completeness'], 'interrupted')
            self.assertEqual(manifest['interrupted_reason'], 'sigkill')
            self.assertEqual(manifest['actions']['interrupted'], 1)

    def test_gate_supervising_regression_traffic_sigterm_marks_gate_manifest_interrupted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / 'gate'
            traffic_output = output / 'suite' / 'phase'
            ready_path = root / 'cli-ready.txt'
            pid_path = root / 'traffic.pid'
            cli = root / 'lbctl-slow'
            cli.write_text(
                f'#!{sys.executable}\n'
                'import os, time; from pathlib import Path; '
                f'Path({str(pid_path)!r}).write_text(str(os.getppid())); '
                f'Path({str(ready_path)!r}).write_text("ready"); '
                'time.sleep(2)\n'
            )
            cli.chmod(0o700)
            cases = root / 'cases.json'
            cases.write_text(
                json.dumps([{'name': 'chat', 'args': ['pipeline', 'run', 'demo', '--message', 'hi'], 'expect': 'OK'}])
            )
            sent = threading.Event()

            def send_sigterm():
                deadline = time.monotonic() + 5
                while not ready_path.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                if ready_path.exists() and pid_path.exists():
                    os.kill(int(pid_path.read_text().strip()), signal.SIGTERM)
                    sent.set()

            killer = threading.Thread(target=send_sigterm, daemon=True)
            killer.start()
            command = [
                sys.executable,
                '-m',
                'tools.runners.regression_traffic',
                '--lbctl',
                str(cli),
                '--config',
                'unused',
                '--cases',
                str(cases),
                '--output',
                str(traffic_output),
                '--duration',
                '5',
                '--rps',
                '1',
                '--workers',
                '1',
                '--cooldown',
                '0',
                '--arrival-mode',
                'open-loop',
            ]
            result = supervise(command, output, 10, {})
            killer.join(timeout=5)
            self.assertTrue(sent.is_set())
            self.assertFalse(result['passed'])
            self.assertEqual(result['exit_code'], -signal.SIGTERM)
            manifest = json.loads((output / 'run-manifest.json').read_text())
            self.assertEqual(manifest['completeness'], 'interrupted')
            self.assertEqual(manifest['interrupted_reason'], 'cancelled')
            self.assertGreaterEqual(manifest['actions']['interrupted'], 1)
            self.assertGreaterEqual(manifest['trace_index']['traces'], 1)

    def test_gate_collects_existing_actions_jsonl_after_drain_timeout_exit_one(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            actions_path = output / 'suite' / 'actions.jsonl'
            code = (
                'from pathlib import Path; '
                'from tools.capabilities.observability_contract import ActionWriter; '
                f'w = ActionWriter(Path({str(actions_path)!r})); '
                'w.begin("drain_op", trace_id="Y-5555666677778888"); '
                'w.interrupt_active(reason="timeout"); '
                'raise SystemExit(1)'
            )
            result = supervise([sys.executable, '-c', code], output, 5, {})
            self.assertFalse(result['passed'])
            self.assertEqual(result['exit_code'], 1)
            manifest = json.loads((output / 'run-manifest.json').read_text())
            self.assertEqual(manifest['completeness'], 'interrupted')
            self.assertEqual(manifest['actions']['interrupted'], 1)
            self.assertEqual(manifest['actions']['interrupt_reasons'], {'timeout': 1})
            self.assertEqual(manifest['trace_index']['traces'], 1)

    def test_gate_survives_sigkill_truncated_inflight_jsonl_and_marks_interrupted(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            actions_path = output / 'suite' / 'actions.jsonl'
            code = (
                'import os, signal; from pathlib import Path; '
                'from tools.capabilities.observability_contract import ActionWriter, inflight_journal_path; '
                f'p = Path({str(actions_path)!r}); '
                'w = ActionWriter(p); '
                'w.begin("good_action", trace_id="Y-aaaa1111bbbb2222"); '
                'j = inflight_journal_path(p); '
                'j.write_text(j.read_text() + "{\\"event\\":\\"action_started\\",\\"action_id\\":\\"a-cut"); '
                'os.kill(os.getpid(), signal.SIGKILL)'
            )
            result = supervise([sys.executable, '-c', code], output, 5, {})
            self.assertFalse(result['passed'])
            self.assertEqual(result['exit_code'], -signal.SIGKILL)
            manifest = json.loads((output / 'run-manifest.json').read_text())
            self.assertEqual(manifest['completeness'], 'interrupted')
            self.assertEqual(manifest['interrupted_reason'], 'sigkill')
            self.assertGreaterEqual(manifest['actions']['interrupted'], 2)
            self.assertEqual(manifest['actions']['corrupt_lines'], 1)
            self.assertEqual(manifest['trace_index']['traces'], 1)

    def test_gate_creates_private_nested_output_and_refuses_existing_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'nested' / 'gate'
            code = (
                'from pathlib import Path; import json; '
                f'p=Path({str(output / "suite")!r}); p.mkdir(); '
                '(p/"summary.json").write_text(json.dumps({"passed":True}))'
            )
            result = supervise([sys.executable, '-c', code], output, 5, {})
            self.assertTrue(result['passed'])
            self.assertEqual(output.stat().st_mode & 0o777, 0o700)
            with self.assertRaises(FileExistsError):
                supervise([sys.executable, '-c', 'pass'], output, 5, {})

    def test_gate_samples_record_relative_elapsed_and_zero_peaks_on_missing_pid(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            code = (
                'import time; from pathlib import Path; import json; time.sleep(0.05); '
                f'p=Path({str(output / "suite")!r}); p.mkdir(); '
                '(p/"summary.json").write_text(json.dumps({"passed":True}))'
            )
            with patch(
                'tools.capabilities.gate.read_process_snapshot',
                side_effect=OSError('process exited'),
            ):
                result = supervise([sys.executable, '-c', code], output, 5, {'dead': 999999})
            self.assertFalse(result['passed'])
            self.assertEqual(
                result['resource_peaks']['dead'],
                {'rss_bytes': 0, 'threads': 0, 'open_fds': 0},
            )
            samples = [json.loads(line) for line in (output / 'resources.jsonl').read_text().splitlines()]
            self.assertTrue(samples)
            self.assertGreaterEqual(samples[0]['elapsed_seconds'], 0)
            self.assertLessEqual(samples[0]['elapsed_seconds'], result['elapsed_seconds'])

    def test_gate_records_zero_resource_peaks_when_process_exits_without_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            with patch('subprocess.Popen') as popen:
                proc = popen.return_value
                proc.poll.return_value = 0
                proc.returncode = 0
                result = supervise([sys.executable, '-c', 'pass'], output, 5, {'worker': os.getpid()})
            self.assertEqual(
                result['resource_peaks']['worker'],
                {'rss_bytes': 0, 'threads': 0, 'open_fds': 0},
            )

    def test_gate_classifies_sighup_as_signal_1(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            code = 'import os, signal; os.kill(os.getpid(), signal.SIGHUP)'
            result = supervise([sys.executable, '-c', code], output, 5, {})
            self.assertFalse(result['passed'])
            self.assertEqual(result['exit_code'], -signal.SIGHUP)
            manifest = json.loads((output / 'run-manifest.json').read_text())
            self.assertEqual(manifest['interrupted_reason'], f'signal_{int(signal.SIGHUP)}')

    def test_gate_indexes_corrupt_actions_file_without_failing(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            actions_path = output / 'suite' / 'actions.jsonl'
            child = (
                'from pathlib import Path; import json\n'
                f'p = Path({str(actions_path)!r})\n'
                'p.parent.mkdir(parents=True)\n'
                'good = json.dumps({"event": "action_completed", "trace_id": "Y-1234567890abcdef", "action": "ok"})\n'
                'p.write_text(good + chr(10) + "{truncated")\n'
                '(p.parent / "summary.json").write_text(json.dumps({"passed": True}))\n'
            )
            result = supervise([sys.executable, '-c', child], output, 5, {})
            self.assertTrue(result['passed'])
            trace_index = json.loads((output / 'trace-index.json').read_text())
            self.assertEqual(trace_index['corrupt_lines'], 1)
            self.assertEqual(trace_index['traces'], 1)

    def test_gate_registers_custom_named_inflight_journals_with_and_without_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'gate'
            worker_a = output / 'suite' / 'worker_a.jsonl'
            worker_b = output / 'suite' / 'worker_b.jsonl'
            child = (
                'import json, os, signal\n'
                'from pathlib import Path\n'
                'from tools.capabilities.observability_contract import ActionWriter, inflight_journal_path\n'
                f'pa, pb = Path({str(worker_a)!r}), Path({str(worker_b)!r})\n'
                'wa = ActionWriter(pa)\n'
                'wa.begin("active_op", trace_id="Y-1111222233334444")\n'
                'pb.parent.mkdir(parents=True, exist_ok=True)\n'
                'pb.write_text(json.dumps({"event": "action_completed", "trace_id": "Y-5555666677778888", "action": "done"}) + chr(10))\n'
                'inflight_journal_path(pb).write_text("")\n'
                'os.kill(os.getpid(), signal.SIGKILL)\n'
            )
            result = supervise([sys.executable, '-c', child], output, 5, {})
            self.assertFalse(result['passed'])
            manifest = json.loads((output / 'run-manifest.json').read_text())
            artifact_names = {Path(a['path']).name for a in manifest['artifacts']}
            self.assertIn('worker_a.jsonl', artifact_names)
            self.assertIn('worker_b.jsonl', artifact_names)
            self.assertGreaterEqual(manifest['trace_index']['traces'], 2)


if __name__ == '__main__':
    unittest.main()
