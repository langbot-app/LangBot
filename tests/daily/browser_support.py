"""Disposable desktop session and loopback model setup for installed browser tests."""

from contextlib import contextmanager
import secrets

from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.local_agent import LOCAL_RUNNER_ID, package_local_agent_plugin
from tests.e2e.utils.runner_runtime import install_plugin, wait_for_runner


@contextmanager
def prepare_console(client, token, pipeline_id, tmp_path, mock_llm):
    # Stand in for the desktop launcher on this test's private Core only.
    path = tmp_path / 'core' / 'data' / 'desktop-launcher.key'
    key = secrets.token_urlsafe(32)
    with path.open('x') as f:
        f.write(key)
    try:
        issued = api(client.post('/api/v1/user/launcher-session', headers={'X-LangBot-Launcher': key}))
        yield {'LANGBOT_TEST_LAUNCH_CODE': issued['code']}
    finally:
        path.unlink()


def install_local_agent(client, token, tmp_path):
    install_plugin(client, token, package_local_agent_plugin(tmp_path), LOCAL_RUNNER_ID)
    assert LOCAL_RUNNER_ID in wait_for_runner(client, token, runner_id=LOCAL_RUNNER_ID)
    return LOCAL_RUNNER_ID


def add_provider(client, backend, name):
    return api(
        client.post(
            '/api/v1/provider/providers',
            json={
                'name': name,
                'requester': 'openai-chat-completions',
                'base_url': backend.base_url,
                'api_keys': ['fixture'],
            },
        )
    )['uuid']


def create_chat_pipeline(client, runner, model, name):
    pipeline = api(client.post('/api/v1/pipelines', json={'name': name, 'description': ''}))['uuid']
    path = f'/api/v1/pipelines/{pipeline}'
    config = api(client.get(path))['pipeline']['config']
    config['ai']['runner'] = {'id': runner, 'expire-time': 0}
    config['ai']['runner_config'] = {
        runner: {'model': {'primary': model}, 'box-enabled': False, 'enable-all-tools': False, 'tools': []}
    }
    api(client.put(path, json={'config': config}))
    return pipeline


def add_chat_model(client, provider, name, *, extra_args=None):
    return api(
        client.post(
            '/api/v1/provider/models/llm',
            json={'name': name, 'provider_uuid': provider, 'abilities': [], 'extra_args': extra_args or {}},
        )
    )['uuid']
