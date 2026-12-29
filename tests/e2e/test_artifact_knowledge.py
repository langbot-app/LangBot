"""Ingest a local upload with the installed full-text LangRAG engine."""

import hashlib
import json
import time

import pytest

from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.test_knowledge_customer_journey import _install, runner_e2e_config_path as runner_e2e_config_path
from tests.e2e.utils.runner_runtime import init_and_auth

pytestmark = pytest.mark.e2e


def test_knowledge_file_keeps_an_uploaded_artifact_until_removal(runner_client, tmp_path):
    client = runner_client
    token = init_and_auth(client)
    client.headers['Authorization'] = f'Bearer {token}'
    engine = 'langbot-team/LangRAG'
    _install(client, token, tmp_path, 'KnowledgeEngine/LangRAG', 'knowledge/engines', 'plugin_id', engine)

    text = '退货仓库 📦\n\nThe depot reference is ORCHARD652.'
    body = text.encode()
    uploaded = api(client.post('/api/v1/artifacts', files={'file': ('depot.md', body, 'text/markdown')}))
    assert uploaded['digest'] == hashlib.sha256(body).hexdigest()
    assert uploaded['lifecycle'] == 'temporary'
    asset = '/api/v1/artifacts/' + uploaded['id']

    def page(**params):
        (block,) = api(client.get(asset + '/read', params={'mode': 'text', **params}))
        return json.loads(block['text'])

    # Text offsets are character positions even across a four-byte code point.
    first = page(max_chars=6)
    assert first['text'] == '退货仓库 📦' and first['next_offset'] == 6
    rest = page(offset=first['next_offset'])
    assert rest['next_offset'] is None and first['text'] + rest['text'] == text

    library = api(
        client.post(
            '/api/v1/knowledge/bases',
            json={'name': 'Return depots', 'knowledge_engine_plugin_id': engine, 'retain_originals': True},
        )
    )
    base = '/api/v1/knowledge/bases/' + library['uuid']
    assert api(client.get(base))['base']['retrieval_mode'] == 'full_text'
    task = api(client.post(base + '/files/artifact', json={'artifact_id': uploaded['id']}))
    deadline = time.monotonic() + 30
    while True:
        runtime = api(client.get(f'/api/v1/system/tasks/{task["task_id"]}'))['runtime']
        if runtime['done']:
            assert runtime['exception'] is None
            break
        assert time.monotonic() < deadline, 'Knowledge ingestion did not finish'
        time.sleep(0.2)

    (document,) = api(client.get(base + '/files'))['files']
    assert (document['file_name'], document['status']) == ('depot.md', 'completed')
    file = base + '/files/' + document['uuid']
    original = client.get(file + '/original')
    assert original.status_code == 200 and original.content == body
    assert api(client.get(asset))['lifecycle'] == 'persistent'

    def search():
        return api(client.post(base + '/retrieve', json={'query': 'ORCHARD652'}))['results']

    (hit,) = search()
    assert any('ORCHARD652' in item.get('text', '') for item in hit['content'])
    api(client.delete(file))
    assert search() == []
    assert api(client.get(asset))['lifecycle'] == 'temporary'
    content = client.get(asset + '/content')
    assert content.status_code == 200 and content.content == body
    api(client.delete(asset))
    assert client.get(asset).status_code == 404
