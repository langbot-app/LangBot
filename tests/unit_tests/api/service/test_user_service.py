"""User directory, account lifecycle and existing authentication contracts."""

from __future__ import annotations

import asyncio
import datetime
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
import sqlalchemy as sa
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.user import ControlPlaneDirectoryRequiredError, UserService
from langbot.pkg.entity.errors.account import (
    AccountEmailMismatchError,
    SpaceAccountBindingRequiredError,
    SpaceAccountNotRegisteredError,
)
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.user import AccountSource, AccountStatus, User
from langbot.pkg.entity.persistence.workspace import (
    MembershipRole,
    MembershipStatus,
    Workspace,
    WorkspaceExecutionState,
    WorkspaceMembership,
)
from langbot.pkg.i18n.workspace import get_workspace_timezone_setting
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.utils import constants
from langbot.pkg.utils.bounded_executor import BlockingWorkCapacityError
from langbot.pkg.workspace.collaboration import WorkspaceCollaborationService
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from langbot.pkg.workspace.policy import CloudWorkspacePolicy
from langbot.pkg.workspace.service import WorkspaceService


pytestmark = pytest.mark.asyncio


@pytest.fixture
async def users(monkeypatch):
    """Only the external Space provider refresh is recorded."""
    monkeypatch.setattr(constants, 'edition', 'community')
    app = SimpleNamespace(
        logger=logging.getLogger(__name__),
        provider_service=SimpleNamespace(update_space_model_provider_api_keys=AsyncMock()),
    )
    engine = create_async_engine('sqlite+aiosqlite://')
    db = app.persistence_mgr = PersistenceManager(app)
    db.db = SimpleNamespace(get_engine=lambda: engine)
    app.workspace_service = WorkspaceService(app, instance_uuid='directory-test')
    app.workspace_collaboration_service = WorkspaceCollaborationService(app, app.workspace_service)
    try:
        async with engine.begin() as conn:
            for entity in (User, Workspace, WorkspaceMembership, WorkspaceExecutionState, WorkspaceMetadata):
                await conn.run_sync(entity.__table__.create)
        yield UserService(app)
    finally:
        await engine.dispose()


async def seed(users, key, **fields):
    email = f'{key}@example.com'
    row = dict(uuid=key, user=email, normalized_email=email, account_type='local', password='local-marker')
    await users.ap.persistence_mgr.execute_async(sa.insert(User).values({**row, **fields}))


async def sync_space(users, subject='owner', *, email=None, expires_in=3600, **options):
    return await users.create_or_update_space_user(
        space_account_uuid=subject,
        email=email or f'{subject}@example.com',
        access_token='fixture-access',
        refresh_token='fixture-refresh',
        api_key='fixture-key',
        expires_in=expires_in,
        **options,
    )


async def test_initialized_and_first_user_follow_the_directory(users):
    assert not await users.is_initialized()
    assert await users.get_first_user() is None
    await seed(users, 'first')
    assert await users.is_initialized()
    assert (await users.get_first_user()).user == 'first@example.com'


async def test_directory_lookups_match_the_requested_identity(users):
    await seed(users, 'neighbor')
    await seed(users, 'main', space_account_uuid='space-main', account_type='space')
    assert (await users.get_user_by_email(' MAIN@Example.COM ')).uuid == 'main'
    assert (await users.get_user_by_space_account_uuid('space-main')).uuid == 'main'
    assert (await users.get_user_by_uuid('main')).normalized_email == 'main@example.com'
    assert await users.get_user_by_email('missing@example.com') is None
    assert await users.get_user_by_email('') is None
    assert await users.get_user_by_space_account_uuid('missing') is None


async def test_directory_capabilities_follow_active_accounts_in_discovery_scope(users):
    db = users.ap.persistence_mgr
    await seed(users, 'inactive', status=AccountStatus.DISABLED.value, space_account_uuid='old')
    # The persistence manager rejects ordinary reads outside a declared scope in Cloud mode.
    db.mode = PersistenceMode.CLOUD_RUNTIME
    assert await users.get_login_capabilities() == {'password_login_enabled': False, 'space_login_enabled': False}
    async with db.directory_projection_uow(users.ap.workspace_service.instance_uuid):
        await seed(users, 'local')
    assert await users.get_login_capabilities() == {'password_login_enabled': True, 'space_login_enabled': False}
    async with db.directory_projection_uow(users.ap.workspace_service.instance_uuid):
        await seed(users, 'remote', account_type='space', space_account_uuid='space-member', password='')
    assert await users.get_login_capabilities() == {'password_login_enabled': True, 'space_login_enabled': True}
    async with db.directory_projection_uow(users.ap.workspace_service.instance_uuid):
        await db.execute_async(sa.update(User).where(User.uuid == 'local').values(status=AccountStatus.DISABLED.value))
    assert await users.get_login_capabilities() == {'password_login_enabled': False, 'space_login_enabled': True}


async def test_workspace_owner_is_a_live_account_inside_and_outside_a_tenant_transaction(users):
    await seed(users, 'admin')
    await seed(users, 'owner')
    db = users.ap.persistence_mgr
    workspace, _ = await users.ap.workspace_service.bootstrap_local_account('owner')
    await db.execute_async(
        sa.insert(WorkspaceMembership).values(
            workspace_uuid=workspace.uuid, account_uuid='admin', role=MembershipRole.ADMIN.value
        )
    )
    assert (await users.get_workspace_owner(workspace.uuid)).user == 'owner@example.com'
    assert await users.get_workspace_owner('unknown') is None
    async with db.tenant_uow(workspace.uuid):
        owner = await users.get_workspace_owner(workspace.uuid)
        assert isinstance(owner, User) and owner.uuid == 'owner'
        await db.execute_async(
            sa.update(WorkspaceMembership)
            .where(WorkspaceMembership.account_uuid == 'owner')
            .values(status=MembershipStatus.DISABLED.value)
        )
        assert await users.get_workspace_owner(workspace.uuid) is None
    await db.execute_async(sa.update(WorkspaceMembership).values(status=MembershipStatus.ACTIVE.value))
    await db.execute_async(sa.update(User).where(User.uuid == 'owner').values(status=AccountStatus.DISABLED.value))
    assert await users.get_workspace_owner(workspace.uuid) is None


async def test_only_one_first_space_account_can_bootstrap_the_workspace(users):
    outcomes = await asyncio.gather(sync_space(users, 'first'), sync_space(users, 'second'), return_exceptions=True)
    (created,) = [result for result in outcomes if isinstance(result, User)]
    assert sum(isinstance(result, SpaceAccountNotRegisteredError) for result in outcomes) == 1
    workspace = await users.ap.workspace_service.get_singleton_workspace()
    assert (await users.get_workspace_owner(workspace.uuid)).uuid == created.uuid == workspace.created_by_account_uuid


async def test_space_bootstrap_creates_owner_and_preserves_timezone_on_refresh(users):
    created = await sync_space(users, email=' Owner@EXAMPLE.COM ', expires_in=0, timezone='Asia/Shanghai')
    workspace = await users.ap.workspace_service.get_singleton_workspace()
    assert (created.user, created.normalized_email, created.account_type, created.password) == (
        'owner@example.com',
        'owner@example.com',
        'space',
        '',
    )
    assert created.space_account_uuid == 'owner'
    assert created.space_access_token_expires_at is None
    assert (created.space_access_token, created.space_refresh_token, created.space_api_key) == (
        'fixture-access',
        'fixture-refresh',
        'fixture-key',
    )
    assert (await users.get_workspace_owner(workspace.uuid)).uuid == created.uuid
    refresh = users.ap.provider_service.update_space_model_provider_api_keys
    refresh.assert_awaited_once_with(workspace.uuid, 'fixture-key')

    updated = await users.create_or_update_space_user(
        'owner', 'owner@example.com', 'updated-access', 'updated-refresh', 'updated-key', 3600, timezone='UTC'
    )
    stored = await users.get_user_by_uuid(created.uuid)
    assert updated.uuid == stored.uuid == created.uuid
    assert updated.space_access_token == stored.space_access_token == 'updated-access'
    assert updated.space_refresh_token == stored.space_refresh_token == 'updated-refresh'
    assert updated.space_api_key == stored.space_api_key == 'updated-key'
    assert isinstance(updated.space_access_token_expires_at, datetime.datetime)
    assert await get_workspace_timezone_setting(users.ap, workspace.uuid, refresh=True) == 'Asia/Shanghai'
    refresh.assert_awaited_with(workspace.uuid, 'updated-key')


async def test_space_member_refresh_leaves_workspace_provider_untouched(users):
    await sync_space(users)
    workspace = await users.ap.workspace_service.get_singleton_workspace()
    await seed(users, 'admin', account_type='space', space_account_uuid='admin', password='')
    await users.ap.persistence_mgr.execute_async(
        sa.insert(WorkspaceMembership).values(
            workspace_uuid=workspace.uuid, account_uuid='admin', role=MembershipRole.ADMIN.value
        )
    )
    assert (await sync_space(users, 'admin')).uuid == 'admin'
    users.ap.provider_service.update_space_model_provider_api_keys.assert_awaited_once_with(
        workspace.uuid, 'fixture-key'
    )


async def test_missing_compatibility_provider_does_not_abort_space_account_creation(users, caplog):
    refresh = users.ap.provider_service.update_space_model_provider_api_keys
    refresh.side_effect = WorkspaceNotFoundError('Provider not found')
    created = await sync_space(users)
    workspace = await users.ap.workspace_service.get_singleton_workspace()
    refresh.assert_awaited_once_with(workspace.uuid, 'fixture-key')
    assert (await users.get_workspace_owner(workspace.uuid)).uuid == created.uuid
    assert any(record.levelno == logging.WARNING and workspace.uuid in record.message for record in caplog.records)


async def test_cloud_refresh_updates_only_the_projected_profile_and_returns_the_saved_values(users):
    users.ap.workspace_service.policy = CloudWorkspacePolicy()
    await seed(
        users,
        'neighbor',
        account_type='space',
        space_account_uuid='neighbor',
        source=AccountSource.CLOUD_PROJECTION.value,
    )
    await seed(
        users,
        'owner',
        user='Cloud Owner',
        account_type='space',
        password='',
        space_account_uuid='owner',
        source=AccountSource.CLOUD_PROJECTION.value,
        projection_revision=7,
    )
    updated = await sync_space(users, email='OWNER@example.com')
    stored = await users.get_user_by_uuid('owner')
    assert updated.uuid == stored.uuid == 'owner'
    assert (stored.user, stored.projection_revision) == ('Cloud Owner', 7)
    assert updated.space_access_token == stored.space_access_token == 'fixture-access'
    assert updated.space_refresh_token == stored.space_refresh_token == 'fixture-refresh'
    assert updated.space_api_key == stored.space_api_key == 'fixture-key'
    assert isinstance(updated.space_access_token_expires_at, datetime.datetime)
    assert (await users.get_user_by_uuid('neighbor')).space_access_token is None
    users.ap.provider_service.update_space_model_provider_api_keys.assert_not_awaited()


async def test_cloud_requires_an_existing_projected_account(users):
    users.ap.workspace_service.policy = CloudWorkspacePolicy()
    with pytest.raises(ControlPlaneDirectoryRequiredError, match='verified Cloud directory'):
        await sync_space(users)
    with pytest.raises(ControlPlaneDirectoryRequiredError, match='LangBot Account'):
        await users.register_invited_account('invite-token', 'member@example.com', 'password')
    assert not await users.is_initialized()


async def test_initialized_directory_distinguishes_an_unknown_space_account(users):
    await seed(users, 'owner')
    with pytest.raises(SpaceAccountNotRegisteredError):
        await sync_space(users, 'new')
    assert await users.get_user_by_space_account_uuid('new') is None


async def test_unknown_space_subject_cannot_claim_existing_account_by_email(users):
    await seed(users, 'owner')
    users.ap.space_service = SimpleNamespace(
        get_user_info_raw=AsyncMock(
            return_value={'account': {'uuid': 'new', 'email': 'owner@example.com'}, 'api_key': 'fixture-key'}
        )
    )
    users.generate_jwt_token = AsyncMock()
    with pytest.raises(SpaceAccountBindingRequiredError):
        await users.authenticate_space_user('fixture-access', 'fixture-refresh', 3600)
    assert (await users.get_user_by_uuid('owner')).space_account_uuid is None
    assert await users.get_user_by_space_account_uuid('new') is None
    users.ap.provider_service.update_space_model_provider_api_keys.assert_not_awaited()
    users.generate_jwt_token.assert_not_awaited()


async def test_bind_space_account_rejects_different_email_without_a_workspace_service(users):
    await seed(users, 'invited')
    del users.ap.workspace_service
    users.ap.space_service = SimpleNamespace(
        exchange_oauth_code=AsyncMock(
            return_value={'access_token': 'access', 'refresh_token': 'refresh', 'expires_in': 3600}
        ),
        get_user_info_raw=AsyncMock(
            return_value={'account': {'uuid': 'other', 'email': 'other@example.com'}, 'api_key': 'key'}
        ),
    )
    with pytest.raises(AccountEmailMismatchError):
        await users.bind_space_account('invited@example.com', 'code')
    assert (await users.get_user_by_uuid('invited')).space_account_uuid is None


async def test_missing_account_errors(users):
    with pytest.raises(ValueError, match='Resource not found'):
        await users.authenticate('nonexistent@example.com', 'password')
    with pytest.raises(ValueError, match='User not found'):
        await users.change_password('nonexistent@example.com', 'current', 'new')
    with pytest.raises(ValueError, match='User not found'):
        await users.set_password('nonexistent@example.com', 'new_password')


async def test_space_only_account_has_no_local_password(users):
    await seed(users, 'space', password='', account_type='space', space_account_uuid='space')
    with pytest.raises(ValueError, match='Please sign in with your LangBot Account'):
        await users.authenticate('space@example.com', 'password')
    with pytest.raises(ValueError, match='No local password set'):
        await users.change_password('space@example.com', 'current', 'new')


async def test_setting_an_existing_password_requires_current_value(users):
    await seed(users, 'local')
    with pytest.raises(ValueError, match='Current password is required'):
        await users.set_password('local@example.com', 'new_password')


async def test_reset_password_updates_only_the_normalized_account(users):
    await seed(users, 'neighbor')
    await seed(users, 'test')
    await users.reset_password(' Test@Example.COM ', 'new_password')
    stored = await users.get_user_by_uuid('test')
    assert PasswordHasher().verify(stored.password, 'new_password')
    with pytest.raises(VerifyMismatchError):
        PasswordHasher().verify(stored.password, 'old-password')
    assert (await users.get_user_by_uuid('neighbor')).password == 'local-marker'


async def test_password_hashing_rejects_concurrent_waiters() -> None:
    service = UserService(SimpleNamespace())
    await service._password_hash_lock.acquire()
    try:
        with pytest.raises(
            BlockingWorkCapacityError,
            match='Password hashing capacity reached',
        ):
            await service._hash_password('secret')
    finally:
        service._password_hash_lock.release()


class TestSpaceOAuthState:
    async def test_login_state_is_opaque_single_use(self):
        service = UserService(SimpleNamespace())

        state = await service.issue_space_oauth_state('login')

        assert state.count('.') == 0
        assert await service.consume_space_oauth_state(state, 'login') is None
        with pytest.raises(ValueError, match='Invalid or expired OAuth state'):
            await service.consume_space_oauth_state(state, 'login')

    async def test_bind_state_resolves_only_bound_active_account(self, users):
        await seed(users, 'neighbor')
        await seed(users, 'account-a')
        state = await users.issue_space_oauth_state('bind', account_uuid='account-a')
        assert (await users.consume_space_oauth_state(state, 'bind')).uuid == 'account-a'

    async def test_state_purpose_mismatch_is_rejected_and_consumed(self):
        service = UserService(SimpleNamespace())
        state = await service.issue_space_oauth_state('login')

        with pytest.raises(ValueError, match='Invalid or expired OAuth state'):
            await service.consume_space_oauth_state(state, 'bind')
        with pytest.raises(ValueError, match='Invalid or expired OAuth state'):
            await service.consume_space_oauth_state(state, 'login')

    async def test_expired_state_is_rejected(self):
        service = UserService(SimpleNamespace())
        state = await service.issue_space_oauth_state('login')
        digest = service._space_oauth_state_digest(state)
        purpose, account_uuid, _, launch_workspace_uuid = service._space_oauth_states[digest]
        service._space_oauth_states[digest] = (purpose, account_uuid, 0, launch_workspace_uuid)

        with pytest.raises(ValueError, match='Invalid or expired OAuth state'):
            await service.consume_space_oauth_state(state, 'login')

    async def test_login_state_can_carry_launch_workspace_without_changing_normal_return(self):
        service = UserService(SimpleNamespace())
        state = await service.issue_space_oauth_state(
            'login',
            launch_workspace_uuid='workspace-a',
        )

        assert await service.consume_space_oauth_state(state, 'login') is None

        state = await service.issue_space_oauth_state(
            'login',
            launch_workspace_uuid='workspace-a',
        )
        consumed = await service.consume_space_oauth_state_details(state, 'login')
        assert consumed.account is None
        assert consumed.launch_workspace_uuid == 'workspace-a'

    async def test_issue_state_does_not_scan_all_live_states(self, monkeypatch):
        service = UserService(SimpleNamespace())
        for _ in range(512):
            await service.issue_space_oauth_state('login')

        class NoGlobalIterationDict(dict):
            def __iter__(self):
                raise AssertionError('OAuth state issuance scanned all live states')

            def keys(self):
                raise AssertionError('OAuth state issuance scanned all live states')

            def items(self):
                raise AssertionError('OAuth state issuance scanned all live states')

            def values(self):
                raise AssertionError('OAuth state issuance scanned all live states')

        guarded_states = NoGlobalIterationDict(service._space_oauth_states)
        monkeypatch.setattr(service, '_space_oauth_states', guarded_states)

        state = await service.issue_space_oauth_state('login')

        assert await service.consume_space_oauth_state(state, 'login') is None
        assert len(guarded_states) == 512


class TestUserServiceGenerateJwtToken:
    """Tests for generate_jwt_token method."""

    @pytest.mark.parametrize('expire', [3600, 7200])
    async def test_generate_jwt_token_returns_valid_token(self, expire):
        """The signed token retains the account and configured lifetime."""
        # Setup
        ap = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {'system': {'jwt': {'secret': 'test_secret', 'expire': expire}}}

        service = UserService(ap)

        # Execute
        before = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        token = await service.generate_jwt_token('test@example.com')
        after = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

        claims = jwt.decode(token, 'test_secret', algorithms=['HS256'], options={'verify_aud': False})
        assert claims['user'] == 'test@example.com'
        assert before + expire <= claims['exp'] <= after + expire


class TestUserServiceVerifyJwtToken:
    """Tests for verify_jwt_token method."""

    async def test_verify_jwt_token_valid(self):
        """Verifies valid JWT token and returns user email."""
        # Setup
        ap = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {'system': {'jwt': {'secret': 'test_secret', 'expire': 3600}}}

        service = UserService(ap)

        # First generate a valid token
        token = await service.generate_jwt_token('verify@example.com')

        # Execute
        user_email = await service.verify_jwt_token(token)

        # Verify
        assert user_email == 'verify@example.com'

    async def test_verify_jwt_token_invalid_raises_error(self):
        """Raises error for invalid JWT token."""
        # Setup
        ap = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {'system': {'jwt': {'secret': 'test_secret', 'expire': 3600}}}

        service = UserService(ap)

        # Execute & Verify - invalid token should raise JWT error
        with pytest.raises(Exception):  # jwt.DecodeError or similar
            await service.verify_jwt_token('invalid.token.here')

    async def test_verify_jwt_token_rejects_foreign_audience(self):
        ap = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {'system': {'jwt': {'secret': 'test_secret', 'expire': 3600}}}
        service = UserService(ap)
        token = jwt.encode(
            {
                'user': 'verify@example.com',
                'iss': 'langbot-core',
                'aud': 'langbot-instance:another-instance',
                'exp': datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
            },
            'test_secret',
            algorithm='HS256',
        )

        with pytest.raises(jwt.InvalidAudienceError):
            await service.verify_jwt_token(token)

    async def test_verify_jwt_token_accepts_legacy_community_token_only_in_oss(self):
        ap = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {'system': {'jwt': {'secret': 'test_secret', 'expire': 3600}}}
        ap.workspace_service = SimpleNamespace(
            instance_uuid='instance-a',
            policy=SimpleNamespace(multi_workspace_enabled=False),
        )
        service = UserService(ap)
        legacy_token = jwt.encode(
            {
                'user': 'legacy@example.com',
                'iss': 'LangBot-community',
                'exp': datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
            },
            'test_secret',
            algorithm='HS256',
        )

        assert await service.verify_jwt_token(legacy_token) == 'legacy@example.com'

        ap.workspace_service.policy.multi_workspace_enabled = True
        with pytest.raises(jwt.MissingRequiredClaimError):
            await service.verify_jwt_token(legacy_token)
