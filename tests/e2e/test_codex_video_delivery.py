"""Feishu video -> Core -> Plugin Runtime -> CodexAgent workspace.

Core, the Plugin Runtime and the CodexAgent plugin are real. The Feishu open
platform and the Codex app-server are deterministic local substitutes.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.e2e.test_runner_plugin_runtime import (  # noqa: F401
    _init_and_auth,
    _install_qa_plugin,
    _wait_for_qa_runner,
    runner_client,
    runner_e2e_config_path,
    runner_e2e_port,
    runner_e2e_tmpdir,
    runner_langbot_process,
    runner_runtime_ports,
    runner_runtime_process,
)
from tests.e2e.utils.process_manager import find_project_root

pytestmark = pytest.mark.e2e

RUNNER_ID = 'plugin:langbot-team/CodexAgent/default'
VIDEO_BYTES = 60 * 1024 * 1024 + 11
FAKE_CODEX = r"""#!{python}
import hashlib, json, os, sys, time
log = os.environ['QA_CODEX_LOG']
def send(**m): print(json.dumps(dict(jsonrpc='2.0', **m)), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    method = m.get('method')
    if method in ('thread/start', 'thread/resume'):
        send(id=m['id'], result=dict(thread=dict(id='thread-qa')))
    elif method == 'turn/start':
        text = m['params']['input'][0]['text']
        started = time.time()
        send(id=m['id'], result={{}})
        send(method='turn/started', params=dict(threadId='thread-qa'))
        files = []
        if 'as JSON' in text:
            for item in json.loads(text.rsplit('\n', 1)[-1]):
                if 'path' in item:
                    with open(item['path'], 'rb') as f:
                        item['sha256'] = hashlib.file_digest(f, 'sha256').hexdigest()
                files.append(item)
        if os.path.exists(os.environ['QA_CODEX_HOLD']) and 'review' not in text:
            time.sleep(8)
        with open(log, 'a') as f:
            f.write(json.dumps(dict(text=text, files=files, started=started, ended=time.time())) + '\n')
        send(method='item/completed', params=dict(threadId='thread-qa', item=dict(
            id=str(time.time()), type='agentMessage', phase='final_answer', text='QA done')))
        send(method='turn/completed', params=dict(threadId='thread-qa', turn=dict(status='completed')))
    elif 'id' in m:
        send(id=m['id'], result={{}})
"""


class _Feishu:
    """Just enough of the open platform, over real HTTP."""

    def __init__(self):
        self.block = bytes(range(256)) * 4096
        self.resource_requests: list[str] = []
        self.sent: list[dict] = []
        self.fail = False
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _json(self, payload, status=200):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if '/resources/' in self.path:
                    outer.resource_requests.append(self.path)
                    if self.headers.get('Authorization') != 'Bearer t-qa':
                        return self._json({'code': 99991663, 'msg': 'token'}, 400)
                    if outer.fail:
                        return self._json({'code': 234037, 'msg': 'too large'}, 400)
                    self.send_response(200)
                    self.send_header('Content-Type', 'video/mp4')
                    self.send_header('Content-Disposition', 'attachment')
                    self.send_header('Content-Length', str(VIDEO_BYTES))
                    self.end_headers()
                    for chunk in outer.chunks():
                        self.wfile.write(chunk)
                    return
                if self.path.startswith('/open-apis/bot/v3/info'):
                    return self._json({'code': 0, 'msg': 'ok', 'bot': {'open_id': 'ou_bot'}})
                match = re.match(r'/open-apis/im/v1/messages/(om_\w+)', self.path)
                if match:
                    item = {
                        'message_id': match[1],
                        'msg_type': 'media',
                        'create_time': '1700000000000',
                        'chat_id': 'oc_1',
                        'body': {'content': json.dumps(outer.video())},
                    }
                    return self._json({'code': 0, 'msg': 'ok', 'data': {'items': [item]}})
                return self._json({'code': 0, 'msg': 'ok', 'data': {}})

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                if 'tenant_access_token' in self.path or 'app_access_token' in self.path:
                    return self._json(
                        {
                            'code': 0,
                            'msg': 'ok',
                            'tenant_access_token': 't-qa',
                            'app_access_token': 'a-qa',
                            'expire': 7200,
                        }
                    )
                if '/reply' in self.path or self.path.startswith('/open-apis/im/v1/messages'):
                    outer.sent.append(json.loads(body))
                self._json({'code': 0, 'msg': 'ok', 'data': {'message_id': 'om_sent'}})

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    @staticmethod
    def video():
        return {'file_key': 'file_v3_qa', 'image_key': 'img_v3_qa', 'file_name': 'clip.mp4', 'duration': 136000}

    def chunks(self):
        left = VIDEO_BYTES
        while left:
            chunk = self.block[: min(left, len(self.block))]
            left -= len(chunk)
            yield chunk

    def digest(self):
        digest = hashlib.sha256()
        for chunk in self.chunks():
            digest.update(chunk)
        return digest.hexdigest()


@pytest.fixture(scope='module')
def feishu():
    platform = _Feishu()
    yield platform
    platform.server.shutdown()
    platform.server.server_close()


def _data(response):
    body = response.json()
    assert body['code'] == 0, body
    return body['data']


def _peak_rss(pid):
    for line in Path(f'/proc/{pid}/status').read_text().splitlines():
        if line.startswith('VmHWM'):
            return int(line.split()[1]) * 1024
    raise AssertionError('VmHWM is unavailable')


def _tree(pid):
    yield pid
    for task in Path(f'/proc/{pid}/task').glob('*/children'):
        for child in task.read_text().split():
            yield from _tree(int(child))


def _wait(predicate, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError('timed out')


@pytest.fixture(scope='module')
def package(runner_e2e_tmpdir):  # noqa: F811
    staged = runner_e2e_tmpdir / 'codex-package'
    shutil.copytree(
        find_project_root() / 'plugins/Runner/codex-agent', staged, ignore=shutil.ignore_patterns('__pycache__')
    )
    return Path(shutil.make_archive(str(runner_e2e_tmpdir / 'codex-agent'), 'zip', root_dir=staged))


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='reads /proc')
@pytest.mark.parametrize('target', ['pipeline', 'agent'])
@pytest.mark.parametrize('adapter', ['lark-omni', 'lark'])
def test_feishu_video_reaches_the_codex_workspace(
    runner_client,  # noqa: F811
    runner_e2e_tmpdir,  # noqa: F811
    runner_langbot_process,  # noqa: F811
    runner_runtime_process,  # noqa: F811
    feishu,
    package,
    adapter,
    target,
):
    if adapter == 'lark' and target == 'agent':
        pytest.skip('legacy adapters only route messages to pipelines')
    client = runner_client
    token = _init_and_auth(client)
    headers = {'Authorization': f'Bearer {token}'}
    if RUNNER_ID not in _wait_for_qa_runner(client, token, timeout=2, runner_id=RUNNER_ID):
        _install_qa_plugin(client, token, package, RUNNER_ID)
        assert RUNNER_ID in _wait_for_qa_runner(client, token, runner_id=RUNNER_ID)

    root = runner_e2e_tmpdir / f'{adapter}-{target}'
    workspace = root / 'workspace'
    workspace.mkdir(parents=True)
    log, hold, codex = root / 'turns.jsonl', root / 'hold', root / 'codex'
    codex.write_text(FAKE_CODEX.format(python=sys.executable))
    codex.chmod(0o700)
    runner_config = {
        'location': 'local',
        'workspace': str(workspace),
        'command': str(codex),
        'env-json': json.dumps(
            {'QA_CODEX_LOG': str(log), 'QA_CODEX_HOLD': str(hold), 'CODEX_HOME': str(root / 'codex-home')}
        ),
        'langbot-assets-enabled': False,
        'streaming': False,
        'timeout': 120,
    }
    if target == 'pipeline':
        uuid = _data(client.post('/api/v1/pipelines', headers=headers, json={'name': f'Video {adapter}'}))['uuid']
        config = _data(client.get(f'/api/v1/pipelines/{uuid}', headers=headers))['pipeline']['config']
        config['ai']['runner'] = {'id': RUNNER_ID, 'expire-time': 0}
        config['ai']['runner_config'] = {RUNNER_ID: runner_config}
        _data(client.put(f'/api/v1/pipelines/{uuid}', headers=headers, json={'config': config}))
    else:
        uuid = _data(
            client.post(
                '/api/v1/agents',
                headers=headers,
                json={
                    'kind': 'agent',
                    'name': 'Video agent',
                    'supported_event_patterns': ['message.*'],
                    'config': {'runner': {'id': RUNNER_ID}, 'runner_config': {RUNNER_ID: runner_config}},
                },
            )
        )['uuid']
    bot = _data(
        client.post(
            '/api/v1/platform/bots',
            headers=headers,
            json={
                'adapter': adapter,
                'name': f'Video {adapter} {target}',
                'enable': True,
                'adapter_config': {
                    'app_id': f'cli_{adapter}_{target}',
                    'app_secret': 'qa',
                    'bot_name': 'qa',
                    'domain': 'custom',
                    'custom_domain': feishu.url,
                    'enable-webhook': True,
                    'verification-token': 'verify',
                    'encrypt-key': '',
                    'enable-stream-reply': False,
                    'app_type': 'self',
                },
                'event_bindings': [{'event_pattern': 'message.received', 'target_type': target, 'target_uuid': uuid}],
                'message_policy': {
                    'trigger': {
                        'group-respond-rules': {'enabled': False},
                        'misc': {'combine-quote-message': True},
                    }
                },
            },
        )
    )['uuid']

    sequence = iter(range(1000))

    def send(message_type, content, parent=None):
        identity = f'om_{adapter.replace("-", "")}{target}{next(sequence)}'
        message = {
            'message_id': identity,
            'chat_id': 'oc_1',
            'chat_type': 'p2p',
            'message_type': message_type,
            'content': json.dumps(content),
            'create_time': str(int(time.time() * 1000)),
        }
        if parent:
            message['parent_id'] = message['root_id'] = parent
        payload = {
            'schema': '2.0',
            'header': {
                'event_id': identity,
                'event_type': 'im.message.receive_v1',
                'token': 'verify',
                'tenant_key': 'tenant1',
                'app_id': 'x',
            },
            'event': {
                'sender': {'sender_id': {'open_id': 'ou_user', 'union_id': 'on_user'}, 'sender_type': 'user'},
                'message': message,
            },
        }
        errors = []

        def post():
            response = client.post(f'/bots/{bot}', json=payload)
            if response.status_code != 200:
                errors.append(response.text)

        thread = threading.Thread(target=post)
        thread.start()
        return identity, thread, errors

    def turns():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def finished(count):
        return _wait(lambda: turns() if len(turns()) >= count else None, 90)

    before = {pid: _peak_rss(pid) for root_pid in (runner_langbot_process.process.pid,) for pid in _tree(root_pid)}
    core_before = before[runner_langbot_process.process.pid]

    # 1. The video alone, held active while the user quotes it one second later.
    hold.touch()
    requested = len(feishu.resource_requests)
    video_id, first, errors = send('media', feishu.video())
    _wait(lambda: len(feishu.resource_requests) > requested)
    time.sleep(2.5)
    _, second, more_errors = send('text', {'text': 'review this clip'}, parent=video_id)
    result = finished(2)
    for thread in (first, second):
        thread.join(60)
    assert not errors and not more_errors
    hold.unlink()

    expected = feishu.digest()
    by_review = {('review' in turn['text']): turn for turn in result}
    assert set(by_review) == {True, False}, result
    for turn in result:
        (item,) = turn['files']
        assert item['sha256'] == expected and item['size'] == VIDEO_BYTES, item
        path = Path(item['path'])
        assert path.is_relative_to(workspace / '.langbot-attachments')
        assert path.stat().st_mode & 0o777 == 0o600
    assert by_review[True]['files'][0]['path'] != by_review[False]['files'][0]['path']
    if target == 'pipeline':
        # One session slot: the follow-up runs after the active run, in the same thread.
        assert by_review[True]['started'] >= by_review[False]['ended']
    # One download per message: nothing is fetched when the event is received.
    assert len(feishu.resource_requests) - requested == 2
    assert all(f'/messages/{video_id}/resources/' in path for path in feishu.resource_requests[requested:])

    # 2. A failed download still answers the message and names the reason.
    feishu.fail = True
    try:
        _, third, errors = send('media', feishu.video())
        (item,) = finished(3)[-1]['files']
        third.join(60)
    finally:
        feishu.fail = False
    assert 'path' not in item and '234037' in item['unavailable'] and not errors

    _wait(lambda: len([m for m in feishu.sent if 'QA done' in json.dumps(m)]) >= 3)
    core_growth = _peak_rss(runner_langbot_process.process.pid) - core_before
    runtime_peaks = {pid: _peak_rss(pid) // 2**20 for pid in _tree(runner_runtime_process.pid)}
    print(
        f'EVIDENCE {adapter}/{target}: sha256={expected[:16]} core_peak_growth_mib={core_growth // 2**20} '
        f'runtime_peaks_mib={runtime_peaks}'
    )
    # Two 60 MiB transfers must not be buffered whole in Core.
    assert core_growth < 120 * 2**20
    open_spools = [
        link
        for link in (
            os.readlink(fd)
            for fd in Path(f'/proc/{runner_langbot_process.process.pid}/fd').iterdir()
            if fd.is_symlink()
        )
        if 'langbot-input-' in link or re.match(r'/.*/#\d+ \(deleted\)', link)
    ]
    assert not open_spools
