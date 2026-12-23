"""Exercise the real HTTP server without LangBot, credentials or dependencies."""

from concurrent.futures import ThreadPoolExecutor
import base64
from http.client import HTTPResponse, IncompleteRead, RemoteDisconnected
import json
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import struct
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import tools.base.fake_llm as mock_llm
from tools.base.fake_llm import MockServer, validate_scenarios


class MockLLMTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        scenarios = json.loads(mock_llm.DEFAULT_SCENARIOS.read_text(encoding='utf-8'))
        scenarios['test-fixed-vector'] = {
            'kind': 'embedding',
            'vector': [1.25, -2.5, 0],
            'status': 503,
            'recover_after': 1,
        }
        scenarios['test-stall-recovery'] = {
            **scenarios['mock-stream-stall'],
            'stall_seconds': 0.2,
            'recover_after': 1,
        }
        scenarios['test-delay-recovery'] = {
            'delay_seconds': 0.2,
            'recover_after': 1,
            'steps': [{'content': 'RECOVERED'}],
        }
        scenarios['test-partial-frame'] = {'steps': [{'content': 'ok'}], 'truncate_after_bytes': 12}
        cls.server = MockServer(('127.0.0.1', 0), scenarios, Path(cls.tmp.name) / 'requests.jsonl')
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.tmp.cleanup()

    def post(self, model='mock-chat', timeout=5, **kwargs):
        body = {
            'model': model,
            'messages': [{'role': 'user', 'content': 'test'}],
            **kwargs,
        }
        request = Request(
            self.url + '/v1/chat/completions',
            data=json.dumps(body).encode(),
            headers={
                'Content-Type': 'application/json',
                'Authorization': 'Bearer must-not-be-recorded',
            },
        )
        with urlopen(request, timeout=timeout) as response:
            return response.read().decode()

    def embed(self, timeout=5, **patch):
        body = {'model': 'mock-embedding', 'input': ['repeatable fixture', 'another fixture'], **patch}
        request = Request(
            self.url + '/v1/embeddings',
            data=json.dumps(body).encode(),
            headers={'Content-Type': 'application/json'},
        )
        with urlopen(request, timeout=timeout) as response:
            return json.load(response)

    def records(self, scope, count):
        rows = self.server.records(expected=count, timeout=5, scope=scope)
        return sorted(rows, key=lambda row: row.get('attempt', 0))

    def release(self, scope):
        with urlopen(Request(self.url + '/_mock/scopes/' + scope, method='DELETE'), timeout=5) as response:
            return json.load(response)

    def test_record_retains_measured_service_duration(self):
        self.post('test-delay-recovery', mock_scope='duration-record')
        row = self.records('duration-record', 1)[0]
        self.assertGreater(row['time'], 0)
        self.assertGreaterEqual(row['duration_seconds'], row['faults'][0]['elapsed_seconds'])
        self.assertTrue(row['response_complete'])

    def test_chat_and_model_discovery(self):
        with urlopen(self.url + '/v1/models') as response:
            models = json.load(response)
        self.assertIn('mock-box', [m['id'] for m in models['data']])
        self.assertEqual(
            json.loads(self.post())['choices'][0]['message']['content'],
            'LANGBOT_CHAT_OK',
        )

    def test_stream_and_usage(self):
        events = self.post(stream=True, stream_options={'include_usage': True}).splitlines()
        self.assertEqual(events[-2], 'data: [DONE]')
        chunks = [json.loads(line[6:]) for line in events if line.startswith('data: {')]
        content = ''.join(c['choices'][0]['delta'].get('content', '') for c in chunks if c['choices'])
        self.assertEqual(content, 'LANGBOT_CHAT_OK')
        self.assertEqual(chunks[-1]['usage']['total_tokens'], 15)

    def test_group_history_requires_previous_user_reply_and_isolation(self):
        first = {'role': 'user', 'content': 'LB_GROUP=group-a LB_TURN=1 LB_TOKEN=aaa LB_PREVIOUS=none'}
        second = {'role': 'user', 'content': 'LB_GROUP=group-a LB_TURN=2 LB_TOKEN=bbb LB_PREVIOUS=aaa'}
        reply = json.loads(self.post(messages=[first]))['choices'][0]['message']
        self.assertIn('GROUP_ACK=aaa', reply['content'])
        result = json.loads(self.post(messages=[first, reply, second]))['choices'][0]['message']
        self.assertIn('GROUP_ACK=bbb', result['content'])
        other = {'role': 'user', 'content': 'LB_GROUP=group-b LB_TURN=1 LB_TOKEN=ccc LB_PREVIOUS=none'}
        for messages in ([second], [first, second], [other, reply, second]):
            with self.subTest(messages=messages), self.assertRaises(HTTPError) as failure:
                self.post(messages=messages)
            self.addCleanup(failure.exception.close)
            self.assertEqual(failure.exception.code, 400)

    def test_embedding_http_float_base64_and_validation(self):
        first = self.embed()['data']
        self.assertEqual(first, self.embed()['data'])
        self.assertEqual([item['index'] for item in first], [0, 1])
        self.assertEqual(len(first[0]['embedding']), 384)
        self.assertAlmostEqual(sum(value * value for value in first[0]['embedding']), 1)
        encoded = self.embed(encoding_format='base64')['data'][0]['embedding']
        decoded = struct.unpack('<384f', base64.b64decode(encoded))
        for actual, expected in zip(decoded, first[0]['embedding']):
            self.assertAlmostEqual(actual, expected, places=6)
        for patch in ({'input': []}, {'dimensions': 0}, {'encoding_format': 'bad'}, {'model': 'unknown'}):
            with self.subTest(patch=patch), self.assertRaises(HTTPError) as caught:
                self.embed(**patch)
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 400)

    def test_fixed_vector_batch_and_recovery(self):
        options = {'model': 'test-fixed-vector', 'mock_scope': 'fixed-vector'}
        # A dimension mismatch must fail without consuming the first injected fault.
        for dimensions, status in ((4, 400), (3, 503)):
            with self.assertRaises(HTTPError) as caught:
                self.embed(**options, dimensions=dimensions)
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, status)
        rows = self.embed(**options)['data']
        self.assertEqual([row['index'] for row in rows], [0, 1])
        self.assertEqual([row['embedding'] for row in rows], [[1.25, -2.5, 0]] * 2)
        encoded = self.embed(**options, dimensions=3, encoding_format='base64')['data']
        expected = struct.pack('<3f', 1.25, -2.5, 0)
        self.assertEqual([base64.b64decode(row['embedding']) for row in encoded], [expected, expected])

    def box_turn(self, streaming=False):
        messages = [{'role': 'user', 'content': 'run box checks'}]
        tools = [
            {
                'type': 'function',
                'function': {'name': 'exec', 'parameters': {'type': 'object'}},
            }
        ]
        commands = []
        for _ in range(2):
            wire = self.post('mock-box', messages=messages, tools=tools, stream=streaming)
            if streaming:
                deltas = [
                    json.loads(line[6:])['choices'][0]['delta']
                    for line in wire.splitlines()
                    if line.startswith('data: {')
                ]
                call = next(d['tool_calls'][0] for d in deltas if d.get('tool_calls') and 'id' in d['tool_calls'][0])
                arguments = ''.join(d['tool_calls'][0]['function']['arguments'] for d in deltas if d.get('tool_calls'))
                call = {
                    **call,
                    'function': {**call['function'], 'arguments': arguments},
                }
                call.pop('index')
                message = {'role': 'assistant', 'content': None, 'tool_calls': [call]}
            else:
                message = json.loads(wire)['choices'][0]['message']
                call = message['tool_calls'][0]
            commands.append(json.loads(call['function']['arguments'])['command'])
            messages.extend(
                [
                    message,
                    {
                        'role': 'tool',
                        'tool_call_id': call['id'],
                        'content': 'LANGBOT_BOX_SENTINEL',
                    },
                ]
            )
        final = json.loads(self.post('mock-box', messages=messages, tools=tools))
        self.assertEqual(final['choices'][0]['message']['content'], 'LANGBOT_BOX_OK')
        self.assertIn('printf LANGBOT_BOX_SENTINEL', commands[0])
        self.assertEqual(commands[1], 'cat /workspace/mock-llm.txt')

    def test_tool_rounds_and_fragmented_stream(self):
        self.box_turn()
        self.box_turn(streaming=True)

    def test_tool_results_require_distinct_call_ids(self):
        for ids in (['same', 'same'], [None], ['']):
            messages = [
                {'role': 'user', 'content': 'run box checks'},
                {'role': 'assistant', 'tool_calls': [{'id': key} for key in ids]},
                {'role': 'tool', 'tool_call_id': ids[0], 'content': 'LANGBOT_BOX_SENTINEL'},
            ]
            tools = [{'type': 'function', 'function': {'name': 'exec'}}]
            with self.subTest(ids=ids), self.assertRaises(HTTPError) as error:
                self.post('mock-box', messages=messages, tools=tools)
            with error.exception as response:
                self.assertEqual(response.code, 400)
                self.assertIn('tool call IDs', json.load(response)['error']['message'])

    def test_concurrent_turns_do_not_share_progress(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.box_turn(), range(8)))

    def test_rag_requires_expected_model_input(self):
        with self.assertRaises(HTTPError) as caught:
            self.post('mock-rag')
        self.addCleanup(caught.exception.close)
        self.assertEqual(caught.exception.code, 400)
        response = json.loads(
            self.post(
                'mock-rag',
                messages=[
                    {'role': 'system', 'content': 'Retrieved document: aurora-parser-rag-9137'},
                    {'role': 'user', 'content': 'What is the documented sentinel?'},
                ],
            )
        )
        self.assertEqual(response['choices'][0]['message']['content'], 'LANGBOT_RAG_OK')

    def test_empty_rag_rejects_context_from_another_knowledge_base(self):
        self.assertIn('LANGBOT_EMPTY_RAG_CHAT_OK', self.post('mock-daily-empty-rag-chat'))
        for leaked in ('aurora-parser-rag-9137', 'cedar-isolation-4826'):
            with self.subTest(leaked=leaked), self.assertRaises(HTTPError) as caught:
                self.post('mock-daily-empty-rag-chat', messages=[{'role': 'user', 'content': leaked}])
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 400)

    def test_concurrent_scopes_fail_independently_then_recover(self):
        def conversation(index):
            scope = f'concurrent-{index}'
            body = {'messages': [{'role': 'user', 'content': f'hello LB_MOCK_SCOPE={scope}'}]}
            with self.assertRaises(HTTPError) as caught:
                self.post('mock-recover-503', **body)
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 503)
            self.assertIn('LANGBOT_CHAT_OK', self.post())
            self.assertIn('LANGBOT_RECOVERY_OK', self.post('mock-recover-503', **body))
            rows = self.records(scope, 2)
            self.assertEqual([row['attempt'] for row in rows], [1, 2])
            self.assertEqual(rows[0]['faults'], [{'kind': 'http_error', 'status': 503}])
            self.assertEqual(rows[1]['faults'], [])
            self.assertTrue(rows[1]['response_complete'])
            self.assertEqual(self.release(scope)['released'], 1)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(conversation, range(8)))

    def test_concurrent_retries_consume_only_one_failure(self):
        def request(_):
            try:
                self.post('mock-recover-503', mock_scope='same-scope')
                return 200
            except HTTPError as exc:
                with exc:
                    return exc.code

        with ThreadPoolExecutor(max_workers=4) as pool:
            statuses = list(pool.map(request, range(8)))
        self.assertEqual(sorted(statuses), [200] * 7 + [503])
        rows = self.records('same-scope', 8)
        self.assertEqual(sorted(row['attempt'] for row in rows), list(range(1, 9)))
        self.assertEqual(self.release('same-scope')['released'], 1)

    def test_stream_closes_mid_json(self):
        with self.assertRaises(IncompleteRead) as caught:
            self.post('test-partial-frame', stream=True)
        self.assertEqual(caught.exception.partial, b'data: {"id":')

    def test_stream_disconnect_is_a_transport_failure_and_recovers(self):
        with self.assertRaises(IncompleteRead) as caught:
            self.post('mock-recover-stream-disconnect', stream=True, mock_scope='disconnect')
        self.assertIn(b'LANGBOT_', caught.exception.partial)
        self.assertNotIn(b'[DONE]', caught.exception.partial)
        result = self.post('mock-recover-stream-disconnect', stream=True, mock_scope='disconnect')
        self.assertIn('data: [DONE]', result)
        rows = self.records('disconnect', 2)
        self.assertEqual(rows[0]['faults'], [{'kind': 'stream_disconnect', 'after_chunks': 2}])
        self.assertFalse(rows[0]['response_complete'])
        self.assertTrue(rows[0]['injected_disconnect'])
        self.assertEqual(rows[1]['faults'], [])
        self.assertTrue(rows[1]['response_complete'])
        self.release('disconnect')

    def test_delay_and_midstream_stall_timeout_then_recover(self):
        for model, stream, kind in (
            ('test-delay-recovery', False, 'delay'),
            ('test-stall-recovery', True, 'stream_stall'),
        ):
            with self.subTest(model=model):
                with self.assertRaises(TimeoutError):
                    self.post(model, stream=stream, timeout=0.05, mock_scope=model)
                self.assertIn('LANGBOT_CHAT_OK', self.post())
                result = self.post(model, stream=stream, mock_scope=model)
                self.assertIn('data: [DONE]' if stream else 'RECOVERED', result)
                rows = self.records(model, 2)
                self.assertEqual(rows[0]['faults'][0]['kind'], kind)
                self.assertGreaterEqual(rows[0]['faults'][0]['elapsed_seconds'], 0.2)
                self.assertEqual(rows[1]['faults'], [])
                self.release(model)

    def test_embedding_errors_timeout_count_and_dimension(self):
        for status in (429, 503):
            scope = f'embed-{status}'
            with self.assertRaises(HTTPError) as caught:
                self.embed(model=f'mock-embedding-{status}', mock_scope=scope)
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, status)
            self.assertEqual(self.records(scope, 1)[0]['faults'], [{'kind': 'http_error', 'status': status}])
        with self.assertRaises(TimeoutError):
            self.embed(model='mock-embedding-timeout', mock_scope='embed-timeout', timeout=0.05)
        self.assertEqual(len(self.embed()['data']), 2)
        for encoding in ('float', 'base64'):
            wrong_count = self.embed(model='mock-embedding-wrong-count', encoding_format=encoding)
            self.assertEqual(len(wrong_count['data']), 1)
            wrong_dimension = self.embed(
                model='mock-embedding-wrong-dimension',
                dimensions=4,
                encoding_format=encoding,
            )
            self.assertEqual([item['index'] for item in wrong_dimension['data']], [0, 1])
            vector = wrong_dimension['data'][0]['embedding']
            self.assertEqual(len(vector) if encoding == 'float' else len(base64.b64decode(vector)) // 4, 3)
        delay = self.records('embed-timeout', 1)[0]['faults'][0]
        self.assertEqual(delay['kind'], 'delay')
        self.assertGreaterEqual(delay['elapsed_seconds'], 2)

    def test_embedding_recovery_scope_does_not_modify_vectors(self):
        expected = self.embed()['data']

        def conversation(scope):
            with self.assertRaises(HTTPError) as caught:
                self.embed(model='mock-embedding-recover-503', mock_scope=scope)
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 503)
            result = self.embed(model='mock-embedding-recover-503', mock_scope=scope)
            self.assertEqual(result['data'], expected)
            self.assertEqual(self.records(scope, 2)[1]['faults'], [])
            self.release(scope)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(conversation, ('embed-a', 'embed-b')))

    def test_markers_select_current_scope_and_invalid_input_does_not_advance(self):
        with self.assertRaises(HTTPError) as caught:
            self.post('mock-recover-503', messages=[], mock_scope='marker-current')
        self.addCleanup(caught.exception.close)
        self.assertEqual(caught.exception.code, 400)
        with self.assertRaises(HTTPError) as caught:
            self.post(
                'mock-recover-503',
                messages=[
                    {'role': 'user', 'content': 'LB_MOCK_SCOPE=marker-old'},
                    {'role': 'assistant', 'content': 'prior reply'},
                    {'role': 'user', 'content': [{'type': 'text', 'text': 'LB_MOCK_SCOPE=marker-current'}]},
                ],
            )
        self.addCleanup(caught.exception.close)
        self.assertEqual(caught.exception.code, 503)
        self.assertEqual(self.records('marker-current', 1)[0]['attempt'], 1)
        self.assertIn('LANGBOT_RECOVERY_OK', self.post('mock-recover-503', mock_scope='marker-current'))
        self.assertEqual(self.release('marker-current')['released'], 1)
        self.assertEqual(self.release('marker-old')['released'], 0)
        with self.assertRaises(HTTPError) as caught:
            self.embed(model='mock-embedding-recover-503', input=['LB_MOCK_SCOPE=marker-embed'])
        self.addCleanup(caught.exception.close)
        self.assertEqual(caught.exception.code, 503)
        self.assertEqual(self.records('marker-embed', 1)[0]['attempt'], 1)
        self.release('marker-embed')

    def test_scope_validation_capacity_expiry_and_cleanup(self):
        for scope in (None, '', [], 'x' * 129, 'bad/scope'):
            with self.subTest(scope=scope), self.assertRaises(HTTPError) as caught:
                self.post('mock-recover-503', mock_scope=scope)
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 400)
        with patch.object(mock_llm, 'MAX_FAULT_SCOPES', len(self.server.fault_scopes) + 1):
            with self.assertRaises(HTTPError) as caught:
                self.post('mock-recover-503', mock_scope='capacity-a')
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 503)
            with self.assertRaises(HTTPError) as caught:
                self.post('mock-recover-503', mock_scope='capacity-b')
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 400)
            self.assertIn('scope limit', caught.exception.read().decode())
            self.assertIn('LANGBOT_RECOVERY_OK', self.post('mock-recover-503', mock_scope='capacity-a'))
            self.assertEqual(self.release('capacity-a')['released'], 1)
            with self.assertRaises(HTTPError) as caught:
                self.post('mock-recover-503', mock_scope='capacity-b')
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 503)
            with patch.object(mock_llm, 'FAULT_SCOPE_TTL_SECONDS', 0), self.assertRaises(HTTPError) as caught:
                self.post('mock-recover-503', mock_scope='capacity-b')
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 503)
        self.assertEqual(self.release('capacity-b')['released'], 1)
        self.assertEqual(self.release('capacity-b')['released'], 0)

    def test_scenario_controls_reject_invalid_values(self):
        for control in (
            {'delay_seconds': 61},
            {'delay_seconds': float('nan')},
            {'delay_seconds': True},
            {'recover_after': 0},
            {'disconnect_after_chunks': -1},
            {'stall_after_chunks': 2},
            {'stall_seconds': 1},
            {'embedding_fault': 'count'},
            {'forbid_prompt': 'not-an-array'},
        ):
            scenario = {'steps': [{'content': 'OK'}], **control}
            if 'forbid_prompt' in control:
                scenario = {'steps': [{'content': 'OK', **control}]}
            with self.subTest(control=control), self.assertRaises(ValueError):
                validate_scenarios({'invalid': scenario})

    def test_errors_and_invalid_requests(self):
        for status in (401, 429, 503):
            with self.subTest(status=status), self.assertRaises(HTTPError) as caught:
                self.post(f'mock-{status}')
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, status)
        for kwargs in (
            {'model': 'unknown'},
            {'messages': []},
            {'stream_options': []},
            {'model': 'mock-box', 'tools': []},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(HTTPError) as caught:
                self.post(**kwargs)
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 400)
        messages = [
            {'role': 'user', 'content': 'test'},
            {'role': 'assistant', 'tool_calls': [{'id': 'call1'}]},
        ]
        with self.assertRaises(HTTPError) as caught:
            self.post('mock-box', messages=messages)
        self.addCleanup(caught.exception.close)
        self.assertEqual(caught.exception.code, 400)
        messages.append({'role': 'tool', 'tool_call_id': 'call1', 'content': 'wrong output'})
        with self.assertRaises(HTTPError) as caught:
            self.post('mock-box', messages=messages)
        self.addCleanup(caught.exception.close)
        self.assertEqual(caught.exception.code, 400)

    def test_record_omits_authorization(self):
        self.post(mock_scope='authorization-log')
        recorded = self.records('authorization-log', 1)[0]
        self.assertNotIn('must-not-be-recorded', json.dumps(recorded))
        self.assertIn('request_id', recorded)


class ScenarioFaultTest(unittest.TestCase):
    def server(self, scenario):
        with patch.object(mock_llm.ThreadingHTTPServer, '__init__', return_value=None):
            server = MockServer(('localhost', 0), {'model': scenario})
        server.record = Mock()
        return server

    def request(self, server, *, embedding=False, stream=False):
        body = {'model': 'model', 'mock_scope': 'one'}
        if embedding:
            path = '/v1/embeddings'
            body['input'] = 'hello'
        else:
            path = '/v1/chat/completions'
            body.update(messages=[{'role': 'user', 'content': 'hello'}], stream=stream)
        payload = json.dumps(body).encode()
        sock = Mock()
        sock.makefile.return_value = BytesIO(
            f'POST {path} HTTP/1.0\r\nContent-Length: {len(payload)}\r\n\r\n'.encode() + payload
        )
        mock_llm.Handler(sock, ('localhost', 1), server)
        sock.makefile.return_value = BytesIO(b''.join(call.args[0] for call in sock.sendall.call_args_list))
        response = HTTPResponse(sock)
        response.begin()
        self.addCleanup(response.close)
        return response

    def test_recording_failure_cannot_look_like_an_empty_log(self):
        with (
            tempfile.TemporaryDirectory() as root,
            MockServer(
                ('127.0.0.1', 0), {'model': {'steps': [{'content': 'ok'}]}}, Path(root) / 'requests.jsonl'
            ) as server,
        ):
            with patch.object(Path, 'open', side_effect=OSError('disk full')), self.assertRaises(OSError):
                server.record({'status': 200})
            with self.assertRaisesRegex(OSError, 'disk full'):
                server.records(expected=1, timeout=0)

    def test_closing_interrupts_injected_delay_and_keeps_incomplete_evidence(self):
        server = self.server({'steps': [{'content': 'ok'}], 'delay_seconds': 1})
        server.closing.set()
        with self.assertRaises(RemoteDisconnected):
            self.request(server)
        entry = server.record.call_args.args[0]
        self.assertTrue(entry['disconnected'])
        self.assertFalse(entry['response_complete'])

    def test_retry_after_is_only_on_injected_error(self):
        for status, delay, embedding in ((429, 0, False), (503, 12, True)):
            with self.subTest(status=status):
                scenario = {'kind': 'embedding'} if embedding else {'steps': [{'content': 'ok'}]}
                server = self.server(dict(scenario, status=status, retry_after=delay, recover_after=1))
                response = self.request(server, embedding=embedding)
                self.assertEqual(response.status, status)
                self.assertEqual(response.getheader('Retry-After'), str(delay))
                self.assertEqual(json.load(response)['error']['code'], str(status))
                recovered = self.request(server, embedding=embedding)
                self.assertEqual(recovered.status, 200)
                self.assertIsNone(recovered.getheader('Retry-After'))

    def test_truncate_inside_utf8_character_and_recover(self):
        scenario = {'steps': [{'content': 'a雪b'}]}
        with (
            patch.object(mock_llm.uuid, 'uuid4', return_value=Mock(hex='fixed')),
            patch.object(mock_llm.time, 'time', return_value=1800000000),
        ):
            full = self.request(self.server(scenario), stream=True).read()
            for limit in (12, full.index('雪'.encode()) + 1):
                server = self.server(dict(scenario, truncate_after_bytes=limit, recover_after=1))
                self.assertEqual(self.request(server).status, 400)
                response = self.request(server, stream=True)
                self.assertTrue(response.chunked)
                with self.assertRaises(IncompleteRead) as caught:
                    response.read()
                self.assertEqual(caught.exception.partial, full[:limit])
                entry = server.record.call_args.args[0]
                self.assertEqual(entry['faults'], [{'kind': 'stream_truncate', 'after_bytes': limit}])
                self.assertTrue(entry['injected_disconnect'])
                self.assertFalse(entry['response_complete'])
                self.assertEqual(self.request(server, stream=True).read(), full)

    def test_invalid_fixed_vectors(self):
        for vector in ([], [0] * 4097, [True], ['1'], [float('nan')], [1e100], [10**400]):
            with self.subTest(vector=vector), self.assertRaisesRegex(ValueError, 'vector'):
                validate_scenarios({'model': {'kind': 'embedding', 'vector': vector}})
        for scenario in ({'kind': 'embedding', 'embedding_fault': 'count'}, {'steps': [{'content': 'chat'}]}):
            with self.subTest(scenario=scenario), self.assertRaisesRegex(ValueError, 'vector'):
                validate_scenarios({'model': {**scenario, 'vector': [0.5]}})

    def test_invalid_controls(self):
        for controls in (
            {'retry_after': 1},
            {'status': 503, 'retry_after': -1},
            {'status': 429, 'retry_after': True},
            {'truncate_after_bytes': 0},
            {'truncate_after_bytes': 1.5},
            {'truncate_after_bytes': True},
            {'kind': 'embedding', 'truncate_after_bytes': 1},
        ):
            with self.subTest(controls=controls), self.assertRaises(ValueError):
                self.server({'steps': [{'content': 'ok'}], **controls})


FIXTURE_PATH = Path(__file__).resolve().parents[1] / 'fixtures/mock_llm/e2e_local_agent.json'


class MockCLITest(unittest.TestCase):
    def test_invalid_configuration_fails_before_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scenarios = root / 'broken.json'
            scenarios.write_text('{', encoding='utf-8')
            state = root / 'ready.json'
            for option, value, reason in (
                ('--scenarios', scenarios, 'broken.json'),
                ('--e2e-fixture', root / 'missing.json', 'missing.json'),
                ('--e2e-fixture', FIXTURE_PATH, 'fault_status'),
                ('--record', root, 'IsADirectoryError'),
                ('--port', '-1', 'port'),
            ):
                with self.subTest(option=option, value=value):
                    result = subprocess.run(
                        [sys.executable, '-m', 'tools.runners.mock_llm', '--state-file', state, option, str(value)],
                        cwd=Path(__file__).resolve().parents[2],
                        env={**os.environ, 'LANGBOT_FAKE_PROVIDER_FAULT_STATUS': '200'},
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(reason, result.stderr)
                    self.assertNotIn('Traceback', result.stderr)
                    self.assertFalse(state.exists())


def fixture_body(text, *, tools=(), previous=(), **options):
    return {
        'model': 'qa-model',
        'messages': [{'role': 'user', 'content': text}, *previous],
        'tools': [{'type': 'function', 'function': {'name': name}} for name in tools],
        **options,
    }


class MockFixtureTest(unittest.TestCase):
    def test_handler_routes_completion_and_records_over_in_memory_transport(self):
        from tools.base.fake_llm_control import MockControl

        control = MockControl('qa-model', {'first_token_delay_ms': 0, 'chunk_delay_ms': 0})
        server = Mock(
            control=control,
            scenarios={},
            fixture=json.loads(FIXTURE_PATH.read_text()),
        )
        body = json.dumps(fixture_body('Reply "abc123"', stream=True)).encode()
        request = Mock()
        request.makefile.return_value = BytesIO(
            b'POST /chat/completions HTTP/1.1\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body
        )
        mock_llm.Handler(request, ('127.0.0.1', 1), server)
        wire = b''.join(call.args[0] for call in request.sendall.call_args_list)
        self.assertIn(b'HTTP/1.0 200', wire)
        self.assertIn(b'"content": "abc123"', wire)
        self.assertTrue(wire.endswith(b'data: [DONE]\n\n'))
        recent = control.snapshot(recent=True)['recent_requests']
        self.assertEqual(recent[0]['status'], 'ok')
        self.assertEqual(recent[0]['content_chunk_count'], 1)

    def select(self, text, *, tools=(), previous=(), request_id='example'):
        from tools.base.fake_llm_control import DEFAULT_CONFIG
        from tools.base.fake_llm_fixture import select_fixture_message

        return select_fixture_message(
            fixture_body(text, tools=tools, previous=previous),
            json.loads(FIXTURE_PATH.read_text()),
            DEFAULT_CONFIG,
            request_id,
        )

    def test_parallel_and_sequential_tools_require_their_results_and_context(self):
        for marker, label, sentinel in (
            ('PARALLEL_COMBO', 'parallel', 'qa_parallel_compaction_sentinel_8142'),
            ('MULTITOOL_COMBO', 'multi', 'qa_multitool_compaction_sentinel_6718'),
            ('COMBO_FINAL', 'combo', 'qa_combo_compaction_sentinel_2406'),
        ):
            with self.subTest(marker=marker):
                inputs = (
                    ['combo-tool-ok-local-agent']
                    if label == 'combo'
                    else [f'{label}-tool-a-local-agent', f'{label}-tool-b-local-agent']
                )
                tools = ['qa_plugin_echo']
                reply = self.select(marker, tools=tools)
                expected = inputs if label == 'parallel' else inputs[:1]
                self.assertEqual(
                    [json.loads(call['function']['arguments'])['text'] for call in reply['tool_calls']], expected
                )
                results = [{'role': 'tool', 'content': 'qa-plugin-smoke:' + item} for item in inputs]
                if label == 'multi':
                    reply = self.select(marker, tools=tools, previous=results[:1])
                    self.assertEqual(json.loads(reply['tool_calls'][0]['function']['arguments'])['text'], inputs[1])
                self.assertIn('_MISSING', self.select(marker, tools=tools, previous=results)['content'])
                context = {'role': 'system', 'content': sentinel + ' azalea-cobalt-7421'}
                reply = self.select(marker, tools=tools, previous=[context, *results])
                final_marker = marker if label == 'combo' else marker + '_FINAL'
                self.assertEqual(
                    reply['content'],
                    ' '.join([final_marker, sentinel, 'azalea-cobalt-7421', *(m['content'] for m in results)]),
                )

    def test_summary_error_loop_and_parameterized_tool(self):
        summary = self.select('Conversation to summarize: qa_compaction_sentinel_7391 and parallel_rag_goal')
        self.assertIn('- qa_compaction_sentinel_7391\n- PARALLEL_RAG_GOAL', summary['content'])
        error = self.select(
            'TOOL_ERROR_RECOVERY',
            tools=['qa_plugin_fail'],
            previous=[{'role': 'tool', 'content': {'error': 'Error: qa-plugin-smoke forced failure'}}],
        )
        self.assertEqual(error['content'], 'TOOL_ERROR_RECOVERY_FINAL qa-plugin-smoke forced failure observed')
        loop = [
            self.select('LOOP_LIMIT', tools=['qa_plugin_echo'], request_id=str(index))['tool_calls'][0]
            for index in range(2)
        ]
        self.assertNotEqual(loop[0]['id'], loop[1]['id'])
        previous = [
            {
                'role': 'assistant',
                'content': None,
                'tool_calls': [{'function': {'name': 'echo', 'arguments': 'azalea-cobalt-7421'}}],
            }
        ]
        self.assertEqual(self.select('check history', previous=previous)['content'], 'azalea-cobalt-7421')
        mcp = self.select('Call qa_mcp_echo with exactly this text: qa-custom:123', tools=['qa_mcp_echo'])
        self.assertEqual(json.loads(mcp['tool_calls'][0]['function']['arguments']), {'text': 'qa-custom:123'})


class MockFixtureHTTPTest(unittest.TestCase):
    def setUp(self):
        self.server = MockServer(
            ('127.0.0.1', 0),
            {'unused': {'steps': [{'content': 'unused'}]}},
            fixture=json.loads(FIXTURE_PATH.read_text()),
            model='qa-model',
            config={'first_token_delay_ms': 0, 'chunk_delay_ms': 0},
        )
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, body=None):
        request = Request(
            f'http://127.0.0.1:{self.server.server_port}{path}',
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type': 'application/json'},
        )
        with urlopen(request, timeout=5) as response:
            return response.read().decode()

    def test_invalid_input_does_not_consume_a_configured_failure(self):
        self.request('/__qa/config', {'fail_first_n': 1, 'fault_status': 503})
        for invalid in (
            {'messages': []},
            {'stream': 'false'},
            {'tools': [None]},
            {'tools': [{'function': 'bad'}]},
            {'messages': [{'role': 'assistant', 'tool_calls': ['bad']}]},
            {'tools': 'bad'},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(HTTPError) as caught:
                self.request('/chat/completions', {**fixture_body('hi'), **invalid})
            with caught.exception as response:
                self.assertEqual(response.code, 400)
                self.assertEqual(json.load(response)['error']['type'], 'invalid_request_error')
        self.assertEqual(json.loads(self.request('/__qa/config'))['request_count'], 0)
        body = fixture_body([{'type': 'text', 'text': 'Reply "reply-ok"'}, {'type': 'image_url'}])
        with self.assertRaises(HTTPError) as caught:
            self.request('/chat/completions', body)
        with caught.exception as response:
            self.assertEqual(response.code, 503)
        result = json.loads(self.request('/chat/completions', body))
        self.assertEqual(result['choices'][0]['message']['content'], 'reply-ok')

    def test_aliases_config_fault_and_stream_telemetry(self):
        self.assertTrue(json.loads(self.request('/healthz'))['ok'])
        self.assertEqual(json.loads(self.request('/models'))['data'][0]['id'], 'qa-model')
        config = {'fail_first_n': 1, 'fault_status': 429, 'chunk_count': 2}
        self.request('/__qa/config', {'config': config})
        with self.assertRaises(HTTPError) as fault:
            self.request('/chat/completions', fixture_body('Reply "abcdef"', stream=True))
        self.addCleanup(fault.exception.close)
        self.assertEqual(fault.exception.code, 429)
        stream = self.request('/v1/chat/completions', fixture_body('Reply "abcdef"', stream=True))
        self.assertIn('"content": "abc"', stream)
        self.assertIn('"content": "def"', stream)
        self.assertTrue(stream.endswith('data: [DONE]\n\n'))
        requests = json.loads(self.request('/__qa/config'))['recent_requests']
        self.assertEqual([row['status'] for row in requests], ['http_fault', 'ok'])
        self.assertEqual(requests[1]['content_chunk_count'], 2)
        self.assertIsNotNone(requests[1]['first_content_chunk_epoch_ms'])
        self.assertEqual(json.loads(self.request('/__qa/reset', {}))['request_count'], 0)

    def test_config_preserves_counts_and_rejects_ambiguous_resets(self):
        self.request('/chat/completions', fixture_body('Reply "abc"'))
        for patch in ({'chunk_count': 2}, {'config': {'chunk_count': 3}}):
            state = json.loads(self.request('/__qa/config', {**patch, 'reset_request_count': False}))
            self.assertEqual(state['request_count'], 1)
            self.assertEqual(state['config']['chunk_count'], patch.get('config', patch)['chunk_count'])
        for patch in ({'reset_request_count': 'false'}, {'config': {}, 'chunk_count': 4}):
            with self.assertRaises(HTTPError) as caught:
                self.request('/__qa/config', patch)
            self.addCleanup(caught.exception.close)
            self.assertEqual(caught.exception.code, 400)
        current = json.loads(self.request('/__qa/config'))
        self.assertEqual(current['request_count'], 1)
        self.assertEqual(current['config']['chunk_count'], 3)

    def test_midstream_error_and_disconnect_have_no_done_marker(self):
        for mode in ('error_event', 'disconnect'):
            with self.subTest(mode=mode):
                self.request('/__qa/config', {'fail_after_first_chunk': True, 'fail_after_first_chunk_mode': mode})
                body = fixture_body('Reply "abcdef"', stream=True)
                if mode == 'disconnect':
                    with self.assertRaises(IncompleteRead):
                        self.request('/v1/chat/completions', body)
                else:
                    stream = self.request('/v1/chat/completions', body)
                    self.assertIn('fake_provider_stream_fault', stream)
                    self.assertNotIn('[DONE]', stream)
                records = json.loads(self.request('/__qa/config'))['recent_requests']
                self.assertEqual(records[0]['status'], 'mid_stream_' + mode)


if __name__ == '__main__':
    unittest.main()
