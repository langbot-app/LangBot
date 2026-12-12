import json
import time

import pytest

from tests.e2e.utils import runner_runtime as runtime
from tests.e2e.utils.http_bot import send_bot_text
from tests.e2e.utils.local_agent import LOCAL_RUNNER_ID, package_local_agent_plugin


@pytest.fixture
def local_agent_api(runner_client, runner_e2e_tmpdir):
    token = runtime.init_and_auth(runner_client)
    package = package_local_agent_plugin(runner_e2e_tmpdir)
    runtime.install_plugin(runner_client, token, package, LOCAL_RUNNER_ID)
    assert LOCAL_RUNNER_ID in runtime.wait_for_runner(runner_client, token, runner_id=LOCAL_RUNNER_ID)
    headers = {'Authorization': f'Bearer {token}'}

    def api(method, path, **kwargs):
        response = runner_client.request(method, '/api/v1/' + path, headers=headers, **kwargs)
        assert response.is_success, response.text
        result = response.json()
        assert result['code'] == 0, result
        return result['data']

    return api


@pytest.mark.e2e
def test_local_agent_without_model(runner_client, local_agent_api):
    api = local_agent_api
    agent = api(
        'POST',
        'agents',
        json={
            'name': 'No model',
            'kind': 'agent',
            'supported_event_patterns': ['message.*'],
            'config': {'runner': {'id': LOCAL_RUNNER_ID}, 'runner_config': {LOCAL_RUNNER_ID: {}}},
        },
    )['uuid']
    bot = api(
        'POST',
        'platform/bots',
        json={
            'name': 'No model',
            'adapter': 'http_bot',
            'enable': True,
            'adapter_config': {'inbound_secret': 'qa-sign', 'signature_required': True},
            'event_bindings': [{'event_pattern': 'message.received', 'target_type': 'agent', 'target_uuid': agent}],
            'message_policy': {'trigger': {'group-respond-rules': {'enabled': False}}},
        },
    )['uuid']
    for index, kind in enumerate(('person', 'group'), start=1):
        send_bot_text(runner_client, bot, 'missing model', session_id=kind, session_type=kind, sync=False)
        deadline = time.monotonic() + 30
        while True:
            runs = api('GET', f'agents/{agent}/runs')['items']
            if len(runs) == index and all(run['status'] == 'failed' for run in runs):
                break
            assert time.monotonic() < deadline, [(run['status'], run.get('status_reason')) for run in runs]
            time.sleep(0.2)
        for run in runs:
            events = api('GET', f'agents/{agent}/runs/{run["run_id"]}/events')['items']
            assert any(
                event['type'] == 'run.failed' and 'runner.no_model' in json.dumps(event['data']) for event in events
            ), [(event['type'], event['data']) for event in events if event['type'] == 'run.failed']


@pytest.mark.e2e
def test_session_model_and_retry(runner_client, local_agent_api, mock_llm):
    api = local_agent_api
    backend = mock_llm({name: {'steps': [{'content': 'hello world'}]} for name in ('mock-a', 'mock-b')})
    api('PUT', 'workspaces/current/language', json={'language': 'zh_Hans'})
    provider = api(
        'POST',
        'provider/providers',
        json={
            'name': 'QA',
            'requester': 'openai-chat-completions',
            'base_url': backend.base_url,
            'api_keys': ['fake-key'],
        },
    )['uuid']
    primary, _ = [
        api('POST', 'provider/models/llm', json={'name': name, 'provider_uuid': provider, 'abilities': []})['uuid']
        for name in ('mock-a', 'mock-b')
    ]
    pipeline = api('POST', 'pipelines', json={'name': 'LocalAgent QA'})['uuid']
    config = api('GET', f'pipelines/{pipeline}')['pipeline']['config']
    config['ai'].update(
        runner={'id': LOCAL_RUNNER_ID}, runner_config={LOCAL_RUNNER_ID: {'model': {'primary': primary}}}
    )
    api('PUT', f'pipelines/{pipeline}', json={'config': config})
    bot = api(
        'POST',
        'platform/bots',
        json={
            'name': 'QA',
            'enable': True,
            'adapter': 'http_bot',
            'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-signer', 'callback_timeout': 10},
            'command_settings': {'builtin': {'model': {'enabled': True}}},
            'event_bindings': [
                {'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': pipeline}
            ],
        },
    )['uuid']

    api('POST', f'platform/bots/{bot}/admins', json={'launcher_type': 'person', 'launcher_id': 'admin'})

    def send(text, sender='admin'):
        reply = send_bot_text(runner_client, bot, text, session_id=sender, secret='qa-signer')
        return ''.join(part['text'] for part in reply['message'] if part.get('type') == 'Plain')

    def chat(text, model, sender='admin'):
        count = len(backend.records())
        assert 'hello world' in send(text, sender)
        assert backend.records(expected=count + 1)[-1]['request']['model'] == model

    chat('first turn', 'mock-a')
    assert send('/model mock-b') == '已切换为 mock-b（仅当前会话）'
    chat('second turn', 'mock-b')
    count = len(backend.records())
    assert '正在重新生成' in send('/retry')
    records = backend.records(expected=count + 1, timeout=20)
    assert len(records) == count + 1
    body = records[-1]['request']
    assert body['model'] == 'mock-b'
    assert 'second turn' in str([msg for msg in body['messages'] if msg['role'] == 'user'][-1]['content'])
    chat('other session', 'mock-a', 'other')
    assert '已开始新会话' in send('/new')
    chat('after reset', 'mock-a')
