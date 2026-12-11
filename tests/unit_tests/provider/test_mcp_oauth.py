"""Unit tests for the remote MCP OAuth 2.1 helpers."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from langbot.pkg.provider.tools.loaders import mcp_oauth


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_generate_pkce_pair_uses_s256_challenge():
    pair = mcp_oauth.generate_pkce_pair()

    assert pair.method == 'S256'
    assert 43 <= len(pair.verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(pair.verifier.encode('ascii')).digest()).decode().rstrip('=')
    assert pair.challenge == expected


def test_protected_resource_metadata_urls_follow_rfc9728_path_insertion():
    urls = mcp_oauth.protected_resource_metadata_urls('https://mcp.example.com/sse')

    assert urls == [
        'https://mcp.example.com/.well-known/oauth-protected-resource/sse',
        'https://mcp.example.com/.well-known/oauth-protected-resource',
    ]


def test_protected_resource_metadata_urls_include_advertised_url():
    urls = mcp_oauth.protected_resource_metadata_urls(
        'https://mcp.example.com/sse',
        'https://mcp.example.com/.well-known/oauth-protected-resource/sse',
    )

    assert urls[0] == 'https://mcp.example.com/.well-known/oauth-protected-resource/sse'


def test_authorization_server_metadata_urls_include_rfc8414_and_oidc():
    urls = mcp_oauth.authorization_server_metadata_urls('https://auth.example.com/tenant')

    assert 'https://auth.example.com/.well-known/oauth-authorization-server/tenant' in urls
    assert 'https://auth.example.com/.well-known/openid-configuration/tenant' in urls


@pytest.mark.asyncio
async def test_discovery_reads_protected_resource_then_authorization_server():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path.endswith('/.well-known/oauth-protected-resource/sse'):
            return httpx.Response(
                200,
                json={
                    'resource': 'https://mcp.example.com/sse',
                    'authorization_servers': ['https://auth.example.com'],
                    'scopes_supported': ['mcp.read', 'mcp.write'],
                },
            )
        if request.url.path == '/.well-known/oauth-authorization-server':
            return httpx.Response(
                200,
                json={
                    'issuer': 'https://auth.example.com',
                    'authorization_endpoint': 'https://auth.example.com/authorize',
                    'token_endpoint': 'https://auth.example.com/token',
                    'registration_endpoint': 'https://auth.example.com/register',
                    'code_challenge_methods_supported': ['S256'],
                },
            )
        return httpx.Response(404)

    async with _client(handler) as http:
        protected = await mcp_oauth.discover_protected_resource(
            http,
            'https://mcp.example.com/sse',
            'https://mcp.example.com/.well-known/oauth-protected-resource/sse',
        )
        server = await mcp_oauth.discover_authorization_server(
            http,
            protected.authorization_servers[0],
        )

    assert protected.resource == 'https://mcp.example.com/sse'
    assert protected.scopes_supported == ('mcp.read', 'mcp.write')
    assert server.authorization_endpoint == 'https://auth.example.com/authorize'
    assert server.token_endpoint == 'https://auth.example.com/token'
    assert calls[0].endswith('/.well-known/oauth-protected-resource/sse')


@pytest.mark.asyncio
async def test_discovery_falls_back_to_root_well_known_urls():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/.well-known/oauth-protected-resource':
            return httpx.Response(
                200,
                json={'resource': 'https://mcp.example.com', 'authorization_servers': ['https://auth.example.com']},
            )
        if request.url.path == '/.well-known/oauth-authorization-server':
            return httpx.Response(
                200,
                json={
                    'issuer': 'https://auth.example.com',
                    'authorization_endpoint': 'https://auth.example.com/authorize',
                    'token_endpoint': 'https://auth.example.com/token',
                },
            )
        return httpx.Response(404)

    async with _client(handler) as http:
        protected = await mcp_oauth.discover_protected_resource(http, 'https://mcp.example.com/sse')
        server = await mcp_oauth.discover_authorization_server(http, protected.authorization_servers[0])

    assert protected.authorization_servers == ('https://auth.example.com',)
    assert server.registration_endpoint is None


@pytest.mark.asyncio
async def test_register_client_sends_public_client_pkce_metadata():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured['url'] = str(request.url)
        captured['body'] = json.loads(request.content)
        return httpx.Response(201, json={'client_id': 'client-1', 'token_endpoint_auth_method': 'none'})

    metadata = mcp_oauth.MCPAuthorizationServerMetadata(
        issuer='https://auth.example.com',
        authorization_endpoint='https://auth.example.com/authorize',
        token_endpoint='https://auth.example.com/token',
        registration_endpoint='https://auth.example.com/register',
        scopes_supported=('mcp.read',),
        token_endpoint_auth_methods_supported=('none',),
        code_challenge_methods_supported=('S256',),
    )

    async with _client(handler) as http:
        client = await mcp_oauth.register_client(
            http,
            metadata,
            'https://langbot.example.com/api/v1/mcp/oauth/callback',
            scope='mcp.read',
        )

    assert captured['url'] == 'https://auth.example.com/register'
    assert captured['body']['redirect_uris'] == ['https://langbot.example.com/api/v1/mcp/oauth/callback']
    assert captured['body']['grant_types'] == ['authorization_code', 'refresh_token']
    assert captured['body']['response_types'] == ['code']
    assert captured['body']['token_endpoint_auth_method'] == 'none'
    assert captured['body']['scope'] == 'mcp.read'
    assert client.client_id == 'client-1'


def test_build_authorization_url_contains_pkce_state_and_resource():
    metadata = mcp_oauth.MCPAuthorizationServerMetadata(
        issuer='https://auth.example.com',
        authorization_endpoint='https://auth.example.com/authorize?audience=mcp',
        token_endpoint='https://auth.example.com/token',
        registration_endpoint=None,
        scopes_supported=(),
        token_endpoint_auth_methods_supported=(),
        code_challenge_methods_supported=(),
    )
    client = mcp_oauth.MCPOAuthClientRegistration(
        client_id='client-1',
        client_secret=None,
        token_endpoint_auth_method='none',
        redirect_uris=('https://langbot.example.com/api/v1/mcp/oauth/callback',),
    )

    url = mcp_oauth.build_authorization_url(
        metadata,
        client,
        redirect_uri='https://langbot.example.com/api/v1/mcp/oauth/callback',
        state='state-1',
        code_challenge='challenge-1',
        resource='https://mcp.example.com/sse',
        scope='mcp.read',
    )
    query = parse_qs(urlsplit(url).query)

    assert urlsplit(url).path == '/authorize'
    assert query['audience'] == ['mcp']
    assert query['response_type'] == ['code']
    assert query['client_id'] == ['client-1']
    assert query['code_challenge_method'] == ['S256']
    assert query['resource'] == ['https://mcp.example.com/sse']
    assert query['scope'] == ['mcp.read']


@pytest.mark.asyncio
async def test_exchange_code_and_refresh_preserve_refresh_token_and_resource():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode())
        requests.append(body)
        if body['grant_type'] == ['authorization_code']:
            return httpx.Response(
                200,
                json={
                    'access_token': 'access-1',
                    'refresh_token': 'refresh-1',
                    'token_type': 'Bearer',
                    'expires_in': 3600,
                    'scope': 'mcp.read',
                },
            )
        return httpx.Response(
            200,
            json={'access_token': 'access-2', 'token_type': 'Bearer', 'expires_in': 7200},
        )

    metadata = mcp_oauth.MCPAuthorizationServerMetadata(
        issuer='https://auth.example.com',
        authorization_endpoint='https://auth.example.com/authorize',
        token_endpoint='https://auth.example.com/token',
        registration_endpoint=None,
        scopes_supported=(),
        token_endpoint_auth_methods_supported=(),
        code_challenge_methods_supported=(),
    )
    client = mcp_oauth.MCPOAuthClientRegistration(
        client_id='client-1',
        client_secret=None,
        token_endpoint_auth_method='none',
        redirect_uris=(),
    )

    async with _client(handler) as http:
        tokens = await mcp_oauth.exchange_authorization_code(
            http,
            metadata,
            client,
            code='code-1',
            code_verifier='verifier-1',
            redirect_uri='https://langbot.example.com/callback',
            resource='https://mcp.example.com/sse',
        )
        refreshed = await mcp_oauth.refresh_access_token(
            http,
            metadata,
            client,
            refresh_token=tokens.refresh_token or '',
            resource='https://mcp.example.com/sse',
        )

    assert requests[0]['code_verifier'] == ['verifier-1']
    assert requests[0]['resource'] == ['https://mcp.example.com/sse']
    assert requests[0]['client_id'] == ['client-1']
    assert tokens.access_token == 'access-1'
    assert tokens.refresh_token == 'refresh-1'
    assert tokens.scope == 'mcp.read'
    assert requests[1]['grant_type'] == ['refresh_token']
    assert refreshed.access_token == 'access-2'
    assert refreshed.refresh_token == 'refresh-1'


@pytest.mark.asyncio
async def test_token_error_does_not_include_token_material():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={'error': 'invalid_grant', 'error_description': 'authorization code expired'},
        )

    metadata = mcp_oauth.MCPAuthorizationServerMetadata(
        issuer='https://auth.example.com',
        authorization_endpoint='https://auth.example.com/authorize',
        token_endpoint='https://auth.example.com/token',
        registration_endpoint=None,
        scopes_supported=(),
        token_endpoint_auth_methods_supported=(),
        code_challenge_methods_supported=(),
    )
    client = mcp_oauth.MCPOAuthClientRegistration(
        client_id='client-1',
        client_secret='super-secret',
        token_endpoint_auth_method='client_secret_basic',
        redirect_uris=(),
    )

    async with _client(handler) as http:
        with pytest.raises(mcp_oauth.MCPOAuthError) as exc_info:
            await mcp_oauth.exchange_authorization_code(
                http,
                metadata,
                client,
                code='secret-code',
                code_verifier='secret-verifier',
                redirect_uri='https://langbot.example.com/callback',
            )

    assert exc_info.value.code == 'invalid_grant'
    assert 'super-secret' not in str(exc_info.value)
    assert 'secret-code' not in str(exc_info.value)


def test_parse_token_response_defaults_expiry_for_servers_without_expires_in():
    tokens = mcp_oauth.parse_token_response({'access_token': 'access-1'}, now=1000)

    assert tokens.expires_at == 4600
    assert tokens.token_type == 'Bearer'
    assert tokens.refresh_token is None


def test_derive_token_key_is_deterministic_and_secret_dependent():
    first = mcp_oauth.derive_token_key('secret-a')
    second = mcp_oauth.derive_token_key('secret-a')
    other = mcp_oauth.derive_token_key('secret-b')

    assert first == second
    assert first != other
    assert len(first) == 44


def test_server_metadata_round_trip_survives_serialization():
    metadata = mcp_oauth.MCPAuthorizationServerMetadata(
        issuer='https://auth.example.com',
        authorization_endpoint='https://auth.example.com/authorize',
        token_endpoint='https://auth.example.com/token',
        registration_endpoint='https://auth.example.com/register',
        scopes_supported=('mcp.read',),
        token_endpoint_auth_methods_supported=('none',),
        code_challenge_methods_supported=('S256',),
    )

    restored = mcp_oauth.server_metadata_from_dict(mcp_oauth.server_metadata_to_dict(metadata))

    assert restored == metadata


def test_tokens_round_trip_rejects_missing_access_token():
    tokens = mcp_oauth.MCPOAuthTokens(
        access_token='access-1',
        refresh_token='refresh-1',
        token_type='Bearer',
        expires_at=time.time() + 60,
        scope='mcp.read',
    )

    assert mcp_oauth.tokens_from_dict(mcp_oauth.tokens_to_dict(tokens)) == tokens
    assert mcp_oauth.tokens_from_dict({'refresh_token': 'refresh-1'}) is None
