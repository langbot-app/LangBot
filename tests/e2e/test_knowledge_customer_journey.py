"""Signed support requests through LocalAgent, LangRAG and AgenticRAG with a scripted HTTP model."""

import json
from pathlib import Path
import shutil
import time

import pytest
import yaml

from tests.e2e.test_external_runners_protocol_e2e import api, create_route
from tests.e2e.utils.http_bot import send_bot_text
from tests.e2e.utils.local_agent import LOCAL_RUNNER_ID, package_local_agent_plugin
from tests.e2e.utils.runner_runtime import init_and_auth, install_plugin, wait_for_runner

pytestmark = pytest.mark.e2e


@pytest.fixture(scope='module')
def runner_e2e_config_path(runner_e2e_config_path):
    config = yaml.safe_load(runner_e2e_config_path.read_text())
    config['vdb']['use'] = 'none'
    runner_e2e_config_path.write_text(yaml.safe_dump(config))
    return runner_e2e_config_path


def _install(client, token, tmp_path, plugin, endpoint, field, identity):
    source = Path(__file__).parents[2] / 'plugins' / plugin
    package = tmp_path / source.name
    shutil.copytree(source, package, ignore=shutil.ignore_patterns('.venv*', '__pycache__', '.*cache*'))
    archive = Path(shutil.make_archive(str(package), 'zip', package))
    install_plugin(client, token, archive, f'langbot-team/{source.name}')
    deadline = time.monotonic() + 60
    while True:
        entries = api(client.get(f'/api/v1/{endpoint}'))[endpoint.split('/')[-1]]
        if any(entry.get(field) == identity for entry in entries):
            return
        assert time.monotonic() < deadline, f'{identity} was not discovered'
        time.sleep(0.25)


def _call(action, **arguments):
    return [{'name': 'query_knowledge', 'arguments': {'action': action, **arguments}}]


def test_support_agent_reads_revised_returns_policy(runner_client, mock_llm, tmp_path):
    """A depot closes between tickets. Every support channel should find the revised policy."""
    client = runner_client
    token = init_and_auth(client)
    client.headers['Authorization'] = f'Bearer {token}'
    install_plugin(client, token, package_local_agent_plugin(tmp_path), LOCAL_RUNNER_ID)
    assert LOCAL_RUNNER_ID in wait_for_runner(client, token, runner_id=LOCAL_RUNNER_ID)
    engine = 'langbot-team/LangRAG'
    _install(client, token, tmp_path, 'KnowledgeEngine/LangRAG', 'knowledge/engines', 'plugin_id', engine)

    # Use the package manifest as the independent source for both schema responses.
    manifest = tmp_path / 'LangRAG/components/knowledge_engine/langrag.yaml'
    spec = yaml.safe_load(manifest.read_text())['spec']
    for phase in ('creation', 'retrieval'):
        settings = api(client.get(f'/api/v1/knowledge/engines/{engine}/{phase}-schema'))['schema']
        assert settings['schema'] and settings['schema'] == spec[f'{phase}_schema']
    assert api(client.get('/api/v1/knowledge/parsers', params={'mime_type': 'text/markdown'})) == {'parsers': []}

    def post(path, **body):
        return api(client.post('/api/v1/' + path, json=body))

    kb = post('knowledge/bases', name='售后手册', knowledge_engine_plugin_id=engine)['uuid']
    base = f'knowledge/bases/{kb}'
    assert api(client.get(f'/api/v1/{base}'))['base']['retrieval_mode'] == 'full_text'
    old, current, other = 'QFDEPOT715', 'QFDEPOT824', 'YCDEPOT309'
    policy = '# 青枫耳机换货\n\n青枫耳机换货请寄到柳河路 7 号，收件仓编码为 ' + old
    file = post(base + '/documents', name='青枫耳机.md', markdown=policy)
    post(base + '/documents', name='云川音箱.md', markdown=f'# 云川音箱换货\n\n云川音箱换货的收件仓编码为 {other}')

    # The scripted provider checks each current input before it issues the next tool call.
    query = {'kb_id': kb, 'top_k': 1}
    fallback = {'steps': [{'expect_current_retrieved': current, 'forbid_prompt': [old, other], 'content': current}]}
    revised = 'QFDEPOT992'

    def document(action, **args):
        return [{'name': 'knowledge_document', 'arguments': {'action': action, 'kb_uuid': kb, **args}}]

    def lookup(action, **args):
        return [{'name': 'knowledge', 'arguments': {'action': action, 'kb_id': kb, **args}}]

    backend = mock_llm(
        {
            'auto-support': {'steps': [{'expect_current_retrieved': old, 'forbid_prompt': [other], 'content': old}]},
            'local-tools': {
                'steps': [
                    {'tool_calls': lookup('search', query_text='青枫耳机换货', top_k=1)},
                    {'expect_tool_output': current, 'tool_calls': lookup('read', document_id=file['file_id'])},
                    {'expect_tool_output': current, 'content': 'LOCAL_LOOKUP_COMPLETE'},
                ]
            },
            'kb-editor': {
                'steps': [
                    {'tool_calls': document('files')},
                    {'expect_tool_output': file['file_id'], 'tool_calls': document('read', file_id=file['file_id'])},
                    {
                        'expect_tool_output': current,
                        'tool_calls': document(
                            'edit', file_id=file['file_id'], expected_version=2, old_text=current, new_text=revised
                        ),
                    },
                    {'expect_tool_output': file['file_id'], 'tool_calls': document('read', file_id=file['file_id'])},
                    {'expect_tool_output': revised, 'content': 'EDIT_COMPLETE'},
                ]
            },
            'kb-reader': {'steps': [{'content': 'READ_ONLY'}]},
            'text-only-model': fallback,
            'tool-disabled': fallback,
            'agent-support': {
                'steps': [
                    {'forbid_prompt': [old, current, other], 'tool_calls': _call('list')},
                    {'expect_tool_output': kb, 'tool_calls': _call('query', query_text=old, **query)},
                    {
                        'expect_tool_output': 'No relevant documents found.',
                        'tool_calls': _call('query', query_text='青枫耳机换货', **query),
                    },
                    {
                        'expect_tool_output': current,
                        'tool_calls': _call('read', kb_id=kb, document_id=file['file_id']),
                    },
                    {'expect_tool_output': current, 'forbid_prompt': [other], 'content': current},
                ]
            },
        }
    )
    provider = post(
        'provider/providers',
        name='Support model',
        requester='openai-chat-completions',
        base_url=backend.base_url,
        api_keys=['fixture'],
    )['uuid']

    def ask(name, question, *, supports_tools=True, enable_tools=True, bases=None, agent_config=None):
        abilities = ['func_call'] if supports_tools else []
        model = post('provider/models/llm', name=name, provider_uuid=provider, abilities=abilities)['uuid']
        config = {
            'model': {'primary': model},
            'knowledge-bases': bases or [kb],
            'knowledge-tool-enabled': agent_config is not None,
            'retrieval-top-k': 1,
            'box-enabled': False,
            'enable-all-tools': enable_tools,
            'tools': [],
        }
        bot = create_route(client, name, LOCAL_RUNNER_ID, config, agent_config=agent_config)
        data = send_bot_text(client, bot, question, session_id=name, secret='fixture-signature')
        failures = [row['error'] for row in backend.records() if row.get('error')]
        assert not failures, (name, failures)
        return ''.join(item['text'] for item in data['message'] if item['type'] == 'Plain')

    assert old in ask('auto-support', '青枫耳机换货的收件仓编码是多少？')
    updated = api(
        client.put(
            f'/api/v1/{base}/files/{file["file_id"]}/document',
            json={
                'markdown': policy.replace(old, current).replace('柳河路 7 号', '青瓷路 9 号'),
                'expected_version': 1,
            },
        )
    )
    assert updated['version'] == 2
    # A newly bound editable library, with only LocalAgent and LangRAG installed.
    question = '青枫耳机换货，仓库搬迁后寄到哪里？'
    assert 'LOCAL_LOOKUP_COMPLETE' in ask('local-tools', question, agent_config={'editable_knowledge_base_uuids': [kb]})
    local = next(row['request'] for row in backend.records() if row['request'].get('model') == 'local-tools')
    names = {tool['function']['name'] for tool in local['tools']}
    assert {'knowledge', 'knowledge_document'} <= names
    assert 'query_knowledge' not in names

    _install(client, token, tmp_path, 'misc/AgenticRAG', 'tools', 'name', 'query_knowledge')
    assert current in ask('text-only-model', question, supports_tools=False)
    assert current in ask('tool-disabled', question, enable_tools=False)
    assert current in ask('agent-support', question)
    rows = backend.records(expected=11)
    assert len(rows) == 11 and all(row['path'] == '/v1/chat/completions' and row['status'] == 200 for row in rows)
    results = [msg['content'] for msg in rows[-1]['request']['messages'] if msg['role'] == 'tool']
    assert len(results) == 4
    assert old not in ''.join(results)
    (hit,) = json.loads(results[2])
    assert hit['metadata']['knowledge_base_id'] == kb
    assert hit['metadata']['file_id'] == file['file_id']
    page = json.loads(results[3])
    assert page['document_id'] == file['file_id']
    assert '青瓷路 9 号' in page['items'][0]['text']

    # Both Agents can search two bases and use all tools. Only one can edit the support guide.
    read_only = post('knowledge/bases', name='Other', knowledge_engine_plugin_id=engine)['uuid']
    for name, grants, expected in [('kb-editor', [kb], 'EDIT_COMPLETE'), ('kb-reader', [], 'READ_ONLY')]:
        answer = ask(
            name,
            f'Change the shipping depot code to {revised}.',
            bases=[kb, read_only],
            agent_config={'editable_knowledge_base_uuids': grants},
        )
        assert expected in answer
        first = next(row['request'] for row in backend.records() if row['request'].get('model') == name)
        tools = [
            tool['function'] for tool in first.get('tools', []) if tool['function']['name'] == 'knowledge_document'
        ]
        names = {tool['function']['name'] for tool in first.get('tools', [])}
        assert len(names & {'knowledge', 'query_knowledge'}) == 1
        if grants:
            assert len(tools) == 1 and tools[0]['parameters']['properties']['kb_uuid']['enum'] == grants
        else:
            assert not tools

    latest = api(client.get(f'/api/v1/{base}/files/{file["file_id"]}/document'))
    assert latest['version'] == 3 and latest['markdown'] == updated['markdown'].replace(current, revised)
    assert revised in json.dumps(post(base + '/retrieve', query=revised)['results'])
    assert not post(base + '/retrieve', query=current)['results']
