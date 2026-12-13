"""Signed LocalAgent requests with built-in, automatic and legacy plugin knowledge retrieval."""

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


def _knowledge(action, **arguments):
    return [{'name': 'knowledge', 'arguments': {'action': action, **arguments}}]


def _legacy_call(action, **arguments):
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

    # The same question retrieves a passage in automatic mode. In agentic mode none
    # of the codes may reach the model before it explicitly requests a search.
    builtin = {
        'steps': [
            {'forbid_prompt': [old, current, other], 'tool_calls': _knowledge('list')},
            {
                'expect_tool_output': kb,
                'forbid_prompt': [old, current, other],
                'tool_calls': _knowledge('search', kb_uuid=kb, query_text='青枫耳机换货', top_k=1),
            },
            {
                'expect_tool_output': current,
                'tool_calls': _knowledge('read', kb_uuid=kb, document_id=file['file_id']),
            },
            {'expect_tool_output': current, 'forbid_prompt': [old, other], 'content': current},
        ],
    }
    scenarios = {
        'builtin-chat': builtin,
        'builtin-agent': builtin,
        'agent-skips-search': {'steps': [{'forbid_prompt': [old, current, other], 'content': 'HELLO'}]},
        'automatic-editor': fallback,
        'builtin-text-only': fallback,
        'builtin-agent-text-only': fallback,
        'builtin-with-plugin': builtin,
        'automatic-with-plugin': fallback,
        'auto-support': {'steps': [{'expect_current_retrieved': old, 'forbid_prompt': [other], 'content': old}]},
        'kb-editor': {
            'steps': [
                {'tool_calls': _knowledge('list')},
                {'expect_tool_output': kb, 'tool_calls': _knowledge('files', kb_uuid=kb)},
                {
                    'expect_tool_output': file['file_id'],
                    'tool_calls': _knowledge('read', kb_uuid=kb, file_id=file['file_id']),
                },
                {
                    'expect_tool_output': current,
                    'tool_calls': _knowledge(
                        'edit',
                        kb_uuid=kb,
                        file_id=file['file_id'],
                        expected_version=2,
                        old_text=current,
                        new_text=revised,
                    ),
                },
                {
                    'expect_tool_output': file['file_id'],
                    'tool_calls': _knowledge('read', kb_uuid=kb, file_id=file['file_id']),
                },
                {'expect_tool_output': revised, 'content': 'EDIT_COMPLETE'},
            ]
        },
        'kb-reader': {'steps': [{'content': 'READ_ONLY'}]},
        'text-only-model': fallback,
        'tool-disabled': fallback,
        'agent-support': {
            'steps': [
                {'forbid_prompt': [old, current, other], 'tool_calls': _legacy_call('list')},
                {'expect_tool_output': kb, 'tool_calls': _legacy_call('query', query_text=old, **query)},
                {
                    'expect_tool_output': 'No relevant documents found.',
                    'tool_calls': _legacy_call('query', query_text='青枫耳机换货', **query),
                },
                {
                    'expect_tool_output': current,
                    'tool_calls': _legacy_call('read', kb_id=kb, document_id=file['file_id']),
                },
                {'expect_tool_output': current, 'forbid_prompt': [other], 'content': current},
            ]
        },
    }
    backend = mock_llm(scenarios)
    provider = post(
        'provider/providers',
        name='Support model',
        requester='openai-chat-completions',
        base_url=backend.base_url,
        api_keys=['fixture'],
    )['uuid']

    def ask(
        name,
        question,
        *,
        mode=None,
        expected_tool=None,
        supports_tools=True,
        enable_tools=True,
        bases=None,
        agent_config=None,
    ):
        abilities = ['func_call'] if supports_tools else []
        model = post('provider/models/llm', name=name, provider_uuid=provider, abilities=abilities)['uuid']
        config = {
            'model': {'primary': model},
            'knowledge-bases': bases or [kb],
            'retrieval-top-k': 1,
            'box-enabled': False,
            'enable-all-tools': enable_tools,
            'tools': [],
        }
        if mode is not None:
            config['knowledge-retrieval-mode'] = mode
        bot = create_route(client, name, LOCAL_RUNNER_ID, config, agent_config=agent_config)
        start = len(backend.records())
        data = send_bot_text(client, bot, question, session_id=name, secret='fixture-signature')
        expected = len(scenarios[name]['steps'])
        rows = backend.records(expected=start + expected)[start:]
        failures = [row['error'] for row in rows if row.get('error')]
        assert not failures, (name, failures)
        assert len(rows) == expected, (name, data)
        assert all(row['path'] == '/v1/chat/completions' and row['status'] == 200 for row in rows)
        first = rows[0]['request']
        tools = [
            tool['function']
            for tool in first.get('tools') or []
            if tool['function']['name'] in {'query_knowledge', 'knowledge'}
        ]
        assert [tool['name'] for tool in tools] == ([expected_tool] if expected_tool else []), name
        results = [msg['content'] for msg in rows[-1]['request']['messages'] if msg['role'] == 'tool']
        answer = ''.join(item['text'] for item in data['message'] if item['type'] == 'Plain')
        return answer, tools, results

    answer, _, _ = ask('auto-support', '青枫耳机换货的收件仓编码是多少？')
    assert old in answer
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
    question = '青枫耳机换货，仓库搬迁后寄到哪里？'

    def check_builtin(name, *, mode='agentic', agent_config=None):
        answer, tools, results = ask(name, question, mode=mode, expected_tool='knowledge', agent_config=agent_config)
        assert current in answer and len(results) == 3
        assert json.loads(results[0]) == [{'kb_uuid': kb, 'name': '售后手册', 'editable': False}]
        assert '青瓷路 9 号' in results[-1]
        actions = tools[0]['parameters']['properties']['action']['enum']
        assert {'list', 'search', 'read'} <= set(actions)
        assert not {'create', 'edit'}.intersection(actions)

    # No AgenticRAG installation is needed for either a Chat or an independent Agent.
    check_builtin('builtin-chat')
    # New independent Agents default to on-demand search. No model call to the
    # tool means no injected passages, even when the question would match.
    check_builtin('builtin-agent', mode=None, agent_config={})
    answer, _, results = ask('agent-skips-search', question, expected_tool='knowledge', agent_config={})
    assert 'HELLO' in answer and not results
    answer, _, _ = ask('builtin-text-only', question, mode='agentic', supports_tools=False)
    assert current in answer
    answer, _, _ = ask('builtin-agent-text-only', question, supports_tools=False, agent_config={})
    assert current in answer

    # Existing configurations keep their plugin. Explicit modes take precedence.
    _install(client, token, tmp_path, 'misc/AgenticRAG', 'tools', 'name', 'query_knowledge')
    check_builtin('builtin-with-plugin')
    answer, _, _ = ask('automatic-with-plugin', question, mode='automatic')
    assert current in answer
    answer, _, _ = ask('text-only-model', question, supports_tools=False)
    assert current in answer
    answer, _, _ = ask('tool-disabled', question, enable_tools=False)
    assert current in answer
    answer, _, results = ask('agent-support', question, expected_tool='query_knowledge')
    assert current in answer
    assert len(results) == 4
    assert old not in ''.join(results)
    (hit,) = json.loads(results[2])
    assert hit['metadata']['knowledge_base_id'] == kb
    assert hit['metadata']['file_id'] == file['file_id']
    page = json.loads(results[3])
    assert page['document_id'] == file['file_id']
    assert '青瓷路 9 号' in page['items'][0]['text']

    # An explicit pre-reply lookup can be combined with document editing without
    # exposing a second, model-initiated search path.
    answer, tools, _ = ask(
        'automatic-editor',
        question,
        mode='automatic',
        expected_tool='knowledge',
        agent_config={'editable_knowledge_base_uuids': [kb]},
    )
    assert current in answer
    assert set(tools[0]['parameters']['properties']['action']['enum']) == {'files', 'read', 'create', 'edit'}

    # Both new Agents can search two bases. Only one can edit the support guide.
    read_only = post('knowledge/bases', name='Other', knowledge_engine_plugin_id=engine)['uuid']
    for name, grants, expected in [('kb-editor', [kb], 'EDIT_COMPLETE'), ('kb-reader', [], 'READ_ONLY')]:
        answer, tools, results = ask(
            name,
            f'Change the shipping depot code to {revised}.',
            expected_tool='knowledge',
            bases=[kb, read_only],
            agent_config={'editable_knowledge_base_uuids': grants},
        )
        assert expected in answer
        if not grants:
            assert 'edit' not in tools[0]['parameters']['properties']['action']['enum']
        if grants:
            assert {row['kb_uuid']: row['editable'] for row in json.loads(results[0])} == {kb: True, read_only: False}
            assert f'Editable bases: {kb}' in tools[0]['description']
            properties = tools[0]['parameters']['properties']
            assert set(properties['kb_uuid']['enum']) == {kb, read_only}
            assert {'files', 'read', 'create', 'edit'} <= set(properties['action']['enum'])

    latest = api(client.get(f'/api/v1/{base}/files/{file["file_id"]}/document'))
    assert latest['version'] == 3 and latest['markdown'] == updated['markdown'].replace(current, revised)
    assert revised in json.dumps(post(base + '/retrieve', query=revised)['results'])
    assert not post(base + '/retrieve', query=current)['results']
