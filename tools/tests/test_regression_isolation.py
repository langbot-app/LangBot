"""Challenge isolation oracles with serialized, duplicated, and crossed evidence."""

import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.runners.ci_scenarios import suite_profile
from tools.cases.cancel_pressure import check_stop, verify_terminal
from tools.cases.isolation import (
    CASE_NAMES,
    cancel_neighbor,
    check_reply,
    overlapping,
    verify_blackbox_replies,
    verify_wire,
)
from tools.cases.local import DEFAULT_GROUPS
from tools.runners.scenarios import expanded_profile
from tools.runners.suite_engine import validate


class IsolationTests(unittest.TestCase):
    def test_old_exec_must_stop_before_the_delayed_write(self):
        def event(action, when, box='old', command='delayed', code='137'):
            return {
                'Action': action,
                'timeNano': int(when * 1e9),
                'Actor': {'ID': box, 'Attributes': {'execID': command, 'exitCode': code}},
            }

        start = event('exec_start: sleep 8; printf LATE_SIDE_EFFECT', 1)
        stopped = event('exec_die', 3)
        death = event('die', 4)
        ok = check_stop([start, stopped, death], 'old', 2)
        self.assertEqual(ok['remaining_before_marker_ms'], 5000)
        for events in (
            [stopped, death],
            [start, death],
            [start, stopped],
            [start, start, stopped, death],
            [start, event('exec_die', 3, command='different'), death],
            [start, event('exec_die', 3, code='0'), death],
            [start, event('exec_die', 1.99), death],
            [start, stopped, event('die', 4, box='replacement')],
            [start, stopped, event('die', 9)],
        ):
            with self.subTest(events=events), self.assertRaises(ValueError):
                check_stop(events, 'old', 2)

    def test_pressure_terminal_contract_distinguishes_host_cancellation(self):
        def event(seq, kind, code=None):
            return dict(sequence=seq, type=kind, source='runner', data_json=json.dumps({'code': code}))

        verify_terminal([event(1, 'message.delta')], cancelled=True)
        verify_terminal([event(1, 'run.cancelled')], cancelled=True)
        verify_terminal([event(1, 'run.failed', 'cancelled')], cancelled=True)
        verify_terminal([event(1, 'run.completed')], cancelled=False)
        for events, cancelled in (
            ([], True),
            ([(1, 'run.failed', 'runner.timeout')], True),
            ([(1, 'run.cancelled'), (2, 'message.delta')], True),
            ([(1, 'run.completed')], True),
            ([(1, 'run.completed'), (2, 'run.completed')], False),
            ([(1, 'run.cancelled'), (2, 'run.completed')], False),
            ([(2, 'run.completed')], False),
            ([(1, 'message.delta')], False),
        ):
            with self.subTest(events=events), self.assertRaises(ValueError):
                verify_terminal([event(*args) for args in events], cancelled=cancelled)

    def test_sync_stream_snapshots_cannot_hide_foreign_or_incomplete_output(self):
        expected = 'LANGBOT_SLOW_OK GROUP_ACK=aaaa'

        def parts(texts):
            return [{'type': 'Plain', 'text': text} for text in texts]

        check_reply(parts(['LANGBOT_', expected, expected]), expected)
        check_reply(
            [{'type': 'At', 'target': 'qa-isolation-member', 'display': ''}] + parts(['LANGBOT_', expected]),
            expected,
        )
        for texts in ([], ['LANGBOT_'], [expected, 'LANGBOT_'], [expected, expected + ' GROUP_ACK=bbbb']):
            with self.subTest(texts=texts), self.assertRaises(ValueError):
                check_reply(parts(texts), expected)
        invalid_replies = (
            [{'type': 'At', 'target': 'other-member', 'display': ''}] + parts([expected]),
            [{'type': 'At', 'target': 'qa-isolation-member', 'display': ''}],
            [
                {'type': 'At', 'target': 'qa-isolation-member', 'display': ''},
                {'type': 'At', 'target': 'qa-isolation-member', 'display': ''},
            ]
            + parts([expected]),
            [{'type': 'At', 'target': 'qa-isolation-member', 'display': ''}]
            + parts([expected])
            + [{'type': 'At', 'target': 'qa-isolation-member', 'display': ''}],
            [{'type': 'At', 'target': 'qa-isolation-member', 'display': ''}, {'type': 'Image', 'url': 'image'}],
        )
        for reply in invalid_replies:
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                check_reply(reply, expected)

    def test_dedicated_finite_profile_does_not_expand_daily(self):
        profile, _ = suite_profile('isolation', 'test')
        validate(profile)
        self.assertEqual([case['scenario'] for case in profile['cases']], list(CASE_NAMES))
        self.assertNotIn('execution', profile)
        self.assertNotIn('isolation', DEFAULT_GROUPS)
        self.assertFalse(set(CASE_NAMES) & {case.get('scenario') for case in expanded_profile(DEFAULT_GROUPS)['cases']})
        with self.assertRaisesRegex(ValueError, 'dedicated suite'):
            expanded_profile(['isolation'])

    def test_serial_execution_or_incomplete_timing_cannot_pass_overlap(self):
        first = {'started_at': '2026-10-29 01:00:00', 'finished_at': '2026-10-29 01:00:02'}
        second = {'started_at': '2026-10-29 01:00:01', 'finished_at': '2026-10-29 01:00:03'}
        self.assertEqual(overlapping([first, second]), [first, second])
        for invalid in ({**second, 'started_at': first['finished_at']}, {**second, 'finished_at': None}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                overlapping([first, invalid])

    def test_wire_rejects_crossed_history_duplicates_wrong_model_and_wrong_reply(self):
        receipt = {'group': 'test-a', 'turn': 2, 'token': 'bbbb', 'model': 'mock-slow', 'expected': 'LANGBOT_SLOW_OK'}
        record = {
            'status': 200,
            'response_complete': True,
            'request': {
                'model': 'mock-slow',
                'messages': [
                    {'role': 'user', 'content': 'LB_GROUP=test-a LB_TURN=1 LB_TOKEN=aaaa LB_PREVIOUS=none'},
                    {'role': 'assistant', 'content': 'LANGBOT_SLOW_OK GROUP_ACK=aaaa'},
                    {'role': 'user', 'content': 'LB_GROUP=test-a LB_TURN=2 LB_TOKEN=bbbb LB_PREVIOUS=aaaa'},
                ],
            },
            'response': {'content': 'LANGBOT_SLOW_OK GROUP_ACK=bbbb'},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'wire.jsonl'
            suite = SimpleNamespace(profile={'smoke': {'mock_records': str(path)}}, path=lambda value: value)

            def check(rows):
                path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
                return verify_wire(suite, {}, [receipt])

            self.assertEqual(check([record])['requests'], 1)
            other = json.loads(json.dumps(record).replace('test-a', 'test-b').replace('bbbb', 'cccc'))
            path.write_text(json.dumps(record) + '\n' + json.dumps(other) + '\n')
            with self.assertRaisesRegex(ValueError, 'another turn'):
                verify_wire(suite, {}, [dict(receipt, token='cccc'), dict(receipt, group='test-b')])
            crossed = copy.deepcopy(record)
            crossed['request']['messages'][0]['content'] = crossed['request']['messages'][0]['content'].replace(
                'test-a', 'test-b'
            )
            wrong_model = copy.deepcopy(record)
            wrong_model['request']['model'] = 'mock-chat'
            wrong_reply = copy.deepcopy(record)
            wrong_reply['response']['content'] = 'LANGBOT_SLOW_OK GROUP_ACK=aaaa'
            incomplete = {**record, 'response_complete': False}
            for rows in ([], [record, record], [crossed], [wrong_model], [wrong_reply], [incomplete]):
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    check(rows)

    def test_verify_blackbox_replies_rejects_missing_or_failed_receipts(self):
        good = {'assertions': {'response_identity': 'passed', 'exact_reply': 'passed'}}
        self.assertEqual(verify_blackbox_replies([good, good], 2), {'receipts': 2, 'isolated': True})
        for bad in (
            [good],
            [good, {'assertions': {'response_identity': 'passed'}}],
            [good, {'assertions': {'response_identity': 'passed', 'exact_reply': 'failed'}}],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify_blackbox_replies(bad, 2)

    def test_cancel_neighbor_marks_blackbox_reply_failed_instead_of_incomplete(self):
        cases = (
            (
                'exact_reply',
                {'response_identity': 'passed', 'exact_reply': 'failed'},
                ValueError('foreign output'),
                True,
            ),
            ('response_identity', {'response_identity': 'failed'}, ValueError('missing reply'), True),
            (
                'transport_only',
                {'response_identity': 'passed', 'exact_reply': 'passed'},
                RuntimeError('db busy'),
                False,
            ),
        )
        for label, receipt_assertions, error, expect_failed in cases:
            with self.subTest(case=label):
                suite = SimpleNamespace(
                    variables={'core_base_url': 'http://127.0.0.1:5300', 'workspace_uuid': 'ws-1'},
                    timeout=lambda seconds: seconds,
                )
                row = {'after_id': 1, 'box_session_id': 'sess-1'}

                def fake_turn(suite_arg, item, number, barrier, receipt):
                    receipt['assertions'] = dict(receipt_assertions)
                    raise error

                def fake_run_case(suite_arg, case, row_arg, *, before_cancel=None):
                    before_cancel()

                with (
                    patch('tools.cases.isolation.turn', side_effect=fake_turn),
                    patch('tools.cases.isolation.execution.run_case', side_effect=fake_run_case),
                    patch(
                        'tools.cases.isolation.execution._poll',
                        return_value={'run_id': 'run-peer', 'started_at': '2026-11-29 00:00:00'},
                    ),
                    patch(
                        'tools.cases.isolation.execution._sessions',
                        return_value={'sess-1': {'status': 'running'}},
                    ),
                    self.assertRaises(type(error)) as ctx,
                ):
                    cancel_neighbor(suite, row, ('bot-1', 'LANGBOT_SLOW_OK', 'mock-slow'))
                self.assertEqual(str(ctx.exception), str(error))
                self.assertEqual(len(row.get('requests', [])), 1)
                if expect_failed:
                    self.assertEqual(row['assertions'].get('blackbox_neighbor_reply'), 'failed')
                else:
                    self.assertNotIn('blackbox_neighbor_reply', row.get('assertions', {}))


if __name__ == '__main__':
    unittest.main()
