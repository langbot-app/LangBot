"""Installed Agent Team Page → private Agent Run → board, with a local HTTP model."""

from contextlib import chdir
from pathlib import Path
import time

import pytest
from langbot_plugin.utils.packaging import build_plugin_package

from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.local_agent import LOCAL_RUNNER_ID, package_local_agent_plugin
from tests.e2e.utils.runner_runtime import init_and_auth, install_plugin, wait_for_runner


@pytest.mark.e2e
def test_board_delegates_to_local_agent_without_a_schedule(runner_client, tmp_path, mock_llm):
    client = runner_client
    token = init_and_auth(client)
    client.headers['Authorization'] = f'Bearer {token}'
    install_plugin(client, token, package_local_agent_plugin(tmp_path), LOCAL_RUNNER_ID)
    assert LOCAL_RUNNER_ID in wait_for_runner(client, token, runner_id=LOCAL_RUNNER_ID)
    with chdir(Path(__file__).resolve().parents[2] / 'plugins/misc/AgentTeam'):
        content, filename = build_plugin_package('.')
    package = tmp_path / filename
    package.write_bytes(content)
    team = 'huanghuoguoguo/AgentTeam'
    install_plugin(client, token, package, team)

    def page(endpoint, **body):
        payload = {'page_id': 'board', 'endpoint': endpoint, 'method': 'GET' if endpoint == '/board' else 'POST'}
        deadline = time.monotonic() + 45
        while True:
            response = client.post(f'/api/v1/plugins/{team}/page-api', json={**payload, 'body': body})
            # Permission confirmation starts the worker asynchronously. Only retry reads.
            if endpoint != '/board' or response.status_code != 400 or response.json().get('msg') != 'Plugin not found':
                return api(response)
            assert time.monotonic() < deadline, response.text
            time.sleep(0.25)

    def create(path, **body):
        return api(client.post('/api/v1/' + path, json=body))['uuid']

    model_name = 'team-writer'
    backend = mock_llm({model_name: {'steps': [{'expect_prompt': 'EDITORIAL_3981', 'content': 'DRAFT_READY'}]}})
    provider = create(
        'provider/providers',
        name='Team',
        requester='openai-chat-completions',
        base_url=backend.base_url,
        api_keys=['test-key'],
    )
    model = create('provider/models/llm', name=model_name, provider_uuid=provider, abilities=[])
    agent = create(
        'agents',
        name='Writer',
        kind='agent',
        config={
            'runner': {'id': LOCAL_RUNNER_ID},
            'runner_config': {LOCAL_RUNNER_ID: {'model': {'primary': model}}},
            'allowed_tools': [],
        },
    )
    board = page('/card', revision=page('/board')['revision'], title='Editorial', brief='EDITORIAL_3981')
    card_id = board['cards'][0]['id']
    board = page('/dispatch', revision=board['revision'], id=card_id, agent=agent)
    (accepted,) = board['cards'][0]['attempts']
    assert accepted['agent_run'].startswith('eba_') and 'schedule' not in accepted, accepted

    # Let the installed worker collect the result without a Page sync.
    deadline = time.monotonic() + 45
    while True:
        (card,) = page('/board')['cards']
        if card['state'] in ('done', 'failed'):
            break
        assert time.monotonic() < deadline, card
        time.sleep(0.25)
    (attempt,) = card['attempts']
    assert card['state'] == 'done' and attempt['output'] == 'DRAFT_READY', attempt
    assert attempt['agent_run'] == accepted['agent_run']
    assert page('/sync')['cards'][0]['attempts'] == [attempt]

    # Leave the legacy schedule grant intact: a missing delegation grant must
    # fail the new attempt without silently sending the work via a timer.
    permissions = f'/api/v1/plugins/{team}/permissions'
    grants = api(client.get(permissions))['grants']
    grants['workspace_operations'].remove('agent.delegation.submit')
    assert 'schedule.create' in grants['workspace_operations']
    api(client.put(permissions, json={**grants, 'confirm': False}))
    board = page('/status', revision=page('/board')['revision'], id=card_id, state='todo')
    board = page('/dispatch', revision=board['revision'], id=card_id, agent=agent)
    previous, denied = board['cards'][0]['attempts']
    assert previous == attempt and denied['ref'] != attempt['ref']
    assert denied['status'] == 'failed' and denied['reason'] == 'permission_denied', denied
    assert not api(client.get('/api/v1/schedules', params={'include_archived': 'true'}))['schedules']
    assert not api(client.get(f'/api/v1/agents/{agent}/runs'))['items']
    (record,) = backend.records(expected=1)
    assert not record['request'].get('tools')
