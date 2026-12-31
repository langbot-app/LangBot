"""A loopback prompt catalogue and an installed LocalAgent for sharing previews."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from tests.daily.browser_support import add_chat_model, add_provider, create_chat_pipeline, install_local_agent
from tests.e2e.test_external_runners_protocol_e2e import api


@contextmanager
def space():
    """Serve only the external catalogue. No publication endpoint is available."""
    path = '/api/v1/marketplace/prompts'
    queries, writes = [], []
    templates = {
        'messaging': ('shipping', 'Shipping instructions', 'Include the tracking number.'),
        'agent': ('inventory', 'Stock checks', 'Count the boxes.'),
    }

    class Catalogue(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path != path:
                self.send_error(404)
                return
            params = parse_qs(url.query)
            kind = params['kind'][0]
            query = params.get('q', [''])[0]
            queries.append((kind, query))
            name, label, content = templates[kind]
            prompts = []
            if query.lower() in label.lower():
                prompts.append(
                    {
                        'prompt_id': f'desk/{name}',
                        'author': 'desk',
                        'name': name,
                        'kind': kind,
                        'label': {'en_US': label},
                        'description': {},
                        'language': 'en_US',
                        'messages': [{'role': 'system', 'content': content}],
                        'version': 1,
                        'tags': [],
                        'variables': [],
                        'use_count': 0,
                        'favorite_count': 0,
                    }
                )
            self.reply({'prompts': prompts, 'total': len(prompts)})

        def do_POST(self):
            writes.append(urlsplit(self.path).path)
            if writes[-1] != path + '/desk/shipping/use':
                self.send_error(404)
                return
            self.reply({'ok': True})

        def reply(self, data):
            body = json.dumps({'code': 0, 'data': data}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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

    assert {('messaging', ''), ('agent', ''), ('messaging', 'missing'), ('messaging', 'Shipping')} <= set(queries)
    # One replacement and one append. Browsing, cancelling and previewing do not count as uses.
    assert writes == [path + '/desk/shipping/use'] * 2


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    runner = install_local_agent(client, token, tmp_path)
    backend = mock_llm(
        {
            'parcel-model': {
                'steps': [
                    {
                        'expect_prompt': 'Include the tracking number.',
                        'forbid_prompt': ['Count the boxes.', 'Draft only'],
                        'content': 'Parcel route confirmed.',
                    }
                ]
            },
        }
    )
    provider = add_provider(client, backend, 'Parcel provider')
    model = add_chat_model(client, provider, 'parcel-model')
    source = create_chat_pipeline(client, runner, model, 'Parcel instructions')
    path = '/api/v1/pipelines/' + source
    config = api(client.get(path))['pipeline']['config']
    config['ai']['runner_config'][runner]['prompt'] = [{'role': 'system', 'content': 'Answer in English.'}]
    api(client.put(path, json={'config': config}))
    yield {
        'LANGBOT_SHARING_SOURCE': source,
        'LANGBOT_SHARING_RUNNER': runner,
        'LANGBOT_SHARING_MODEL': model,
    }
    # A saved copy must not change the source. The actual model receives both instructions in order.
    unchanged = api(client.get(path))['pipeline']['config']['ai']['runner_config'][runner]
    assert unchanged['prompt'] == [{'role': 'system', 'content': 'Answer in English.'}]
    assert unchanged['model']['primary'] == model
    (call,) = backend.records(expected=1)
    assert call['status'] == 200 and call['response_complete']
    assert call['request']['model'] == 'parcel-model'
    messages = json.dumps(call['request']['messages'])
    assert messages.index('Answer in English.') < messages.index('Include the tracking number.')
    assert 'Check parcel XY17' in messages
