"""Signed HTTP Bot messages through Core, lbctl and an installed full-text LangRAG engine."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.e2e.test_external_runners_protocol_e2e import api, create_route, deployment  # noqa: F401
from tests.e2e.test_knowledge_customer_journey import _install
from tests.e2e.utils.http_bot import send_bot_text
from tests.e2e.utils.runner_runtime import wait_for_runner

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not os.environ.get('LANGBOT_TEST_LBCTL'), reason='requires the paired lbctl binary'),
    pytest.mark.skipif(not os.environ.get('LANGBOT_PLUGIN_WHEELHOUSE'), reason='requires LangRAG dependency wheels'),
]
RUNNER = 'runtime:knowledge/opencode'

# Only ACP is scripted. The child discovers its granted KB and document through the real CLI.
PEER = r"""
import json, os, subprocess, sys

def send(**message):
    print(json.dumps({'jsonrpc': '2.0', **message}), flush=True)

def knowledge(action, **body):
    cmd = [os.environ['LBCTL_BIN'], 'run', 'knowledge', action, '--json', '-', '-o', 'json']
    proc = subprocess.run(cmd, input=json.dumps(body), capture_output=True, text=True, timeout=20)
    result = json.loads(proc.stdout)
    if proc.returncode:
        return {'exit': proc.returncode, 'http': result['error'].get('http_status')}
    return result['data']

def exercise(prompt):
    (base,) = knowledge('list')['items']
    kb = base['kb_id']
    (hit,) = knowledge('search', kb_id=kb, query='LUNARDEPOT', top_k=1)['results']
    doc = hit['metadata']['file_id']

    def read():
        result = knowledge('read', kb_id=kb, document_id=doc)
        return result['items'][0]['text']

    def edit(version, old, new):
        return knowledge('edit', kb_id=kb, arguments={
            'file_id': doc, 'expected_version': version, 'old_text': old, 'new_text': new,
        })

    report = {'base': kb, 'file': doc, 'before': read()}
    if 'update-depot' in prompt:
        report['edit'] = edit(1, 'DOCK715', 'DOCK824')
        report['after'] = read()
        # The old text still matches, so the stale version alone must prevent this write.
        report['stale'] = edit(1, 'DOCK824', 'STALE')
    else:
        report['denied'] = edit(2, 'DOCK824', 'DENIED')
    report['latest'] = read()
    return report

for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    if method == 'initialize':
        result = {'protocolVersion': 1, 'agentCapabilities': {}}
    elif method == 'session/new':
        result = {'sessionId': 'knowledge-fixture'}
    elif method == 'session/prompt':
        params = request['params']
        report = exercise(params['prompt'][0]['text'])
        send(method='session/update', params={'sessionId': params['sessionId'], 'update': {
            'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': json.dumps(report)}
        }})
        result = {'stopReason': 'end_turn'}
    else:
        raise ValueError(method)
    send(id=request['id'], result=result)
"""


@pytest.fixture
def knowledge_runtime(deployment, tmp_path):  # noqa: F811
    _, _, client, token, env, *_ = deployment
    binary = Path(os.environ['LANGBOT_TEST_LBCTL']).resolve(strict=True)
    peer = tmp_path / 'opencode'
    peer.write_text('#!' + sys.executable + '\n' + PEER)
    peer.chmod(0o700)
    work = tmp_path / 'work'
    work.mkdir()
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps({'root': str(work), 'executables': {'opencode': str(peer)}}))
    subprocess.run(
        [binary, 'runtime', 'trust', 'opencode', '--policy', policy, '--yes'],
        check=True,
        capture_output=True,
        timeout=15,
        env=env,
    )
    credential = api(client.post('/api/v1/apikeys', json={'name': 'knowledge', 'scopes': ['runtime.operate']}))['key'][
        'key'
    ]
    proc = subprocess.Popen(
        [
            binary,
            'runtime',
            '--endpoint',
            str(client.base_url),
            '--runtime-id',
            'knowledge',
            '--policy',
            policy,
            '--api-key-stdin',
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        proc.stdin.write((credential + '\n').encode())
        proc.stdin.close()
        assert RUNNER in wait_for_runner(client, token, timeout=15, runner_id=RUNNER)
        yield client, token
        assert proc.poll() is None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def test_versioned_edit_from_http_bot(knowledge_runtime, tmp_path):
    client, token = knowledge_runtime
    engine = 'langbot-team/LangRAG'
    _install(client, token, tmp_path, 'KnowledgeEngine/LangRAG', 'knowledge/engines', 'plugin_id', engine)
    kb = api(client.post('/api/v1/knowledge/bases', json={'name': 'Depots', 'knowledge_engine_plugin_id': engine}))[
        'uuid'
    ]
    base = f'/api/v1/knowledge/bases/{kb}'
    assert api(client.get(base))['base']['retrieval_mode'] == 'full_text'
    markdown = '# LUNARDEPOT\n\nShip to DOCK715'
    file = api(client.post(base + '/documents', json={'name': 'depot.md', 'markdown': markdown}))

    def ask(name, grants):
        bot = create_route(
            client,
            name,
            RUNNER,
            {'knowledge-bases': [kb], 'timeout': 60},
            agent_config={'editable_knowledge_base_uuids': grants},
        )
        reply = send_bot_text(client, bot, name, session_id=name, secret='fixture-signature')
        text = ''.join(item['text'] for item in reply['message'] if item['type'] == 'Plain')
        report = json.loads(text)
        assert report['base'] == kb and report['file'] == file['file_id']
        return report

    updated = ask('update-depot', [kb])
    assert 'DOCK715' in updated['before']
    assert updated['edit']['version'] == 2 and updated['edit']['file_id'] == file['file_id']
    assert 'DOCK824' in updated['after'] and updated['after'] == updated['latest']
    assert updated['stale'] == {'exit': 6, 'http': 409}

    readonly = ask('read-depot', [])
    assert readonly['denied'] == {'exit': 4, 'http': 403}
    assert readonly['before'] == readonly['latest'] == updated['latest']
    saved = api(client.get(f'{base}/files/{file["file_id"]}/document'))
    assert saved['version'] == 2 and saved['markdown'] == markdown.replace('DOCK715', 'DOCK824')
    assert 'DOCK824' in json.dumps(api(client.post(base + '/retrieve', json={'query': 'DOCK824'}))['results'])
    assert not api(client.post(base + '/retrieve', json={'query': 'DOCK715'}))['results']
