from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import jwt
import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.mcp import (
    MCPService,
    _is_sensitive_config_key,
    _validate_mcp_mode,
    redact_mcp_secrets,
    restore_mcp_secret_placeholders,
    unfilled_mcp_placeholders,
)
from langbot.pkg.api.http.service.totp import TotpRequiredError
from langbot.pkg.api.http.service.user import AccountDisabledError, UserService
from langbot.pkg.entity.persistence.user import AccountStatus


pytestmark = pytest.mark.asyncio

_WORKSPACE = 'workspace-a'
_INSTANCE = 'instance-a'


def _user_service() -> UserService:
    ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={'system': {'jwt': {'secret': 'test-secret', 'expire': 300}}},
        ),
        workspace_service=SimpleNamespace(
            instance_uuid=_INSTANCE,
            policy=SimpleNamespace(multi_workspace_enabled=False),
        ),
    )
    return UserService(ap)


def _mcp_context(
    workspace_uuid: str = _WORKSPACE,
    instance_uuid: str = _INSTANCE,
    placement_generation: int = 1,
) -> ExecutionContext:
    return ExecutionContext(
        instance_uuid=instance_uuid,
        workspace_uuid=workspace_uuid,
        placement_generation=placement_generation,
    )


def _mcp_service(*, binding_instance_uuid: str = _INSTANCE) -> tuple[MCPService, SimpleNamespace]:
    ap = SimpleNamespace(
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid=binding_instance_uuid)),
        ),
    )
    return MCPService(ap), ap


async def test_user_lookup_casefolds_and_trims_email_identity():
    service = _user_service()
    service._identity_scalar = AsyncMock(return_value=None)

    await service.get_user_by_email('  Admin@Example.COM  ')

    statement, identity = service._identity_scalar.await_args.args
    assert identity == 'email:admin@example.com'
    assert 'admin@example.com' in statement.compile().params.values()


async def test_authenticate_verifies_active_account_and_issues_token_after_primary_factors():
    service = _user_service()
    account = SimpleNamespace(
        uuid='account-a',
        user='admin@example.com',
        password='argon-hash',
        status=AccountStatus.ACTIVE.value,
        projection_revision=4,
    )
    service.get_user_by_email = AsyncMock(return_value=account)
    service._verify_password = AsyncMock()
    service.generate_jwt_token = AsyncMock(return_value='session-token')

    assert await service.authenticate('admin@example.com', 'correct-password') == 'session-token'
    service._verify_password.assert_awaited_once_with('argon-hash', 'correct-password')
    service.generate_jwt_token.assert_awaited_once_with(account)


async def test_authenticate_rejects_disabled_account_before_password_verification():
    service = _user_service()
    account = SimpleNamespace(
        uuid='account-a',
        user='admin@example.com',
        password='argon-hash',
        status=AccountStatus.DISABLED.value,
    )
    service.get_user_by_email = AsyncMock(return_value=account)
    service._verify_password = AsyncMock()

    with pytest.raises(AccountDisabledError, match='Account is disabled'):
        await service.authenticate('admin@example.com', 'correct-password')

    service._verify_password.assert_not_awaited()


async def test_authenticate_requires_enrolled_totp_before_jwt_issuance():
    service = _user_service()
    account = SimpleNamespace(
        uuid='account-a',
        user='admin@example.com',
        password='argon-hash',
        status=AccountStatus.ACTIVE.value,
    )
    totp = SimpleNamespace(is_enrolled=AsyncMock(return_value=True), verify_code=AsyncMock())
    service.ap.totp_service = totp
    service.get_user_by_email = AsyncMock(return_value=account)
    service._verify_password = AsyncMock()
    service.generate_jwt_token = AsyncMock(return_value='must-not-be-issued')

    with pytest.raises(TotpRequiredError, match='second factor is required'):
        await service.authenticate('admin@example.com', 'correct-password')

    totp.verify_code.assert_not_awaited()
    service.generate_jwt_token.assert_not_awaited()


async def test_authenticate_passes_recovery_permission_to_totp_verification():
    service = _user_service()
    account = SimpleNamespace(
        uuid='account-a',
        user='admin@example.com',
        password='argon-hash',
        status=AccountStatus.ACTIVE.value,
    )
    totp = SimpleNamespace(
        is_enrolled=AsyncMock(return_value=True),
        verify_code=AsyncMock(return_value=True),
    )
    service.ap.totp_service = totp
    service.get_user_by_email = AsyncMock(return_value=account)
    service._verify_password = AsyncMock()
    service.generate_jwt_token = AsyncMock(return_value='session-token')

    assert await service.authenticate('admin@example.com', 'password', 'recovery-code') == 'session-token'
    totp.verify_code.assert_awaited_once_with('account-a', 'recovery-code', allow_recovery=True)


async def test_jwt_claims_bind_instance_account_and_revision():
    service = _user_service()
    account = SimpleNamespace(
        uuid='account-a',
        user='admin@example.com',
        status=AccountStatus.ACTIVE.value,
        projection_revision=7,
    )

    token = await service.generate_jwt_token(account)
    claims = jwt.decode(
        token,
        'test-secret',
        algorithms=['HS256'],
        issuer='langbot-core',
        audience='langbot-instance:instance-a',
    )

    assert claims['sub'] == 'account-a'
    assert claims['user'] == 'admin@example.com'
    assert claims['account_revision'] == 7

    service.get_user_by_uuid = AsyncMock(return_value=account)
    assert await service.get_authenticated_account(token) is account

    account.projection_revision = 8
    with pytest.raises(ValueError, match='token revision is stale'):
        await service.get_authenticated_account(token)


async def test_oauth_state_is_single_use_and_bound_to_its_purpose():
    service = _user_service()
    state = await service.issue_space_oauth_state('login', ttl_seconds=3600)

    with pytest.raises(ValueError, match='Invalid or expired OAuth state'):
        await service.consume_space_oauth_state(state, 'bind')
    with pytest.raises(ValueError, match='Invalid or expired OAuth state'):
        await service.consume_space_oauth_state(state, 'login')


async def test_passkey_challenge_is_single_use_and_expires_without_sleep():
    service = _user_service()
    token, challenge = await service.issue_passkey_challenge(
        'auth',
        'localhost',
        'http://localhost:3000',
    )

    consumed = await service.consume_passkey_challenge(token, 'auth')
    assert consumed.challenge == challenge
    with pytest.raises(ValueError, match='Invalid or expired passkey challenge'):
        await service.consume_passkey_challenge(token, 'auth')

    expired_token, _ = await service.issue_passkey_challenge(
        'auth',
        'localhost',
        'http://localhost:3000',
        ttl_seconds=0,
    )
    with pytest.raises(ValueError, match='Invalid or expired passkey challenge'):
        await service.consume_passkey_challenge(expired_token, 'auth')


async def test_reset_password_normalizes_identity_and_never_persists_plaintext():
    service = _user_service()
    service._hash_password = AsyncMock(return_value='new-argon-hash')
    service._identity_execute = AsyncMock()

    await service.reset_password('  Admin@Example.COM  ', 'new-password')

    statement, identity = service._identity_execute.await_args.args
    assert identity == 'email:admin@example.com'
    assert statement.compile().params['password'] == 'new-argon-hash'
    assert 'new-password' not in str(statement.compile().params.values())


async def test_workspace_owner_lookup_requires_active_owner_membership_in_requested_workspace():
    service = _user_service()
    service.ap.persistence_mgr = SimpleNamespace(current_session=Mock(return_value=None))
    service._identity_scalar = AsyncMock(return_value=None)

    await service.get_workspace_owner('workspace-requested')

    statement, identity = service._identity_scalar.await_args.args
    params = statement.compile().params
    assert identity == 'workspace-owner:workspace-requested'
    assert 'workspace-requested' in params.values()
    assert 'owner' in params.values()
    assert 'active' in params.values()


@pytest.mark.parametrize('mode', ['stdio', 'remote', 'sse', 'http'])
def test_mcp_accepts_only_documented_transport_modes(mode):
    _validate_mcp_mode(mode)


@pytest.mark.parametrize('mode', [None, '', 'streamable_http', 'shell', [], {}])
def test_mcp_rejects_unknown_transport_modes(mode):
    with pytest.raises(ValueError, match='MCP server mode must be one of'):
        _validate_mcp_mode(mode)


@pytest.mark.parametrize(
    ('key', 'sensitive'),
    [
        ('Authorization', True),
        ('accessToken', True),
        ('database-url', True),
        ('public_key', False),
        ('TOKENIZER', False),
    ],
)
def test_mcp_sensitive_key_classifier_preserves_public_configuration(key, sensitive):
    assert _is_sensitive_config_key(key) is sensitive


def test_mcp_redaction_masks_nested_secrets_and_does_not_mutate_source():
    source = {
        'name': 'weather',
        'extra_args': {
            'url': 'https://user:password@mcp.example.test/mcp?api_key=url-secret&region=sg',
            'headers': {'Authorization': 'Bearer header-secret', 'Accept': 'application/json'},
            'env': {'ACCESS_TOKEN': 'env-secret', 'TOKENIZER': 'public-model'},
            'credentials': {'username': 'service-user', 'password': 'db-secret'},
            'public_key': 'public-material',
        },
    }
    original = copy.deepcopy(source)

    redacted = redact_mcp_secrets(source)

    assert redacted['extra_args']['url'] == 'https://***@mcp.example.test/mcp?api_key=***&region=sg'
    assert redacted['extra_args']['headers'] == {'Authorization': '***', 'Accept': 'application/json'}
    assert redacted['extra_args']['env'] == {'ACCESS_TOKEN': '***', 'TOKENIZER': 'public-model'}
    assert redacted['extra_args']['credentials'] == {'username': '***', 'password': '***'}
    assert redacted['extra_args']['public_key'] == 'public-material'
    assert source == original


def test_mcp_masked_update_restores_secrets_but_keeps_replace_and_clear():
    current = {
        'extra_args': {
            'url': 'https://user:password@mcp.example.test/mcp?token=url-secret&region=sg',
            'headers': {'Authorization': 'Bearer old-secret', 'X-API-Key': 'old-api-key'},
        }
    }
    submitted = redact_mcp_secrets(current)
    submitted['extra_args']['headers']['X-API-Key'] = 'new-api-key'
    submitted['extra_args']['headers']['Authorization'] = '***'
    submitted['extra_args']['url'] = 'https://***@mcp.example.test/mcp?token=***&region=us'

    restored = restore_mcp_secret_placeholders(submitted, current)

    assert restored == {
        'extra_args': {
            'url': 'https://user:password@mcp.example.test/mcp?token=url-secret&region=us',
            'headers': {'Authorization': 'Bearer old-secret', 'X-API-Key': 'new-api-key'},
        }
    }


def test_mcp_masked_new_secret_fails_closed():
    with pytest.raises(ValueError, match='Masked MCP secret has no existing value'):
        restore_mcp_secret_placeholders({'extra_args': {'headers': {'Authorization': '***'}}}, {})


def test_mcp_placeholder_reporting_returns_names_without_secret_values():
    assert unfilled_mcp_placeholders(
        {
            'url': 'https://mcp.example.test/mcp?token=${TOKEN}&region=sg',
            'headers': {'Authorization': 'Bearer ${TOKEN}', 'X-Api-Key': '${API_KEY}'},
        }
    ) == ['TOKEN', 'API_KEY']
    assert unfilled_mcp_placeholders({'url': 'https://mcp.example.test/mcp'}) == []
    assert unfilled_mcp_placeholders(None) == []


@pytest.mark.parametrize(
    'context',
    [
        _mcp_context(instance_uuid='', placement_generation=1),
        _mcp_context(placement_generation=0),
        _mcp_context(placement_generation=True),
        _mcp_context(placement_generation='1'),
    ],
)
async def test_mcp_execution_context_requires_fenced_instance_and_generation(context):
    service, ap = _mcp_service()

    with pytest.raises(ValueError, match='explicit fenced execution context'):
        await service._execution_context(context)

    ap.workspace_service.get_execution_binding.assert_not_awaited()


async def test_mcp_execution_context_rejects_a_binding_for_another_instance():
    service, ap = _mcp_service(binding_instance_uuid='instance-b')

    with pytest.raises(ValueError, match='belongs to another LangBot instance'):
        await service._execution_context(_mcp_context())

    ap.workspace_service.get_execution_binding.assert_awaited_once_with(_WORKSPACE, expected_generation=1)


async def test_mcp_server_lookup_keeps_workspace_predicate():
    service, ap = _mcp_service()
    ap.persistence_mgr = SimpleNamespace(execute_async=AsyncMock(return_value=SimpleNamespace(first=lambda: None)))

    assert await service._get_mcp_server_by_uuid_raw(_mcp_context(), 'server-a') is None

    statement = ap.persistence_mgr.execute_async.await_args.args[0]
    assert _WORKSPACE in statement.compile().params.values()
    assert 'server-a' in statement.compile().params.values()


async def test_mcp_create_ignores_caller_workspace_and_binds_execution_workspace():
    service, ap = _mcp_service()
    ap.instance_config = SimpleNamespace(data={'system': {'limitation': {'max_extensions': -1}}})
    ap.tool_mgr = SimpleNamespace(mcp_tool_loader=None)
    ap.persistence_mgr = SimpleNamespace(
        execute_async=AsyncMock(
            side_effect=[
                SimpleNamespace(first=lambda: None),
                SimpleNamespace(),
                SimpleNamespace(first=lambda: None),
            ]
        ),
    )

    await service.create_mcp_server(
        _mcp_context(),
        {'name': '  Weather  ', 'mode': 'remote', 'workspace_uuid': 'attacker-workspace'},
    )

    insert_statement = ap.persistence_mgr.execute_async.await_args_list[1].args[0]
    params = insert_statement.compile().params
    assert params['workspace_uuid'] == _WORKSPACE
    assert params['name'] == 'Weather'
    assert 'attacker-workspace' not in params.values()


async def test_mcp_update_discards_caller_identity_fields_and_scopes_write():
    service, ap = _mcp_service()
    old_server = {'uuid': 'server-a', 'name': 'Weather', 'enable': True, 'mode': 'remote'}
    ap.persistence_mgr = SimpleNamespace(
        execute_async=AsyncMock(
            side_effect=[
                SimpleNamespace(first=lambda: old_server),
                SimpleNamespace(rowcount=1),
            ]
        ),
        serialize_model=Mock(return_value=old_server),
    )
    ap.tool_mgr = SimpleNamespace(mcp_tool_loader=None)

    await service.update_mcp_server(
        _mcp_context(),
        'server-a',
        {'uuid': 'attacker-server', 'workspace_uuid': 'attacker-workspace', 'enable': False},
    )

    update_statement = ap.persistence_mgr.execute_async.await_args_list[1].args[0]
    params = update_statement.compile().params
    assert 'attacker-server' not in params.values()
    assert 'attacker-workspace' not in params.values()
    assert _WORKSPACE in params.values()
    assert 'server-a' in params.values()


async def test_mcp_delete_scopes_row_and_cleans_matching_runtime_session():
    service, ap = _mcp_service()
    server = {'uuid': 'server-a', 'name': 'Weather', 'enable': True}
    ap.persistence_mgr = SimpleNamespace(
        execute_async=AsyncMock(
            side_effect=[
                SimpleNamespace(first=lambda: server),
                SimpleNamespace(rowcount=1),
            ]
        ),
        serialize_model=Mock(return_value=server),
    )
    loader = SimpleNamespace(has_session=Mock(return_value=True), remove_mcp_server=AsyncMock())
    ap.tool_mgr = SimpleNamespace(mcp_tool_loader=loader)

    await service.delete_mcp_server(_mcp_context(), 'server-a')

    delete_statement = ap.persistence_mgr.execute_async.await_args_list[1].args[0]
    params = delete_statement.compile().params
    assert _WORKSPACE in params.values()
    assert 'server-a' in params.values()
    loader.remove_mcp_server.assert_awaited_once_with(_mcp_context(), 'Weather')
