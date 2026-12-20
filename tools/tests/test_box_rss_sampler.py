"""Check Box RSS sampling independently of the traffic process."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.base import box_rss


class BoxRssTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.phase = self.root / 'mixed'
        self.output = self.phase / 'box-rss.jsonl'
        self.proc = self.root / 'proc'
        self.enterContext(patch.object(box_rss, '_PROC', self.proc))
        self.process(123, 70, '456')
        self.process(456, 29)

    def process(self, pid, rss, children=''):
        process = self.proc / str(pid)
        task = process / 'task' / str(pid)
        task.mkdir(parents=True)
        (task / 'children').write_text(children)
        (process / 'status').write_text(f'VmRSS: {rss} kB\nThreads: 1\n')
        (process / 'stat').write_text(f'{pid} (private name) S 0 0 0 0 0 0 0 0 0 0 7 5 0 0 0 0 1 0 789\n')

    def test_directory_belongs_to_runner_and_failure_propagates_after_sampling(self):
        with self.assertRaisesRegex(ValueError, 'traffic error'):
            with box_rss.capture_box_rss(123, self.phase):
                self.phase.mkdir(exist_ok=False)
                raise ValueError('traffic error')
        row = json.loads(self.output.read_text().splitlines()[0])
        self.assertGreater(row.pop('time'), 0)
        self.assertEqual(
            row,
            dict(pid=123, start_ticks=789, rss_bytes=99 * 1024, root_rss_bytes=70 * 1024, processes=2),
        )

    def test_sampler_times_each_observation_and_recovers_from_a_failed_sample(self):
        self.phase.mkdir()
        stop = Mock()
        stop.wait.side_effect = [False, True]
        with (
            patch.object(box_rss.time, 'monotonic', side_effect=[10, 10.25, 11, 11.5]),
            patch.object(box_rss, '_read_process_ids', side_effect=[OSError('private data'), [123, 456]]),
        ):
            box_rss._record(123, 789, self.phase, stop)
        self.assertEqual([call.args[0] for call in stop.wait.call_args_list], [0.75, 0.5])
        first, second = map(json.loads, self.output.read_text().splitlines())
        self.assertEqual(first['error'], 'sample_failed')
        self.assertNotIn('private', self.output.read_text())
        self.assertEqual(second['rss_bytes'], 99 * 1024)

    def test_pid_reuse_and_missing_root_never_produce_a_valid_measurement(self):
        self.assertEqual(box_rss._sample(123, 788)['error'], 'root_identity_lost')
        self.assertEqual(box_rss._sample(123, None)['error'], 'root_unavailable')
        (self.proc / '123/status').unlink()
        self.assertEqual(box_rss._sample(123, 789)['error'], 'root_unavailable')

    def test_retry_refreshes_the_entire_tree_after_an_unreadable_child(self):
        self.phase.mkdir()
        stop = Mock()
        stop.wait.side_effect = [False, True]
        with patch.object(box_rss, '_sample', side_effect=[{'error': 'child_rss_unavailable'}, {'rss_bytes': 99}]):
            box_rss._record(123, 789, self.phase, stop)
        self.assertEqual(json.loads(self.output.read_text()), {'rss_bytes': 99})

    def test_exited_child_is_omitted_but_unreadable_rss_is_not_zero(self):
        with patch.object(box_rss, '_read_process_ids', return_value=[123, 987]):
            row = box_rss._sample(123, 789)
            self.assertEqual((row['processes'], row['rss_bytes']), (1, row['root_rss_bytes']))
        (self.proc / '456/status').unlink()
        self.assertEqual(box_rss._sample(123, 789)['error'], 'child_rss_unavailable')
        (self.proc / '456/stat').write_text('456 (docker) Z 123')
        self.assertEqual(box_rss._sample(123, 789)['processes'], 1)

    def test_startup_and_output_errors_cannot_replace_a_traffic_error(self):
        with patch.object(box_rss.threading.Thread, 'start', side_effect=RuntimeError('busy')):
            with self.assertRaisesRegex(ValueError, 'traffic error'):
                with box_rss.capture_box_rss(123, self.phase):
                    raise ValueError('traffic error')
        self.assertFalse(self.phase.exists())
        self.phase.mkdir()
        self.output.write_text('existing evidence')
        with self.assertRaisesRegex(ValueError, 'traffic error'):
            with box_rss.capture_box_rss(123, self.phase):
                raise ValueError('traffic error')
        self.assertEqual(self.output.read_text(), 'existing evidence')
