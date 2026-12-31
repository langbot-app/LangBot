"""Run installed LocalAgent conversations and model administration against loopback providers."""

from collections import Counter
from contextlib import contextmanager
import json
from threading import Thread

from werkzeug.serving import make_server
from werkzeug.wrappers import Request, Response

from tests.daily.browser_support import add_chat_model, add_provider, create_chat_pipeline, install_local_agent
from tests.e2e.test_external_runners_protocol_e2e import api
from tools.base.fake_llm import mock_embeddings


@contextmanager
def _model_gateway(client):
    """Serve the non-chat probes the model editor sends to a New API provider."""
    calls = Counter()

    def reply(data, status=200):
        return Response(json.dumps(data), status=status, mimetype='application/json')

    @Request.application
    def handle(request):
        path = request.path
        if request.method == 'GET' and path == '/v1/models':
            calls[path, 'list'] += 1
            return reply(
                {
                    'data': [
                        {
                            'id': 'catalogue-chat',
                            'type': 'llm',
                            'abilities': ['vision'],
                            'llm_abilities': ['func_call'],
                        },
                        {'id': 'catalogue-vector', 'type': 'embedding'},
                        {'id': 'catalogue-score', 'type': 'rerank'},
                        {'id': 'catalogue-voice', 'type': 'tts'},
                    ]
                }
            )
        if request.method != 'POST':
            return Response(status=405)
        if path == '/v1/audio/transcriptions':
            calls[path, request.form['model']] += 1
            audio = request.files['file'].read()
            if audio.startswith(b'RIFF') and audio[8:12] == b'WAVE' and len(audio) > 44:
                return reply({'text': 'Audio received'})
            return Response(status=400)
        data = request.get_json()
        calls[path, data['model']] += 1
        if path == '/v1/embeddings' and data['input'] == ['Hello, world!']:
            return reply(mock_embeddings(data))
        if path == '/v1/rerank':
            if data['model'] == 'retired-ranker':
                return reply({'error': 'Ranker retired'}, 400)
            if data['query'] and len(data['documents']) == data['top_n'] == 2:
                return reply({'results': [{'index': 0, 'relevance_score': 0.9}, {'index': 1, 'relevance_score': 0.1}]})
        if path == '/v1/audio/speech' and data['input'] and data.get('voice') == 'alloy':
            # The connection test consumes bytes only. Do not synthesize or play speech.
            return Response(b'ID3\x04\x00\x00\x00\x00\x00\x00', mimetype='audio/mpeg')
        return reply({'error': 'Unexpected model probe'}, 400)

    with make_server('127.0.0.1', 0, handle) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            provider = api(
                client.post(
                    '/api/v1/provider/providers',
                    json={
                        'name': 'Local model gateway',
                        'requester': 'new-api-chat-completions',
                        'base_url': f'http://127.0.0.1:{server.server_port}/v1',
                        'api_keys': ['fixture'],
                    },
                )
            )
            yield provider['uuid']
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()

    # Neither CRUD nor preview cancellation should make extra inference calls.
    expected = Counter(
        {('/v1/models', 'list'): 2, ('/v1/rerank', 'retired-ranker'): 1, ('/v1/rerank', 'new-ranker'): 1}
    )
    for kind, path in (
        ('embedding', '/v1/embeddings'),
        ('rerank', '/v1/rerank'),
        ('asr', '/v1/audio/transcriptions'),
        ('tts', '/v1/audio/speech'),
    ):
        for version in (1, 2):
            expected[path, f'browser-{kind}-v{version}'] = 1
    assert calls == expected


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
    with _model_gateway(client) as gateway:
        yield {
            'LANGBOT_DIALOG_PIPELINE': create_chat_pipeline(client, runner, dialog, 'LocalAgent conversations'),
            'LANGBOT_RETRY_PIPELINE': create_chat_pipeline(client, runner, retry, 'Transient model failure'),
            'LANGBOT_MODEL_GATEWAY': gateway,
            'LANGBOT_DIALOG_MODEL': dialog,
            'LANGBOT_RETRY_MODEL': retry,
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
