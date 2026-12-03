"""LANG-439: credential redaction and validation before sharing to Space."""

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
