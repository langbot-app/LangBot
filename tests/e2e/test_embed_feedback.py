"""Exercise the public widget protocol against an isolated Core and the QA runner."""

import json
import time
from uuid import uuid4

import pytest
from websockets.sync.client import connect
import yaml

from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.runner_runtime import create_boundary_pipeline, write_runner_config


@pytest.fixture(scope='module')
def runner_e2e_config_path(runner_e2e_tmpdir, runner_e2e_port, runner_runtime_ports):
    # The shared runner configuration omits the page adapter. Load it only
    # for the local widget test, alongside its WebSocket transport.
    path = write_runner_config(runner_e2e_tmpdir, runner_e2e_port, runner_runtime_ports)
    config = yaml.safe_load(path.read_text(encoding='utf-8'))
    config['system']['disabled_adapters'] = [
        name for name in config['system']['disabled_adapters'] if name != 'web_page_bot'
    ]
    path.write_text(yaml.safe_dump(config), encoding='utf-8')
    return path


def _ask_widget(base_url, path, session):
    origin = str(base_url).rstrip('/')
    address = f'{origin.replace("http://", "ws://")}{path}/ws/connect?session_type=person&session_id={session}'
    with connect(address, origin=origin, proxy=None) as peer:
        # The stock widget has no session token on an unconfigured local bot.
        peer.send(json.dumps({'type': 'authenticate', 'token': ''}))
        assert json.loads(peer.recv(timeout=10))['type'] == 'connected'
        message = [{'type': 'Plain', 'text': 'parcel'}]
        peer.send(json.dumps({'type': 'message', 'message': message, 'stream': True}))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            event = json.loads(peer.recv(timeout=max(0.1, deadline - time.monotonic())))
            assert event['type'] != 'error'
            if event['type'] == 'response' and event['data']['is_final']:
                reply = event['data']
                assert reply['role'] == 'assistant'
                assert reply['content'] == 'e2e echo: parcel'
                peer.send(json.dumps({'type': 'disconnect'}))
                return reply['id']
    pytest.fail('Widget received no final answer')


@pytest.mark.e2e
def test_widget_feedback_changes_and_withdraws_the_same_answer(qa_runner):
    client, token = qa_runner
    owner = {'Authorization': f'Bearer {token}'}
    pipeline = create_boundary_pipeline(client, token)
    bot = api(
        client.post(
            '/api/v1/platform/bots',
            headers=owner,
            json={
                'name': 'Parcel widget',
                'adapter': 'web_page_bot',
                'adapter_config': {},
                'enable': True,
                'event_bindings': [
                    {'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': pipeline}
                ],
            },
        )
    )['uuid']
    path = f'/api/v1/embed/{bot}'
    session = str(uuid4())
    message = _ask_widget(client.base_url, path, session)
    history = api(client.get(f'{path}/messages/person', params={'session_id': session}))['messages']
    assert [(row['id'], row['content']) for row in history if row['role'] == 'assistant'] == [
        (message, 'e2e echo: parcel')
    ]

    def vote(kind):
        payload = {'session_id': session, 'session_type': 'person', 'message_id': message, 'feedback_type': kind}
        return api(client.post(f'{path}/feedback', json=payload))['feedback_id']

    def records():
        return api(client.get('/api/v1/monitoring/feedback', headers=owner, params={'botId': bot}))['feedback']

    original = vote(1)
    (first,) = records()
    assert first['feedback_id'] == original
    assert (first['feedback_type'], first['message_id'], first['pipeline_id']) == (1, str(message), pipeline)
    assert vote(2) == original
    (changed,) = records()
    assert (changed['feedback_id'], changed['feedback_type']) == (original, 2)
    assert vote(3) == original
    assert records() == []
    api(client.post(f'{path}/reset/person', params={'session_id': session}, json={}))
    assert api(client.get(f'{path}/messages/person', params={'session_id': session}))['messages'] == []
