"""Loopback vendor fixtures and native CLI entry points for the external Runner E2E."""

from __future__ import annotations

import base64
import contextlib
import hmac
import queue
import time
from email.parser import BytesParser
from email.policy import default
import json
import os
import selectors
import stat
import subprocess
import sys
import threading
import tomllib
import urllib.parse
import uuid
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def record(path, method, **fields):
    if 'transport' not in fields:
        fields['daemon'] = os.environ.get('LANGBOT_FIXTURE_DAEMON') == '1'
    with Path(path).open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'method': method, **fields}) + '\n')


def pairs(value):
    if isinstance(value, list):
        return {item['name']: item['value'] for item in value}
    return dict(value)


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
UPLOAD_ID = 'd8a61b32-e26b-43dd-a6ae-975ad2395c54'
DIFY_FILE_ID = '5d840d0f-951d-463d-8acc-281e4a99c603'
DIFY_FILE_PATH = f'/files/{DIFY_FILE_ID}/image-preview'
DIFY_FILE_QUERY = 'timestamp=1&nonce=fixture&sign=fixture-sig'
DIFY_FILE_URL = f'{DIFY_FILE_PATH}?{DIFY_FILE_QUERY}'
JWT_SECRET = 'fixture-n8n-jwt-secret-for-hs256-protocol'


def probe_mcp(server, log=None, *, question=False, output_filename=None, workspace=False):
    headers = pairs(server.get('http_headers') or server.get('headers', {}))
    env = pairs(server.get('env', {}))
    http = 'url' in server
    endpoint = server['url'] if http else env['LANGBOT_AGENT_MCP_ENDPOINT']
    url = urllib.parse.urlsplit(endpoint)
    assert url.scheme == 'http' and url.hostname == '127.0.0.1'
    if http:
        assert headers['Authorization'].startswith('Bearer ')
    with contextlib.ExitStack() as stack:
        if http:

            def exchange(payload):
                with contextlib.closing(HTTPConnection(url.hostname, url.port, timeout=25)) as connection:
                    connection.request(
                        'POST',
                        url.path,
                        body=json.dumps(payload),
                        headers={
                            **headers,
                            'Content-Type': 'application/json',
                        },
                    )
                    with connection.getresponse() as response:
                        if 'id' not in payload:
                            assert response.status == 202
                            return None
                        assert response.status == 200, response.status
                        return json.load(response)
        else:
            assert server['args'] == ['-m', 'langbot_plugin.api.agent_tools.mcp_stdio']
            proc = stack.enter_context(
                subprocess.Popen(
                    [server['command'], *server['args']],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    env={**os.environ, **env, 'NO_PROXY': '127.0.0.1'},
                    text=True,
                )
            )

            def stop():
                proc.stdin.close()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

            stack.callback(stop)
            selector = stack.enter_context(selectors.DefaultSelector())
            selector.register(proc.stdout, selectors.EVENT_READ)

            def exchange(payload):
                proc.stdin.write(json.dumps(payload) + '\n')
                proc.stdin.flush()
                if 'id' in payload:
                    assert selector.select(25), 'MCP stdio response timed out'
                    return json.loads(proc.stdout.readline())

        def call(seq, method, params):
            payload = {'jsonrpc': '2.0', 'method': method, 'params': params}
            if seq is not None:
                payload['id'] = seq
            response = exchange(payload)
            if log:
                record(log, method, transport='http' if http else 'stdio')
            if seq is not None:
                assert response['jsonrpc'] == '2.0' and response['id'] == seq and 'error' not in response
                return response['result']

        initialized = call(
            1,
            'initialize',
            {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'runner-e2e', 'version': '1'}},
        )
        assert initialized['protocolVersion']
        call(None, 'notifications/initialized', {})
        if output_filename is not None:
            tool = 'deliver_output_file'
            assert tool in {item['name'] for item in call(2, 'tools/list', {})['tools']}
            result = call(3, 'tools/call', {'name': tool, 'arguments': {'filename': output_filename}})
            assert not result.get('isError'), result
            return 'Workbook ready'
        if workspace:

            def invoke(seq, name, **args):
                return call(seq, 'tools/call', {'name': name, 'arguments': args})

            assets = invoke(2, 'langbot_list_assets', include_schemas=True)['structuredContent']
            operations = {op['id']: op for op in assets['workspace_operations']}
            assert set(operations) == {'bot.list', 'skill.create'}
            assert 'input_schema' in operations['bot.list']
            assert operations['skill.create']['side_effect']
            assert [item['skill_name'] for item in assets['skills']] == ['visible']
            tool = 'langbot_call_workspace_operation'
            assert invoke(3, tool, operation_id='agent.list')['isError']
            bots = invoke(4, tool, operation_id='bot.list')['structuredContent']
            assert bots['ok'] and any(bot['name'] == 'direct-agent-assets' for bot in bots['result'])
            assert invoke(5, 'langbot_activate_skill', skill_name='hidden')['isError']
            activated = invoke(6, 'langbot_activate_skill', skill_name='visible')
            assert 'fixture-instructions-visible' in json.dumps(activated), activated
            data = {'name': 'runner-created', 'instructions': 'Saved by the external Runner'}
            created = invoke(7, tool, operation_id='skill.create', arguments={'data': data})
            assert created['structuredContent']['ok'], created
            return 'WORKSPACE_OK'
        tool = 'ask_user_question' if question else 'langbot_history_page'
        assert tool in {item['name'] for item in call(2, 'tools/list', {})['tools']}
        arguments = {'questions': [{'id': 'color', 'question': 'Choose fixture color'}]} if question else {'limit': 20}
        result = call(3, 'tools/call', {'name': tool, 'arguments': arguments})
        assert not result.get('isError'), tool
        if question:
            assert result['structuredContent']['answers'][0]['answer'] == 'violet'
            return 'CLAUDE_QUESTION_OK'
        items = result['structuredContent']['items']
        seed = next(item['content'] for item in items if item['role'] == 'user' and item['content'] == 'history-seed')
        return f'{tool}:{seed}'


def return_workbook(prompt, server, log):
    # Executed as a CLI script; the workbook fixture is its sibling.
    from codex_order_app_server import summarize

    entries = json.loads(next(line for line in prompt.splitlines() if line.startswith('[{') and '"path"' in line))
    source = Path(next(item['path'] for item in entries if item.get('path')))
    prefix = 'LangBot output directory: '
    directory = Path(json.loads(next(line[len(prefix) :] for line in prompt.splitlines() if line.startswith(prefix))))
    result = directory / 'summary.xlsx'
    summarize(source, result)
    return probe_mcp(server, log, output_filename=result.name)


def emit(payload):
    print(json.dumps(payload), flush=True)


def steering(prompt, log):
    if 'STEER_HOLD' in prompt:
        directory = Path(log).parent
        (directory / 'steer-ready').touch()
        deadline = time.monotonic() + 20
        while not (directory / 'steer-release').exists():
            assert time.monotonic() < deadline, 'steering release timed out'
            time.sleep(0.05)
    return ' STEERED_OK' if 'STEER_FOLLOWUP' in prompt else ''


def request_host(method, params):
    emit({'jsonrpc': '2.0', 'id': 'fixture-request', 'method': method, 'params': params})
    response = json.loads(sys.stdin.readline())
    assert response['id'] == 'fixture-request'
    return response['result']


def _acp_sessions_path(log):
    return Path(log).parent / 'acp-sessions.json'


def _read_acp_sessions(log):
    path = _acp_sessions_path(log)
    if not path.is_file():
        return {'next': 1, 'sessions': []}
    return json.loads(path.read_text(encoding='utf-8'))


def _write_acp_sessions(log, data):
    path = _acp_sessions_path(log)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(data), encoding='utf-8')
    tmp.replace(path)


def _extract_asset_token(body):
    if isinstance(body.get('inputs'), dict):
        return body['inputs'].pop('langbot_asset_run_token', None)
    tweaks = body.get('tweaks')
    if isinstance(tweaks, dict) and isinstance(tweaks.get('langbot_asset_run_token'), dict):
        return tweaks.pop('langbot_asset_run_token').get('input_value')
    if isinstance(body.get('custom_variables'), dict):
        return body['custom_variables'].pop('langbot_asset_run_token', None)
    return body.pop('langbot_asset_run_token', None)


def run_rpc(mode, log):
    session = f'{mode}-fixture-session'
    server = None
    for line in sys.stdin:
        message = json.loads(line)
        method = message['method']
        params = message.get('params', {})
        seq = message.get('id')

        def reply(result):
            emit({'jsonrpc': '2.0', 'id': seq, 'result': result})

        def notify(event, data):
            emit({'jsonrpc': '2.0', 'method': event, 'params': data})

        if method == 'session/new':
            servers = params['mcpServers']
            server = next(s for s in servers if s['name'] == 'langbot_agent')
            store = _read_acp_sessions(log)
            num = store['next']
            store['next'] = num + 1
            session = f'{mode}-fixture-session-{num}'
            store['sessions'].append(
                {
                    'sessionId': session,
                    'title': f'Fixture ACP {num}',
                    'cwd': params.get('cwd') or '',
                    'updatedAt': f'2026-01-01T00:00:{num:02d}Z',
                }
            )
            _write_acp_sessions(log, store)
            record(
                log,
                method,
                incoming=params.get('sessionId'),
                session=session,
                url=server.get('url'),
                bearer=pairs(server.get('headers', {})).get('Authorization', '').startswith('Bearer '),
            )
            reply({'sessionId': session})
        elif method in ('session/load', 'session/resume'):
            servers = params['mcpServers']
            server = next(s for s in servers if s['name'] == 'langbot_agent')
            incoming = params.get('sessionId')
            store = _read_acp_sessions(log)
            assert any(item['sessionId'] == incoming for item in store['sessions']), (incoming, store)
            session = incoming
            record(
                log,
                method,
                incoming=incoming,
                session=session,
                url=server.get('url'),
                bearer=pairs(server.get('headers', {})).get('Authorization', '').startswith('Bearer '),
            )
            reply({'sessionId': session})
        elif method == 'session/list':
            store = _read_acp_sessions(log)
            record(log, method, cwd=params.get('cwd'), count=len(store['sessions']))
            reply({'sessions': store['sessions']})
        elif method == 'session/delete':
            target = params['sessionId']
            store = _read_acp_sessions(log)
            remaining = [item for item in store['sessions'] if item['sessionId'] != target]
            assert len(remaining) == len(store['sessions']) - 1, (target, store)
            store['sessions'] = remaining
            _write_acp_sessions(log, store)
            record(log, method, session=target)
            reply({})
        elif method in ('thread/start', 'thread/resume'):
            record(log, method, incoming=params.get('threadId'), session=session)
            reply({'thread': {'id': session}})
        elif method == 'initialize':
            record(log, method)
            reply(
                {
                    'protocolVersion': 1,
                    'agentCapabilities': {
                        'loadSession': True,
                        'promptCapabilities': {'image': True},
                        'sessionCapabilities': {'list': {}, 'delete': {}},
                    },
                }
                if mode == 'acp'
                else {}
            )
        elif method == 'initialized':
            record(log, method)
        elif method in ('session/prompt', 'turn/start'):
            blocks = params['prompt'] if mode == 'acp' else params['input']
            prompt = '\n'.join(b.get('text', '') for b in blocks)
            record(log, method, prompt=prompt, session=params.get('sessionId') or params.get('threadId'))
            assert (params.get('sessionId') or params.get('threadId')) == session
            if mode == 'acp' and 'SIM_FAIL' in prompt:
                emit({'jsonrpc': '2.0', 'id': seq, 'error': {'code': -32000, 'message': 'SIM_FAIL'}})
                continue
            answer = f'{mode.upper()}_SIM_OK {session}'
            if mode == 'acp' and Path(log).name == 'workbook.jsonl':
                answer = return_workbook(prompt, server, log)
            answer += steering(prompt, log)
            if mode == 'acp' and 'PERMISSION_PROBE' in prompt:
                result = request_host(
                    'session/request_permission',
                    {
                        'sessionId': session,
                        'options': [
                            {'optionId': 'reject-once', 'name': 'Reject', 'kind': 'reject_once'},
                            {'optionId': 'allow-once', 'name': 'Allow once', 'kind': 'allow_once'},
                        ],
                    },
                )
                assert result == {'outcome': {'outcome': 'selected', 'optionId': 'allow-once'}}
                answer += ' ACP_PERMISSION_OK'
            if 'ATTACHMENT_PROBE' in prompt:
                if mode == 'acp':
                    (image,) = [block for block in blocks if block['type'] == 'image']
                    assert base64.b64decode(image['data'], validate=True) == PNG
                else:
                    line = next(line for line in prompt.splitlines() if line.startswith('[{"ref":'))
                    attachment = json.JSONDecoder().raw_decode(line)[0][0]
                    path = Path(attachment['path']).resolve()
                    assert path.is_relative_to(Path(log).parent / '.langbot-attachments') and path.read_bytes() == PNG
                answer += ' ATTACHMENT_OK'
            if 'MCP_PROBE' in prompt:
                if mode == 'codex':
                    with (Path(os.environ['CODEX_HOME']) / 'config.toml').open('rb') as stream:
                        server = tomllib.load(stream)['mcp_servers']['langbot_agent']
                    if 'url' in server:
                        assert 'type' not in server and 'headers' not in server and 'http_headers' in server
                    else:
                        assert 'command' in server
                answer += ' ' + probe_mcp(server, log, workspace='WORKSPACE_MCP_PROBE' in prompt)
            if mode == 'acp':
                for chunk in (answer[:4], answer[4:]):
                    notify(
                        'session/update',
                        {
                            'sessionId': session,
                            'update': {
                                'sessionUpdate': 'agent_message_chunk',
                                'content': {'type': 'text', 'text': chunk},
                            },
                        },
                    )
                reply({'stopReason': 'end_turn'})
            else:
                turn = {'id': 'fixture-turn'}
                reply({'turn': turn})
                notify('turn/started', {'threadId': session, 'turn': turn})
                if 'APPROVAL_PROBE' in prompt:
                    result = request_host(
                        'item/commandExecution/requestApproval',
                        {
                            'threadId': session,
                            'turnId': turn['id'],
                            'itemId': 'fixture-item',
                            'command': 'echo fixture',
                        },
                    )
                    assert result == {'decision': 'accept'}
                    answer += ' CODEX_APPROVAL_OK'
                if 'FILE_CHANGE_REJECT_PROBE' in prompt:
                    notify(
                        'item/started',
                        {
                            'threadId': session,
                            'turnId': turn['id'],
                            'item': {
                                'type': 'fileChange',
                                'id': 'fixture-file-item',
                                'changes': [{'path': 'fixture.txt', 'kind': {'type': 'update'}}],
                            },
                        },
                    )
                    result = request_host(
                        'item/fileChange/requestApproval',
                        {
                            'threadId': session,
                            'turnId': turn['id'],
                            'itemId': 'fixture-file-item',
                            'reason': 'Modify fixture file',
                        },
                    )
                    assert result == {'decision': 'cancel'}
                    answer += ' CODEX_FILE_CHANGE_REJECTED'
                if 'QUESTION_PROBE' in prompt:
                    result = request_host(
                        'item/tool/call',
                        {
                            'threadId': session,
                            'turnId': turn['id'],
                            'callId': 'fixture-call',
                            'tool': 'ask_user_question',
                            'arguments': {'questions': [{'id': 'color', 'question': 'Choose fixture color'}]},
                        },
                    )
                    assert result['success'] and json.loads(result['contentItems'][0]['text']) == {'color': 'violet'}
                    answer += ' CODEX_QUESTION_OK'
                if 'SIM_FAIL' in prompt:
                    turn.update(status='failed', error={'message': 'SIM_FAIL'})
                else:
                    if 'NON_STREAM_PROBE' in prompt:
                        notify(
                            'item/agentMessage/delta',
                            {'threadId': session, 'turnId': turn['id'], 'itemId': 'item', 'delta': answer[:4]},
                        )
                    notify(
                        'item/completed',
                        {
                            'threadId': session,
                            'item': {'type': 'agentMessage', 'id': 'item', 'phase': 'final_answer', 'text': answer},
                        },
                    )
                    turn['status'] = 'completed'
                notify('turn/completed', {'threadId': session, 'turn': turn})
        else:
            raise ValueError(f'Unexpected {mode} request {method}')


def run_claude(log, argv):
    prompt = sys.stdin.read()
    assert prompt and all(prompt not in arg for arg in argv)
    assert '--output-format' in argv and argv[argv.index('--output-format') + 1] == 'stream-json'
    flag = '--resume' if '--resume' in argv else '--session-id'
    session = argv[argv.index(flag) + 1]
    path = Path(argv[argv.index('--mcp-config') + 1])
    assert os.name != 'posix' or stat.S_IMODE(path.stat().st_mode) == 0o600
    server = json.loads(path.read_text())['mcpServers']['langbot_agent']
    token = (
        server.get('headers', {}).get('Authorization', '').removeprefix('Bearer ')
        or server['env']['LANGBOT_AGENT_MCP_TOKEN']
    )
    assert token and all(token not in arg for arg in argv)
    record(log, flag, session=session, prompt=prompt)
    if 'SIM_FAIL' in prompt:
        sys.exit('SIM_FAIL')
    emit({'type': 'system', 'subtype': 'init', 'session_id': session})
    answer = f'CLAUDE_SIM_OK {session}' + steering(prompt, log)
    if 'QUESTION_PROBE' in prompt:
        answer += ' ' + probe_mcp(server, log, question=True)
    if Path(log).name == 'workbook.jsonl':
        answer = return_workbook(prompt, server, log)
    if 'MCP_PROBE' in prompt:
        answer += ' ' + probe_mcp(server, log)
    emit(
        {
            'type': 'assistant',
            'session_id': session,
            'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': answer}]},
        }
    )
    emit({'type': 'result', 'subtype': 'success', 'session_id': session, 'result': answer})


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
            marker = probe_mcp({'url': gateway, 'headers': {'Authorization': 'Bearer ' + token}})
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
            if method == 'POST' and path in ('/langflow/api/v1/run/fixture-flow', '/langflow/api/v1/run/schedule-flow'):
                event_payload = {
                    'session_id': body['session_id'],
                    'outputs': [{'outputs': [{'outputs': {'message': {'message': 'LANGFLOW_SIM_OK' + marker}}}]}],
                }
                # Langflow uses the same request shape for both modes. The scheduler needs a JSON response.
                if path.endswith('/schedule-flow'):
                    return 200, 'application/json', event_payload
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


if __name__ == '__main__':
    protocol, logfile, *arguments = sys.argv[1:]
    if protocol == 'claude':
        run_claude(logfile, arguments)
    else:
        run_rpc(protocol, logfile)
