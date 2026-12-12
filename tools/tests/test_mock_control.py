"""Live mock configuration must match the requested faults and preserve existing evidence on rejection."""

import unittest
from unittest.mock import patch

from tools.base.fake_llm_control import MockControl, mark_timing


class MockControlTests(unittest.TestCase):
    def setUp(self):
        self.control = MockControl('chat', {'fail_every_n': '2', 'fail_models': 'bad-a, bad-b'})

    def start(self, model='chat'):
        return self.control.begin({'model': model}, {'request_id': 'test', 'time': 0}, '/v1/chat/completions')[1]

    def test_default_provider_is_healthy_and_every_request_can_be_failed(self):
        control = MockControl('chat', {})
        config = control.snapshot()['config']
        self.assertTrue(config['dynamic_response'])
        self.assertFalse(config['fail_after_first_chunk'])
        self.assertEqual(config['fault_status'], 500)
        self.assertEqual((config['fail_first_n'], config['fail_every_n']), (0, 0))
        control.snapshot(updates={'fail_every_n': 1})
        for i in range(2):
            _, record = control.begin({'model': 'chat'}, {'request_id': str(i), 'time': 0}, '/chat/completions')
            self.assertTrue(record['should_fail'])

    def test_first_failure_boundaries_and_health_contract(self):
        for status in (400, 599):
            with self.subTest(status=status):
                state = MockControl('chat', {'fail_first_n': 1, 'fault_status': str(status)})
                self.assertEqual(state.snapshot()['config']['fault_status'], status)
                self.assertNotIn('recent_requests', state.snapshot())
                self.assertNotIn('recent_request_count', state.snapshot())
                for number in (1, 2):
                    _, row = state.begin(
                        {'model': 'chat'}, {'request_id': str(number), 'time': 42}, '/chat/completions'
                    )
                    self.assertEqual(row['should_fail'], number == 1)
                    self.assertEqual(row['message_count'], 0)
                    self.assertEqual(row['started_epoch_ms'], 42000)
                    self.assertEqual(row['content_chunk_count'], 0)
                    self.assertIsNone(row['first_chunk_ms'])
                health = state.snapshot(health=True)
                self.assertTrue(health['ok'])
                self.assertEqual(health['recent_request_count'], 2)

    def test_timing_distinguishes_wall_clock_from_elapsed_milliseconds(self):
        record = {}
        with patch('time.time', return_value=1000), patch('time.monotonic', return_value=5.0123456):
            mark_timing(record, 'first_chunk', 5)
        self.assertEqual(record['first_chunk_epoch_ms'], 1000000)
        self.assertEqual(record['first_chunk_ms'], 12.346)

    def test_rejected_configuration_is_atomic_even_with_reset(self):
        self.start()
        before = self.control.snapshot(recent=True)
        for invalid in (
            {'fail_frist_n': 1},
            {'fault_status': 399},
            {'fault_status': 600},
            {'fail_first_n': '2ms'},
            {'fail_models': [None]},
            {'dynamic_response': 'sometimes'},
            {'chunk_count': -1},
            {'fail_after_first_chunk_mode': 'unknown'},
            {'response_text': []},
            [],
        ):
            with self.subTest(invalid=invalid):
                updates = {'fail_every_n': 1, **invalid} if isinstance(invalid, dict) else invalid
                with self.assertRaises(ValueError):
                    self.control.snapshot(updates=updates, reset=True)
                self.assertEqual(self.control.snapshot(recent=True), before)
        self.assertTrue(self.start()['should_fail'])

    def test_reconfigure_retains_the_counter_and_trims_recent_requests(self):
        self.assertFalse(self.start()['should_fail'])
        self.assertTrue(self.start()['should_fail'])
        self.assertTrue(self.start('bad-b')['should_fail'])
        after = self.control.snapshot(recent=True, updates={'request_log_limit': 1, 'dynamic_response': 'off'})
        self.assertFalse(after['config']['dynamic_response'])
        self.assertEqual([row['request_number'] for row in after['recent_requests']], [3])
        self.assertTrue(self.start()['should_fail'])
        reset = self.control.snapshot(reset=True, health=True, updates={'request_log_limit': 0})
        self.assertEqual((reset['request_count'], reset['recent_request_count']), (0, 0))
        self.assertFalse(self.start()['should_fail'])
        self.assertEqual(self.control.snapshot(recent=True)['recent_requests'], [])
