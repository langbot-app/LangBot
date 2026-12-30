"""Quoted Telegram replies still arrive when the quoted message is gone."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from telegram.request import HTTPXRequest

from langbot_plugin.api.entities.builtin.platform import message as platform_message
from tests.unit_tests.platform.test_telegram_eba_adapter import base_message_payload, make_adapter, make_update


@pytest.fixture
def deleted_quote_api(monkeypatch):
    """Answer like the Bot API does when the replied-to message no longer exists."""
    sent = []

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        params = request_data.json_parameters
        reply = json.loads(params['reply_parameters']) if 'reply_parameters' in params else None
        if reply and not reply.get('allow_sending_without_reply'):
            error = {'ok': False, 'error_code': 400, 'description': 'Bad Request: message to be replied not found'}
            return 400, json.dumps(error).encode()
        sent.append((url.rsplit('/', 1)[-1], reply))
        result = {'message_id': 900 + len(sent), 'date': 1, 'chat': {'id': 123, 'type': 'private'}}
        return 200, json.dumps({'ok': True, 'result': result}).encode()

    monkeypatch.setattr(HTTPXRequest, 'do_request', do_request)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize('recovered', [False, True])
async def test_reply_is_sent_when_the_quoted_message_was_deleted(deleted_quote_api, recovered):
    adapter = make_adapter()
    chain = platform_message.MessageChain(
        [
            platform_message.Plain(text='answer'),
            platform_message.File(name='result.txt', base64=base64.b64encode(b'evidence').decode()),
        ]
    )

    if recovered:
        await adapter._send_to_target('123', chain, reply_to_message_id=10)
    else:
        source = SimpleNamespace(source_platform_object=make_update({'message': base_message_payload()}))
        await adapter.reply_message(source, chain, quote_origin=True)

    assert [name for name, _ in deleted_quote_api] == ['sendMessage', 'sendDocument']
    assert all(reply['message_id'] == 10 for _, reply in deleted_quote_api)
