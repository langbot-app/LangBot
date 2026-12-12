from __future__ import annotations

import dataclasses
import datetime
import hashlib
import secrets
import typing
import uuid
import asyncio
from contextlib import asynccontextmanager
from collections.abc import Awaitable, Callable

import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..entity.persistence.user import AccountStatus, User
from ..entity.persistence.workspace import (
    InvitationStatus,
    MembershipRole,
    MembershipSource,
    MembershipStatus,
    Workspace,
    WorkspaceInvitation,
    WorkspaceMembership,
    WorkspaceStatus,
)
from .entities import WorkspaceExecutionBinding
from .errors import WorkspaceExecutionUnavailableError, WorkspaceInvariantError, WorkspaceNotFoundError
from .policy import CloudWorkspacePolicy, SingleWorkspacePolicy
from .service import WorkspaceService

if typing.TYPE_CHECKING:
    from ..core.app import Application


class WorkspaceCollaborationError(Exception):
    """Stable collaboration error surfaced by the Workspace API."""

    code = 'workspace_collaboration_error'


class MembershipNotFoundError(WorkspaceCollaborationError):
    code = 'membership_not_found'


class MembershipPermissionError(WorkspaceCollaborationError):
    code = 'permission_denied'


class LastOwnerError(WorkspaceCollaborationError):
    code = 'last_owner_required'


class InvitationError(WorkspaceCollaborationError):
    code = 'invitation_invalid'


class InvitationExpiredError(InvitationError):
    code = 'invitation_expired'


class InvitationRevokedError(InvitationError):
    code = 'invitation_revoked'


class InvitationUsedError(InvitationError):
    code = 'invitation_used'


class InvitationEmailMismatchError(InvitationError):
    code = 'invitation_email_mismatch'


class InvitationRoleError(InvitationError):
    code = 'invitation_role_invalid'


class AlreadyMemberError(InvitationError):
    code = 'already_a_member'


class MemberLimitReachedError(InvitationError):
    code = 'member_limit_reached'


@dataclasses.dataclass(frozen=True, slots=True)
class ResolvedWorkspaceAccess:
    workspace: Workspace
    membership: WorkspaceMembership
    execution: WorkspaceExecutionBinding


@dataclasses.dataclass(frozen=True, slots=True)
class WorkspaceMemberView:
    membership: WorkspaceMembership
    display_name: str
    email: str


@dataclasses.dataclass(frozen=True, slots=True)
class CreatedInvitation:
    invitation: WorkspaceInvitation
    token: str


@dataclasses.dataclass(slots=True)
class _InvitationLockEntry:
    lock: asyncio.Lock
    users: int = 0


T = typing.TypeVar('T')


def normalize_email(email: str) -> str:
    """Return the canonical email identity used by invitations."""

    normalized = email.strip().casefold()
    if not normalized or '@' not in normalized:
        raise ValueError('A valid email address is required')
    if len(normalized) > 320:
        raise ValueError('Email address exceeds the normalized identity limit')
    return normalized


def hash_invitation_token(token: str) -> str:
    """Hash an invitation bearer secret for lookup and at-rest storage."""

    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class WorkspaceCollaborationService:
    """Membership and invitation operations for the local Workspace directory."""

    def __init__(
        self,
        ap: Application,
        workspace_service: WorkspaceService,
        *,
        policy: SingleWorkspacePolicy | CloudWorkspacePolicy | None = None,
    ) -> None:
        self.ap = ap
        self.workspace_service = workspace_service
        self.policy = policy or workspace_service.policy
        self._invitation_locks: dict[str, _InvitationLockEntry] = {}
        self._invitation_locks_guard = asyncio.Lock()

    def _session_factory(self) -> async_sessionmaker[AsyncSession]:
        return async_sessionmaker(
            self.ap.persistence_mgr.get_db_engine(),
            expire_on_commit=False,
        )

    async def resolve_account_workspace(
        self,
        account_uuid: str,
        requested_workspace_uuid: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> ResolvedWorkspaceAccess:
        """Resolve a selector against an active Account membership."""

        normalized_workspace_uuid = requested_workspace_uuid.strip() if requested_workspace_uuid else None
        if normalized_workspace_uuid is None and self.policy.multi_workspace_enabled:
            raise WorkspaceNotFoundError('A Workspace selector is required')
        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        if session is None and normalized_workspace_uuid is not None and callable(tenant_uow):
            async with tenant_uow(normalized_workspace_uuid) as uow:
                return await self.resolve_account_workspace(
                    account_uuid,
                    normalized_workspace_uuid,
                    session=uow.session,
                )

        async def operation(active_session: AsyncSession) -> ResolvedWorkspaceAccess:
            workspace_uuid = normalized_workspace_uuid
            if workspace_uuid is None:
                if self.policy.multi_workspace_enabled:
                    raise WorkspaceNotFoundError('A Workspace selector is required')
                workspace, membership = await self.workspace_service.get_singleton_with_membership(
                    account_uuid, session=active_session
                )
            else:
                workspace = await active_session.get(Workspace, workspace_uuid)
                if (
                    workspace is None
                    or workspace.instance_uuid != self.workspace_service.instance_uuid
                    or workspace.status != WorkspaceStatus.ACTIVE.value
                ):
                    raise WorkspaceNotFoundError('Workspace not found')

                membership = await active_session.scalar(
                    sqlalchemy.select(WorkspaceMembership).where(
                        WorkspaceMembership.workspace_uuid == workspace.uuid,
                        WorkspaceMembership.account_uuid == account_uuid,
                        WorkspaceMembership.status == MembershipStatus.ACTIVE.value,
                    )
                )
            if membership is None:
                # Deliberately hide Workspace existence across Accounts.
                raise WorkspaceNotFoundError('Workspace not found')

            execution = await self.workspace_service.get_execution_binding(
                workspace.uuid,
                session=active_session,
            )
            return ResolvedWorkspaceAccess(workspace, membership, execution)

        return await self._run(operation, session=session, read_only=True)

    async def list_account_workspaces(
        self,
        account_uuid: str,
        *,
        session: AsyncSession | None = None,
    ) -> list[ResolvedWorkspaceAccess]:
        current_session = getattr(self.ap.persistence_mgr, 'current_session', lambda: None)
        account_uow = getattr(self.ap.persistence_mgr, 'account_discovery_uow', None)
        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        if session is None and current_session() is None and callable(account_uow) and callable(tenant_uow):
            # Discovery exposes only this Account's active Membership rows.
            # Each resulting Workspace is then re-read under its own tenant
            # transaction; directory discovery never grants business access.
            async with account_uow(account_uuid) as discovery:
                workspace_uuids = list(
                    (
                        await discovery.session.scalars(
                            sqlalchemy.select(WorkspaceMembership.workspace_uuid)
                            .where(
                                WorkspaceMembership.account_uuid == account_uuid,
                                WorkspaceMembership.status == MembershipStatus.ACTIVE.value,
                            )
                            .order_by(WorkspaceMembership.workspace_uuid)
                        )
                    ).all()
                )

            accesses: list[ResolvedWorkspaceAccess] = []
            for workspace_uuid in workspace_uuids:
                async with tenant_uow(workspace_uuid) as workspace_uow:
                    try:
                        accesses.append(
                            await self.resolve_account_workspace(
                                account_uuid,
                                workspace_uuid,
                                session=workspace_uow.session,
                            )
                        )
                    except (
                        WorkspaceExecutionUnavailableError,
                        WorkspaceInvariantError,
                        WorkspaceNotFoundError,
                    ) as exc:
                        self.ap.logger.warning(
                            f'Skipping inactive Workspace discovery projection {workspace_uuid!r}: {exc}'
                        )
            accesses.sort(key=lambda access: (access.workspace.created_at, access.workspace.uuid))
            return accesses

        async def operation(active_session: AsyncSession) -> list[ResolvedWorkspaceAccess]:
            statement = (
                sqlalchemy.select(WorkspaceMembership, Workspace)
                .join(Workspace, Workspace.uuid == WorkspaceMembership.workspace_uuid)
                .where(
                    WorkspaceMembership.account_uuid == account_uuid,
                    WorkspaceMembership.status == MembershipStatus.ACTIVE.value,
                    Workspace.instance_uuid == self.workspace_service.instance_uuid,
                    Workspace.status == WorkspaceStatus.ACTIVE.value,
                )
                .order_by(Workspace.created_at, Workspace.uuid)
            )
            rows = (await active_session.execute(statement)).all()
            accesses: list[ResolvedWorkspaceAccess] = []
            for membership, workspace in rows:
                execution = await self.workspace_service.get_execution_binding(
                    workspace.uuid,
                    session=active_session,
                )
                accesses.append(ResolvedWorkspaceAccess(workspace, membership, execution))
            return accesses

        return await self._run(operation, session=session, read_only=True)

    async def list_members(
        self,
        workspace_uuid: str,
        actor: WorkspaceMembership,
        *,
        session: AsyncSession | None = None,
    ) -> list[WorkspaceMemberView]:
        if session is None:
            current_session = getattr(self.ap.persistence_mgr, 'current_session', lambda: None)()
            tenant_uow: typing.Any = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
            if current_session is None and callable(tenant_uow):
                async with tenant_uow(workspace_uuid) as workspace_uow:
                    return await self.list_members(
                        workspace_uuid,
                        actor,
                        session=workspace_uow.session,
                    )

        async def operation(active_session: AsyncSession) -> list[WorkspaceMemberView]:
            await self._require_active_workspace(active_session, workspace_uuid)
            await self._load_actor(active_session, workspace_uuid, actor)
            statement = (
                sqlalchemy.select(WorkspaceMembership, User.user, User.normalized_email)
                .join(User, User.uuid == WorkspaceMembership.account_uuid)
                .where(
                    WorkspaceMembership.workspace_uuid == workspace_uuid,
                    WorkspaceMembership.status == MembershipStatus.ACTIVE.value,
                    User.status == AccountStatus.ACTIVE.value,
                )
                .order_by(WorkspaceMembership.created_at, WorkspaceMembership.uuid)
            )
            return [
                WorkspaceMemberView(
                    membership=membership,
                    display_name=display_name,
                    email=email,
                )
                for membership, display_name, email in (await active_session.execute(statement)).all()
            ]

        return await self._run(operation, session=session, read_only=True)

    async def list_invitations(
        self,
        workspace_uuid: str,
        actor: WorkspaceMembership,
        *,
        session: AsyncSession | None = None,
    ) -> list[WorkspaceInvitation]:
        async def operation(active_session: AsyncSession) -> list[WorkspaceInvitation]:
            await self._require_active_workspace(active_session, workspace_uuid)
            persisted_actor = await self._load_actor(active_session, workspace_uuid, actor)
            self._require_member_manager(persisted_actor, workspace_uuid)
            await self._expire_pending_invitations(active_session, workspace_uuid=workspace_uuid)
            statement = (
                sqlalchemy.select(WorkspaceInvitation)
                .where(
                    WorkspaceInvitation.workspace_uuid == workspace_uuid,
                    WorkspaceInvitation.status == InvitationStatus.PENDING.value,
                )
                .order_by(WorkspaceInvitation.created_at, WorkspaceInvitation.uuid)
            )
            return list((await active_session.scalars(statement)).all())

        return await self._run(operation, session=session)

    async def create_invitation(
        self,
        workspace_uuid: str,
        actor: WorkspaceMembership,
        email: str,
        role: str,
        *,
        expires_in: datetime.timedelta = datetime.timedelta(days=7),
        session: AsyncSession | None = None,
    ) -> CreatedInvitation:
        if role not in {
            MembershipRole.ADMIN.value,
            MembershipRole.DEVELOPER.value,
            MembershipRole.OPERATOR.value,
            MembershipRole.VIEWER.value,
        }:
            raise InvitationRoleError('Invitations cannot grant this role')
        normalized_email = normalize_email(email)
        if expires_in <= datetime.timedelta(0):
            raise InvitationError('Invitation expiry must be in the future')
        max_members = await self._member_limit(workspace_uuid)

        async def operation(active_session: AsyncSession) -> CreatedInvitation:
            await self._require_active_workspace(active_session, workspace_uuid)
            persisted_actor = await self._load_actor(active_session, workspace_uuid, actor, for_update=True)
            self._require_member_manager(persisted_actor, workspace_uuid)
            existing_account = await active_session.scalar(
                sqlalchemy.select(User).where(User.normalized_email == normalized_email)
            )
            if existing_account is not None:
                existing_membership = await active_session.scalar(
                    sqlalchemy.select(WorkspaceMembership).where(
                        WorkspaceMembership.workspace_uuid == workspace_uuid,
                        WorkspaceMembership.account_uuid == existing_account.uuid,
                        WorkspaceMembership.status == MembershipStatus.ACTIVE.value,
                    )
                )
                if existing_membership is not None:
                    raise AlreadyMemberError('This Account is already a Workspace member')

            existing_pending = await active_session.scalar(
                sqlalchemy.select(WorkspaceInvitation)
                .where(
                    WorkspaceInvitation.workspace_uuid == workspace_uuid,
                    WorkspaceInvitation.normalized_email == normalized_email,
                    WorkspaceInvitation.status == InvitationStatus.PENDING.value,
                )
                .with_for_update()
            )
            now = self._utcnow()
            if existing_pending is not None:
                existing_pending.status = InvitationStatus.REVOKED.value
                existing_pending.revoked_at = now
                await active_session.flush()
            # Replacing a pending invitation for the same email does not take
            # another seat, so count reservations only after revoking it.
            await self._enforce_member_limit(
                active_session,
                workspace_uuid,
                max_members,
                include_pending_invitations=True,
            )

            token = f'lbi_{secrets.token_urlsafe(32)}'
            invitation = WorkspaceInvitation(
                uuid=str(uuid.uuid4()),
                workspace_uuid=workspace_uuid,
                normalized_email=normalized_email,
                role=role,
                token_hash=hash_invitation_token(token),
                status=InvitationStatus.PENDING.value,
                expires_at=now + expires_in,
                created_by_account_uuid=persisted_actor.account_uuid,
            )
            active_session.add(invitation)
            await active_session.flush()
            return CreatedInvitation(invitation, token)

        return await self._run(operation, session=session)

    async def inspect_invitation(
        self,
        token: str,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[WorkspaceInvitation, Workspace]:
        if session is None:
            scoped_session = getattr(self.ap.persistence_mgr, 'current_session', lambda: None)()
            invitation_uow = getattr(self.ap.persistence_mgr, 'invitation_discovery_uow', None)
            tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
            if scoped_session is None and callable(invitation_uow) and callable(tenant_uow):
                token_hash = hash_invitation_token(token)
                async with invitation_uow(token_hash) as discovery:
                    invitation = await self._get_invitation_by_token(discovery.session, token, for_update=False)
                    workspace_uuid = invitation.workspace_uuid
                async with tenant_uow(workspace_uuid) as workspace_uow:
                    return await self.inspect_invitation(token, session=workspace_uow.session)

        async def operation(active_session: AsyncSession) -> tuple[WorkspaceInvitation, Workspace]:
            invitation = await self._get_invitation_by_token(active_session, token, for_update=True)
            self._validate_invitation_state(invitation)
            workspace = await active_session.get(Workspace, invitation.workspace_uuid)
            if (
                workspace is None
                or workspace.instance_uuid != self.workspace_service.instance_uuid
                or workspace.status != WorkspaceStatus.ACTIVE.value
            ):
                raise InvitationError('The invitation Workspace is unavailable')
            return invitation, workspace

        return await self._run(operation, session=session)

    async def accept_invitation(
        self,
        token: str,
        account_uuid: str,
        *,
        session: AsyncSession | None = None,
    ) -> WorkspaceMembership:
        if session is None:
            scoped_session = getattr(self.ap.persistence_mgr, 'current_session', lambda: None)()
            invitation_uow = getattr(self.ap.persistence_mgr, 'invitation_discovery_uow', None)
            tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
            if scoped_session is None and callable(invitation_uow) and callable(tenant_uow):
                token_digest = hash_invitation_token(token)
                async with invitation_uow(token_digest) as discovery:
                    invitation = await self._get_invitation_by_token(discovery.session, token, for_update=False)
                    workspace_uuid = invitation.workspace_uuid
                async with tenant_uow(workspace_uuid) as workspace_uow:
                    return await self.accept_invitation(token, account_uuid, session=workspace_uow.session)

        async def operation(active_session: AsyncSession) -> WorkspaceMembership:
            invitation = await self._get_invitation_by_token(active_session, token, for_update=True)
            self._validate_invitation_state(invitation)
            await self._require_active_workspace(active_session, invitation.workspace_uuid)
            account = await active_session.scalar(sqlalchemy.select(User).where(User.uuid == account_uuid))
            if account is None or account.status != AccountStatus.ACTIVE.value:
                raise MembershipNotFoundError('Account not found')
            if account.normalized_email != invitation.normalized_email:
                raise InvitationEmailMismatchError('Invitation email does not match the Account')

            membership = await active_session.scalar(
                sqlalchemy.select(WorkspaceMembership)
                .where(
                    WorkspaceMembership.workspace_uuid == invitation.workspace_uuid,
                    WorkspaceMembership.account_uuid == account_uuid,
                )
                .with_for_update()
            )
            if membership is None or membership.status != MembershipStatus.ACTIVE.value:
                # Seats may have been consumed after the invitation was sent.
                await self._enforce_member_limit(
                    active_session,
                    invitation.workspace_uuid,
                    await self._member_limit(invitation.workspace_uuid),
                    include_pending_invitations=False,
                )
            now = self._utcnow()
            if membership is None:
                membership = WorkspaceMembership(
                    uuid=str(uuid.uuid4()),
                    workspace_uuid=invitation.workspace_uuid,
                    account_uuid=account_uuid,
                    role=invitation.role,
                    status=MembershipStatus.ACTIVE.value,
                    source=MembershipSource.LOCAL.value,
                    invited_by_account_uuid=invitation.created_by_account_uuid,
                    joined_at=now,
                    projection_revision=0,
                )
                active_session.add(membership)
            elif membership.status != MembershipStatus.ACTIVE.value:
                membership.role = invitation.role
                membership.status = MembershipStatus.ACTIVE.value
                membership.source = MembershipSource.LOCAL.value
                membership.invited_by_account_uuid = invitation.created_by_account_uuid
                membership.joined_at = now

            invitation.status = InvitationStatus.ACCEPTED.value
            invitation.accepted_at = now
            await active_session.flush()
            return membership

        token_digest = hash_invitation_token(token)
        async with self._invitation_lock(token_digest):
            return await self._run(operation, session=session)

    @asynccontextmanager
    async def _invitation_lock(self, lock_key: str):
        """Serialize one token within workspace scope while retaining only active lock entries."""

        async with self._invitation_locks_guard:
            entry = self._invitation_locks.get(lock_key)
            if entry is None:
                entry = _InvitationLockEntry(lock=asyncio.Lock())
                self._invitation_locks[lock_key] = entry
            entry.users += 1

        await entry.lock.acquire()
        try:
            yield
        finally:
            entry.lock.release()
            async with self._invitation_locks_guard:
                entry.users -= 1
                if entry.users == 0:
                    self._invitation_locks.pop(lock_key, None)

    async def revoke_invitation(
        self,
        workspace_uuid: str,
        invitation_uuid: str,
        actor: WorkspaceMembership,
        *,
        session: AsyncSession | None = None,
    ) -> WorkspaceInvitation:
        async def operation(active_session: AsyncSession) -> WorkspaceInvitation:
            await self._require_active_workspace(active_session, workspace_uuid)
            persisted_actor = await self._load_actor(active_session, workspace_uuid, actor, for_update=True)
            self._require_member_manager(persisted_actor, workspace_uuid)
            invitation = await active_session.scalar(
                sqlalchemy.select(WorkspaceInvitation)
                .where(
                    WorkspaceInvitation.uuid == invitation_uuid,
                    WorkspaceInvitation.workspace_uuid == workspace_uuid,
                )
                .with_for_update()
            )
            if invitation is None:
                raise InvitationError('Invitation not found')
            if invitation.status == InvitationStatus.REVOKED.value:
                return invitation
            if invitation.status != InvitationStatus.PENDING.value:
                self._validate_invitation_state(invitation)
            invitation.status = InvitationStatus.REVOKED.value
            invitation.revoked_at = self._utcnow()
            await active_session.flush()
            return invitation

        return await self._run(operation, session=session)

    async def cleanup_expired_invitations(
        self,
        *,
        retention: datetime.timedelta = datetime.timedelta(0),
        active_bindings: typing.Iterable[WorkspaceExecutionBinding] | None = None,
    ) -> int:
        """Delete expired invitation records without crossing Cloud tenant scopes."""
        cutoff = self._utcnow() - retention

        async def cleanup_session(active_session: AsyncSession, workspace_uuid: str | None = None) -> int:
            statement = sqlalchemy.delete(WorkspaceInvitation).where(
                WorkspaceInvitation.status.in_((InvitationStatus.PENDING.value, InvitationStatus.EXPIRED.value)),
                WorkspaceInvitation.expires_at <= cutoff,
            )
            if workspace_uuid is not None:
                statement = statement.where(WorkspaceInvitation.workspace_uuid == workspace_uuid)
            result = await active_session.execute(statement)
            return int(result.rowcount or 0)

        if getattr(getattr(self.ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime':
            list_bindings = getattr(self.workspace_service, 'list_active_execution_bindings', None)
            tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
            if not callable(list_bindings) or not callable(tenant_uow):
                raise RuntimeError('Cloud invitation cleanup requires tenant units of work')
            deleted = 0
            bindings = active_bindings if active_bindings is not None else await list_bindings()
            for binding in bindings:
                async with tenant_uow(binding.workspace_uuid) as uow:
                    deleted += await cleanup_session(uow.session, binding.workspace_uuid)
            return deleted
        return await self._run(cleanup_session, session=None)

    async def run_expired_invitation_cleanup(self, *, interval_seconds: float = 3600) -> None:
        """Periodically remove expired records, waiting first so expiry inspection wins."""
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await self.cleanup_expired_invitations()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.ap.logger.exception('Expired Workspace invitation cleanup failed')

    async def update_member_role(
        self,
        workspace_uuid: str,
        target_account_uuid: str,
        role: str,
        actor: WorkspaceMembership,
        *,
        session: AsyncSession | None = None,
    ) -> WorkspaceMembership:
        if role not in {item.value for item in MembershipRole}:
            raise MembershipPermissionError('Unknown Workspace role')
        if role == MembershipRole.OWNER.value:
            raise MembershipPermissionError('Workspace ownership cannot be transferred')

        async def operation(active_session: AsyncSession) -> WorkspaceMembership:
            await self._require_active_workspace(active_session, workspace_uuid)
            persisted_actor = await self._load_actor(active_session, workspace_uuid, actor, for_update=True)
            self._require_member_manager(persisted_actor, workspace_uuid)
            target = await self._get_active_member_for_update(
                active_session,
                workspace_uuid,
                target_account_uuid,
            )
            self._require_can_manage_target(persisted_actor, target, new_role=role)
            if target.role == MembershipRole.OWNER.value:
                raise LastOwnerError('The Workspace owner cannot be removed or demoted')
            target.role = role
            await active_session.flush()
            return target

        return await self._run(operation, session=session)

    async def remove_member(
        self,
        workspace_uuid: str,
        target_account_uuid: str,
        actor: WorkspaceMembership,
        *,
        session: AsyncSession | None = None,
    ) -> WorkspaceMembership:
        async def operation(active_session: AsyncSession) -> WorkspaceMembership:
            await self._require_active_workspace(active_session, workspace_uuid)
            persisted_actor = await self._load_actor(active_session, workspace_uuid, actor, for_update=True)
            self._require_member_manager(persisted_actor, workspace_uuid)
            target = await self._get_active_member_for_update(
                active_session,
                workspace_uuid,
                target_account_uuid,
            )
            self._require_can_manage_target(persisted_actor, target)
            if target.role == MembershipRole.OWNER.value:
                raise LastOwnerError('The Workspace owner cannot be removed or demoted')
            target.status = MembershipStatus.REMOVED.value
            await active_session.flush()
            return target

        return await self._run(operation, session=session)

    async def _get_invitation_by_token(
        self,
        session: AsyncSession,
        token: str,
        *,
        for_update: bool,
    ) -> WorkspaceInvitation:
        if not isinstance(token, str) or not token.startswith('lbi_'):
            raise InvitationError('Invitation not found')
        statement = sqlalchemy.select(WorkspaceInvitation).where(
            WorkspaceInvitation.token_hash == hash_invitation_token(token)
        )
        if for_update:
            statement = statement.with_for_update()
        invitation = await session.scalar(statement)
        if invitation is None:
            raise InvitationError('Invitation not found')
        return invitation

    async def _require_active_workspace(
        self,
        session: AsyncSession,
        workspace_uuid: str,
    ) -> Workspace:
        workspace = await session.get(Workspace, workspace_uuid)
        if (
            workspace is None
            or workspace.instance_uuid != self.workspace_service.instance_uuid
            or workspace.status != WorkspaceStatus.ACTIVE.value
        ):
            raise WorkspaceNotFoundError('Workspace not found')
        return workspace

    async def _member_limit(self, workspace_uuid: str) -> int:
        """Return the Workspace member cap, or -1 when members are uncapped.

        Only Cloud entitlements cap members; self-hosted editions keep their
        existing unlimited collaboration behavior.
        """

        if getattr(getattr(self.ap, 'deployment', None), 'mode', None) != 'cloud':
            return -1
        from ..api.http.service.workspace_limits import workspace_limits

        return (await workspace_limits(self.ap, workspace_uuid)).get('max_members', -1)

    async def _enforce_member_limit(
        self,
        session: AsyncSession,
        workspace_uuid: str,
        max_members: int,
        *,
        include_pending_invitations: bool,
    ) -> None:
        """Reject a seat reservation once active members (and pending invites) fill the plan."""

        if max_members < 0:
            return
        # Serialize seat accounting across concurrent invites and accepts.
        await session.execute(
            sqlalchemy.select(Workspace.uuid).where(Workspace.uuid == workspace_uuid).with_for_update()
        )
        total = await session.scalar(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(WorkspaceMembership)
            .where(
                WorkspaceMembership.workspace_uuid == workspace_uuid,
                WorkspaceMembership.status == MembershipStatus.ACTIVE.value,
            )
        )
        if include_pending_invitations:
            total += await session.scalar(
                sqlalchemy.select(sqlalchemy.func.count())
                .select_from(WorkspaceInvitation)
                .where(
                    WorkspaceInvitation.workspace_uuid == workspace_uuid,
                    WorkspaceInvitation.status == InvitationStatus.PENDING.value,
                    WorkspaceInvitation.expires_at > self._utcnow(),
                )
            )
        if total >= max_members:
            raise MemberLimitReachedError(f'Workspace member limit ({max_members}) reached')

    def _validate_invitation_state(self, invitation: WorkspaceInvitation) -> None:
        if invitation.status == InvitationStatus.REVOKED.value:
            raise InvitationRevokedError('Invitation was revoked')
        if invitation.status == InvitationStatus.ACCEPTED.value:
            raise InvitationUsedError('Invitation was already accepted')
        if invitation.status == InvitationStatus.EXPIRED.value or invitation.expires_at <= self._utcnow():
            invitation.status = InvitationStatus.EXPIRED.value
            raise InvitationExpiredError('Invitation has expired')
        if invitation.status != InvitationStatus.PENDING.value:
            raise InvitationError('Invitation is not pending')

    async def _expire_pending_invitations(
        self,
        session: AsyncSession,
        *,
        workspace_uuid: str,
    ) -> None:
        await session.execute(
            sqlalchemy.update(WorkspaceInvitation)
            .where(
                WorkspaceInvitation.workspace_uuid == workspace_uuid,
                WorkspaceInvitation.status == InvitationStatus.PENDING.value,
                WorkspaceInvitation.expires_at <= self._utcnow(),
            )
            .values(status=InvitationStatus.EXPIRED.value)
        )

    async def _get_active_member_for_update(
        self,
        session: AsyncSession,
        workspace_uuid: str,
        account_uuid: str,
    ) -> WorkspaceMembership:
        membership = await session.scalar(
            sqlalchemy.select(WorkspaceMembership)
            .where(
                WorkspaceMembership.workspace_uuid == workspace_uuid,
                WorkspaceMembership.account_uuid == account_uuid,
                WorkspaceMembership.status == MembershipStatus.ACTIVE.value,
            )
            .with_for_update()
        )
        if membership is None:
            raise MembershipNotFoundError('Workspace member not found')
        return membership

    async def _load_actor(
        self,
        session: AsyncSession,
        workspace_uuid: str,
        actor: WorkspaceMembership,
        *,
        for_update: bool = False,
    ) -> WorkspaceMembership:
        self._require_actor_workspace(actor, workspace_uuid)
        statement = sqlalchemy.select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_uuid == workspace_uuid,
            WorkspaceMembership.account_uuid == actor.account_uuid,
            WorkspaceMembership.status == MembershipStatus.ACTIVE.value,
        )
        if for_update:
            statement = statement.with_for_update()
        persisted_actor = await session.scalar(statement)
        if persisted_actor is None:
            raise WorkspaceNotFoundError('Workspace not found')
        return persisted_actor

    def _require_actor_workspace(self, actor: WorkspaceMembership, workspace_uuid: str) -> None:
        if actor.workspace_uuid != workspace_uuid or actor.status != MembershipStatus.ACTIVE.value:
            raise WorkspaceNotFoundError('Workspace not found')

    def _require_member_manager(self, actor: WorkspaceMembership, workspace_uuid: str) -> None:
        self._require_actor_workspace(actor, workspace_uuid)
        if actor.role not in {MembershipRole.OWNER.value, MembershipRole.ADMIN.value}:
            raise MembershipPermissionError('Member management permission is required')

    def _require_can_manage_target(
        self,
        actor: WorkspaceMembership,
        target: WorkspaceMembership,
        *,
        new_role: str | None = None,
    ) -> None:
        if actor.role == MembershipRole.ADMIN.value and (
            target.role == MembershipRole.OWNER.value or new_role == MembershipRole.OWNER.value
        ):
            raise MembershipPermissionError('Admins cannot manage Workspace owners')

    @staticmethod
    def _utcnow() -> datetime.datetime:
        return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

    async def _run(
        self,
        operation: Callable[[AsyncSession], Awaitable[T]],
        *,
        session: AsyncSession | None,
        read_only: bool = False,
    ) -> T:
        if session is not None:
            return await operation(session)
        current_session = getattr(self.ap.persistence_mgr, 'current_session', lambda: None)()
        if current_session is not None:
            return await operation(current_session)
        if getattr(getattr(self.ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime':
            require_current_session = getattr(self.ap.persistence_mgr, 'require_current_session', None)
            if callable(require_current_session):
                require_current_session()
            raise RuntimeError('Cloud collaboration services require an explicit persistence unit of work')
        async with self._session_factory()() as owned_session:
            if read_only:
                return await operation(owned_session)
            async with owned_session.begin():
                return await operation(owned_session)
