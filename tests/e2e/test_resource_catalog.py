"""Resolve saved model and plugin metadata through an isolated Core and SDK."""

import pytest

from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.runner_runtime import create_boundary_pipeline, init_and_auth

pytestmark = pytest.mark.e2e


def test_model_details_and_default_follow_the_selected_provider(runner_client, mock_llm):
    """Check saved settings without submitting inference jobs to the test provider."""
    client = runner_client
    token = init_and_auth(client)
    client.headers['Authorization'] = f'Bearer {token}'
    base = '/api/v1/provider'
    requester = 'new-api-chat-completions'
    info = api(client.get(f'{base}/requesters/{requester}'))['requester']
    assert info['name'] == requester
    assert {'llm', 'text-embedding', 'rerank', 'asr', 'tts'} <= set(info['spec']['support_type'])

    backend = mock_llm()
    provider = api(
        client.post(
            f'{base}/providers',
            json={
                'name': 'Catalog gateway',
                'requester': requester,
                'base_url': backend.base_url,
                'api_keys': ['fixture'],
            },
        )
    )['uuid']
    ids = {}
    for kind in ('llm', 'embedding', 'rerank', 'asr', 'tts'):
        path = f'{base}/models/{kind}'
        name = f'catalog-{kind}'
        model_id = api(client.post(path, json={'name': name, 'provider_uuid': provider}))['uuid']
        ids[kind] = model_id
        saved = api(client.get(f'{path}/{model_id}'))['model']
        assert (saved['uuid'], saved['name'], saved['provider_uuid']) == (model_id, name, provider)
        assert saved['provider']['uuid'] == provider
        assert saved['provider']['requester'] == requester
        assert saved['provider']['base_url'] == backend.base_url

    # This disposable owner has no Space account or remote recommendation.
    starred = f'{base}/models/llm/_/starred'
    default = f'{base}/models/llm/_/default'
    assert api(client.get(default))['uuid'] is None
    api(client.put(starred, json={'uuid': ids['llm']}))
    assert api(client.get(default)) == {'uuid': ids['llm']}
    api(client.put(starred, json={'uuid': None}))
    assert api(client.get(default))['uuid'] is None
    assert backend.records() == []


def test_installed_tool_detail_matches_pipeline_catalog(qa_runner):
    client, token = qa_runner
    client.headers['Authorization'] = f'Bearer {token}'
    pipeline = create_boundary_pipeline(client, token)
    query = {'pipeline_uuid': pipeline}
    catalog = api(client.get('/api/v1/tools', params=query))['tools']
    (entry,) = [tool for tool in catalog if tool['name'].endswith('qa_boundary_tool')]
    detail = api(client.get(f'/api/v1/tools/{entry["name"]}', params=query))['tool']
    assert detail == entry
    assert (detail['source'], detail['source_id']) == ('plugin', 'e2e/agent-runner-qa')
    assert detail['description'] == 'QA boundary tool'
    assert detail['parameters'] == {}


def test_commands_match_the_installed_qa_plugin(qa_runner):
    client, token = qa_runner
    client.headers['Authorization'] = f'Bearer {token}'
    commands = api(client.get('/api/v1/plugins/commands'))['commands']
    installed = [cmd['manifest']['metadata']['name'] for cmd in commands if cmd['owner'] == 'e2e/agent-runner-qa']
    assert installed.count('qa_boundary_command') == 1
    assert installed.count('whoami') == 1


def test_installed_asset_matches_the_packaged_file(qa_runner, runner_e2e_tmpdir):
    client, _ = qa_runner
    assets = '/api/v1/plugins/e2e/agent-runner-qa/assets/'
    icon = client.get(assets + 'icon.svg')
    assert icon.status_code == 200
    assert icon.headers['content-type'].split(';')[0] == 'image/svg+xml'
    assert icon.content == (runner_e2e_tmpdir / 'agent-runner-qa-package/assets/icon.svg').read_bytes()
    missing = client.get(assets + 'no-such-icon.svg')
    assert missing.status_code == 404
