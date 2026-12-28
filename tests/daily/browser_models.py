"""Run installed LocalAgent conversations through a loopback OpenAI provider."""

from contextlib import contextmanager

from tests.daily.browser_support import add_chat_model, add_provider, install_local_agent
from tests.e2e.test_external_runners_protocol_e2e import api


def _pipeline(client, runner, model, name):
    pipeline = api(client.post('/api/v1/pipelines', json={'name': name, 'description': ''}))['uuid']
    path = f'/api/v1/pipelines/{pipeline}'
    config = api(client.get(path))['pipeline']['config']
    config['ai']['runner'] = {'id': runner, 'expire-time': 0}
    config['ai']['runner_config'] = {
        runner: {'model': {'primary': model}, 'box-enabled': False, 'enable-all-tools': False, 'tools': []}
    }
    api(client.put(path, json={'config': config}))
    return pipeline


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    runner = install_local_agent(client, token, tmp_path)
    backend = mock_llm(
        {
            'browser-dialog': {'steps': [{'content': 'Accepted'}]},
            'browser-retry': {'steps': [{'content': 'Recovered'}], 'status': 503, 'recover_after': 1},
        }
    )
    provider = add_provider(client, backend, 'Debug chat provider')
    dialog = add_chat_model(client, provider, 'browser-dialog')
    retry = add_chat_model(
        client,
        provider,
        'browser-retry',
        extra_args={'request_policy': {'retries': 1}, 'extra_body': {'mock_scope': 'browser-retry'}},
    )
    yield {
        'LANGBOT_DIALOG_PIPELINE': _pipeline(client, runner, dialog, 'LocalAgent conversations'),
        'LANGBOT_RETRY_PIPELINE': _pipeline(client, runner, retry, 'Transient model failure'),
    }

    # Browser output cannot distinguish a provider retry from a second user submission.
    tokens = ('aa01', 'aa02', 'bb01', 'bb02', 'cc01', 'cc02', 'ee01', 'ee02', 'ff01', 'ff02', 'ab01', 'ab02')
    records = backend.records(expected=len(tokens) + 2)
    assert all(r['path'] == '/v1/chat/completions' and r['response_complete'] for r in records)
    retries = [r for r in records if r['request']['model'] == 'browser-retry']
    assert [(r['attempt'], r['status']) for r in retries] == [(1, 503), (2, 200)]
    assert retries[0]['request']['messages'] == retries[1]['request']['messages']
    turns = [r for r in records if r['request']['model'] == 'browser-dialog']
    assert len(turns) + len(retries) == len(records)
    assert all(r['status'] == 200 for r in turns)
    # Each successful browser turn carries a distinct token, including concurrent turns.
    assert sorted(r['response']['content'] for r in turns) == sorted(f'Accepted GROUP_ACK={t}' for t in tokens)
