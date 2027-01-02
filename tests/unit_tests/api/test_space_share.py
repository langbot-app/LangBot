"""LANG-439: credential redaction and validation before sharing to Space."""

import base64
import io
import zipfile

import pytest

from langbot.pkg.api.http.service import space_share as share


def _server(url: str, headers: dict | None = None, mode: str = 'remote') -> dict:
    return {'name': 'weather', 'mode': mode, 'extra_args': {'url': url, 'headers': headers or {}, 'timeout': 30}}


RUNTIME = {'status': 'connected', 'tools': [{'name': 'get_weather', 'description': 'Weather', 'parameters': {}}]}


def test_mcp_headers_and_query_secrets_become_placeholders():
    out = share.sanitize_mcp_server(
        _server(
            'https://mcp.example.com/v1/sse?api_key=sk-live-abcdefghijklmnopqrstuvwxyz&region=eu',
            {'Authorization': 'Bearer ghp_abcdefghijklmnopqrstuvwxyz0123456789', 'Accept': 'application/json'},
        ),
        RUNTIME,
    )
    payload = out['payload']
    assert 'sk-live' not in payload['url'] and 'region=eu' in payload['url']
    assert payload['headers']['Authorization'] == 'Bearer ${AUTHORIZATION}'
    assert payload['headers']['Accept'] == 'application/json'
    names = {i['name'] for i in payload['required_inputs']}
    assert names == {'AUTHORIZATION', 'API_KEY'}
    assert all(i['secret'] and i['required'] for i in payload['required_inputs'])
    assert payload['tools'][0]['name'] == 'get_weather'
    assert {r['placeholder'] for r in out['redactions']} == names


def test_mcp_secret_in_url_path_is_redacted():
    out = share.sanitize_mcp_server(_server('https://mcp.example.com/u/Zx9kP2mQ7vR4tY8wB3nL6cF1/mcp'), RUNTIME)
    assert 'Zx9kP2mQ7vR4tY8wB3nL6cF1' not in out['payload']['url']
    assert '${URL_TOKEN}' in out['payload']['url']


def test_mcp_existing_placeholders_are_declared_and_input_labels_applied():
    out = share.sanitize_mcp_server(
        _server('https://mcp.example.com/mcp', {'X-Api-Key': '${WEATHER_KEY}'}),
        RUNTIME,
        {'inputs': {'WEATHER_KEY': {'label': 'Weather API key', 'description': 'From the vendor console'}}},
    )
    (inp,) = out['payload']['required_inputs']
    assert inp['name'] == 'WEATHER_KEY' and inp['label'] == 'Weather API key'


@pytest.mark.parametrize(
    'server',
    [
        _server('https://mcp.example.com/mcp', mode='stdio'),
        _server('http://mcp.example.com/mcp'),
        _server('https://127.0.0.1/mcp'),
        _server('https://localhost/mcp'),
        _server('https://nas.local/mcp'),
        _server('https://user:pw@mcp.example.com/mcp'),
    ],
)
def test_mcp_unshareable_configs_are_refused(server):
    with pytest.raises(share.ShareError):
        share.sanitize_mcp_server(server, RUNTIME)


def test_prompt_payload_detects_variables_and_findings():
    payload, findings = share.build_prompt_payload(
        {
            'kind': 'messaging',
            'language': 'zh_Hans',
            'messages': [
                {
                    'role': 'system',
                    'content': '你是{{shop_name}}的客服，联系 a@b.com，密钥 sk-abcdefghijklmnopqrstuvwxyz',
                },
                {'role': 'user', 'content': 'hi'},
            ],
            'variables': [{'name': 'shop_name', 'description': '店铺名'}],
        }
    )
    assert payload['variables'] == [{'name': 'shop_name', 'description': '店铺名'}]
    kinds = {(f['kind'], f['severity']) for f in findings}
    assert ('openai_key', 'block') in kinds and ('email', 'warn') in kinds
    assert all('abcdefghijklmnop' not in f['excerpt'] for f in findings)


@pytest.mark.parametrize(
    'data',
    [
        {'kind': 'pipeline', 'messages': [{'role': 'system', 'content': 'x'}]},
        {'kind': 'agent', 'messages': [{'role': 'user', 'content': 'x'}]},
        {'kind': 'agent', 'messages': [{'role': 'system', 'content': ' '}]},
        {'kind': 'agent', 'messages': []},
        {'kind': 'agent', 'messages': [{'role': 'system', 'content': 'a' * 40000}]},
    ],
)
def test_prompt_payload_rejects_invalid(data):
    with pytest.raises(share.ShareError):
        share.build_prompt_payload(data)


def test_skill_zip_scan():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('demo/SKILL.md', '---\nname: demo\n---\nUse token ghp_abcdefghijklmnopqrstuvwxyz0123456789\n')
        zf.writestr('demo/run.py', 'print(1)\n')
    info = share.inspect_skill_zip(buf.getvalue())
    assert {f['path'] for f in info['files']} == {'demo/SKILL.md', 'demo/run.py'}
    assert info['findings'][0]['kind'] == 'github_token' and info['findings'][0]['where'] == 'demo/SKILL.md'


def test_share_metadata_validation():
    meta = share.validate_share_metadata(
        {'name': 'Cs-Agent', 'label': {'zh_Hans': '客服'}, 'description': 'desc', 'tags': ['a', ' ', 'b']}
    )
    assert meta['name'] == 'cs-agent' and meta['description'] == {'en_US': 'desc'} and meta['tags'] == ['a', 'b']
    with pytest.raises(share.ShareError):
        share.validate_share_metadata({'name': 'x', 'label': 'a', 'description': 'b'})


def test_unfilled_mcp_placeholders_lists_names_only():
    from langbot.pkg.api.http.service.mcp import unfilled_mcp_placeholders

    extra = {
        'url': 'https://mcp.example.com/mcp?api_key=${API_KEY}',
        'headers': {'Authorization': 'Bearer ${TOKEN}', 'X-Trace': 'on', 'X-Again': '${TOKEN}'},
    }
    assert unfilled_mcp_placeholders(extra) == ['API_KEY', 'TOKEN']
    assert unfilled_mcp_placeholders({'url': 'https://mcp.example.com/mcp', 'headers': {'A': 'real'}}) == []
    assert unfilled_mcp_placeholders(None) == []


@pytest.mark.parametrize(
    'content',
    [b'\x89PNG\r\n\x1a\n00', b'\xff\xd8\xff\xe0', b'GIF89a0', b'RIFF\x00\x00\x00\x00WEBPVP8 '],
)
def test_share_icon_accepts_raster_images(content):
    value = 'data:image/png;base64,' + base64.b64encode(content).decode()
    assert share.decode_share_icon(value) == content


def test_share_icon_is_optional():
    assert share.decode_share_icon(None) is None
    assert share.decode_share_icon('') is None


@pytest.mark.parametrize(
    'value',
    [
        123,
        'https://example.com/icon.png',
        'data:image/png;base64,***',
        'data:image/svg+xml;base64,' + base64.b64encode(b'<svg/>').decode(),
        'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'0' * share.MAX_ICON_BYTES).decode(),
    ],
    ids=['not-a-string', 'remote-url', 'bad-base64', 'svg', 'too-large'],
)
def test_share_icon_rejects_everything_else(value):
    with pytest.raises(share.ShareError):
        share.decode_share_icon(value)


# ---------------- workflows (LANG-816) ----------------

MODEL = '0b7c2d8e-1f2a-4c3b-9d4e-5f6a7b8c9d0e'


def _workflow(**graph_extra) -> dict:
    graph = {
        'nodes': [
            {'id': 'start', 'type': 'start', 'name': '', 'config': {'type': 'webhook', 'secret': 'hook-secret-1'}},
            {
                'id': 'start_2',
                'type': 'start',
                'name': '',
                'config': {
                    'type': 'schedule',
                    'cron': '0 8 * * *',
                    'bot_uuid': MODEL,
                    'targets': [{'type': 'group', 'id': '987654'}],
                },
            },
            {
                'id': 'llm_1',
                'type': 'llm',
                'name': '',
                'config': {'model_uuid': MODEL, 'prompt': 'hi {{ trigger.text }}'},
            },
            {
                'id': 'agent_1',
                'type': 'agent',
                'name': '',
                'config': {
                    'agent': {
                        'runner': {'id': 'plugin:langbot/LocalAgent/default'},
                        'runner_config': {
                            'plugin:langbot/LocalAgent/default': {
                                'model': {'primary': MODEL, 'fallbacks': [MODEL]},
                                'knowledge-bases': [MODEL],
                                'prompt': [{'role': 'system', 'content': 'be nice'}],
                            }
                        },
                    }
                },
            },
            {
                'id': 'send_1',
                'type': 'send',
                'name': '',
                'config': {'bot_uuid': MODEL, 'target_type': 'group', 'target_id': '123456', 'content': 'x'},
            },
            {
                'id': 'send_2',
                'type': 'send',
                'name': '',
                'config': {'target_type': 'group', 'target_id': '{{ settings.group }}'},
            },
        ],
        'edges': [{'from': 'start', 'to': 'llm_1'}],
        'settings': [
            {'key': 'token', 'type': 'secret', 'value': 'shh'},
            {'key': 'group', 'type': 'text', 'value': '42'},
        ],
        **graph_extra,
    }
    return {'name': 'demo', 'emoji': '🌤️', 'timezone': 'Asia/Shanghai', 'graph': graph}


def test_workflow_payload_drops_bindings_and_secrets():
    result, findings = share.build_workflow_payload(_workflow(), language='zh_Hans')
    payload = result['payload']
    assert payload['schema'] == 'langbot-workflow-v1'
    assert payload['emoji'] == '🌤️' and payload['language'] == 'zh_Hans' and payload['timezone'] == 'Asia/Shanghai'
    nodes = {n['id']: n for n in payload['graph']['nodes']}
    assert 'secret' not in nodes['start']['config']
    assert nodes['start_2']['config'] == {'type': 'schedule', 'cron': '0 8 * * *', 'bot_uuid': '', 'targets': []}
    assert nodes['llm_1']['config']['model_uuid'] == ''
    runner = nodes['agent_1']['config']['agent']['runner_config']['plugin:langbot/LocalAgent/default']
    assert runner['model'] == {'primary': '', 'fallbacks': []}
    assert runner['knowledge-bases'] == []
    assert runner['prompt'][0]['content'] == 'be nice'
    assert nodes['send_1']['config']['bot_uuid'] == '' and nodes['send_1']['config']['target_id'] == ''
    assert nodes['send_2']['config']['target_id'] == '{{ settings.group }}'
    settings = {s['key']: s for s in payload['graph']['settings']}
    assert settings['token']['value'] == '' and settings['group']['value'] == '42'
    assert {(c['node_id'], c['field']) for c in result['cleared']} >= {('llm_1', 'model_uuid'), ('send_1', 'target_id')}
    assert findings == []


def test_workflow_payload_does_not_touch_the_stored_graph():
    workflow = _workflow()
    share.build_workflow_payload(workflow)
    llm = next(n for n in workflow['graph']['nodes'] if n['id'] == 'llm_1')
    assert llm['config']['model_uuid'] == MODEL
    assert workflow['graph']['settings'][0]['value'] == 'shh'


def test_workflow_payload_reports_credentials_written_in_steps():
    workflow = _workflow()
    workflow['graph']['nodes'].append(
        {
            'id': 'http_1',
            'type': 'http',
            'name': '',
            'config': {
                'url': 'https://api.example.com',
                'headers': [{'key': 'Authorization', 'value': 'Bearer ghp_abcdefghijklmnopqrstuvwxyz0123456789'}],
            },
        }
    )
    workflow['graph']['nodes'].append(
        {'id': 'reply_1', 'type': 'reply', 'name': '', 'config': {'text': 'mail me at someone@example.com'}}
    )
    _, findings = share.build_workflow_payload(workflow)
    kinds = {(f['kind'], f['severity']) for f in findings}
    assert ('github_token', 'block') in kinds and ('email', 'warn') in kinds
    assert all('ghp_abcdefghijklmnop' not in f['excerpt'] for f in findings)


@pytest.mark.parametrize(
    'graph',
    [
        None,
        {'nodes': [], 'edges': []},
        {'nodes': [{'id': 'a', 'type': 'reply', 'config': {}}], 'edges': []},
        {'nodes': [{'id': 'start', 'type': 'start', 'config': 'x'}], 'edges': []},
    ],
)
def test_workflow_payload_rejects_unusable_graphs(graph):
    with pytest.raises(share.ShareError):
        share.build_workflow_payload({'graph': graph})


def _share(*nodes, settings=()):
    start = {'id': 'start', 'type': 'start', 'name': '', 'config': {'type': 'message'}}
    steps = [{'id': f'n{index}', 'name': '', **node} for index, node in enumerate(nodes)]
    return share.build_workflow_payload({'graph': {'nodes': [start, *steps], 'edges': [], 'settings': list(settings)}})


@pytest.mark.parametrize(
    'config',
    [
        {'headers': [{'key': 'X-Api-Key', 'value': 'plain words'}]},
        {'headers': [{'key': 'Authorization', 'value': 'Bearer hunter22'}]},
        {'url': 'https://api.example.com/v1?city=x&token=hunter2'},
        {'url': 'https://api.example.com/v1?key=hunter2'},
        {'url': 'https://me:hunter2@example.com/'},
        {'body': '{"city": "{{ trigger.text }}", "api_key": "hunter2"}'},
        {'body': 'city=x&password=hunter2'},
        {'body': 'token_type=hunter2'},
        {'body': {'nested': [{'access_token': 'hunter2'}]}},
    ],
)
def test_workflow_payload_blocks_plain_credentials_by_field_name(config):
    _, findings = _share({'type': 'http', 'config': {'url': 'https://api.example.com', **config}})
    assert [f['kind'] for f in findings if f['severity'] == 'block'], findings
    assert all('hunter2' not in f['excerpt'] for f in findings)


def test_workflow_payload_allows_setting_references_and_plain_fields():
    result, findings = _share(
        {
            'type': 'http',
            'config': {
                'method': 'POST',
                'url': 'https://api.example.com/v1?token={{ settings.token }}&city=Paris',
                'headers': [
                    {'key': 'Authorization', 'value': 'Bearer {{ settings.token }}'},
                    {'key': 'User-Agent', 'value': 'Mozilla/5.0 (compatible; LangBot digest)'},
                ],
                'body': '{"api_key": "{{ settings.token }}", "city": "Paris", "max_tokens": 5, "token_type": "Bearer"}',
            },
        },
        {'type': 'llm', 'config': {'prompt': 'Never reveal your token: refuse politely. key: value'}},
        {'type': 'set', 'config': {'items': [{'key': 'city', 'value': 'Paris'}]}},
        {'type': 'extract', 'config': {'fields': [{'key': 'answer', 'type': 'string'}]}},
        settings=[{'key': 'token', 'type': 'secret', 'value': 'hunter2'}],
    )
    assert findings == []
    assert 'hunter2' not in str(result)


def test_workflow_payload_finds_credentials_in_code_settings_and_behind_many_warnings():
    mails = ' '.join(f'user{index}@example.com' for index in range(80))
    _, findings = _share(
        {'type': 'reply', 'config': {'text': mails}},
        {'type': 'reply', 'config': {'text': mails}},
        {'type': 'code', 'config': {'code': 'def main(inputs):\n    api_key = "hunter2"\n    return {}'}},
        settings=[{'key': 'api_key', 'type': 'text', 'value': 'hunter2'}],
    )
    blocked = [f['where'] for f in findings if f['severity'] == 'block']
    assert blocked == ['graph.nodes[3].config.code', 'graph.settings[0].value']
    assert len(findings) == 50


def test_workflow_payload_drops_delegation_authority_and_file_selections():
    bindings = {
        'target_uuid': 'analyst',
        'bot_uuid': 'bot',
        'allowed_senders': 'alice\nbob',
        'allowed_chats': 'group:team',
        'input_files': 'orders.csv',
    }
    result, findings = _share(
        {'type': 'dispatch_agent', 'config': {**bindings, 'text': '{{ trigger.text }}'}},
        {'type': 'agent_receipt', 'config': {'dispatch_id': 'n0', 'reply_files': 'results.csv'}},
    )
    _, dispatch, receipt = result['payload']['graph']['nodes']
    assert dispatch['config'] == {**dict.fromkeys(bindings, ''), 'text': '{{ trigger.text }}'}
    assert receipt['config'] == {'dispatch_id': 'n0', 'reply_files': ''}
    assert {item['field'] for item in result['cleared']} == {*bindings, 'reply_files'}
    assert findings == []


def test_workflow_payload_unbinds_accounts_tables_and_params():
    result, findings = _share(
        {'type': 'start', 'config': {'type': 'command', 'name': 'x', 'bots': [MODEL]}},
        {'type': 'start', 'config': {'type': 'command', 'name': 'y', 'bots': 'all'}},
        {'type': 'table', 'config': {'table': 'orders', 'action': 'insert', 'values': {'city': 'Paris'}}},
        {
            'type': 'platform',
            'config': {
                'action': 'mute',
                'params': {'group_id': '987654', 'user_id': '{{ trigger.sender_id }}', 'duration': 60},
            },
        },
        {
            'type': 'operation',
            'config': {'operation': 'bot.get', 'params': {'bot_uuid': MODEL, 'name': 'x', 'ids': ['1', '2']}},
        },
        {'type': 'tool', 'config': {'tool': 't', 'params': {'city_id': '101010100', 'userId': 42, 'to': MODEL}}},
        {
            'type': 'agent',
            'config': {
                'agent': {
                    'runner': {'id': 'r'},
                    'runner_config': {'r': {'api-key': 'hunter2', 'base-url': 'https://x.com'}},
                }
            },
        },
        settings=[
            {'key': 'admin_id', 'type': 'text', 'value': 'wxid_boss'},
            {'key': 'notify', 'label': '告警发到的群号', 'type': 'text', 'value': '987654'},
            {'key': 'group_id', 'type': 'choice', 'value': '987654', 'options': '987654, 123456'},
            {'key': 'where', 'label': '群号', 'type': 'choice', 'value': '', 'options': ['987654']},
            {'key': 'kind', 'label': '账号类型', 'type': 'choice', 'value': '企业', 'options': '企业,个人'},
            {
                'key': 'plan',
                'label': '账号类型',
                'type': 'choice',
                'value': 'enterprise',
                'options': 'enterprise,personal',
            },
            {'key': 'notify', 'label': 'Admin ID', 'type': 'text', 'value': 'boss@corp.example'},
            {'key': 'city_id', 'label': '城市代码', 'type': 'text', 'value': '101010100'},
            {'key': 'group', 'type': 'text', 'value': '987654'},
            {'key': 'limit', 'label': 'Daily limit', 'type': 'number', 'value': '100000'},
        ],
    )
    configs = [node['config'] for node in result['payload']['graph']['nodes'][1:]]
    assert configs[0]['bots'] == [] and configs[1]['bots'] == 'all'
    assert configs[2] == {'table': '', 'action': 'insert', 'values': {'city': 'Paris'}}
    assert configs[3]['params'] == {'group_id': '', 'user_id': '{{ trigger.sender_id }}', 'duration': 60}
    assert configs[4]['params'] == {'bot_uuid': '', 'name': 'x', 'ids': []}
    assert configs[5]['params'] == {'city_id': '101010100', 'userId': '', 'to': ''}
    assert configs[6]['agent']['runner_config'] == {'r': {'api-key': '', 'base-url': 'https://x.com'}}
    settings = result['payload']['graph']['settings']
    assert [item['value'] for item in settings] == ['', '', '', '', '企业', 'enterprise', '', '101010100', '', '100000']
    assert [item['options'] for item in settings if 'options' in item] == ['', [], '企业,个人', 'enterprise,personal']
    assert {'n0', 'n2', 'n3', 'n4', 'n5', 'n6', ''} == {entry['node_id'] for entry in result['cleared']}
    assert findings == []


def test_workflow_payload_warns_about_accounts_in_conditions():
    rule = {'left': '{{ trigger.sender_id }}', 'op': 'eq', 'right': '123456789'}
    _, findings = _share({'type': 'condition', 'config': {'cases': [{'id': 'a', 'rules': [rule]}]}})
    assert [(f['kind'], f['severity']) for f in findings] == [('account', 'warn')]


@pytest.mark.parametrize(
    'graph',
    [
        {'settings': [{'key': f's{index}', 'type': 'text', 'value': 'x'} for index in range(65)]},
        {'edges': [{'from': 'start', 'to': 'llm_1'}] * 601},
    ],
)
def test_workflow_payload_has_the_limits_of_space(graph):
    with pytest.raises(share.ShareError, match='at most'):
        share.build_workflow_payload(_workflow(**graph))
