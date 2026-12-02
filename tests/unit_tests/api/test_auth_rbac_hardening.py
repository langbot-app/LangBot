from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy

from langbot.pkg.api.authz import Permission, permissions_for_role
from langbot.pkg.api.http.service import totp as totp_module
from langbot.pkg.api.http.service.apikey import ApiKeyService
from langbot.pkg.api.http.service.totp import TotpAlreadyEnrolledError, TotpInvalidCodeError, TotpService
from langbot.pkg.api.http.service.user import UserService
from langbot.pkg.entity.persistence.apikey import ApiKeyStatus
from langbot.pkg.workspace.collaboration import (
    InvitationError,
    MembershipPermissionError,
    WorkspaceCollaborationService,
)
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


pytestmark = pytest.mark.asyncio


class _AsyncContext:
    def __init__(self, value=None):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _SessionFactory:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return _AsyncContext(self.session)


class _ScalarResult:
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        return iter(self.rows)


def _totp_credential(*, confirmed_at=None, disabled_at=None):
    return SimpleNamespace(
        uuid='credential-1',
        account_uuid='account-1',
        secret_ciphertext='ciphertext',
        key_version=1,
        algorithm='SHA1',
        digits=6,
        period=30,
        confirmed_at=confirmed_at,
        disabled_at=disabled_at,
        last_used_counter=None,
    )


def _totp_service_with_session(results):
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=results),
        begin=Mock(side_effect=lambda: _AsyncContext()),
        add=Mock(),
        commit=AsyncMock(),
    )
    service = TotpService(SimpleNamespace())
    service._session_factory = lambda: _SessionFactory(session)
    return service, session


def test_totp_rejects_non_ascii_code_before_constant_time_compare():
    service = TotpService(SimpleNamespace())

    with pytest.raises(TotpInvalidCodeError):
        service._verify_counter(_totp_credential(), '１２３４５６')


async def test_totp_counter_compare_and_set_loss_is_rejected():
    service, session = _totp_service_with_session([SimpleNamespace(rowcount=0)])
    service.get_credential = AsyncMock(return_value=_totp_credential(confirmed_at=datetime.datetime.now()))
    service._verify_counter = Mock(return_value=42)

    with pytest.raises(TotpInvalidCodeError):
        await service.verify_code('account-1', '123456')

    statement = session.execute.await_args.args[0]
    assert isinstance(statement, sqlalchemy.sql.dml.Update)


async def test_totp_confirmation_compare_and_set_loss_does_not_mint_recovery_codes():
    service, _session = _totp_service_with_session([SimpleNamespace(rowcount=0)])
    service.get_credential = AsyncMock(return_value=_totp_credential())
    service._verify_counter = Mock(return_value=42)
    service._store_recovery_codes = Mock()

    with pytest.raises(TotpAlreadyEnrolledError):
        await service.confirm_enrollment('account-1', '123456')

    service._store_recovery_codes.assert_not_called()


async def test_totp_enrollment_and_disable_preserve_historical_disabled_at_rows(monkeypatch):
    monkeypatch.setattr(totp_module, '_generate_totp_secret', lambda: 'JBSWY3DPEHPK3PXP')
    monkeypatch.setattr(totp_module, 'render_totp_qr_data_url', lambda _uri: 'data:image/png;base64,test')

    service, session = _totp_service_with_session([SimpleNamespace(rowcount=1), SimpleNamespace(rowcount=1)])
    service.get_credential = AsyncMock(return_value=None)
    service._fernet = lambda: SimpleNamespace(encrypt=lambda _value: b'ciphertext')

    await service.begin_enrollment('account-1', 'user@example.com')
    begin_statement = session.execute.await_args_list[0].args[0]
    assert 'disabled_at IS NULL' in str(begin_statement.compile())

    active = _totp_credential(confirmed_at=datetime.datetime.now())
    service.get_credential = AsyncMock(return_value=active)
    service.verify_code = AsyncMock(return_value=True)
    session.execute.reset_mock()
    session.execute.side_effect = [SimpleNamespace(rowcount=1), SimpleNamespace(rowcount=1)]

    assert await service.disable('account-1', code='123456') is True
    disable_statement = session.execute.await_args_list[0].args[0]
    assert 'disabled_at IS NULL' in str(disable_statement.compile())


async def test_totp_disable_reports_a_compare_and_set_loss():
    service, _session = _totp_service_with_session([SimpleNamespace(rowcount=0), SimpleNamespace(rowcount=1)])
    service.get_credential = AsyncMock(return_value=_totp_credential(confirmed_at=datetime.datetime.now()))
    service.verify_code = AsyncMock(return_value=True)

    assert await service.disable('account-1', code='123456') is False


async def test_malformed_non_ascii_recovery_digest_fails_closed():
    row = SimpleNamespace(id=1, salt='salt', iterations=1, digest='恢复码')
    scalar_result = _ScalarResult((row,))
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=scalar_result),
        execute=AsyncMock(),
        commit=AsyncMock(),
    )
    service = TotpService(SimpleNamespace())
    service._session_factory = lambda: _SessionFactory(session)

    assert await service.use_recovery_code('account-1', 'A' * 16) is False
    session.execute.assert_not_awaited()


async def test_global_api_key_non_ascii_input_fails_closed_without_type_error():
    persistence_mgr = SimpleNamespace(execute_async=AsyncMock())
    application = SimpleNamespace(
        persistence_mgr=persistence_mgr,
        instance_config=SimpleNamespace(data={'api': {'global_api_key': 'configured-secret'}}),
        workspace_service=SimpleNamespace(
            policy=SimpleNamespace(multi_workspace_enabled=False),
            get_local_execution_binding=AsyncMock(),
        ),
    )

    assert await ApiKeyService(application).authenticate_api_key('密碼🔐') is None
    persistence_mgr.execute_async.assert_not_awaited()


async def test_public_totp_challenge_is_never_bound_to_an_account():
    totp_service = TotpService(SimpleNamespace())
    user_service = UserService(SimpleNamespace(totp_service=totp_service))
    user_service.get_user_by_email = AsyncMock(return_value=SimpleNamespace(uuid='account-1'))

    challenge_token = await user_service.issue_uniform_totp_login_challenge('user@example.com')

    assert challenge_token not in totp_service._challenges
    assert (
        await user_service.verify_totp_second_factor(
            'user@example.com',
            '123456',
            challenge_token=challenge_token,
        )
        is False
    )


@pytest.mark.parametrize(
    ('status', 'expires_at'),
    [
        (ApiKeyStatus.REVOKED.value, None),
        (ApiKeyStatus.ACTIVE.value, datetime.datetime(2000, 1, 1)),
    ],
)
async def test_api_key_authentication_rejects_revoked_and_expired_keys(status, expires_at):
    key = SimpleNamespace(
        id=1,
        uuid='key-1',
        workspace_uuid='workspace-a',
        key_hash='hash',
        status=status,
        expires_at=expires_at,
        scopes=[Permission.RESOURCE_VIEW.value],
    )
    first = Mock(first=Mock(return_value=key))
    second = Mock(first=Mock(return_value=key))
    persistence_mgr = SimpleNamespace(
        execute_async=AsyncMock(side_effect=[first, second]),
        current_session=Mock(return_value=None),
    )
    application = SimpleNamespace(
        persistence_mgr=persistence_mgr,
        instance_config=SimpleNamespace(data={'api': {'global_api_key': ''}}),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock()),
    )

    assert await ApiKeyService(application).authenticate_api_key('lbk_test') is None
    application.workspace_service.get_execution_binding.assert_not_awaited()


async def test_api_key_expiry_is_rechecked_after_workspace_binding():
    key = SimpleNamespace(
        id=1,
        uuid='key-1',
        workspace_uuid='workspace-a',
        key_hash='hash',
        status=ApiKeyStatus.ACTIVE.value,
        expires_at=datetime.datetime(2025, 1, 1),
        scopes=[Permission.RESOURCE_VIEW.value],
    )
    first = Mock(first=Mock(return_value=key))
    second = Mock(first=Mock(return_value=key))
    persistence_mgr = SimpleNamespace(
        execute_async=AsyncMock(side_effect=[first, second]),
        current_session=Mock(return_value=None),
    )
    workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(return_value=SimpleNamespace(workspace_uuid='workspace-a')),
    )
    application = SimpleNamespace(
        persistence_mgr=persistence_mgr,
        instance_config=SimpleNamespace(data={'api': {'global_api_key': ''}}),
        workspace_service=workspace_service,
    )
    service = ApiKeyService(application)
    service._utcnow = Mock(side_effect=[datetime.datetime(2024, 12, 31), datetime.datetime(2025, 1, 2)])

    assert await service.authenticate_api_key('lbk_test') is None
    workspace_service.get_execution_binding.assert_awaited_once_with('workspace-a')
    assert persistence_mgr.execute_async.await_count == 2


def test_rbac_role_matrix_does_not_give_viewers_member_management_or_deletion():
    viewer_permissions = permissions_for_role('viewer')

    assert Permission.MEMBER_INVITE.value not in viewer_permissions
    assert Permission.MEMBER_UPDATE_ROLE.value not in viewer_permissions
    assert Permission.MEMBER_REMOVE.value not in viewer_permissions
    assert Permission.WORKSPACE_DELETE.value not in viewer_permissions


def test_admin_cannot_manage_a_workspace_owner():
    service = WorkspaceCollaborationService(SimpleNamespace(), SimpleNamespace(policy=SimpleNamespace()))
    actor = SimpleNamespace(role='admin')
    target = SimpleNamespace(role='owner')

    with pytest.raises(MembershipPermissionError):
        service._require_can_manage_target(actor, target)


async def test_member_listing_rejects_inactive_workspace_before_reading_members():
    service = WorkspaceCollaborationService(SimpleNamespace(), SimpleNamespace(policy=SimpleNamespace()))
    service._require_active_workspace = AsyncMock(side_effect=WorkspaceNotFoundError('Workspace not found'))
    service._load_actor = AsyncMock()

    with pytest.raises(WorkspaceNotFoundError):
        await service.list_members(
            'workspace-suspended',
            SimpleNamespace(workspace_uuid='workspace-suspended', account_uuid='account-1', status='active'),
            session=SimpleNamespace(),
        )

    service._load_actor.assert_not_awaited()


async def test_invitation_inspection_rejects_a_workspace_from_another_instance():
    service = WorkspaceCollaborationService(
        SimpleNamespace(),
        SimpleNamespace(instance_uuid='instance-a', policy=SimpleNamespace()),
    )
    invitation = SimpleNamespace(
        workspace_uuid='workspace-b',
        status='pending',
        expires_at=datetime.datetime(2099, 1, 1),
    )
    service._get_invitation_by_token = AsyncMock(return_value=invitation)
    session = SimpleNamespace(
        get=AsyncMock(
            return_value=SimpleNamespace(
                instance_uuid='instance-b',
                status='active',
            )
        )
    )

    with pytest.raises(InvitationError):
        await service.inspect_invitation('lbi_test', session=session)


async def test_totp_disable_does_not_delete_recovery_codes_when_cas_fails(monkeypatch):
    service = TotpService(SimpleNamespace())
    credential = SimpleNamespace(uuid='old-cred', account_uuid='account-a', confirmed_at=datetime.datetime(2026, 1, 1))
    monkeypatch.setattr(service, 'get_credential', AsyncMock(return_value=credential))
    monkeypatch.setattr(service, 'verify_code', AsyncMock(return_value=True))
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(rowcount=0)),
        begin=Mock(return_value=_AsyncContext()),
    )
    monkeypatch.setattr(service, '_session_factory', lambda: lambda: _AsyncContext(session))

    assert await service.disable('account-a', code='123456') is False
    # Only the conditional UPDATE should run; recovery codes for a concurrently rotated factor stay untouched.
    assert session.execute.await_count == 1
    assert session.execute.await_args.args[0].is_update
