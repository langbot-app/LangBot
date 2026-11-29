"""Characterize MCP, session, and Codex authorization context boundaries."""

from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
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


def test_codex_config_normalizes_chatgpt_auth_inputs():
    config = {'requester': 'openai-codex', 'base_url': '', 'api_keys': ''}

    validate_config(config)

    assert config['base_url'] == 'https://chatgpt.com/backend-api/codex'
    assert config['api_keys'] == []


def test_codex_tokens_extract_account_and_reuse_refresh_token():
    access = _jwt({'https://api.openai.com/auth': {'chatgpt_account_id': 'account-a'}})
    result = _tokens({'access_token': access, 'expires_in': 300}, {'refresh_token': 'refresh-a'})

    assert result['account_id'] == 'account-a'
    assert result['refresh_token'] == 'refresh-a'
    assert result['access_token'] == access


def test_codex_tokens_rejects_missing_or_expired_authorization():
    access = _jwt({'https://api.openai.com/auth': {'chatgpt_account_id': 'account-a'}})
    cases = [
        {'access_token': access, 'expires_in': 300},
        {'refresh_token': 'refresh-a', 'expires_in': 300},
        {'access_token': _jwt({}), 'refresh_token': 'refresh-a', 'expires_in': 300},
        {'access_token': access, 'refresh_token': 'refresh-a', 'expires_in': 0},
        {'access_token': access, 'refresh_token': 'refresh-a', 'expires_in': 'invalid'},
    ]

    for payload in cases:
        with pytest.raises(ValueError, match='incomplete authorization'):
            _tokens(payload)


@pytest.mark.asyncio
async def test_codex_storage_errors_are_redacted_for_execute_and_read():
    secret = 'access_token=super-secret'
    auth = CodexAuth(
        SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=AsyncMock(side_effect=RuntimeError(secret))))
    )

    with pytest.raises(ValueError, match='credential storage failed') as execute_error:
        await auth._execute(Mock())
    assert secret not in str(execute_error.value)

    auth._execute = AsyncMock(return_value=SimpleNamespace(first=Mock(side_effect=RuntimeError(secret))))
    with pytest.raises(ValueError, match='credential storage failed') as read_error:
        await auth._read('workspace-a', 'provider-a')
    assert secret not in str(read_error.value)

    auth._execute = AsyncMock(
        return_value=SimpleNamespace(first=Mock(return_value=SimpleNamespace(_mapping={'payload': {}})))
    )
    assert await auth._read('workspace-a', 'provider-a') == {'payload': {}}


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


@pytest.mark.asyncio
async def test_codex_access_uses_valid_cached_tokens_without_refresh():
    auth = CodexAuth(SimpleNamespace(persistence_mgr=SimpleNamespace()))
    tokens = {
        'access_token': 'access-a',
        'refresh_token': 'refresh-a',
        'account_id': 'account-a',
        'expires_at': 9999999999,
    }
    auth._provider = AsyncMock(return_value='workspace-a')
    auth._read = AsyncMock(return_value={'payload': {'tokens': tokens}})
    auth._lease = Mock(side_effect=AssertionError('cached credentials should not acquire a lease'))

    assert await auth.access(_CONTEXT, 'provider-a') == tokens
    auth._provider.assert_awaited_once_with(_CONTEXT, 'provider-a')


@pytest.mark.asyncio
async def test_codex_access_rejects_invalid_cached_credentials():
    auth = CodexAuth(SimpleNamespace(persistence_mgr=SimpleNamespace()))
    auth._provider = AsyncMock(return_value='workspace-a')
    auth._read = AsyncMock(return_value={'payload': {'invalid': True}})

    with pytest.raises(ValueError, match='ChatGPT sign-in required'):
        await auth.access(_CONTEXT, 'provider-a')


@pytest.mark.asyncio
async def test_codex_disconnect_and_cancel_use_authorized_workspace_and_empty_cache():
    auth = CodexAuth(SimpleNamespace(persistence_mgr=SimpleNamespace()))
    auth._provider = AsyncMock(return_value='workspace-a')
    auth._execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))

    await auth.disconnect(_request_context(), 'provider-a')
    auth._provider.assert_awaited_once_with(_request_context(), 'provider-a', user=True)
    auth._execute.assert_awaited_once()

    auth._provider.reset_mock()
    auth._read = AsyncMock(return_value=None)
    await auth.cancel(_request_context(), 'provider-a', 'authorization-a')
    auth._provider.assert_awaited_once_with(_request_context(), 'provider-a', user=True)
    auth._read.assert_awaited_once_with('workspace-a', 'provider-a')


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


@pytest.mark.parametrize('bot_uuid', ['', '   ', None])
def test_session_key_rejects_missing_bot_uuid_with_trusted_context(bot_uuid, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sessionmgr, 'get_query_execution_context', Mock(return_value=_CONTEXT))
    with pytest.raises(ExecutionContextRequiredError, match='Query.bot_uuid is required for session lookup'):
        sessionmgr._query_session_key(_query(context=_CONTEXT, bot_uuid=bot_uuid))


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
    old_session = SimpleNamespace(shutdown=AsyncMock(), server_name='docs')
    loader.sessions[('instance-a', 'workspace-a', 1, 'docs')] = old_session
    session = SimpleNamespace(start=AsyncMock(), shutdown=AsyncMock(), server_name='docs')
    loader.load_mcp_server = AsyncMock(return_value=session)

    await loader._host_mcp_server(_CONTEXT, {'name': 'docs', 'uuid': 'srv-a'})

    session.start.assert_awaited_once()
    old_session.shutdown.assert_awaited_once()
    assert loader.sessions[('instance-a', 'workspace-a', 1, 'docs')] is session


@pytest.mark.asyncio
async def test_mcp_host_logs_start_failure_after_replacing_session():
    binding = SimpleNamespace(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={}),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=binding)),
        persistence_mgr=SimpleNamespace(mode=SimpleNamespace(value='oss')),
    )
    loader = MCPLoader(ap)
    old_session = SimpleNamespace(shutdown=AsyncMock(), server_name='docs')
    loader.sessions[('instance-a', 'workspace-a', 1, 'docs')] = old_session
    session = SimpleNamespace(
        start=AsyncMock(side_effect=RuntimeError('start failed')), shutdown=AsyncMock(), server_name='docs'
    )
    loader.load_mcp_server = AsyncMock(return_value=session)

    await loader._host_mcp_server(_CONTEXT, {'name': 'docs', 'uuid': 'srv-a'})

    old_session.shutdown.assert_awaited_once()
    ap.logger.error.assert_called_once()
    assert loader.sessions[('instance-a', 'workspace-a', 1, 'docs')] is session


@pytest.mark.asyncio
async def test_mcp_cloud_loading_uses_each_tenant_uow_and_dispatches_bound_server(monkeypatch: pytest.MonkeyPatch):
    import asyncio

    binding = SimpleNamespace(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
    server = SimpleNamespace(uuid='srv-a', workspace_uuid='workspace-a')
    result = SimpleNamespace(all=Mock(return_value=[server]))
    tenant_workspaces = []

    @asynccontextmanager
    async def tenant_uow(workspace_uuid):
        tenant_workspaces.append(workspace_uuid)
        yield

    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={}),
        workspace_service=SimpleNamespace(
            list_active_execution_bindings=AsyncMock(return_value=[binding]),
        ),
        persistence_mgr=SimpleNamespace(
            mode=SimpleNamespace(value='cloud_runtime'),
            tenant_uow=tenant_uow,
            serialize_model=Mock(return_value={'name': 'docs', 'uuid': 'srv-a', 'mode': 'sse', 'enable': True}),
            execute_async=AsyncMock(return_value=result),
        ),
    )
    loader = MCPLoader(ap)
    loader._reset_runtime_state = AsyncMock()
    loader._host_server_configs_bounded = AsyncMock()
    tasks = []

    def create_task(coro, **_kwargs):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setitem(loader.load_mcp_servers_from_db.__globals__, 'create_detached_task', create_task)
    monkeypatch.setattr(loader, '_track_host_dispatch_task', Mock())

    await loader.load_mcp_servers_from_db()
    await asyncio.gather(*tasks)

    assert tenant_workspaces == ['workspace-a']
    loader._host_server_configs_bounded.assert_awaited_once_with(
        [
            (
                _CONTEXT,
                {'name': 'docs', 'uuid': 'srv-a', 'mode': 'sse', 'enable': True},
            )
        ]
    )


@pytest.mark.asyncio
async def test_mcp_loading_skips_server_when_binding_lookup_fails():
    server = SimpleNamespace(uuid='srv-a', workspace_uuid='workspace-a')
    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={}),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(side_effect=RuntimeError('binding unavailable')),
        ),
        persistence_mgr=SimpleNamespace(
            mode=SimpleNamespace(value='oss'),
            serialize_model=Mock(return_value={'name': 'docs', 'uuid': 'srv-a'}),
            execute_async=AsyncMock(return_value=SimpleNamespace(all=Mock(return_value=[server]))),
        ),
    )
    loader = MCPLoader(ap)
    loader._reset_runtime_state = AsyncMock()
    loader._host_server_configs_bounded = AsyncMock()

    await loader.load_mcp_servers_from_db()

    loader._host_server_configs_bounded.assert_not_awaited()
    ap.logger.warning.assert_called_once()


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
