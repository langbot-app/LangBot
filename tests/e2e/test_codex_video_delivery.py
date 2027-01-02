"""Round-trip real Runner attachments through Core, Plugin Runtime and a local Feishu peer."""

from __future__ import annotations

import email.parser
import email.policy
import hashlib
import http.server
import json
import os
import re
import shlex
import shutil
import sys
import threading
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest

from tests.e2e.utils.process_manager import find_project_root
from tests.e2e.utils.runner_runtime import init_and_auth, install_plugin, wait_for_runner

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
            for item in json.loads(next(row for row in text.splitlines() if row.startswith('[{{'))):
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
        self.workbooks = {}
        self.uploads = {}
        self.file_replies = []
        self.reject_replies = set()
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
                    if self.path in outer.workbooks:
                        content = outer.workbooks[self.path]
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/octet-stream')
                        self.send_header('Content-Length', str(len(content)))
                        self.end_headers()
                        self.wfile.write(content)
                        return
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
                if self.path.split('?', 1)[0] == '/open-apis/im/v1/files':
                    head = f'Content-Type: {self.headers["Content-Type"]}\r\n\r\n'.encode()
                    upload = email.parser.BytesParser(policy=email.policy.default).parsebytes(head + body)
                    fields = {
                        part.get_param('name', header='content-disposition'): part.get_payload(decode=True)
                        for part in upload.iter_parts()
                    }
                    key = 'file_' + hashlib.sha256(fields['file']).hexdigest()
                    outer.uploads[key] = (fields['file_name'].decode(), fields['file'])
                    return self._json({'code': 0, 'msg': 'ok', 'data': {'file_key': key}})
                if '/reply' in self.path or self.path.startswith('/open-apis/im/v1/messages'):
                    item = json.loads(body)
                    if item.get('msg_type') == 'file':
                        target = self.path.split('/')[-2] if '/reply' in self.path else item['receive_id']
                        key = json.loads(item['content'])['file_key']
                        outer.file_replies.append((target, key))
                        if target in outer.reject_replies:
                            return self._json({'code': 230001, 'msg': f'QA channel refused delivery to {target}'}, 400)
                    outer.sent.append(item)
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
    status = Path(f'/proc/{pid}/status').read_text()
    for line in status.splitlines():
        if line.startswith('VmHWM'):
            return int(line.split()[1]) * 1024
    if re.search(r'^State:\s+[ZXx]\b', status, re.MULTILINE):
        raise ProcessLookupError(f'Process {pid} exited during RSS sampling')
    raise AssertionError(f'VmHWM is unavailable for process {pid}')


def _tree(pid):
    yield pid
    for task in Path(f'/proc/{pid}/task').glob('*/children'):
        for child in task.read_text().split():
            yield from _tree(int(child))


def _tree_peaks(pid):
    # Short-lived commands can exit between reading children and status.
    # Retry the whole snapshot so no partial measurement can pass the gate.
    for attempt in range(11):
        try:
            return {child: _peak_rss(child) for child in _tree(pid)}
        except (FileNotFoundError, ProcessLookupError):
            if attempt == 10:
                raise
            time.sleep(0.1)


@pytest.mark.parametrize('condition', ['exiting', 'gone', 'persistent', 'live'])
def test_video_memory_snapshot_requires_a_complete_tree(tmp_path, monkeypatch, condition):
    root = tmp_path / 'proc' / '1'
    children = root / 'task' / '1' / 'children'
    children.parent.mkdir(parents=True)
    children.write_text('2')
    (root / 'status').write_text('VmHWM:\t42 kB\n')
    if condition != 'gone':
        (tmp_path / 'proc' / '2').mkdir()
        state = 'S (sleeping)' if condition == 'live' else 'Z (zombie)'
        (tmp_path / 'proc' / '2' / 'status').write_text(f'State:\t{state}\n')
    monkeypatch.setattr(sys.modules[__name__], 'Path', lambda path: tmp_path / path.lstrip('/'))

    def on_retry(_delay):
        if condition != 'persistent':
            children.write_text('')

    monkeypatch.setattr(sys.modules[__name__], 'time', SimpleNamespace(sleep=on_retry))
    if condition == 'live':
        with pytest.raises(AssertionError, match='VmHWM'):
            _tree_peaks(1)
    elif condition == 'persistent':
        with pytest.raises(ProcessLookupError):
            _tree_peaks(1)
    else:
        assert _tree_peaks(1) == {1: 42 * 1024}
        assert not children.read_text()


def _wait(predicate, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError('timed out')


@pytest.fixture(scope='module')
def package(runner_e2e_tmpdir):
    staged = runner_e2e_tmpdir / 'codex-package'
    shutil.copytree(
        find_project_root() / 'plugins/Runner/codex-agent', staged, ignore=shutil.ignore_patterns('__pycache__')
    )
    return Path(shutil.make_archive(str(runner_e2e_tmpdir / 'codex-agent'), 'zip', root_dir=staged))


def _create_runner_bot(
    client,
    headers,
    runner_config,
    feishu,
    adapter,
    target,
    name,
    *,
    runner_id=RUNNER_ID,
    agent_config=None,
    return_processor=False,
):
    if target == 'pipeline':
        uuid = _data(client.post('/api/v1/pipelines', headers=headers, json={'name': f'{name} {adapter}'}))['uuid']
        config = _data(client.get(f'/api/v1/pipelines/{uuid}', headers=headers))['pipeline']['config']
        config['ai']['runner'] = {'id': runner_id, 'expire-time': 0}
        config['ai']['runner_config'] = {runner_id: runner_config}
        _data(client.put(f'/api/v1/pipelines/{uuid}', headers=headers, json={'config': config}))
    else:
        uuid = _data(
            client.post(
                '/api/v1/agents',
                headers=headers,
                json={
                    'kind': 'agent',
                    'name': name,
                    'supported_event_patterns': ['message.*'],
                    'config': {
                        **(agent_config or {}),
                        'runner': {'id': runner_id},
                        'runner_config': {runner_id: runner_config},
                    },
                },
            )
        )['uuid']
    bot = _data(
        client.post(
            '/api/v1/platform/bots',
            headers=headers,
            json={
                'adapter': adapter,
                'name': f'{name} {adapter} {target}',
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

    return (bot, uuid) if return_processor else bot


def _webhook_payload(identity, chat_id, chat_type, message_type, content, parent=None):
    message = {
        'message_id': identity,
        'chat_id': chat_id,
        'chat_type': chat_type,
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
    return payload


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='reads /proc')
# The legacy adapter only routes messages to pipelines.
@pytest.mark.parametrize(
    ('adapter', 'target'), [('lark-omni', 'pipeline'), ('lark-omni', 'agent'), ('lark', 'pipeline')]
)
def test_feishu_video_reaches_the_codex_workspace(
    runner_client,
    runner_e2e_tmpdir,
    runner_langbot_process,
    runner_runtime_process,
    feishu,
    package,
    adapter,
    target,
):
    client = runner_client
    token = init_and_auth(client)
    headers = {'Authorization': f'Bearer {token}'}
    if RUNNER_ID not in wait_for_runner(client, token, timeout=2, runner_id=RUNNER_ID):
        install_plugin(client, token, package, RUNNER_ID)
        assert RUNNER_ID in wait_for_runner(client, token, runner_id=RUNNER_ID)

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
    bot = _create_runner_bot(client, headers, runner_config, feishu, adapter, target, 'Video')

    sequence = iter(range(1000))

    def send(message_type, content, parent=None):
        identity = f'om_{adapter.replace("-", "")}{target}{next(sequence)}'
        payload = _webhook_payload(identity, 'oc_1', 'p2p', message_type, content, parent)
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

    before = _tree_peaks(runner_langbot_process.process.pid)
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
    runtime_peaks = {pid: peak // 2**20 for pid, peak in _tree_peaks(runner_runtime_process.pid).items()}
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


@pytest.mark.parametrize(('target', 'streaming'), [('pipeline', True), ('agent', False)])
def test_codex_local_workbooks_return_to_their_groups_without_box(
    runner_client,
    runner_e2e_tmpdir,
    feishu,
    package,
    target,
    streaming,
):
    import sqlite3
    from contextlib import closing
    from concurrent.futures import ThreadPoolExecutor

    from tests.e2e.utils import codex_order_app_server as orders

    root = runner_e2e_tmpdir / f'orders-{target}'
    workspace = root / 'workspace'
    workspace.mkdir(parents=True)
    codex = root / 'codex'
    codex.write_text(f'#!{sys.executable}\n' + Path(orders.__file__).read_text())
    codex.chmod(0o700)
    qs = {
        'pair_a': ([17, 12, 5], 34),
        'pair_b': ([203, 9], 212),
        'cancel': ([19, 10], 29),
        'refused': ([61, 2], 63),
    }
    core_log = runner_e2e_tmpdir / 'langbot.stdout.log'
    assert 'Box runtime disabled by config' in core_log.read_text()
    inputs = {case: orders.order_book(numbers) for case, (numbers, _) in qs.items()}
    inputs_by_digest = {hashlib.sha256(data).hexdigest(): case for case, data in inputs.items()}
    (root / 'cases.json').write_text(json.dumps(inputs_by_digest))

    client = runner_client
    token = init_and_auth(client)
    headers = {'Authorization': f'Bearer {token}'}
    box_status = _data(client.get('/api/v1/box/status', headers=headers))
    assert box_status['enabled'] is False and box_status['available'] is False
    if RUNNER_ID not in wait_for_runner(client, token, timeout=2, runner_id=RUNNER_ID):
        install_plugin(client, token, package, RUNNER_ID)
        assert RUNNER_ID in wait_for_runner(client, token, runner_id=RUNNER_ID)
    config = {
        'location': 'local',
        'workspace': str(workspace),
        'command': str(codex),
        'env-json': json.dumps({'QA_ORDER_STATE': str(root), 'CODEX_HOME': str(root / 'codex-home')}),
        'langbot-assets-enabled': True,
        'mcp-bridge-transport': 'http',
        'streaming': streaming,
        'timeout': 100,
    }
    bot = _create_runner_bot(client, headers, config, feishu, 'lark-omni', target, 'Orders')

    def group(case):
        return f'oc_{target}_{case}'

    def source_id(case):
        return f'om_{target}_{case}'

    def post(case):
        message_id = source_id(case)
        key = f'file_v3_{case}'
        feishu.workbooks[f'/open-apis/im/v1/messages/{message_id}/resources/{key}?type=file'] = inputs[case]
        payload = _webhook_payload(
            message_id, group(case), 'group', 'file', {'file_key': key, 'file_name': '订单.xlsx'}
        )
        result = client.post(f'/bots/{bot}', json=payload, timeout=125)
        assert result.status_code == 200, result.text

    def replies(case):
        return [key for to, key in feishu.file_replies if to in {source_id(case), group(case)}]

    def record(case):
        return json.loads((root / f'{case}.json').read_text())

    def terminal_run(case):
        db = runner_e2e_tmpdir / 'data' / 'langbot.db'
        with closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True)) as connection:
            row = connection.execute(
                "SELECT status, status_reason FROM agent_run WHERE conversation_id=? AND status IN ('completed', 'failed', 'cancelled')",
                (f'group_{group(case)}',),
            ).fetchone()
        return row

    # Both app-server turns wait at a barrier after reading different files with the same name.
    with ThreadPoolExecutor(max_workers=2) as workers:
        for result in [workers.submit(post, case) for case in ('pair_a', 'pair_b')]:
            result.result()
    for case in ('pair_a', 'pair_b'):
        (key,) = _wait(lambda: replies(case))
        name, returned = feishu.uploads[key]
        observed = record(case)
        assert name == 'summary.xlsx'
        assert observed['input_digest'] == hashlib.sha256(inputs[case]).hexdigest()
        assert observed['output_digest'] == hashlib.sha256(returned).hexdigest()
        assert Path(observed['input_path']).name.endswith('-订单.xlsx')
        assert observed['called_tools'] == ['deliver_output_file']
        assert 'error' not in observed['response'] and not observed['response']['result'].get('isError')
        _assert_workbook(inputs[case], returned, qs[case][1])
    assert record('pair_a')['input_path'] != record('pair_b')['input_path']
    assert record('pair_a')['output_path'] != record('pair_b')['output_path']

    # The app-server selected a valid output but the turn ended before a final answer.
    post('cancel')
    _wait(lambda: (root / 'cancel.json').is_file())
    _wait(lambda: not Path(record('cancel')['output_path']).exists())
    assert not replies('cancel')
    status, reason = _wait(lambda: terminal_run('cancel'))
    assert status == 'failed' and 'interrupted' in reason.lower(), (status, reason)

    feishu.reject_replies.update([source_id('refused'), group('refused')])
    accepted_before = len([m for m in feishu.sent if m.get('msg_type') == 'file'])
    log_offset = core_log.stat().st_size
    post('refused')
    _wait(lambda: replies('refused'))
    _wait(lambda: not Path(record('refused')['output_path']).exists())
    assert len([m for m in feishu.sent if m.get('msg_type') == 'file']) == accepted_before
    status, reason = _wait(lambda: terminal_run('refused'))
    if target == 'agent':
        assert status == 'failed' and 'file reply was not confirmed' in reason, (status, reason)
    else:
        assert status in ('failed', 'cancelled'), (status, reason)
        # The pipeline logs its channel exception after cancellation is recorded in agent_run.
        expected = [
            f'Lark reply_message failed: 230001 QA channel refused delivery to {destination}'.encode()
            for destination in (source_id('refused'), group('refused'))
        ]

        def logged_refusal():
            with core_log.open('rb') as log:
                log.seek(log_offset)
                errors = log.read()
            return any(message in errors for message in expected)

        _wait(logged_refusal)
    assert all(name != 'private.txt' for name, _ in feishu.uploads.values())


def _assert_workbook(source, returned, expected):
    with ZipFile(BytesIO(returned)) as output, ZipFile(BytesIO(source)) as original:
        assert output.testzip() is None
        assert output.read('xl/worksheets/sheet1.xml') == original.read('xl/worksheets/sheet1.xml')
        book = ElementTree.fromstring(output.read('xl/workbook.xml'))
        assert [entry.attrib['name'] for entry in book.findall('.//{*}sheet')] == ['Orders', 'Summary']
        summary = ElementTree.fromstring(output.read('xl/worksheets/sheet2.xml'))
        assert [int(v.text) for v in summary.findall('.//{*}v')] == [expected]


@pytest.mark.parametrize(
    ('mode', 'plugin', 'runner_id', 'target'),
    [
        ('acp', 'acp-agent-runner', 'plugin:langbot-team/ACPAgentRunner/default', 'pipeline'),
        ('claude', 'claude-code-agent', 'plugin:langbot-team/ClaudeCodeAgent/default', 'agent'),
    ],
)
def test_local_runner_returns_user_workbook_by_default(
    runner_client,
    runner_e2e_tmpdir,
    feishu,
    mode,
    plugin,
    runner_id,
    target,
):
    from tests.e2e.utils import codex_order_app_server as orders, external_runner_simulators as simulators

    workspace = runner_e2e_tmpdir / f'{mode}-workbook'
    workspace.mkdir()
    client = runner_client
    token = init_and_auth(client)
    source = find_project_root() / 'plugins/Runner' / plugin
    package = Path(shutil.make_archive(str(workspace / 'runner'), 'zip', root_dir=source))
    install_plugin(client, token, package, runner_id)
    assert runner_id in wait_for_runner(client, token, runner_id=runner_id)

    command = shlex.join([sys.executable, simulators.__file__, mode, str(workspace / 'workbook.jsonl')])
    config = {'location': 'local', 'workspace': str(workspace), 'mcp-bridge-transport': 'http'}
    if mode == 'acp':
        config.update({'provider': 'custom', 'acp-command': command})
    else:
        config['command'] = command
    bot = _create_runner_bot(
        client, {'Authorization': f'Bearer {token}'}, config, feishu, 'lark-omni', target, mode, runner_id=runner_id
    )
    group, message, key = f'oc_{mode}_orders', f'om_{mode}_order', f'file_v3_{mode}_order'
    original = orders.order_book([13, 26])
    feishu.workbooks[f'/open-apis/im/v1/messages/{message}/resources/{key}?type=file'] = original
    event = _webhook_payload(message, group, 'group', 'file', {'file_key': key, 'file_name': 'orders.xlsx'})
    response = client.post(f'/bots/{bot}', json=event, timeout=90)
    assert response.status_code == 200, response.text
    (returned_key,) = _wait(lambda: [k for to, k in feishu.file_replies if to in (message, group)])
    name, content = feishu.uploads[returned_key]
    assert name == 'summary.xlsx'
    _assert_workbook(original, content, 39)
