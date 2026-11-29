"""Device enrollment and scoped OAuth service for Harness."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
import uuid
from contextlib import asynccontextmanager

import jwt
import sqlalchemy as sa
from argon2.exceptions import VerifyMismatchError

from ..api.authz import permissions_for_role
from ..api.http.service.totp import TotpInvalidCodeError, TotpRequiredError
from ..cloud.directory import DirectoryProjectionUnavailableError
from ..entity.persistence.harness_oauth import HarnessDevice, HarnessOAuthGrant
from ..entity.persistence.harness_registration import HarnessBinding, HarnessRegistrationLink
from ..entity.persistence.user import AccountSource, User
from ..entity.persistence.workspace import MembershipSource, Workspace, WorkspaceMembership, WorkspaceSource
from ..utils import constants
from .binding import HarnessBindings, _KEY, lock_keys
from .handoff import HandoffRequired, HarnessHandoffs
from .rotation import SERVING_KEY_STATES, finish_if_ready

ACCESS_TTL = 3600
REFRESH_TTL = 180 * 24 * 3600
FIRST_AUTH_TTL = 300
_DIRECT = 'direct'
_DIRECT_SPACE = 'direct_space'
_CLOUD_SPACE = 'cloud_space'
_DIRECT_METHODS = (_DIRECT, _DIRECT_SPACE, _CLOUD_SPACE)
_DEFAULT_SCOPES = ('workspace.view', 'agent.run', 'resource.view')
SCOPES = frozenset({'workspace.view', 'resource.view', 'resource.manage', 'member.view', 'agent.run'})
SCOPE_PERMISSIONS = {
    'workspace.view': 'workspace.view',
    'resource.view': 'resource.view',
    'resource.manage': 'resource.manage',
    'member.view': 'member.view',
    'agent.run': 'runtime.operate',
}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _key_bytes(value: str) -> bytes:
    try:
        decoded = base64.b64decode(value, validate=True)
    except Exception as exc:
        raise ValueError('invalid device key') from exc
    if len(decoded) != 32:
        raise ValueError('invalid device key')
    return decoded


async def require_cloud_directory_membership(ap, account_uuid, workspace_uuid):
    try:
        workspaces = await ap.directory_projection_service.reconcile_workspaces((workspace_uuid,))
    except DirectoryProjectionUnavailableError:
        raise ValueError('workspace_forbidden') from None
    if not any(
        workspace.uuid == workspace_uuid
        and workspace.status == 'active'
        and any(
            member.account_uuid == account_uuid
            and member.account_status == 'active'
            and member.membership_status == 'active'
            and 'workspace.view' in permissions_for_role(member.role)
            for member in workspace.members
        )
        for workspace in workspaces
    ):
        raise ValueError('workspace_forbidden')


class HarnessOAuthService:
    def __init__(self, ap):
        self.ap = ap
        self.engine = ap.persistence_mgr.get_db_engine()
        self.instance_uuid = constants.instance_id
        self.cloud = getattr(getattr(ap, 'deployment', None), 'mode', None) == 'cloud'

    async def begin_password_enrollment(self, payload: dict) -> dict:
        bindings = HarnessBindings(self.ap)
        if bindings.cloud:
            raise ValueError('unsupported_grant_type')
        if payload['instance_uuid'] != bindings.instance_uuid:
            raise ValueError('invalid_instance')
        for name in ('x25519_pub', 'ed25519_pub'):
            _key_bytes(payload[name])
        try:
            token = await self.ap.user_service.authenticate(
                payload['email'],
                payload['password'],
                payload.get('totp_code'),
            )
            account = await self.ap.user_service.get_authenticated_account(token)
        except TotpRequiredError:
            raise ValueError('totp_required') from None
        except TotpInvalidCodeError:
            raise ValueError('totp_invalid_code') from None
        except (ValueError, VerifyMismatchError):
            raise ValueError('invalid_grant') from None
        return await self.begin_account_enrollment(bindings, account.uuid, payload)

    async def begin_account_enrollment(
        self, bindings, account_uuid, payload, *, space_subject=None, cloud_workspace=None
    ):
        if cloud_workspace:
            if not bindings.cloud:
                raise ValueError('invalid_grant')
            access = await self.ap.workspace_collaboration_service.resolve_account_workspace(
                account_uuid, cloud_workspace
            )
            if (
                access.membership.source != MembershipSource.CLOUD_PROJECTION.value
                or access.workspace.source != WorkspaceSource.CLOUD_PROJECTION.value
            ):
                raise ValueError('workspace_forbidden')
            workspaces = (
                [
                    {
                        'uuid': access.workspace.uuid,
                        'name': access.workspace.name,
                        'role': access.membership.role,
                    }
                ]
                if 'workspace.view' in permissions_for_role(access.membership.role)
                else []
            )
        else:
            if bindings.cloud:
                raise ValueError('invalid_grant')
            workspaces = await self._workspaces(account_uuid)
        if not workspaces:
            return {'workspaces': []}

        binding_id, device_id = str(uuid.uuid4()), str(uuid.uuid4())
        async with self.engine.begin() as conn:
            await lock_keys(conn)
            key = await bindings._active_key(conn)
            now = int(time.time())
            expires_at = now + FIRST_AUTH_TTL
            await conn.execute(
                HarnessRegistrationLink.__table__.insert().values(
                    id=binding_id,
                    token_hash=_hash(f'consumed:{binding_id}'),
                    instance_uuid=self.instance_uuid,
                    issuer_workspace_uuid=workspaces[0]['uuid'],
                    space_workspace_uuid=cloud_workspace,
                    created_by_account_uuid=account_uuid,
                    kid=key['kid'],
                    preferred_auth=_CLOUD_SPACE if cloud_workspace else (_DIRECT_SPACE if space_subject else _DIRECT),
                    expires_at=expires_at,
                    consumed_at=now,
                )
            )
            await conn.execute(
                HarnessDevice.__table__.insert().values(
                    id=device_id,
                    binding_id=binding_id,
                    device_kid=payload['device_kid'],
                    x25519_pub=payload['x25519_pub'],
                    ed25519_pub=payload['ed25519_pub'],
                    platform='unknown',
                    created_at=now,
                )
            )
        return {
            'harness_id': binding_id,
            'instance_uuid': bindings.instance_uuid,
            'base_url': bindings.base_url,
            'kid': key['kid'],
            'pub_x25519': key['x25519_pub'],
            'pub_ed25519': key['ed25519_pub'],
            'device_id': device_id,
            'device_kid': payload['device_kid'],
            'device_enroll': 1,
            'expires_at': expires_at,
            'workspaces': workspaces,
        }

    @asynccontextmanager
    async def _first_workspace_transaction(self, workspace_uuid):
        if not self.cloud:
            async with self.engine.begin() as conn:
                await lock_keys(conn)
                yield conn
            return
        async with self.ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            yield uow.session

    async def select_first_workspace(self, binding_id, device_id, workspace_uuid, *, kid):
        """Complete an enrollment after HTS1 proves possession of its keys."""
        if self.cloud:
            # Check the server-issued selector before consulting the control plane.
            async with self.engine.connect() as conn:
                account_uuid = await conn.scalar(
                    sa.select(HarnessRegistrationLink.created_by_account_uuid)
                    .where(
                        HarnessRegistrationLink.id == binding_id,
                        HarnessRegistrationLink.instance_uuid == self.instance_uuid,
                        HarnessRegistrationLink.space_workspace_uuid == workspace_uuid,
                        HarnessRegistrationLink.preferred_auth == _CLOUD_SPACE,
                        HarnessRegistrationLink.revoked_at.is_(None),
                        HarnessRegistrationLink.expires_at > int(time.time()),
                    )
                    .join(HarnessDevice, HarnessDevice.binding_id == HarnessRegistrationLink.id)
                    .where(
                        HarnessDevice.id == device_id,
                        HarnessDevice.revoked_at.is_(None),
                        HarnessDevice.account_uuid.is_(None),
                    )
                )
            if account_uuid is None:
                raise ValueError('workspace_forbidden')
            await require_cloud_directory_membership(self.ap, account_uuid, workspace_uuid)
        async with self._first_workspace_transaction(workspace_uuid) as conn:
            now = int(time.time())
            link = (
                (
                    await conn.execute(
                        sa.select(HarnessRegistrationLink.__table__)
                        .where(
                            HarnessRegistrationLink.id == binding_id,
                            HarnessRegistrationLink.instance_uuid == self.instance_uuid,
                            HarnessRegistrationLink.preferred_auth.in_(
                                (_CLOUD_SPACE,) if self.cloud else (_DIRECT, _DIRECT_SPACE)
                            ),
                            HarnessRegistrationLink.revoked_at.is_(None),
                            HarnessRegistrationLink.consumed_at.is_not(None),
                            HarnessRegistrationLink.expires_at > now,
                            HarnessRegistrationLink.kid == kid,
                        )
                        .with_for_update(of=HarnessRegistrationLink.__table__)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if link is None:
                raise ValueError('invalid_grant')
            if self.cloud and link['space_workspace_uuid'] != workspace_uuid:
                raise ValueError('workspace_forbidden')
            device = (
                (
                    await conn.execute(
                        sa.select(HarnessDevice.__table__).where(
                            HarnessDevice.id == device_id,
                            HarnessDevice.binding_id == binding_id,
                            HarnessDevice.revoked_at.is_(None),
                            HarnessDevice.account_uuid.is_(None),
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if device is None:
                raise ValueError('invalid_grant')
            account_uuid = link['created_by_account_uuid']
            statement = (
                sa.select(WorkspaceMembership.role, User.space_account_uuid, User.source)
                .join(
                    User,
                    User.uuid == WorkspaceMembership.account_uuid,
                )
                .join(Workspace, Workspace.uuid == WorkspaceMembership.workspace_uuid)
                .where(
                    User.uuid == account_uuid,
                    User.status == 'active',
                    Workspace.uuid == workspace_uuid,
                    Workspace.instance_uuid == self.instance_uuid,
                    Workspace.status == 'active',
                    WorkspaceMembership.status == 'active',
                )
            )
            if self.cloud:
                statement = statement.where(
                    Workspace.source == WorkspaceSource.CLOUD_PROJECTION.value,
                    WorkspaceMembership.source == MembershipSource.CLOUD_PROJECTION.value,
                )
                await self.ap.workspace_service.get_execution_binding(workspace_uuid, session=conn)
            else:
                statement = statement.with_for_update()
            member = (await conn.execute(statement)).one_or_none()
            if link['preferred_auth'] == _DIRECT_SPACE and (
                not HarnessBindings(self.ap).space_enabled or member is None or not member.space_account_uuid
            ):
                raise ValueError('invalid_grant')
            if self.cloud and (
                member is None
                or member.space_account_uuid != account_uuid
                or member.source != AccountSource.CLOUD_PROJECTION.value
            ):
                raise ValueError('workspace_forbidden')
            permissions = permissions_for_role(member.role) if member is not None else ()
            scopes = [scope for scope in _DEFAULT_SCOPES if SCOPE_PERMISSIONS[scope] in permissions]
            if 'workspace.view' not in scopes:
                raise ValueError('workspace_forbidden')
            # For direct enrollment the selected workspace owns management.
            tokens = await self.finish_password_grant(
                conn,
                link if self.cloud else {**link, 'issuer_workspace_uuid': workspace_uuid},
                device,
                account_uuid,
                workspace_uuid,
                scopes,
                now,
            )
        return {**tokens, 'workspace_uuid': workspace_uuid}

    async def _workspaces(self, account_uuid):
        accesses = await self.ap.workspace_collaboration_service.list_account_workspaces(account_uuid)
        return [
            {'uuid': access.workspace.uuid, 'name': access.workspace.name, 'role': access.membership.role}
            for access in accesses
            if 'workspace.view' in permissions_for_role(access.membership.role)
        ]

    async def list_authorized_workspaces(
        self, binding_id: str, device_id: str, *, email: str, password: str, totp_code: str | None = None
    ) -> list[dict]:
        """List only workspaces the signing-in account currently belongs to.

        The device must already be enrolled for this exact pending or active
        binding. Workspace UUIDs supplied by a client are never treated as
        authority; password_grant revalidates membership when issuing tokens.
        """
        if not all(isinstance(value, str) and value for value in (email, password)):
            raise ValueError('invalid_grant')
        async with self.engine.connect() as conn:
            device = (
                await conn.execute(
                    sa.select(HarnessDevice.account_uuid).where(
                        HarnessDevice.id == device_id,
                        HarnessDevice.binding_id == binding_id,
                        HarnessDevice.revoked_at.is_(None),
                        sa.exists(
                            sa.select(HarnessRegistrationLink.id).where(
                                HarnessRegistrationLink.id == HarnessDevice.binding_id,
                                HarnessRegistrationLink.instance_uuid == self.instance_uuid,
                                HarnessRegistrationLink.consumed_at.is_not(None),
                                HarnessRegistrationLink.revoked_at.is_(None),
                                *(HarnessRegistrationLink.preferred_auth.is_distinct_from(m) for m in _DIRECT_METHODS),
                            )
                        ),
                    )
                )
            ).one_or_none()
        if device is None:
            raise ValueError('invalid_device')
        try:
            token = await self.ap.user_service.authenticate(email, password, totp_code)
            account = await self.ap.user_service.get_authenticated_account(token)
        except (ValueError, VerifyMismatchError) as exc:
            raise ValueError('invalid_grant') from exc
        if account is None or (device[0] is not None and device[0] != account.uuid):
            raise ValueError('invalid_grant')
        return await self._workspaces(account.uuid)

    async def register_device(self, binding_id: str, enrollment_token: str, payload: dict) -> dict:
        required = ('device_kid', 'x25519_pub', 'ed25519_pub')
        if not isinstance(payload, dict) or any(not isinstance(payload.get(k), str) for k in required):
            raise ValueError('device key is required')
        _key_bytes(payload['x25519_pub'])
        _key_bytes(payload['ed25519_pub'])
        device_id = str(uuid.uuid4())
        now = int(time.time())
        async with self.engine.begin() as conn:
            await lock_keys(conn)
            binding = await conn.execute(
                sa.select(HarnessRegistrationLink.id, HarnessRegistrationLink.token_hash).where(
                    HarnessRegistrationLink.id == binding_id,
                    HarnessRegistrationLink.consumed_at.is_not(None),
                    HarnessRegistrationLink.revoked_at.is_(None),
                    HarnessRegistrationLink.instance_uuid == self.instance_uuid,
                    *(HarnessRegistrationLink.preferred_auth.is_distinct_from(m) for m in _DIRECT_METHODS),
                    HarnessRegistrationLink.expires_at > now,
                    sa.exists(
                        sa.select(_KEY.c.kid).where(
                            _KEY.c.kid == HarnessRegistrationLink.kid,
                            _KEY.c.status.in_(SERVING_KEY_STATES),
                        )
                    ),
                )
            )
            record = binding.one_or_none()
            if record is None or not hmac.compare_digest(record.token_hash, _hash(enrollment_token)):
                return None
            consumed = await conn.execute(
                sa.update(HarnessRegistrationLink)
                .where(
                    HarnessRegistrationLink.id == binding_id,
                    HarnessRegistrationLink.token_hash == record.token_hash,
                    HarnessRegistrationLink.consumed_at.is_not(None),
                    HarnessRegistrationLink.revoked_at.is_(None),
                )
                # Keep the unique index valid when multiple pending enrollment
                # links are consumed for distinct devices.
                .values(token_hash=_hash(f'consumed:{binding_id}'))
            )
            if consumed.rowcount != 1:
                return None
            await conn.execute(
                HarnessDevice.__table__.insert().values(
                    id=device_id,
                    binding_id=binding_id,
                    device_kid=payload['device_kid'],
                    x25519_pub=payload['x25519_pub'],
                    ed25519_pub=payload['ed25519_pub'],
                    platform=str(payload.get('platform', 'unknown'))[:32],
                    created_at=now,
                )
            )
        return {'device_id': device_id, 'device_kid': payload['device_kid']}

    async def lookup_device(self, binding_id: str, device_kid: str) -> dict | None:
        """Resolve HTS1 keys in this instance; a key match is not account authorization."""
        binding = sa.select(HarnessBinding.id).where(
            HarnessBinding.id == HarnessDevice.binding_id,
            HarnessBinding.instance_uuid == self.instance_uuid,
        )
        async with self.engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        sa.select(HarnessDevice.__table__).where(
                            HarnessDevice.binding_id == binding_id,
                            HarnessDevice.device_kid == device_kid,
                            HarnessDevice.revoked_at.is_(None),
                            sa.exists(
                                sa.select(HarnessRegistrationLink.id).where(
                                    HarnessRegistrationLink.id == HarnessDevice.binding_id,
                                    HarnessRegistrationLink.instance_uuid == self.instance_uuid,
                                    HarnessRegistrationLink.consumed_at.is_not(None),
                                    HarnessRegistrationLink.revoked_at.is_(None),
                                )
                            ),
                            sa.or_(
                                sa.and_(
                                    HarnessDevice.account_uuid.is_not(None),
                                    sa.exists(binding.where(HarnessBinding.revoked_at.is_(None))),
                                ),
                                sa.and_(
                                    HarnessDevice.account_uuid.is_(None),
                                    ~sa.exists(binding),
                                    sa.exists(
                                        sa.select(HarnessRegistrationLink.id).where(
                                            HarnessRegistrationLink.id == HarnessDevice.binding_id,
                                            sa.or_(
                                                HarnessRegistrationLink.expires_at > int(time.time()),
                                                sa.and_(
                                                    *(
                                                        HarnessRegistrationLink.preferred_auth.is_distinct_from(m)
                                                        for m in _DIRECT_METHODS
                                                    )
                                                ),
                                            ),
                                        )
                                    ),
                                ),
                            ),
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        return dict(row) if row else None

    async def password_grant(self, binding_id: str, payload: dict) -> dict:
        if self.cloud or not isinstance(payload, dict) or payload.get('grant_type') != 'password':
            raise ValueError('unsupported_grant_type')
        email, password, device_id, workspace_uuid = (
            payload.get('username'),
            payload.get('password'),
            payload.get('device_id'),
            payload.get('workspace_uuid'),
        )
        if not all(isinstance(v, str) and v for v in (email, password, device_id, workspace_uuid)):
            raise ValueError('invalid_grant')
        async with self.engine.connect() as conn:
            device = (
                (
                    await conn.execute(
                        sa.select(HarnessDevice.__table__).where(
                            HarnessDevice.id == device_id,
                            HarnessDevice.binding_id == binding_id,
                            HarnessDevice.revoked_at.is_(None),
                            sa.exists(
                                sa.select(HarnessRegistrationLink.id).where(
                                    HarnessRegistrationLink.id == HarnessDevice.binding_id,
                                    HarnessRegistrationLink.instance_uuid == self.instance_uuid,
                                    HarnessRegistrationLink.consumed_at.is_not(None),
                                    HarnessRegistrationLink.revoked_at.is_(None),
                                    *(
                                        HarnessRegistrationLink.preferred_auth.is_distinct_from(m)
                                        for m in _DIRECT_METHODS
                                    ),
                                )
                            ),
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        if device is None:
            raise ValueError('invalid_device')
        try:
            # A supplied code is verified inline; without one a second-factor
            # account falls through to the browser handoff below.
            await self.ap.user_service.authenticate(email, password, payload.get('totp_code'))
        except TotpRequiredError as exc:
            if exc.account is None or device['account_uuid'] not in (None, exc.account.uuid):
                raise ValueError('invalid_grant') from None
            details = await HarnessHandoffs(self.ap).issue(binding_id, device_id, exc.account, workspace_uuid)
            raise HandoffRequired(details) from None
        except Exception as exc:
            # Keep a rejected code distinguishable from a rejected password so a
            # client with a code does not have to restart the whole sign-in.
            if exc.__class__.__name__ == 'TotpInvalidCodeError':
                raise ValueError('totp_invalid_code') from exc
            raise ValueError('invalid_grant') from exc
        account = await self.ap.user_service.get_user_by_email(email)
        if account is None or (device['account_uuid'] is not None and device['account_uuid'] != account.uuid):
            raise ValueError('invalid_grant')
        access = await self.ap.workspace_collaboration_service.resolve_account_workspace(account.uuid, workspace_uuid)
        workspace_uuid = access.workspace.uuid
        raw_scope = payload.get('scope', 'workspace.view agent.run resource.view')
        if not isinstance(raw_scope, str):
            raise ValueError('invalid_scope')
        permissions = set(permissions_for_role(access.membership.role))
        scopes = sorted(scope for scope in set(raw_scope.split()) & SCOPES if SCOPE_PERMISSIONS[scope] in permissions)
        if not scopes:
            raise ValueError('insufficient_scope')
        # The instance link remains a pending enrollment until successful account
        # authentication and Workspace authorization. Only now create the durable
        # binding used by grants and management APIs.
        now = int(time.time())
        async with self.engine.begin() as conn:
            await lock_keys(conn)
            link = (
                (
                    await conn.execute(
                        sa.select(HarnessRegistrationLink.__table__).where(
                            HarnessRegistrationLink.id == binding_id,
                            HarnessRegistrationLink.instance_uuid == self.instance_uuid,
                            HarnessRegistrationLink.consumed_at.is_not(None),
                            HarnessRegistrationLink.revoked_at.is_(None),
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if link is None:
                raise ValueError('invalid_binding')
            return await self.finish_password_grant(conn, link, device, account.uuid, workspace_uuid, scopes, now)

    async def finish_password_grant(self, conn, link, device, account_uuid, workspace_uuid, scopes, now):
        binding_id, device_id = link['id'], device['id']
        if device['account_uuid'] is not None:
            active = await conn.scalar(
                sa.select(HarnessBinding.id)
                .where(
                    HarnessBinding.id == binding_id,
                    HarnessBinding.instance_uuid == self.instance_uuid,
                    HarnessBinding.revoked_at.is_(None),
                )
                .join(HarnessDevice, HarnessDevice.binding_id == HarnessBinding.id)
                .where(
                    HarnessDevice.id == device_id,
                    HarnessDevice.account_uuid == account_uuid,
                    HarnessDevice.revoked_at.is_(None),
                )
            )
            if active is None:
                raise ValueError('invalid_device')
            return await self._issue_grant(conn, binding_id, device_id, account_uuid, workspace_uuid, scopes)
        if not await conn.scalar(
            sa.select(_KEY.c.kid).where(
                _KEY.c.kid == link['kid'],
                _KEY.c.status.in_(SERVING_KEY_STATES),
            )
        ):
            raise ValueError('invalid_binding')
        claimed = await conn.execute(
            HarnessDevice.__table__.update()
            .where(
                HarnessDevice.id == device_id,
                HarnessDevice.binding_id == binding_id,
                HarnessDevice.account_uuid.is_(None),
                HarnessDevice.revoked_at.is_(None),
            )
            .values(account_uuid=account_uuid)
        )
        if claimed.rowcount != 1:
            raise ValueError('invalid_device')
        await conn.execute(
            HarnessBinding.__table__.insert().values(
                id=binding_id,
                instance_uuid=self.instance_uuid,
                issuer_workspace_uuid=link['issuer_workspace_uuid'],
                space_workspace_uuid=link['space_workspace_uuid'] if self.cloud else None,
                created_at=now,
            )
        )
        return await self._issue_grant(conn, binding_id, device_id, account_uuid, workspace_uuid, scopes)

    async def switch_workspace(self, account_uuid, binding_id, device_id, workspace_uuid):
        if self.cloud:
            raise ValueError('workspace_forbidden')
        access = await self.ap.workspace_collaboration_service.resolve_account_workspace(account_uuid, workspace_uuid)
        permissions = permissions_for_role(access.membership.role)
        if 'workspace.view' not in permissions:
            raise ValueError('workspace_forbidden')
        scopes = [
            scope
            for scope in ('workspace.view', 'agent.run', 'resource.view')
            if SCOPE_PERMISSIONS[scope] in permissions
        ]
        async with self.engine.begin() as conn:
            tokens = await self._issue_grant(conn, binding_id, device_id, account_uuid, access.workspace.uuid, scopes)
        return {**tokens, 'workspace_uuid': access.workspace.uuid}

    async def _issue_grant(self, conn, binding_id, device_id, account_uuid, workspace_uuid, scopes):
        now = int(time.time())
        refresh = 'hr_' + secrets.token_urlsafe(48)
        grant = {
            'id': str(uuid.uuid4()),
            'binding_id': binding_id,
            'device_id': device_id,
            'account_uuid': account_uuid,
            'workspace_uuid': workspace_uuid,
            'scope': ' '.join(scopes),
        }
        tokens = await self._mint_from_grant(grant, refresh)
        await conn.execute(
            HarnessOAuthGrant.__table__.insert().values(
                **grant,
                refresh_token_hash=_hash(refresh),
                refresh_expires_at=now + REFRESH_TTL,
                created_at=now,
            )
        )
        return tokens

    async def refresh_grant(self, refresh_token: str, *, binding_id: str, device_id: str) -> dict:
        now = int(time.time())
        token_hash = _hash(refresh_token)
        reused = False
        async with self.engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        sa.select(HarnessOAuthGrant.__table__)
                        .where(
                            HarnessOAuthGrant.binding_id == binding_id,
                            HarnessOAuthGrant.device_id == device_id,
                            sa.or_(
                                HarnessOAuthGrant.refresh_token_hash == token_hash,
                                HarnessOAuthGrant.previous_refresh_token_hash == token_hash,
                            ),
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise ValueError('invalid_grant')
            if row['revoked_at'] is not None or row['refresh_expires_at'] <= now:
                raise ValueError('invalid_grant')
            # A previous token can only be observed when a rotated token was
            # replayed. Revoke the whole grant family before returning an
            # error; this invalidates every access token on the device at the
            # next request as well as the current refresh chain.
            if row['previous_refresh_token_hash'] == token_hash:
                await conn.execute(
                    HarnessOAuthGrant.__table__.update().where(HarnessOAuthGrant.id == row['id']).values(revoked_at=now)
                )
                reused = True
            else:
                binding = (
                    await conn.execute(
                        sa.select(HarnessBinding.space_workspace_uuid).where(
                            HarnessBinding.id == row['binding_id'],
                            HarnessBinding.instance_uuid == self.instance_uuid,
                            HarnessBinding.revoked_at.is_(None),
                        )
                    )
                ).one_or_none()
                device = await conn.scalar(
                    sa.select(HarnessDevice.id).where(
                        HarnessDevice.id == row['device_id'],
                        HarnessDevice.binding_id == row['binding_id'],
                        HarnessDevice.account_uuid == row['account_uuid'],
                        HarnessDevice.revoked_at.is_(None),
                    )
                )
                if binding is None or device is None:
                    raise ValueError('invalid_grant')
                if self.cloud:
                    if binding.space_workspace_uuid != row['workspace_uuid']:
                        raise ValueError('workspace_forbidden')
                    await require_cloud_directory_membership(self.ap, row['account_uuid'], row['workspace_uuid'])
                account = await self.ap.user_service.get_user_by_uuid(row['account_uuid'])
                if (
                    account is None
                    or account.status != 'active'
                    or (
                        self.cloud
                        and (
                            account.source != AccountSource.CLOUD_PROJECTION.value
                            or account.space_account_uuid != account.uuid
                        )
                    )
                ):
                    raise ValueError('invalid_grant')
                access = await self.ap.workspace_collaboration_service.resolve_account_workspace(
                    row['account_uuid'], row['workspace_uuid']
                )
                if self.cloud and access.membership.source != MembershipSource.CLOUD_PROJECTION.value:
                    raise ValueError('workspace_forbidden')
                allowed = set(permissions_for_role(access.membership.role))
                scopes = [scope for scope in row['scope'].split() if SCOPE_PERMISSIONS.get(scope) in allowed]
                if not scopes:
                    raise ValueError('insufficient_scope')
                new_refresh = 'hr_' + secrets.token_urlsafe(48)
                updated = await conn.execute(
                    HarnessOAuthGrant.__table__.update()
                    .where(
                        HarnessOAuthGrant.id == row['id'],
                        HarnessOAuthGrant.refresh_token_hash == token_hash,
                        HarnessOAuthGrant.revoked_at.is_(None),
                    )
                    .values(
                        refresh_token_hash=_hash(new_refresh),
                        previous_refresh_token_hash=token_hash,
                        refresh_generation=row['refresh_generation'] + 1,
                        scope=' '.join(scopes),
                    )
                )
                if updated.rowcount != 1:
                    raise ValueError('invalid_grant')
                row = dict(row)
                row['scope'] = ' '.join(scopes)
        if reused:
            # Raise only after the transaction commits the revocation.
            raise ValueError('refresh_token_reuse')
        return await self._mint_from_grant(row, new_refresh)

    async def _mint_from_grant(self, row, refresh):
        now = int(time.time())
        scopes = row['scope'].split()
        token = jwt.encode(
            {
                'typ': 'langbot_harness_at',
                'gid': row['id'],
                'sub': row['account_uuid'],
                'ws': row['workspace_uuid'],
                'bid': row['binding_id'],
                'dev': row['device_id'],
                'scp': scopes,
                'iss': self.instance_uuid,
                'exp': now + ACCESS_TTL,
                'iat': now,
            },
            self.ap.instance_config.data['system']['jwt']['secret'],
            algorithm='HS256',
        )
        return {
            'access_token': token,
            'token_type': 'Bearer',
            'expires_in': ACCESS_TTL,
            'refresh_token': refresh,
            'scope': ' '.join(scopes),
        }

    async def revoke_device(self, device_id: str, account_uuid: str) -> bool:
        """Revoke a device and all grants issued to it."""
        now = int(time.time())
        async with self.engine.begin() as conn:
            await lock_keys(conn)
            result = await conn.execute(
                HarnessDevice.__table__.update()
                .where(
                    HarnessDevice.id == device_id,
                    HarnessDevice.account_uuid == account_uuid,
                    HarnessDevice.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            if result.rowcount != 1:
                return False
            await conn.execute(
                HarnessOAuthGrant.__table__.update()
                .where(
                    HarnessOAuthGrant.device_id == device_id,
                    HarnessOAuthGrant.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            await finish_if_ready(conn, self.instance_uuid)
        return True
