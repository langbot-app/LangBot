"""Challenge the file lifecycle and OneBot wire oracles without external dependencies."""

from contextlib import nullcontext
import hashlib
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.regression import regression_platform_storage_cases as cases
from tools.regression import regression_resource_cases as resources


class PlatformStorageCasesTests(unittest.TestCase):
    def setUp(self):
        self.suite = SimpleNamespace(
            secrets=[],
            variables={'workspace_uuid': 'workspace', 'core_base_url': 'http://localhost', 'chat_pipeline': 'pipeline'},
            timeout=lambda seconds: seconds,
            write=Mock(),
        )
        self.row = {'case': 'platform_bidirectional_flow'}

    def test_file_uses_the_returned_artifact_and_attempts_delete_once(self):
        self.row['case'] = 'file_upload_roundtrip'
        meta = {'id': 'art_' + 'a' * 32}
        account_meta = {'id': 'art_' + 'b' * 32}
        state = {'content': None}

        def upload(suite, path, name, content, **kwargs):
            self.assertEqual(path, '/api/v1/files/images')
            if name.endswith('.exe') or name.startswith('qa/'):
                return 200, {}, {'code': 400, 'msg': 'rejected'}
            target = account_meta if 'account' in name else meta
            target.update(
                name=name, digest=hashlib.sha256(content).hexdigest(), size=len(content), mime_type='image/png'
            )
            state['content'] = content
            return 200, {}, {'code': 0, 'data': {'file_key': 'sample.png', 'artifact_id': target['id']}}

        def raw_response(suite, method, path, *args, **kwargs):
            if path.startswith('/api/v1/files/image/qa-missing-'):
                return 404, {}, b''
            return 200, {'content-type': 'image/png'}, state['content']

        with (
            patch.object(cases, 'auth_headers', return_value={}),
            patch.object(cases, 'user_headers', return_value={'Authorization': 'Bearer user'}),
            patch.object(cases, 'multipart_upload', side_effect=upload),
            patch.object(resources, 'raw_request', side_effect=raw_response) as raw,
            patch.object(
                cases,
                'request',
                side_effect=[meta, account_meta, {'code': 'artifact_in_use'}],
            ) as requests,
        ):
            cases.file_upload_roundtrip(self.suite, {'expect': 'OK'}, self.row)
        path = '/api/v1/artifacts/' + meta['id']
        account_path = '/api/v1/artifacts/' + account_meta['id']
        self.assertEqual(
            [call.args[2:4] for call in requests.call_args_list],
            [('GET', path), ('GET', account_path), ('DELETE', path)],
        )
        self.assertEqual(self.row['assertions']['legacy_alias_delete_guarded'], 'passed')
        self.assertEqual(self.row['assertions']['image_invalid_extension_rejected'], 'passed')
        self.assertEqual(self.row['assertions']['image_path_separator_rejected'], 'passed')
        self.assertEqual(
            [entry['state'] for entry in self.row['owned_resources']],
            ['pinned_by_legacy_alias', 'pinned_by_legacy_alias'],
        )
        self.assertEqual(self.row['expected_log_anomalies'][-1]['pattern'], f'core|CORE.HTTP|access||DELETE {path} 409')
        self.assertIn(('GET', path + '/content'), [call.args[1:3] for call in raw.call_args_list])

    def test_unknown_bot_fingerprint(self):
        with patch.object(resources, 'raw_request', return_value=(404, {}, b'{"error":"Bot not found"}')) as raw:
            cases._verify_webhook_boundary(self.suite, self.row)
        self.assertRegex(raw.call_args.args[2], r'^/bots/[0-9a-f-]{36}$')
        (rule,) = self.row['expected_log_anomalies']
        self.assertEqual(rule['pattern'], 'core|CORE.HTTP|access||POST /bots/# 404')
        self.assertEqual(rule['max_count'], 1)
        self.assertLessEqual(rule['not_before'], rule['not_after'])

    def test_onebot_wire_and_delayed_persistence(self):
        expected = [
            ('private', 'user_id', 10001, 'person_10001'),
            ('group', 'group_id', 20001, 'groupmember_5_20001_10001'),
        ]
        for fault in ('', 'type', 'target', 'text'):
            with self.subTest(fault=fault):
                ws = Mock()
                frames, messages = [], []
                for kind, field, target, session in expected:
                    params = {
                        'message_type': 'group' if fault == 'type' else kind,
                        field: target + (fault == 'target'),
                        'message': 'wrong' if fault == 'text' else 'LANGBOT_CHAT_OK',
                    }
                    frames.append(json.dumps({'action': 'send_msg', 'echo': kind, 'params': params}))
                    messages.append(
                        {
                            'bot_id': 'bot',
                            'pipeline_id': 'pipeline',
                            'role': 'assistant',
                            'status': 'success',
                            'session_id': session,
                        }
                    )
                ws.recv.side_effect = frames
                with (
                    patch.object(cases, 'owned_resource', return_value=nullcontext(('/bots/bot', 'bot'))),
                    patch.object(cases, '_verify_webhook_boundary'),
                    patch.dict(
                        sys.modules,
                        {'websockets.sync.client': SimpleNamespace(connect=Mock(return_value=nullcontext(ws)))},
                    ),
                    patch.object(
                        cases,
                        'api',
                        side_effect=[(200, {'code': 0, 'data': {'messages': m}}) for m in (messages[:1], messages)],
                    ) as read,
                ):
                    if fault:
                        with self.assertRaises(ValueError):
                            cases.platform_bidirectional_flow(self.suite, {'expect': 'OK'}, self.row)
                    else:
                        cases.platform_bidirectional_flow(self.suite, {'expect': 'OK'}, self.row)
                        self.assertEqual(read.call_count, 2)
                        self.assertEqual(self.row['assertions']['platform_conversation_persistence'], 'passed')

    def test_monitoring_session_ids_use_canonical_group_member_shape(self):
        peer = cases.OneBotSandboxPeer(12000002, user_id=7, group_id=12345)
        self.assertEqual(
            cases._expected_monitoring_sessions(peer),
            {'person_7', 'groupmember_5_12345_7'},
        )
