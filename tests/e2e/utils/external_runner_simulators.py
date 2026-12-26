"""Loopback HTTP vendor fixtures for the external Runner E2E."""

from __future__ import annotations

import base64
import contextlib
import hmac
import queue
from email.parser import BytesParser
from email.policy import default
import json
import threading
import urllib.parse
import uuid
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
UPLOAD_ID = 'd8a61b32-e26b-43dd-a6ae-975ad2395c54'
DIFY_FILE_ID = '5d840d0f-951d-463d-8acc-281e4a99c603'
DIFY_FILE_PATH = f'/files/{DIFY_FILE_ID}/image-preview'
DIFY_FILE_QUERY = 'timestamp=1&nonce=fixture&sign=fixture-sig'
DIFY_FILE_URL = f'{DIFY_FILE_PATH}?{DIFY_FILE_QUERY}'
JWT_SECRET = 'fixture-n8n-jwt-secret-for-hs256-protocol'


def probe_mcp(url, token):
    endpoint = urllib.parse.urlsplit(url)
    assert endpoint.scheme == 'http' and endpoint.hostname == '127.0.0.1'
    assert token

    def call(seq, method, params):
        payload = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if seq is not None:
            payload['id'] = seq
        with contextlib.closing(HTTPConnection(endpoint.hostname, endpoint.port, timeout=25)) as connection:
            connection.request(
                'POST',
                endpoint.path,
                body=json.dumps(payload),
                headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
            )
            with connection.getresponse() as response:
                if seq is None:
                    assert response.status == 202
                    return None
                assert response.status == 200, response.status
                result = json.load(response)
        assert result['jsonrpc'] == '2.0' and result['id'] == seq and 'error' not in result
        return result['result']

    initialized = call(
        1,
        'initialize',
        {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'runner-e2e', 'version': '1'}},
    )
    assert initialized['protocolVersion']
    call(None, 'notifications/initialized', {})
    tool = 'langbot_history_page'
    assert tool in {item['name'] for item in call(2, 'tools/list', {})['tools']}
    result = call(3, 'tools/call', {'name': tool, 'arguments': {'limit': 20}})
    assert not result.get('isError'), tool
    items = result['structuredContent']['items']
    seed = next(item['content'] for item in items if item['role'] == 'user' and item['content'] == 'history-seed')
    return f'{tool}:{seed}'


def _extract_asset_token(body):
    if isinstance(body.get('inputs'), dict):
        return body['inputs'].pop('langbot_asset_run_token', None)
    tweaks = body.get('tweaks')
    if isinstance(tweaks, dict) and isinstance(tweaks.get('langbot_asset_run_token'), dict):
        return tweaks.pop('langbot_asset_run_token').get('input_value')
    if isinstance(body.get('custom_variables'), dict):
        return body['custom_variables'].pop('langbot_asset_run_token', None)
    return body.pop('langbot_asset_run_token', None)


class Vendor:
    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()
        self.sessions = {}
        self.dify_sessions = {}
        self.dify_stale_fired = set()
        self.callbacks = queue.Queue()
        self.gateways = {}
        self.upload_users = set()

    def dispatch(self, method, raw_path, body, headers):
        split = urllib.parse.urlsplit(raw_path)
        path = split.path
        query = urllib.parse.parse_qs(split.query)
        headers = {name.lower(): value for name, value in headers.items()}
        with self.lock:
            token = _extract_asset_token(body)
            event = {'method': method, 'path': path, 'body': body}
            if query:
                event['query'] = query
            self.requests.append(event)
            if (method, path) == ('GET', '/assets/probe.png'):
                return 200, 'image/png', PNG
            if (method, path) == ('GET', '/dify' + DIFY_FILE_PATH):
                event['auth_present'] = 'authorization' in headers
                event['raw_query'] = split.query
                if event['auth_present']:
                    return 403, 'application/json', {'error': 'unexpected authorization on signed file url'}
                if split.query != DIFY_FILE_QUERY:
                    return 400, 'application/json', {'error': 'signature query mismatch'}
                return 200, 'image/png', PNG
            if path.startswith(('/dify/', '/multica/', '/deerflow/', '/coze/')):
                event['auth_ok'] = headers.get('authorization') == 'Bearer fixture'
                if not event['auth_ok']:
                    return 401, 'application/json', {'error': 'unauthorized'}
            elif path.startswith(('/langflow/', '/weknora/')):
                event['auth_ok'] = headers.get('x-api-key') == 'fixture'
                if not event['auth_ok']:
                    return 401, 'application/json', {'error': 'unauthorized'}
            if path.startswith('/multica/'):
                event['workspace_ok'] = headers.get('x-workspace-id') == 'fixture'
                if not event['workspace_ok']:
                    return 403, 'application/json', {'error': 'wrong workspace'}
            if 'SIM_HTTP_500' in json.dumps(body):
                return 500, 'application/json', {'error': 'SIM_HTTP_500'}
            if (method, path) == ('POST', '/dify/v1/files/upload'):
                assert body['png_ok']
                self.upload_users.add(body['user'])
                return 200, 'application/json', {'id': UPLOAD_ID}
            if (method, path) == ('POST', '/coze/v1/files/upload'):
                assert body['png_ok']
                self.upload_users.add('coze')
                return 200, 'application/json', {'code': 0, 'msg': '', 'data': {'id': UPLOAD_ID}}
            if (method, path) == ('POST', '/dify/v1/workflows/run'):
                assert body['inputs']['langbot_user_message_text'] == 'WORKFLOW_PROBE'
                events = [
                    {'event': item, 'data': {'id': 'node'}}
                    for item in ('workflow_started', 'node_started', 'node_finished')
                ]
                events.append({'event': 'workflow_finished', 'data': {'outputs': {'answer': 'WORKFLOW_OK'}}})
                return 200, 'text/event-stream', ''.join('data: ' + json.dumps(e) + '\n\n' for e in events)
            gateway = None
            if 'ASSET_GATEWAY_PROBE' in json.dumps(body):
                assert token
                gateway = self.gateways[path]
        marker = ''
        if gateway:
            marker = probe_mcp(gateway, token)
        with self.lock:
            if (method, path) == ('POST', '/dify/v1/chat-messages'):
                user = body['user']
                if 'SIM_SSE_ERROR' in body['query']:
                    events = [{'event': 'error', 'message': 'SIM_SSE_ERROR'}]
                elif 'STALE_404_PROBE' in body['query'] and user not in self.dify_stale_fired:
                    assert body['conversation_id'] and body['conversation_id'] == self.dify_sessions.get(user)
                    self.dify_stale_fired.add(user)
                    del self.dify_sessions[user]
                    return (
                        404,
                        'application/json',
                        {'code': 'not_found', 'status': 404, 'message': 'Conversation Not Exists'},
                    )
                else:
                    if body['conversation_id'] != self.dify_sessions.get(user, ''):
                        return 409, 'application/json', {'error': 'unexpected conversation_id'}
                    seed_key = (
                        f'fixture:dify:{user}:recovered' if user in self.dify_stale_fired else f'fixture:dify:{user}'
                    )
                    session = self.dify_sessions.setdefault(user, str(uuid.uuid5(uuid.NAMESPACE_URL, seed_key)))
                    event['response_conversation_id'] = session
                    if 'AGENT_PROBE' in body['query']:
                        events = [
                            {
                                'event': 'agent_thought',
                                'id': 'thought-1',
                                'tool': 'fixture_search',
                                'observation': '',
                                'conversation_id': session,
                            },
                            {
                                'event': 'agent_thought',
                                'id': 'thought-1',
                                'tool': 'fixture_search',
                                'observation': 'ok',
                                'conversation_id': session,
                            },
                            {
                                'event': 'message_file',
                                'id': 'file-1',
                                'type': 'image',
                                'belongs_to': 'assistant',
                                'url': DIFY_FILE_URL,
                                'conversation_id': session,
                            },
                            {'event': 'agent_message', 'answer': 'AGENT_OK', 'conversation_id': session},
                            {'event': 'message_end', 'conversation_id': session, 'metadata': {}},
                        ]
                        return 200, 'text/event-stream', ''.join('data: ' + json.dumps(e) + '\n\n' for e in events)
                    if 'ATTACHMENT_PROBE' in body['query']:
                        assert user in self.upload_users and [file['upload_file_id'] for file in body['files']] == [
                            UPLOAD_ID
                        ]
                        marker = ' ATTACHMENT_OK'
                    if 'CHATFLOW_PROBE' in body['query']:
                        marker = '<think>hidden</think>CHATFLOW_OK'
                    events = [
                        {'event': 'message', 'answer': 'DIFY_SIM_OK' + marker, 'conversation_id': session},
                        {
                            'event': 'message_end',
                            'conversation_id': session,
                            'metadata': {'retriever_resources': [{'document_name': 'Fixture handbook'}]},
                        },
                    ]
                return 200, 'text/event-stream', ''.join('data: ' + json.dumps(e) + '\n\n' for e in events)
            if (method, path) == ('POST', '/deerflow/api/langgraph/threads'):
                tid = f'deerflow-{len(self.sessions) + 1}'
                self.sessions[tid] = {'vendor': 'deerflow'}
                return 200, 'application/json', {'thread_id': tid}
            if (
                method == 'POST'
                and path.startswith('/deerflow/api/langgraph/threads/')
                and path.endswith('/runs/stream')
            ):
                tid = path.removeprefix('/deerflow/api/langgraph/threads/').removesuffix('/runs/stream')
                if tid not in self.sessions:
                    return 404, 'application/json', {'error': 'unknown thread'}
                if 'SIM_SSE_ERROR' in json.dumps(body):
                    return 200, 'text/event-stream', 'event: error\ndata: {"message": "SIM_SSE_ERROR"}\n\n'
                payload = (
                    'event: values\n'
                    + 'data: '
                    + json.dumps({'messages': [{'type': 'ai', 'content': 'DEERFLOW_SIM_OK'}]})
                    + '\n\n'
                    + 'event: end\ndata: {}\n\n'
                )
                return 200, 'text/event-stream', payload
            if (method, path) == ('POST', '/langflow/api/v1/run/fixture-flow'):
                event_payload = {
                    'session_id': body['session_id'],
                    'outputs': [{'outputs': [{'outputs': {'message': {'message': 'LANGFLOW_SIM_OK' + marker}}}]}],
                }
                return 200, 'text/event-stream', 'data: ' + json.dumps(event_payload) + '\n\n'
            if (method, path) == ('POST', '/weknora/api/v1/sessions'):
                sid = f'weknora-{len(self.sessions) + 1}'
                self.sessions[sid] = {'vendor': 'weknora'}
                return 200, 'application/json', {'data': {'id': sid}}
            if method == 'POST' and path.startswith('/weknora/api/v1/agent-chat/'):
                sid = path.removeprefix('/weknora/api/v1/agent-chat/')
                if sid not in self.sessions:
                    return 404, 'application/json', {'error': 'unknown session'}
                if 'SIM_SSE_ERROR' in json.dumps(body):
                    return (
                        200,
                        'text/event-stream',
                        'data: ' + json.dumps({'response_type': 'error', 'content': 'SIM_SSE_ERROR'}) + '\n\n',
                    )
                chunks = [
                    {'response_type': 'answer', 'content': 'WEKNORA_SIM_OK', 'done': False},
                    {'response_type': 'answer', 'content': '', 'done': True},
                ]
                return 200, 'text/event-stream', ''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks)
            if (method, path) == ('POST', '/coze/v3/chat'):
                conv = query.get('conversation_id', [''])[0]
                event['conversation_id'] = conv
                if not conv:
                    conv = f'coze-{len(self.sessions) + 1}'
                    self.sessions[conv] = {'vendor': 'coze'}
                elif conv not in self.sessions:
                    return 404, 'application/json', {'error': 'unknown conversation'}
                event['response_conversation_id'] = conv
                if 'SIM_SSE_ERROR' in json.dumps(body):
                    err = {'conversation_id': conv, 'last_error': {'code': 5000, 'msg': 'SIM_SSE_ERROR'}}
                    return 200, 'text/event-stream', f'event:conversation.chat.failed\ndata:{json.dumps(err)}\n\n'
                if 'ATTACHMENT_PROBE' in json.dumps(body):
                    msg = body['additional_messages'][0]
                    assert msg['content_type'] == 'object_string'
                    parts = json.loads(msg['content'])
                    assert 'coze' in self.upload_users and any(
                        p.get('type') == 'image' and p.get('file_id') == UPLOAD_ID for p in parts
                    ), parts
                    marker = ' ATTACHMENT_OK'
                sse_events = [
                    ('conversation.message.delta', {'conversation_id': conv, 'content': 'COZE_SIM_OK' + marker}),
                    (
                        'conversation.message.completed',
                        {'conversation_id': conv, 'type': 'answer', 'role': 'assistant', 'content': ''},
                    ),
                    ('conversation.chat.completed', {'conversation_id': conv}),
                ]
                return (
                    200,
                    'text/event-stream',
                    ''.join(f'event:{kind}\ndata:{json.dumps(data)}\n\n' for kind, data in sse_events),
                )
            if (method, path) == ('POST', '/n8n/webhook'):
                if body['chatInput'].startswith('AUTH_'):
                    mode = body['chatInput'][5:]
                    auth = headers.get('authorization', '')
                    if mode == 'basic':
                        ok = auth == 'Basic ' + base64.b64encode(b'fixture:pass').decode()
                    elif mode == 'header':
                        ok = headers.get('x-n8n-fixture') == 'fixture-value'
                    else:
                        import jwt

                        try:
                            claims = jwt.decode(
                                auth.removeprefix('Bearer '),
                                JWT_SECRET,
                                algorithms=['HS256'],
                                options={'require': ['exp', 'iat', 'sub']},
                            )
                            ok = auth.startswith('Bearer ') and claims['sub'] == 'n8n-webhook'
                        except jwt.InvalidTokenError:
                            ok = False
                    event['auth_ok'] = ok
                    if not ok:
                        return 401, 'application/json', {}
                    marker = ' AUTH_OK'
                if 'SIM_NDJSON' in body['chatInput']:
                    return (
                        200,
                        'application/x-ndjson',
                        '\n'.join(
                            json.dumps(x)
                            for x in (
                                {'type': 'item', 'content': 'N8N_'},
                                {'type': 'item', 'content': 'STREAM_OK'},
                                {'type': 'end'},
                            )
                        ),
                    )
                return 200, 'application/json', {'response': 'N8N_SIM_OK' + marker}
            root = '/multica/api/chat/sessions'
            if (method, path) == ('GET', '/multica/api/agents'):
                data = [{'name': 'Protocol Agent', 'id': 'agent-1'}, {'name': 'Second Agent', 'id': 'agent-2'}]
            elif (method, path) == ('GET', '/multica/api/workspaces/fixture'):
                data = {'id': 'fixture', 'name': 'Fixture Workspace', 'slug': 'fixture', 'issue_prefix': 'FIX'}
            elif (method, path) == ('GET', '/multica/api/issues/FIX-42'):
                data = {
                    'id': 'issue-42',
                    'identifier': 'FIX-42',
                    'title': 'Fixture Issue 42',
                    'status': 'in_progress',
                    'priority': 'high',
                    'description': 'Fix protocol coverage',
                }
            elif (method, path) == ('POST', root) and body['agent_id'] in ('agent-1', 'agent-2'):
                session = f'multica-{len(self.sessions) + 1}'
                self.sessions[session] = {'agent_id': body['agent_id']}
                data = {'id': session}
            elif path.startswith(root + '/'):
                session, action = path[len(root) + 1 :].split('/', 1)
                state = self.sessions[session]
                if (method, action) == ('POST', 'messages'):
                    task = 'task-' + str(state.get('count', 0) + 1)
                    state.update(
                        count=state.get('count', 0) + 1, task=task, polls=0, fail='SIM_TASK_FAIL' in body['content']
                    )
                    data = {'task_id': task}
                elif (method, action) == ('GET', 'pending-task'):
                    state['polls'] += 1
                    status = ('queued', 'running', 'gone')[min(state['polls'], 3) - 1]
                    event['status'] = status
                    data = {} if status == 'gone' else {'task_id': state['task'], 'status': status}
                elif (method, action) == ('GET', 'messages/page'):
                    text = 'MULTICA_SIM_OK' + (' ' + state['agent_id'] if state.get('agent_id') == 'agent-2' else '')
                    row = {'task_id': state['task'], 'role': 'assistant', 'content': text}
                    if state['fail']:
                        row.update(failure_reason='SIM_TASK_FAIL', content='SIM_TASK_FAIL')
                    data = {'messages': [row] if state['polls'] >= 3 else []}
                else:
                    return 404, 'application/json', {}
            else:
                return 404, 'application/json', {}
            return 200, 'application/json', data

    def snapshot(self):
        with self.lock:
            return self.requests.copy()


@contextlib.contextmanager
def vendor_server():
    vendor = Vendor()

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            if self.path.startswith('/callback/'):
                from tools.base.http_bot import signature

                expected = signature('fixture-signature', body, self.headers.get('X-LB-Timestamp', ''))
                if not hmac.compare_digest(expected, self.headers.get('X-LB-Signature', '')):
                    self.send_error(401)
                    return
                payload = json.loads(body)
                # The callback consumer skips intermediate frames. Retain all deliveries for count checks.
                with vendor.lock:
                    vendor.requests.append({'method': self.command, 'path': self.path, 'body': payload})
                vendor.callbacks.put((self.path, payload))
                status, kind, data = 200, 'application/json', {}
            else:
                path = urllib.parse.urlsplit(self.path).path
                if path in ('/dify/v1/files/upload', '/coze/v1/files/upload'):
                    mime = BytesParser(policy=default).parsebytes(
                        b'Content-Type: ' + self.headers['Content-Type'].encode() + b'\r\n\r\n' + body
                    )
                    parts = {
                        part.get_param('name', header='content-disposition'): part.get_payload(decode=True)
                        for part in mime.iter_parts()
                    }
                    payload = {'png_ok': parts.get('file') == PNG}
                    if 'user' in parts:
                        payload['user'] = parts['user'].decode()
                else:
                    payload = json.loads(body) if body else {}
                status, kind, data = vendor.dispatch(self.command, self.path, payload, dict(self.headers))
            encoded = (
                data if isinstance(data, bytes) else (data if isinstance(data, str) else json.dumps(data)).encode()
            )
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        do_GET = do_POST = handle_request

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        server.daemon_threads = False  # Join active request handlers on server_close().
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', vendor
        finally:
            server.shutdown()
            thread.join()
