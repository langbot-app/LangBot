"""Signed support requests through LocalAgent and LangRAG with a scripted HTTP model."""

import hashlib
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
    with pytest.MonkeyPatch.context() as env:
        env.setenv('LITELLM_LOCAL_MODEL_COST_MAP', 'True')
        yield runner_e2e_config_path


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
    return [{'name': 'knowledge', 'arguments': {'action': action, **arguments}}]


@pytest.mark.daily_journey
@pytest.mark.contract('knowledge_lookup_modes')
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
            'once': {
                'steps': [
                    {'forbid_prompt': [current], 'tool_calls': lookup('search', query_text='青枫耳机换货')},
                    {'expect_tool_output': current, 'content': 'ONE_SEARCH'},
                ]
            },
            'no-lookup': {'steps': [{'forbid_prompt': [old, current, other], 'content': 'NO_LOOKUP'}]},
            'disabled': {'steps': [{'forbid_prompt': [old, current, other], 'content': 'DISABLED'}]},
            'agent-support': {
                'steps': [
                    {'forbid_prompt': [old, current, other], 'tool_calls': _call('list')},
                    {'expect_tool_output': kb, 'tool_calls': _call('search', query_text=old, **query)},
                    {
                        'expect_tool_output': 'failed_kb_ids',
                        'tool_calls': _call('search', query_text='青枫耳机换货', **query),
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

    def retrievals():
        snapshot = post(f'plugins/{engine}/page-api', page_id='observability', endpoint='/snapshot', method='GET')
        return [event['knowledge_base_id_hash'] for event in snapshot['recent']['retrieval']]

    def ask(name, question, *, supports_tools=True, enable_tools=True, bases=None, agent_config=None):
        abilities = ['func_call'] if supports_tools else []
        model = post('provider/models/llm', name=name, provider_uuid=provider, abilities=abilities)['uuid']
        config = {
            'model': {'primary': model},
            'knowledge-bases': bases or [kb],
            'knowledge-auto-retrieve': name not in ('agent-support', 'once', 'no-lookup', 'disabled', 'subset'),
            'retrieval-top-k': 1,
            'box-enabled': False,
            'enable-all-tools': enable_tools,
            'tools': [],
        }
        # Exercise both Chat and standalone Agent defaults with the setting absent.
        if name in ('disabled', 'tool-disabled', 'text-only-model', 'auto-support'):
            config['knowledge-tool-enabled'] = False
        bot = create_route(client, name, LOCAL_RUNNER_ID, config, agent_config=agent_config)
        before = retrievals()
        data = send_bot_text(client, bot, question, session_id=name, secret='fixture-signature')
        if bases is None:
            after = retrievals()
            count = {'no-lookup': 0, 'disabled': 0, 'local-tools': 2, 'agent-support': 2}.get(name, 1)
            assert after == [hashlib.sha256(kb.encode()).hexdigest()[:16]] * count + before, name
            print(name, 'retrievals', after[:count])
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
    assert 'NO_LOOKUP' in ask('no-lookup', question, supports_tools=False)
    assert 'ONE_SEARCH' in ask('once', question, agent_config={})
    assert 'DISABLED' in ask('disabled', question)
    assert current in ask('text-only-model', question, supports_tools=False)
    assert current in ask('tool-disabled', question, enable_tools=False)
    assert current in ask('agent-support', question, supports_tools=False)
    rows = backend.records(expected=15)
    assert len(rows) == 15 and all(row['path'] == '/v1/chat/completions' and row['status'] == 200 for row in rows)
    for row in rows:
        request = row['request']
        name = request['model']
        count = sum(t['function']['name'] == 'knowledge' for t in request.get('tools', []))
        print(
            name,
            'stream',
            request.get('stream'),
            'lookup tools',
            count,
            'roles',
            [msg['role'] for msg in request['messages']],
        )
        assert count == int(name in ('local-tools', 'agent-support', 'once', 'no-lookup'))
        assert json.dumps(request['messages']).count('Prefer the `knowledge`') == int(
            name in ('agent-support', 'once', 'no-lookup')
        )
    results = [msg['content'] for msg in rows[-1]['request']['messages'] if msg['role'] == 'tool']
    assert len(results) == 4
    assert old not in ''.join(results)
    assert json.loads(results[1]) == {'results': [], 'failed_kb_ids': []}
    (hit,) = json.loads(results[2])['results']
    assert hit['kb_id'] == kb
    assert hit['document_id'] == file['file_id']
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
        assert 'knowledge' in names
        if grants:
            assert len(tools) == 1 and tools[0]['parameters']['properties']['kb_uuid']['enum'] == grants
        else:
            assert not tools

    # Three authorized bases, but the tool may search only two of them.
    third = post('knowledge/bases', name='Private returns', knowledge_engine_plugin_id=engine)['uuid']
    for target, marker in [(read_only, 'B_ONLY'), (third, 'C_ONLY')]:
        post(f'knowledge/bases/{target}/documents', name='return.md', markdown=f'青枫耳机换货 {marker}')
    backend.scenarios['subset'] = {
        'steps': [
            {
                'forbid_prompt': ['B_ONLY', 'C_ONLY', revised],
                'tool_calls': _call('search', kb_ids=[kb, read_only], query_text='青枫耳机换货', top_k=5),
            },
            {'expect_tool_output': 'B_ONLY', 'forbid_prompt': ['C_ONLY'], 'content': 'SUBSET_OK'},
        ]
    }
    before = retrievals()
    assert 'SUBSET_OK' in ask('subset', question, bases=[kb, read_only, third], agent_config={})
    hashes = [hashlib.sha256(key.encode()).hexdigest()[:16] for key in (read_only, kb)]
    assert retrievals() == hashes + before
    print('subset retrievals', hashes)
    last = backend.records()[-1]['request']
    hits = json.loads(next(m['content'] for m in last['messages'] if m['role'] == 'tool'))['results']
    assert {hit['kb_id'] for hit in hits} == {kb, read_only}
    assert revised in str(hits)

    latest = api(client.get(f'/api/v1/{base}/files/{file["file_id"]}/document'))
    assert latest['version'] == 3 and latest['markdown'] == updated['markdown'].replace(current, revised)
    assert revised in json.dumps(post(base + '/retrieve', query=revised)['results'])
    assert not post(base + '/retrieve', query=current)['results']

    # Scheduled conversations use the same installed Runner without streaming.
    from tests.e2e.test_external_runners_protocol_e2e import callback
    from tests.e2e.test_scheduled_tasks_e2e import INTERVAL, SCHEDULES, _terminal_run
    from tests.e2e.utils.external_runner_simulators import vendor_server

    backend.scenarios['scheduled-policy'] = {
        'steps': [
            {'forbid_prompt': [revised], 'tool_calls': lookup('search', query_text='青枫耳机换货')},
            {'expect_tool_output': revised, 'content': 'SCHEDULED_POLICY_OK'},
        ]
    }
    model = post('provider/models/llm', name='scheduled-policy', provider_uuid=provider, abilities=[])['uuid']
    with vendor_server() as (url, vendor):
        bot = create_route(
            client,
            'scheduled-policy',
            LOCAL_RUNNER_ID,
            {
                'model': {'primary': model},
                'knowledge-bases': [kb],
                'knowledge-tool-enabled': True,
                'knowledge-auto-retrieve': False,
                'box-enabled': False,
            },
            url + '/callback/scheduled-policy',
        )
        action = {
            'type': 'conversation',
            'bot_uuid': bot,
            'target': {'target_type': 'person', 'target_id': f'session-{bot}'},
            'processor': {'mode': 'route'},
            'instruction': question,
            'allow_skip': False,
        }
        task = post('schedules', **INTERVAL, name='scheduled-policy', action_spec=action)['uuid']
        path = f'{SCHEDULES}/{task}'
        try:
            before = retrievals()
            run = _terminal_run(client, {}, task, api(client.post(path + '/trigger'))['uuid'])
            assert run['status'] == 'completed' and run['result_summary'] == 'SCHEDULED_POLICY_OK', run
            assert callback(vendor, 'scheduled-policy', bot, 'SCHEDULED_POLICY_OK')['stream'] is False
            assert retrievals() == [hashlib.sha256(kb.encode()).hexdigest()[:16]] + before
            requests = [r['request'] for r in backend.records() if r['request']['model'] == 'scheduled-policy']
            assert len(requests) == 2
            for request in requests:
                assert not request.get('stream')
                assert [t['function']['name'] for t in request['tools']].count('knowledge') == 1
                assert json.dumps(request['messages']).count('Prefer the `knowledge`') == 1
            print('scheduled-policy stream False requests 2 retrievals', retrievals()[:1])
        finally:
            api(client.delete(path))
