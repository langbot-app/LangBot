"""Loopback peers for bot delivery, the Space template catalogue and model calls."""

from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import time
from threading import Thread

from tests.daily.browser_support import add_chat_model, add_provider, install_local_agent
from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.http_bot import send_bot_text
from tools.cases.lifecycle import CallbackReceiver


@contextmanager
def space():
    """Serve only the external Space side. The browser uses Core throughout."""
    workflow = {
        'author': 'desk',
        'name': 'tracking',
        'label': {'en_US': 'Parcel tracking'},
        'version': 1,
        'use_count': 0,
        'graph': {
            'nodes': [
                {'id': 'start', 'type': 'start', 'name': 'Start', 'config': {'type': 'message'}},
                {
                    'id': 'lookup',
                    'type': 'llm',
                    'name': 'Look up parcel',
                    'config': {'model_uuid': '', 'prompt': 'Track parcel {{ trigger.text }}'},
                },
                {'id': 'answer', 'type': 'reply', 'name': 'Answer', 'config': {'text': '{{ lookup.text }}'}},
            ],
            'edges': [{'from': 'start', 'to': 'lookup'}, {'from': 'lookup', 'to': 'answer'}],
        },
    }
    prompt = {
        'author': 'desk',
        'name': 'shipping',
        'kind': 'messaging',
        'label': {'en_US': 'Shipping instructions'},
        'description': {},
        'language': 'en_US',
        'version': 1,
        'messages': [{'role': 'system', 'content': 'Include the tracking number.'}],
    }
    marketplace = '/api/v1/marketplace'
    catalogue = {
        f'{marketplace}/workflows': {'workflows': [], 'total': 0},
        f'{marketplace}/workflows/desk/tracking': {'workflow': workflow},
        f'{marketplace}/prompts/desk/shipping': {'prompt': prompt},
    }

    class Catalogue(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split('?')[0]
            if path not in catalogue:
                self.send_error(404)
                return
            self._reply(catalogue[path])

        def do_POST(self):
            if not self.path.endswith('/use') or self.path.removesuffix('/use') not in catalogue:
                self.send_error(404)
                return
            self._reply({'ok': True})

        def _reply(self, payload):
            data = json.dumps({'code': 0, 'data': payload}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Catalogue) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {'SPACE__URL': f'http://127.0.0.1:{server.server_port}'}
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def _bind(client, secret, url, name, kind, target):
    return api(
        client.post(
            '/api/v1/platform/bots',
            json={
                'name': name,
                'adapter': 'http_bot',
                'enable': True,
                'adapter_config': {
                    'signature_required': True,
                    'inbound_secret': secret,
                    'callback_url': url,
                },
                'message_policy': {'trigger': {'group-respond-rules': {'enabled': False}}},
                'event_bindings': [
                    {
                        'id': 'message',
                        'event_pattern': 'message.received',
                        'target_type': kind,
                        'target_uuid': target,
                    }
                ],
            },
        )
    )['uuid']


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    runner = install_local_agent(client, token, tmp_path)
    backend = mock_llm(
        {'tracking': {'steps': [{'expect_prompt': 'Track parcel AX376', 'content': 'AX376 is in transit.'}]}}
    )
    provider = add_provider(client, backend, 'Shipping desk')
    model = add_chat_model(client, provider, 'tracking')
    secret = secrets.token_urlsafe(32)
    with CallbackReceiver(secret) as receiver:
        bot = _bind(client, secret, receiver.url, 'Delivery desk', 'pipeline', pipeline_id)
        # Use a real incoming turn so the schedule picker has a recent group.
        reply = send_bot_text(
            client, bot, 'join', secret=secret, session_type='group', session_id='design', sender={'id': 'author'}
        )
        assert reply['message'][0]['text'] == 'e2e echo: join'
        yield {'LANGBOT_DISPATCH_BOT': bot, 'LANGBOT_DISPATCH_MODEL': model, 'LANGBOT_DISPATCH_RUNNER': runner}

        (call,) = backend.records(expected=1)
        assert call['path'] == '/v1/chat/completions' and call['status'] == 200
        assert call['request']['model'] == 'tracking'

        # A successful test in the editor does not guarantee an actual bot
        # can trigger the saved graph. Check a second input through the adapter.
        flows = api(client.get('/api/v1/workflows'))['workflows']
        (flow,) = [f['uuid'] for f in flows if f['name'] == 'Opening hours']
        live_bot = _bind(client, secret, receiver.url, 'Business hours desk', 'workflow', flow)
        reply = send_bot_text(client, live_bot, 'Store hours please', secret=secret, session_id='customer')
        assert [(part['type'], part.get('text')) for part in reply['message']] == [
            ('Plain', 'We are open 9:00–18:00 every day.')
        ]
        executions = f'/api/v1/workflows/{flow}/executions'
        deadline = time.monotonic() + 10
        while True:
            runs = [r for r in api(client.get(executions))['executions'] if r['bot_uuid'] == live_bot]
            if runs and runs[0]['status'] == 'completed':
                break
            assert time.monotonic() < deadline, [r['status'] for r in runs]
            time.sleep(0.1)
        (run,) = runs
        steps = api(client.get(f'{executions}/{run["uuid"]}'))['execution']['steps']
        path = [step['node_id'] for step in steps]
        assert path == ['start', 'condition_1', 'reply_1'], path

        # The first transport attempt receives a 503. The retry must carry the
        # same bytes. Each intended recipient must accept its message once.
        expected = Counter(
            [
                ('design', 'Review drawings'),
                ('field', 'Revised notes'),
                ('east', 'Morning brief'),
                ('west', 'Evening brief'),
            ]
        )
        with receiver.condition:
            assert receiver.condition.wait_for(lambda: len(receiver.records) >= 5, timeout=15), 'Missing callbacks'
            assert not receiver.condition.wait_for(lambda: len(receiver.records) > 5, timeout=0.5), 'Extra callbacks'
    rejected, *accepted = receiver.records
    assert rejected['status'] == 503, 'The callback peer did not exercise the retry path'
    assert all(r['status'] == 200 for r in accepted), [r['status'] for r in accepted]
    assert sum(r['body'] == rejected['body'] for r in accepted) == 1, 'Missing or changed retry payload'
    actual = Counter()
    for record in accepted:
        payload = record['payload']
        assert payload['reply_to'] == '' and payload['is_final'] is True
        (part,) = payload['message']
        assert part['type'] == 'Plain'
        actual[(payload['session_id'], part['text'])] += 1
    assert actual == expected, f'Missing deliveries {expected - actual}, unexpected deliveries {actual - expected}'
