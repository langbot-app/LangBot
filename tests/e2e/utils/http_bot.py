"""Signed text ingress through the HTTP Bot adapter of a running Core."""

import json

import httpx

from tools.base.http_bot import signed_headers


def send_bot_text(
    client: httpx.Client,
    bot: str,
    text: str,
    *,
    session_id: str,
    session_type: str = 'person',
    sender: dict | None = None,
    secret: str = 'qa-sign',
    sync: bool = True,
) -> dict:
    """Return a synchronous reply or an asynchronous receipt for follow-up assertions."""
    payload = {'session_id': session_id, 'session_type': session_type, 'message': [{'type': 'Plain', 'text': text}]}
    if sender is not None:
        payload['sender'] = sender
    body = json.dumps(payload).encode()
    path = f'/bots/{bot}/sync' if sync else f'/bots/{bot}'
    response = client.post(path, content=body, headers=signed_headers(body, secret))
    assert response.status_code == (200 if sync else 202), response.text
    result = response.json()
    assert result['code'] == 0, result
    data = result['data']
    assert data['session_id'] == session_id, data
    assert data['reply_to' if sync else 'accepted_message_id'], data
    return data
