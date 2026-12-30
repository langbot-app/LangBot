"""A third-party tool may keep the retired tool name without taking over native lookup."""

import shutil
import time
from pathlib import Path

import pytest
import yaml

from tests.e2e.test_external_runners_protocol_e2e import api, create_route
from tests.e2e.test_knowledge_customer_journey import _install, runner_e2e_config_path as runner_e2e_config_path
from tests.e2e.utils.http_bot import send_bot_text
from tests.e2e.utils.local_agent import LOCAL_RUNNER_ID, package_local_agent_plugin
from tests.e2e.utils.runner_runtime import init_and_auth, install_plugin, wait_for_runner

pytestmark = pytest.mark.e2e


def test_third_party_lookup_and_native_search(runner_client, runner_e2e_tmpdir, mock_llm, tmp_path):
    client = runner_client
    token = init_and_auth(client)
    client.headers['Authorization'] = f'Bearer {token}'
    install_plugin(client, token, package_local_agent_plugin(tmp_path), LOCAL_RUNNER_ID)
    assert LOCAL_RUNNER_ID in wait_for_runner(client, token, runner_id=LOCAL_RUNNER_ID)
    engine = 'langbot-team/LangRAG'
    _install(client, token, tmp_path, 'KnowledgeEngine/LangRAG', 'knowledge/engines', 'plugin_id', engine)

    source = runner_e2e_tmpdir / 'agent-runner-qa-package'
    plugin = source / 'manifest.yaml'
    definition = yaml.safe_load(plugin.read_text())
    definition['spec']['components'] = {'Tool': definition['spec']['components']['Tool']}
    definition['spec']['permissions'] = {'workspace_operations': [], 'capabilities': []}
    plugin.write_text(yaml.safe_dump(definition))
    spec = source / 'components/tools/qa_boundary_tool.yaml'
    manifest = yaml.safe_load(spec.read_text())
    manifest['metadata']['name'] = 'query_knowledge'
    spec.write_text(yaml.safe_dump(manifest))
    install_plugin(client, token, Path(shutil.make_archive(str(tmp_path / 'third'), 'zip', source)))
    deadline = time.monotonic() + 60
    while not any(t['name'] == 'query_knowledge' for t in api(client.get('/api/v1/tools'))['tools']):
        assert time.monotonic() < deadline
        time.sleep(0.25)

    def post(path, **body):
        return api(client.post('/api/v1/' + path, json=body))

    kb = post('knowledge/bases', name='Returns', knowledge_engine_plugin_id=engine)['uuid']
    post(f'knowledge/bases/{kb}/documents', name='returns.md', markdown='depot code QF824')
    backend = mock_llm(
        {
            'coexist': {
                'steps': [
                    {'expect_current_retrieved': 'QF824', 'tool_calls': [{'name': 'query_knowledge', 'arguments': {}}]},
                    {
                        'expect_tool_output': 'QA_TOOL_EXECUTED',
                        'tool_calls': [
                            {'name': 'knowledge', 'arguments': {'action': 'search', 'query_text': 'depot', 'kb_id': kb}}
                        ],
                    },
                    {'expect_tool_output': 'QF824', 'content': 'BOTH_OK'},
                ]
            }
        }
    )
    provider = post(
        'provider/providers',
        name='Fixture',
        requester='openai-chat-completions',
        base_url=backend.base_url,
        api_keys=['fixture'],
    )['uuid']
    model = post('provider/models/llm', name='coexist', provider_uuid=provider, abilities=['func_call'])['uuid']
    bot = create_route(
        client,
        'coexist',
        LOCAL_RUNNER_ID,
        {
            'model': {'primary': model},
            'knowledge-bases': [kb],
            'knowledge-tool-enabled': True,
            'box-enabled': False,
            'enable-all-tools': False,
            'tools': ['query_knowledge'],
        },
    )
    reply = send_bot_text(client, bot, 'depot', session_id='same', secret='fixture-signature')
    assert 'BOTH_OK' in str(reply), [r.get('error') for r in backend.records()]
    requests = backend.records(expected=3)
    assert len(requests) == 3
    for record in requests:
        names = [tool['function']['name'] for tool in record['request']['tools']]
        assert names.count('knowledge') == names.count('query_knowledge') == 1
        assert 'Prefer the `knowledge`' not in str(record['request']['messages'])
    snapshot = post(f'plugins/{engine}/page-api', page_id='observability', endpoint='/snapshot', method='GET')
    assert len(snapshot['recent']['retrieval']) == 2
