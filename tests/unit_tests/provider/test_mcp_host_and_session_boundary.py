"""Characterize MCP, session, and Codex authorization context boundaries."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.authz import Permission
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext, ExecutionContext
from langbot.pkg.pipeline.pool import ExecutionContextMismatchError, ExecutionContextRequiredError
from langbot.pkg.provider.modelmgr.codex_auth import CodexAuth, _tokens, validate_config
from langbot.pkg.provider.session import sessionmgr
from langbot.pkg.provider.tools.loaders.mcp import MCPLoader
from langbot.pkg.workspace.errors import WorkspaceInvariantError, WorkspaceNotFoundError


_CONTEXT = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)


def _query(*, context=None, bot_uuid='bot-a'):
    return SimpleNamespace(
        launcher_type=SimpleNamespace(value='person'),
        launcher_id='launcher-a',
        sender_id='sender-a',
        bot_uuid=bot_uuid,
        _execution_context=context,
    )


def _request_context() -> RequestContext:
    return RequestContext(
        instance_uuid='instance-a',
        placement_generation=1,
        request_id='request-a',
        auth_type='session',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-a'),
        workspace=WorkspaceContext('workspace-a', 'member-a', 'owner', frozenset({Permission.PROVIDER_SECRET_MANAGE})),
    )


def _jwt(payload: dict) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip('=')
    return f'header.{encoded}.signature'


@pytest.mark.parametrize(
    ('payload', 'message'),
    [
        ({'requester': 'openai-codex', 'base_url': 'https://other.invalid'}, 'fixed ChatGPT endpoint'),
        ({'requester': 'openai-codex', 'api_keys': ['secret']}, 'API keys'),
    ],
)
def test_codex_config_rejects_incompatible_auth_inputs(payload, message):
    with pytest.raises(ValueError, match=message):
        validate_config(payload)


def test_codex_tokens_extract_account_and_reuse_refresh_token():
    access = _jwt({'https://api.openai.com/auth': {'chatgpt_account_id': 'account-a'}})
    result = _tokens({'access_token': access, 'expires_in': 300}, {'refresh_token': 'refresh-a'})

    assert result['account_id'] == 'account-a'
    assert result['refresh_token'] == 'refresh-a'
    assert result['access_token'] == access


@pytest.mark.asyncio
async def test_codex_provider_requires_authorized_request_context():
    auth = CodexAuth(SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=AsyncMock())))

    with pytest.raises(ValueError, match='authorized workspace user'):
        await auth._provider(_CONTEXT, 'provider-a', user=True)


@pytest.mark.asyncio
async def test_codex_status_maps_connected_expired_and_disconnected_state():
    auth = CodexAuth(SimpleNamespace(persistence_mgr=SimpleNamespace()))
    auth._provider = AsyncMock(return_value='workspace-a')
    auth._read = AsyncMock(
        side_effect=[
            {'payload': {'tokens': {'expires_at': 123}}},
            {'payload': {'invalid': True}},
            {'payload': {}},
        ]
    )

    assert (await auth.status(_CONTEXT, 'provider-a'))['status'] == 'connected'
    assert (await auth.status(_CONTEXT, 'provider-a'))['status'] == 'expired'
    assert (await auth.status(_CONTEXT, 'provider-a'))['status'] == 'disconnected'


@pytest.mark.asyncio
async def test_codex_provider_validates_provider_kind_and_workspace():
    result = SimpleNamespace(scalar=Mock(return_value='openai-codex'))
    ap = SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=AsyncMock(return_value=result)))
    auth = CodexAuth(ap)
    context = _request_context()

    assert await auth._provider(context, 'provider-a', user=True) == 'workspace-a'
    ap.persistence_mgr.execute_async.assert_awaited_once()

    result.scalar.return_value = None
    with pytest.raises(WorkspaceNotFoundError, match='Provider not found'):
        await auth._provider(context, 'missing', user=False)

    result.scalar.return_value = 'openai'
    with pytest.raises(ValueError, match='does not use ChatGPT sign-in'):
        await auth._provider(context, 'other', user=False)


def test_session_key_requires_trusted_context_and_matching_bot():
    with pytest.raises(ExecutionContextRequiredError):
        sessionmgr._query_session_key(_query())

    context = ExecutionContext(
        instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1, bot_uuid='bot-b'
    )
    with pytest.raises(ExecutionContextMismatchError):
        sessionmgr._query_session_key(_query(context=context, bot_uuid='bot-a'))

    key, bound = sessionmgr._query_session_key(_query(context=_CONTEXT))
    assert key[:4] == ('instance-a', 'workspace-a', 1, 'bot-a')
    assert bound.bot_uuid == 'bot-a'


@pytest.mark.asyncio
async def test_mcp_host_rejects_cross_workspace_configuration_and_stale_binding():
    binding = SimpleNamespace(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={}),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=binding)),
        persistence_mgr=SimpleNamespace(mode=SimpleNamespace(value='oss')),
    )
    loader = MCPLoader(ap)
    loader.load_mcp_server = AsyncMock()

    with pytest.raises(ValueError, match='another Workspace'):
        await loader._host_mcp_server(_CONTEXT, {'name': 'docs', 'uuid': 'srv-a', 'workspace_uuid': 'workspace-b'})
    loader.load_mcp_server.assert_not_awaited()

    ap.workspace_service.get_execution_binding.return_value = SimpleNamespace(
        instance_uuid='instance-other', workspace_uuid='workspace-a', placement_generation=1
    )
    with pytest.raises(WorkspaceInvariantError, match='caller instance does not match'):
        await loader._host_mcp_server(_CONTEXT, {'name': 'docs', 'uuid': 'srv-a'})


@pytest.mark.asyncio
async def test_mcp_host_registers_and_starts_session_in_workspace_scope():
    binding = SimpleNamespace(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={}),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=binding)),
        persistence_mgr=SimpleNamespace(mode=SimpleNamespace(value='oss')),
    )
    loader = MCPLoader(ap)
    session = SimpleNamespace(start=AsyncMock(), shutdown=AsyncMock(), server_name='docs')
    loader.load_mcp_server = AsyncMock(return_value=session)

    await loader._host_mcp_server(_CONTEXT, {'name': 'docs', 'uuid': 'srv-a'})

    session.start.assert_awaited_once()
    assert loader.sessions[('instance-a', 'workspace-a', 1, 'docs')] is session


@pytest.mark.asyncio
async def test_mcp_cloud_loading_requires_instance_discovery_and_tenant_uow():
    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={}),
        workspace_service=SimpleNamespace(),
        persistence_mgr=SimpleNamespace(mode=SimpleNamespace(value='cloud_runtime'), execute_async=AsyncMock()),
    )
    loader = MCPLoader(ap)

    with pytest.raises(RuntimeError, match='explicit instance discovery and tenant UoWs'):
        await loader.load_mcp_servers_from_db()
