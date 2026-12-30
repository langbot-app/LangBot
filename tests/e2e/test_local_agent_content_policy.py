"""A provider content-review refusal must not block the rest of the conversation (LANG-1129)."""

import json
import threading

import pytest
from aiohttp import web

from tests.e2e.test_local_agent_commands import local_agent_api  # noqa: F401
from tests.e2e.utils.http_bot import send_bot_text
from tests.e2e.utils.local_agent import LOCAL_RUNNER_ID

FLAGGED = 'FLAGGED-INPUT-1129'
AUDIT_BODY = {
    'error': {
        'message': 'The current input was flagged by the content audit. Please revise it and try again.',
        'type': 'content_policy_violation',
        'param': '',
        'code': None,
    }
}


class AuditingModel:
    """OpenAI-compatible model that refuses any request containing the flagged text."""

    def __init__(self):
        self.requests: list[dict] = []
        self.statuses: list[int] = []
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.base_url = ''

    def _serve(self):
        import asyncio

        async def handle(request):
            body = await request.json()
            self.requests.append(body)
            if FLAGGED in json.dumps(body, ensure_ascii=False):
                self.statuses.append(400)
                return web.json_response(AUDIT_BODY, status=400)
            self.statuses.append(200)
            if not body.get('stream'):
                return web.json_response(
                    {
                        'id': 'c1',
                        'object': 'chat.completion',
                        'model': body['model'],
                        'choices': [
                            {
                                'index': 0,
                                'message': {'role': 'assistant', 'content': 'ok-reply'},
                                'finish_reason': 'stop',
                            }
                        ],
                        'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2},
                    }
                )
            response = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
            await response.prepare(request)
            for delta, finish in (({'role': 'assistant', 'content': 'ok-reply'}, None), ({}, 'stop')):
                chunk = {
                    'id': 'c1',
                    'object': 'chat.completion.chunk',
                    'model': body['model'],
                    'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}],
                }
                await response.write(f'data: {json.dumps(chunk)}\n\n'.encode())
            await response.write(b'data: [DONE]\n\n')
            return response

        async def main():
            app = web.Application()
            app.router.add_post('/v1/chat/completions', handle)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, '127.0.0.1', 0)
            await site.start()
            self.base_url = f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1'
            self._ready.set()
            while True:
                await asyncio.sleep(3600)

        asyncio.run(main())

    def start(self):
        self._thread.start()
        assert self._ready.wait(10)
        return self


@pytest.mark.e2e
def test_content_policy_refusal_does_not_block_the_conversation(runner_client, local_agent_api):  # noqa: F811
    api = local_agent_api
    model = AuditingModel().start()
    api('PUT', 'workspaces/current/language', json={'language': 'zh_Hans'})
    provider = api(
        'POST',
        'provider/providers',
        json={'name': 'Audit', 'requester': 'openai-chat-completions', 'base_url': model.base_url, 'api_keys': ['k']},
    )['uuid']
    llm = api('POST', 'provider/models/llm', json={'name': 'audit-model', 'provider_uuid': provider, 'abilities': []})[
        'uuid'
    ]
    pipeline = api('POST', 'pipelines', json={'name': 'Content policy QA'})['uuid']
    config = api('GET', f'pipelines/{pipeline}')['pipeline']['config']
    config['ai'].update(runner={'id': LOCAL_RUNNER_ID}, runner_config={LOCAL_RUNNER_ID: {'model': {'primary': llm}}})
    api('PUT', f'pipelines/{pipeline}', json={'config': config})
    bot = api(
        'POST',
        'platform/bots',
        json={
            'name': 'QA',
            'enable': True,
            'adapter': 'http_bot',
            'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-signer', 'callback_timeout': 20},
            'event_bindings': [
                {'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': pipeline}
            ],
        },
    )['uuid']

    def send(text):
        reply = send_bot_text(runner_client, bot, text, session_id='user-1', secret='qa-signer')
        return ''.join(part['text'] for part in reply['message'] if part.get('type') == 'Plain')

    assert 'ok-reply' in send('hello')

    # The refused message gets the specific explanation, not "Invalid request parameters".
    count = len(model.requests)
    refused = send(f'please open {FLAGGED}')
    assert '内容审核拦截' in refused, refused
    # One retry without history; the current input itself stays refused.
    assert model.statuses[count:] == [400, 400]

    # The next message succeeds: the retry drops the unanswered refused message.
    count = len(model.requests)
    assert 'ok-reply' in send('why is it unavailable')
    assert model.statuses[count:] == [400, 200]
    retried = json.dumps(model.requests[-1], ensure_ascii=False)
    assert FLAGGED not in retried
    assert 'why is it unavailable' in retried
    assert 'hello' in retried

    # Later turns keep working even though the refused text is still in the transcript.
    count = len(model.requests)
    assert 'ok-reply' in send('one more question')
    assert model.statuses[count:] in ([200], [400, 200])
    assert FLAGGED not in json.dumps(model.requests[-1], ensure_ascii=False)
