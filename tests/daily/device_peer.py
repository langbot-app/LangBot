"""Script a pending device and a successful device per local test Core generation."""

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx


def install():
    """Substitute only the external issuer. The real provider service owns all state."""
    from tests.integration.persistence.test_codex_auth import token_response

    local = httpx.AsyncHTTPTransport.handle_async_request
    events = Path.cwd() / 'device-events.txt'
    issuer = 'https://auth.openai.com'
    starts = 0

    def reply(event, data, status=200):
        # Only fixed event names are needed to check the number of exchanges.
        with events.open('a') as output:
            print(event, file=output)
        return httpx.Response(
            status, headers={'Content-Type': 'application/json'}, stream=httpx.ByteStream(json.dumps(data).encode())
        )

    async def handle(transport, request):
        nonlocal starts
        if request.url.host in {'127.0.0.1', 'localhost', '::1'}:
            return await local(transport, request)
        url = str(request.url)
        if request.method == 'POST' and url == issuer + '/api/accounts/deviceauth/usercode':
            starts += 1
            return reply(
                'start',
                {
                    'user_code': f'TEST-000{starts}',
                    'device_auth_id': f'fixture-{starts}',
                    'expires_in': 300,
                    'interval': 5,
                },
            )
        if request.method == 'POST' and url == issuer + '/api/accounts/deviceauth/token':
            data = json.loads(request.content)
            if data != {'user_code': f'TEST-000{starts}', 'device_auth_id': f'fixture-{starts}'}:
                raise AssertionError('Unexpected local device')
            if starts == 1:
                return reply('pending', {}, 403)
            if starts == 2:
                return reply('approved', {'authorization_code': 'fixture-grant', 'code_verifier': 'fixture-verifier'})
        if request.method == 'POST' and url == issuer + '/oauth/token' and starts == 2:
            fields = parse_qs(request.content.decode())
            if (
                fields.get('grant_type') == ['authorization_code']
                and fields.get('code') == ['fixture-grant']
                and fields.get('code_verifier') == ['fixture-verifier']
            ):
                return reply('issued', token_response())
        raise httpx.ConnectError('No device fixture for external request', request=request)

    httpx.AsyncHTTPTransport.handle_async_request = handle
