"""Daily revision and distractor checks through an installed LangRAG and LocalAgent.

The loopback provider uses deterministic token vectors and a scripted reranker.
This exercises index updates, ranking and model inputs, not model accuracy.
"""

from contextlib import closing
import json
import sqlite3
import time

import httpx
import pytest

from tests.e2e.test_external_runners_protocol_e2e import api, create_route, terminal_conversation
from tests.e2e.test_knowledge_customer_journey import _install
from tests.e2e.utils.http_bot import send_bot_text
from tests.e2e.utils.local_agent import LOCAL_RUNNER_ID, package_local_agent_plugin
from tests.e2e.utils.runner_runtime import (
    init_and_auth,
    install_plugin,
    runner_e2e_config_path as runner_e2e_config_path,
    runner_e2e_port as runner_e2e_port,
    runner_e2e_tmpdir as runner_e2e_tmpdir,
    runner_langbot_process as runner_langbot_process,
    runner_runtime_ports as runner_runtime_ports,
    runner_runtime_process as runner_runtime_process,
    wait_for_runner,
)

pytestmark = pytest.mark.daily_journey
ENGINE = 'langbot-team/LangRAG'


def _check_history(work_dir, bot, reply, expected):
    """HTTP sync can complete before the pipeline finishes recording the answer."""
    ingress = f'platform:{bot}:{reply["reply_to"]}'
    database = work_dir / 'data' / 'langbot.db'
    with closing(sqlite3.connect(f'{database.as_uri()}?mode=ro', uri=True)) as db:
        session = terminal_conversation(db, bot, LOCAL_RUNNER_ID, ingress, 'completed')
        assert session == f'person_{reply["session_id"]}'
        deadline = time.monotonic() + 10
        while True:
            rows = db.execute(
                'SELECT role, status, message_content FROM monitoring_messages '
                'WHERE bot_id=? AND event_id=? AND session_id=? ORDER BY role',
                (bot, ingress, session),
            ).fetchall()
            if len(rows) >= 2 and all(row[1] == 'success' for row in rows):
                break
            assert time.monotonic() < deadline, rows
            time.sleep(0.05)
        assert [role for role, _, _ in rows] == ['assistant', 'user']
        assert json.loads(rows[0][2]) == [{'type': 'Plain', 'text': expected}]


@pytest.fixture(scope='module')
def installed_rag(runner_e2e_port, runner_langbot_process, tmp_path_factory):  # noqa: F811
    root = tmp_path_factory.mktemp('rag-packages')
    with httpx.Client(base_url=f'http://127.0.0.1:{runner_e2e_port}', timeout=90, trust_env=False) as client:
        token = init_and_auth(client)
        client.headers['Authorization'] = f'Bearer {token}'
        install_plugin(client, token, package_local_agent_plugin(root), LOCAL_RUNNER_ID)
        assert LOCAL_RUNNER_ID in wait_for_runner(client, token, runner_id=LOCAL_RUNNER_ID)
        _install(client, token, root, 'KnowledgeEngine/LangRAG', 'knowledge/engines', 'plugin_id', ENGINE)
        yield client


@pytest.mark.parametrize(
    'fallback',
    [
        pytest.param(False, id='reorder', marks=pytest.mark.contract('rag_quality')),
        pytest.param(True, id='malformed', marks=pytest.mark.contract('rag_revision_fallback')),
    ],
)
def test_rerank_revised_policy(installed_rag, runner_e2e_tmpdir, mock_llm, fallback):  # noqa: F811
    client = installed_rag
    label = 'fallback' if fallback else 'reorder'

    def post(path, **body):
        return api(client.post('/api/v1/' + path, json=body))

    # Valid reranking must reverse the vector order. Invalid output must preserve
    # it. Change the lexical overlap so that the relevant document wins in both.
    distractor = 'Frostglass return shipping label code for headphones'
    question = 'Frostglass headset exchanges depot tag' if fallback else distractor
    wrong, old, new = ('SPEAKER118', 'DEPOT927', 'DEPOT462') if fallback else ('SPEAKER990', 'DEPOT726', 'DEPOT554')
    backend = mock_llm(
        {
            'ranker': {'steps': [{'expect_prompt': wrong, 'content': 'invalid ranking' if fallback else '1,0'}]},
            'before': {'steps': [{'expect_current_retrieved': old, 'forbid_prompt': [wrong, new], 'content': old}]},
            'after': {'steps': [{'expect_current_retrieved': new, 'forbid_prompt': [wrong, old], 'content': new}]},
        }
    )
    provider = post(
        'provider/providers',
        name=f'Quality fixture {label}',
        requester='openai-chat-completions',
        base_url=backend.base_url,
        api_keys=['fixture'],
    )['uuid']
    embedding = post('provider/models/embedding', name='mock-embedding', provider_uuid=provider)['uuid']
    ranker = post('provider/models/llm', name='ranker', provider_uuid=provider, abilities=[])['uuid']
    kb = post(
        'knowledge/bases',
        name=f'Returns {label}',
        knowledge_engine_plugin_id=ENGINE,
        creation_settings={'embedding_model_uuid': embedding, 'index_type': 'chunk', 'chunk_size': 512, 'overlap': 50},
        retrieval_settings={
            'search_type': 'vector',
            'top_k': 1,
            'query_rewrite': 'off',
            'rerank': 'llm',
            'rerank_llm_model_uuid': ranker,
        },
    )['uuid']
    base = f'knowledge/bases/{kb}'
    post(base + '/documents', name='speakers.md', markdown=f'{distractor}? No. Speakers only: {wrong}.')
    policy = 'Frostglass headset exchanges must use depot tag ' + old
    document = post(base + '/documents', name='headsets.md', markdown=policy)

    def ask(name, expected, stale):
        model = post('provider/models/llm', name=name, provider_uuid=provider, abilities=[])['uuid']
        config = {
            'model': {'primary': model},
            'knowledge-bases': [kb],
            'retrieval-top-k': 1,
            'box-enabled': False,
            'enable-all-tools': False,
            'tools': [],
        }
        bot = create_route(client, f'{label}-{name}', LOCAL_RUNNER_ID, config)
        start = len(backend.records())
        reply = send_bot_text(client, bot, question, session_id=name, secret='fixture-signature')
        records = backend.records()[start:]
        assert not [record['error'] for record in records if record.get('error')]
        assert any(record['path'] == '/v1/embeddings' for record in records)
        # Verify the precondition for each path independently of the final answer.
        (rank,) = [record['request'] for record in records if record['request']['model'] == 'ranker']
        prompt = json.dumps(rank['messages'])
        assert (prompt.index(expected) < prompt.index(wrong)) == fallback, prompt
        assert stale not in prompt
        assert [part['text'] for part in reply['message'] if part['type'] == 'Plain'] == [expected]
        _check_history(runner_e2e_tmpdir, bot, reply, expected)

    ask('before', old, new)
    update = api(
        client.put(
            f'/api/v1/{base}/files/{document["file_id"]}/document',
            json={'markdown': policy.replace(old, new), 'expected_version': 1},
        )
    )
    assert update['version'] == 2
    # A fresh conversation must not inherit an answer from the previous session.
    ask('after', new, old)
