"""QQ official webhook callbacks must carry a valid X-Signature-Ed25519."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from langbot.libs.qq_official_api.api import QQOfficialClient

pytestmark = pytest.mark.asyncio

SECRET = 'naOC0ocQE3shWLAfffVLB1rhYPG7'
TIMESTAMP = '1725442341'
FORGED = {
    'op': 0,
    'id': 'forge-1',
    't': 'C2C_MESSAGE_CREATE',
    'd': {'author': {'user_openid': 'attacker'}, 'attachments': [], 'content': 'hi', 'id': 'x'},
}
INTERACTION = {'op': 0, 'id': 'forge-2', 't': 'INTERACTION_CREATE', 'd': {'id': 'interaction'}}


def sign(body: bytes, timestamp: str = TIMESTAMP) -> str:
    seed = (SECRET * 2)[:32].encode()
    return ed25519.Ed25519PrivateKey.from_private_bytes(seed).sign(timestamp.encode() + body).hex()


def callback(body: bytes, headers=None):
    return SimpleNamespace(get_data=AsyncMock(return_value=body), headers=headers or {})


@pytest.fixture
def client():
    instance = QQOfficialClient(SECRET, 'token', 'app-id', AsyncMock(), unified_mode=True)
    instance._handle_message = AsyncMock()
    instance._interaction_handler = AsyncMock()
    return instance


async def test_key_derivation_matches_documented_public_key(client):
    # Public key listed for this secret in the QQ open platform signing documentation.
    seed = await client.repeat_seed(SECRET)
    public_key = ed25519.Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes_raw()
    assert list(public_key[:8]) == [215, 195, 98, 254, 120, 174, 248, 31]


@pytest.mark.parametrize('payload', [FORGED, INTERACTION], ids=['message', 'interaction'])
@pytest.mark.parametrize(
    'headers',
    [
        {},
        {'X-Signature-Ed25519': '00' * 64, 'X-Signature-Timestamp': TIMESTAMP},
        {'X-Signature-Ed25519': 'not-hex', 'X-Signature-Timestamp': TIMESTAMP},
        {'X-Signature-Ed25519': sign(json.dumps(FORGED).encode(), '1'), 'X-Signature-Timestamp': TIMESTAMP},
    ],
    ids=['missing', 'zeroed', 'malformed', 'wrong-timestamp'],
)
async def test_unsigned_or_invalid_events_are_rejected(client, payload, headers):
    response = await client.handle_unified_webhook(callback(json.dumps(payload).encode(), headers))

    assert response[1] == 401
    client._handle_message.assert_not_awaited()
    client._interaction_handler.assert_not_awaited()


async def test_signed_events_are_dispatched(client):
    for payload in (FORGED, INTERACTION):
        body = json.dumps(payload).encode()
        headers = {'X-Signature-Ed25519': sign(body), 'X-Signature-Timestamp': TIMESTAMP}
        assert await client.handle_unified_webhook(callback(body, headers)) == {'code': 0, 'message': 'success'}

    client._handle_message.assert_awaited_once()
    client._interaction_handler.assert_awaited_once()


async def test_validation_challenge_cannot_sign_a_forged_event(client):
    body = json.dumps(FORGED).encode()
    challenge = {'op': 13, 'd': {'event_ts': TIMESTAMP, 'plain_token': body.decode()}}

    response = await client.handle_unified_webhook(callback(json.dumps(challenge).encode()))

    assert response[1] == 400


async def test_validation_challenge_still_answered(client):
    challenge = {'op': 13, 'd': {'event_ts': TIMESTAMP, 'plain_token': 'Arq0D5A61EgUu4OxUvOp'}}

    response, status = await client.handle_unified_webhook(callback(json.dumps(challenge).encode()))

    assert status == 200
    assert response['plain_token'] == 'Arq0D5A61EgUu4OxUvOp'
    assert len(bytes.fromhex(response['signature'])) == 64
