"""OAuth orchestration tests for MCPService without live authorization servers."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.mcp import MCPService
from langbot.pkg.provider.tools.loaders import mcp_oauth


_WORKSPACE_UUID = '22222222-2222-2222-2222-222222222222'
_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid=_WORKSPACE_UUID,
    placement_generation=1,
)
_SERVER_UUID = '11111111-1111-1111-1111-111111111111'
_SERVER = {
    'uuid': _SERVER_UUID,
    'name': 'OAuth MCP',
    'mode': 'remote',
    'enable': True,
    'extra_args': {'url': 'https://mcp.example.com/sse', 'headers': {}},
}


class _FakeStore:
    def __init__(self, record: mcp_oauth.MCPOAuthCredentialRecord | None = None):
        self.record = record
        self.deleted = False

    async def get(self, workspace_uuid: str, server_uuid: str):
        return self.record

    async def put(self, workspace_uuid: str, server_uuid: str, payload: dict, *, expected_version=None):
        version = self.record.version if self.record else 0
        if expected_version is not None and expected_version != version:
            raise mcp_oauth.MCPOAuthError('conflict', code='credential_conflict')
        self.record = mcp_oauth.MCPOAuthCredentialRecord(
            payload=dict(payload),
            version=version + 1,
            key_version=1,
        )
        return self.record

    async def delete(self, workspace_uuid: str, server_uuid: str) -> None:
        self.deleted = True
        self.record = None


class _AsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _service(store: _FakeStore) -> MCPService:
    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={'api': {'webui_url': 'https://langbot.example.com'}}),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(
                return_value=SimpleNamespace(instance_uuid='instance-a', placement_generation=1)
            )
        ),
        tool_mgr=SimpleNamespace(
            mcp_tool_loader=SimpleNamespace(
                get_session=Mock(return_value=None),
                has_session=Mock(return_value=False),
                host_mcp_server=AsyncMock(),
                remove_mcp_server=AsyncMock(),
            )
        ),
    )
    service = MCPService(ap)
    service._oauth_store = store
    service._require_server = AsyncMock(return_value=(_CONTEXT, _SERVER))
    service._oauth_http_client = AsyncMock(return_value=_AsyncContext())
    return service


@pytest.mark.asyncio
async def test_start_oauth_authorization_discovers_registers_and_saves_pending(monkeypatch):
    store = _FakeStore()
    service = _service(store)
    protected = mcp_oauth.MCPProtectedResourceMetadata(
        resource='https://mcp.example.com/sse',
        authorization_servers=('https://auth.example.com',),
        scopes_supported=('mcp.read',),
        metadata_url='https://mcp.example.com/.well-known/oauth-protected-resource/sse',
    )
    metadata = mcp_oauth.MCPAuthorizationServerMetadata(
        issuer='https://auth.example.com',
        authorization_endpoint='https://auth.example.com/authorize',
        token_endpoint='https://auth.example.com/token',
        registration_endpoint='https://auth.example.com/register',
        scopes_supported=('mcp.read',),
        token_endpoint_auth_methods_supported=('none',),
        code_challenge_methods_supported=('S256',),
    )
    client = mcp_oauth.MCPOAuthClientRegistration(
        client_id='client-1',
        client_secret=None,
        token_endpoint_auth_method='none',
        redirect_uris=('https://langbot.example.com/api/v1/mcp/oauth/callback',),
    )
    monkeypatch.setattr(mcp_oauth, 'discover_protected_resource', AsyncMock(return_value=protected))
    monkeypatch.setattr(mcp_oauth, 'discover_authorization_server', AsyncMock(return_value=metadata))
    monkeypatch.setattr(mcp_oauth, 'register_client', AsyncMock(return_value=client))

    result = await service.start_oauth_authorization(_CONTEXT, 'OAuth MCP')

    assert result['authorization_url'].startswith('https://auth.example.com/authorize?')
    assert result['redirect_uri'] == 'https://langbot.example.com/api/v1/mcp/oauth/callback'
    assert store.record is not None
    pending = store.record.payload['pending']
    assert pending['state'] == result['state']
    assert pending['code_verifier']
    assert store.record.payload['client']['client_id'] == 'client-1'


@pytest.mark.asyncio
async def test_complete_oauth_authorization_exchanges_code_and_restarts_server(monkeypatch):
    state = f'{_WORKSPACE_UUID}.{_SERVER_UUID}.nonce'
    pending = {
        'state': state,
        'code_verifier': 'verifier-1',
        'redirect_uri': 'https://langbot.example.com/api/v1/mcp/oauth/callback',
        'resource': 'https://mcp.example.com/sse',
        'scope': 'mcp.read',
        'expires_at': time.time() + 300,
    }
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
        redirect_uris=('https://langbot.example.com/api/v1/mcp/oauth/callback',),
    )
    payload = {
        'server_metadata': mcp_oauth.server_metadata_to_dict(metadata),
        'client': mcp_oauth.client_to_dict(client),
        'resource': 'https://mcp.example.com/sse',
        'pending': pending,
    }
    store = _FakeStore(mcp_oauth.MCPOAuthCredentialRecord(payload=payload, version=1, key_version=1))
    service = _service(store)
    service._get_mcp_server_by_uuid_raw = AsyncMock(return_value=_SERVER)
    service._restart_mcp_server = AsyncMock()
    tokens = mcp_oauth.MCPOAuthTokens(
        access_token='access-1',
        refresh_token='refresh-1',
        token_type='Bearer',
        expires_at=time.time() + 3600,
        scope='mcp.read',
    )
    exchange = AsyncMock(return_value=tokens)
    monkeypatch.setattr(mcp_oauth, 'exchange_authorization_code', exchange)

    status = await service.complete_oauth_authorization(
        state,
        'code-1',
        error=None,
        error_description=None,
    )

    assert status['connected'] is True
    assert status['status'] == 'connected'
    exchange.assert_awaited_once()
    assert store.record is not None
    assert 'pending' not in store.record.payload
    assert store.record.payload['tokens']['access_token'] == 'access-1'
    service._restart_mcp_server.assert_awaited_once_with(_CONTEXT, _SERVER)


@pytest.mark.asyncio
async def test_get_oauth_access_token_refreshes_expiring_token(monkeypatch):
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
    old_tokens = mcp_oauth.MCPOAuthTokens(
        access_token='old-access',
        refresh_token='refresh-1',
        token_type='Bearer',
        expires_at=time.time() + 5,
        scope='mcp.read',
    )
    payload = {
        'server_metadata': mcp_oauth.server_metadata_to_dict(metadata),
        'client': mcp_oauth.client_to_dict(client),
        'resource': 'https://mcp.example.com/sse',
        'tokens': mcp_oauth.tokens_to_dict(old_tokens),
    }
    store = _FakeStore(mcp_oauth.MCPOAuthCredentialRecord(payload=payload, version=1, key_version=1))
    service = _service(store)
    refreshed = mcp_oauth.MCPOAuthTokens(
        access_token='new-access',
        refresh_token='refresh-2',
        token_type='Bearer',
        expires_at=time.time() + 3600,
        scope='mcp.read',
    )
    refresh = AsyncMock(return_value=refreshed)
    monkeypatch.setattr(mcp_oauth, 'refresh_access_token', refresh)

    token = await service.get_oauth_access_token(_CONTEXT, _SERVER)

    assert token == 'new-access'
    refresh.assert_awaited_once()
    assert store.record is not None
    assert store.record.payload['tokens']['access_token'] == 'new-access'


@pytest.mark.asyncio
async def test_disconnect_oauth_deletes_credentials_and_reports_disconnected():
    store = _FakeStore(
        mcp_oauth.MCPOAuthCredentialRecord(payload={'tokens': {'access_token': 'access-1'}}, version=1, key_version=1)
    )
    service = _service(store)
    service._restart_mcp_server = AsyncMock()

    status = await service.disconnect_oauth(_CONTEXT, 'OAuth MCP')

    assert store.deleted is True
    assert status['connected'] is False
    assert status['status'] == 'disconnected'
