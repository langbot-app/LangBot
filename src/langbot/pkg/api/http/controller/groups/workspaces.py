from __future__ import annotations

import typing

import quart

from .....cloud.message_quota import message_quota_display, message_quota_status

from ...authz import Permission, permissions_for_role
from ...context import PrincipalType, RequestContext
from ...service.user import AccountExistsLoginRequiredError, ControlPlaneDirectoryRequiredError
from .....entity.persistence.workspace import Workspace, WorkspaceInvitation, WorkspaceMembership
from .....entity.persistence.workspace import WorkspaceSource
from .....workspace.collaboration import WorkspaceMemberView
from .....workspace.errors import WorkspaceNotFoundError
from .....workspace.invitation_delivery import InvitationDeliveryService
from .....operation_trace import service as settings_service
from .. import group
from .....i18n import SUPPORTED_LANGUAGES
from .....i18n.workspace import (
    DEFAULT_TIMEZONE,
    get_workspace_language,
    get_workspace_timezone_setting,
    set_workspace_language,
    set_workspace_timezone,
)


def _workspace_payload(workspace: Workspace) -> dict[str, typing.Any]:
    return {
        'uuid': workspace.uuid,
        'instance_uuid': workspace.instance_uuid,
        'name': workspace.name,
        'slug': workspace.slug,
        'type': workspace.type,
        'status': workspace.status,
        'source': workspace.source,
    }


def _membership_payload(
    membership: WorkspaceMembership,
    *,
    display_name: str,
    email: str,
) -> dict[str, typing.Any]:
    return {
        'uuid': membership.uuid,
        'workspace_uuid': membership.workspace_uuid,
        'account_uuid': membership.account_uuid,
        'display_name': display_name,
        'email': email,
        'role': membership.role,
        'status': membership.status,
        'joined_at': membership.joined_at.isoformat() if membership.joined_at else None,
        'created_at': membership.created_at.isoformat() if membership.created_at else None,
    }


def _invitation_payload(invitation: WorkspaceInvitation) -> dict[str, typing.Any]:
    """Serialize an invitation without its bearer-secret hash."""

    return {
        'uuid': invitation.uuid,
        'workspace_uuid': invitation.workspace_uuid,
        'normalized_email': invitation.normalized_email,
        'role': invitation.role,
        'status': invitation.status,
        'expires_at': invitation.expires_at.isoformat(),
        'created_at': invitation.created_at.isoformat() if invitation.created_at else None,
    }


def _mask_invitation_email(email: str) -> str:
    """Hint which address an invitation targets without disclosing it."""
    local, sep, domain = (email or '').partition('@')
    if not sep or not local or not domain:
        return '***'
    return f'{local[0]}***@{domain}'


def _invitation_preview_payload(invitation: WorkspaceInvitation) -> dict[str, typing.Any]:
    return {
        'masked_email': _mask_invitation_email(invitation.normalized_email),
        'role': invitation.role,
        'status': invitation.status,
        'expires_at': invitation.expires_at.isoformat(),
    }


def _workspace_preview_payload(workspace: Workspace) -> dict[str, typing.Any]:
    return {
        'name': workspace.name,
        'slug': workspace.slug,
    }


@group.group_class('workspaces', '/api/v1/workspaces')
class WorkspacesRouterGroup(group.RouterGroup):
    async def _run_in_workspace_uow(
        self, workspace_uuid: str, operation: typing.Callable[[], typing.Awaitable[typing.Any]]
    ):
        """Bind collaboration persistence to the selected tenant in Cloud."""
        cloud_runtime = getattr(getattr(self.ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
        if cloud_runtime:
            async with self.ap.persistence_mgr.tenant_uow(workspace_uuid):
                return await operation()
        return await operation()

    async def initialize(self) -> None:
        async def workspace_operation(operation_id, context, payload):
            from langbot.pkg.api.application import ApplicationAPIException

            try:
                return self.success(data=await self.ap.application_api.execute(operation_id, context, payload))
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)

        @self.route('/current/services/search', methods=['GET'], permission=Permission.WORKSPACE_VIEW)
        async def get_search_settings(request_context: RequestContext):
            return await workspace_operation('services.search.get', request_context, {})

        @self.route('/current/services/search', methods=['PUT'], permission=Permission.WORKSPACE_UPDATE)
        async def update_search_settings(request_context: RequestContext):
            return await workspace_operation('services.search.update', request_context, await quart.request.get_json())

        @self.route('/current/services/search/test', methods=['POST'], permission=Permission.WORKSPACE_UPDATE)
        async def test_search_settings(request_context: RequestContext):
            return await workspace_operation('services.search.test', request_context, {})

        @self.route('/current/services/render', methods=['GET'], permission=Permission.WORKSPACE_VIEW)
        async def get_render_settings(request_context: RequestContext):
            return await workspace_operation('services.render.get', request_context, {})

        @self.route('/current/services/render', methods=['PUT'], permission=Permission.WORKSPACE_UPDATE)
        async def update_render_settings(request_context: RequestContext):
            return await workspace_operation('services.render.update', request_context, await quart.request.get_json())

        @self.route('/current/services/render/templates', methods=['GET'], permission=Permission.WORKSPACE_VIEW)
        async def get_render_templates(request_context: RequestContext):
            return await workspace_operation('services.render.templates', request_context, {})

        @self.route('/current/services/render/test', methods=['POST'], permission=Permission.WORKSPACE_UPDATE)
        async def test_render_settings(request_context: RequestContext):
            return await workspace_operation('services.render.test', request_context, {})

        @self.route(
            '/current/sandbox',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.WORKSPACE_VIEW,
        )
        async def get_sandbox(request_context: RequestContext):
            return await workspace_operation(
                'workspace.sandbox.get', request_context, {'refresh': quart.request.args.get('refresh') == 'true'}
            )

        @self.route(
            '/current/sandbox',
            methods=['PUT'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.WORKSPACE_UPDATE,
        )
        async def update_sandbox(request_context: RequestContext):
            return await workspace_operation(
                'workspace.sandbox.update', request_context, await quart.request.get_json()
            )

        @self.route(
            '/current/sandbox',
            methods=['DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.WORKSPACE_UPDATE,
        )
        async def reset_sandbox(request_context: RequestContext):
            return await workspace_operation('workspace.sandbox.reset', request_context, {})

        @self.route(
            '/current/sandbox/check',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.WORKSPACE_UPDATE,
        )
        async def check_sandbox(request_context: RequestContext):
            return await workspace_operation('workspace.sandbox.check', request_context, await quart.request.get_json())

        @self.route(
            '/current/sandbox/test',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.WORKSPACE_UPDATE,
        )
        async def test_sandbox(request_context: RequestContext):
            return await workspace_operation('workspace.sandbox.test', request_context, await quart.request.get_json())

        @self.route(
            '/current/language',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.WORKSPACE_VIEW,
        )
        async def get_language(request_context: RequestContext):
            return self.success(
                data={
                    'language': await get_workspace_language(self.ap, request_context.workspace_uuid, refresh=True),
                    'supported_languages': list(SUPPORTED_LANGUAGES),
                }
            )

        @self.route(
            '/current/language',
            methods=['PUT'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.WORKSPACE_UPDATE,
        )
        async def update_language(request_context: RequestContext):
            body = await quart.request.get_json()
            locale = body.get('language') if isinstance(body, dict) else None
            if locale not in SUPPORTED_LANGUAGES:
                return self.http_status(400, 'invalid_language', 'Unsupported Workspace language')
            locale = await set_workspace_language(self.ap, request_context.workspace_uuid, locale)
            return self.success(data={'language': locale})

        @self.route(
            '/current/timezone',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.WORKSPACE_VIEW,
        )
        async def get_timezone(request_context: RequestContext):
            configured = await get_workspace_timezone_setting(self.ap, request_context.workspace_uuid, refresh=True)
            return self.success(data={'timezone': configured or DEFAULT_TIMEZONE, 'configured': configured is not None})

        @self.route(
            '/current/timezone',
            methods=['PUT'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.WORKSPACE_UPDATE,
        )
        async def update_timezone(request_context: RequestContext):
            body = await quart.request.get_json()
            value = body.get('timezone') if isinstance(body, dict) else None
            try:
                value = await set_workspace_timezone(self.ap, request_context.workspace_uuid, value)
            except ValueError:
                return self.http_status(400, 'invalid_timezone', 'Unknown time zone')
            return self.success(data={'timezone': value, 'configured': True})

        @self.route('/bootstrap', methods=['GET'], auth_type=group.AuthType.ACCOUNT_TOKEN)
        async def _(account) -> typing.Any:
            """List the active Workspaces available to an authenticated Account.

            This account-only endpoint intentionally runs before Workspace
            selection. It never accepts a selector as authority and does not
            choose a default Workspace for a multi-membership Account.
            """

            accesses = await self.ap.workspace_collaboration_service.list_account_workspaces(account.uuid)
            resolver = getattr(self.ap, 'entitlement_resolver', None)
            workspaces: list[dict[str, typing.Any]] = []
            for access in accesses:
                plan_name: str | None = None
                if access.workspace.source == WorkspaceSource.CLOUD_PROJECTION.value and resolver is not None:
                    entitlement = await resolver.resolve(
                        access.workspace.uuid,
                        minimum_revision=access.membership.projection_revision,
                    )
                    plan_name = entitlement.plan_name
                workspaces.append(
                    {
                        'workspace': _workspace_payload(access.workspace),
                        'membership': _membership_payload(
                            access.membership,
                            display_name=account.user,
                            email=account.normalized_email,
                        ),
                        'permissions': sorted(permissions_for_role(access.membership.role)),
                        'placement_generation': access.execution.placement_generation,
                        'plan_name': plan_name,
                    }
                )
            return self.success(data={'workspaces': workspaces})

        @self.route('', methods=['GET'], auth_type=group.AuthType.ACCOUNT_TOKEN)
        async def _(account) -> typing.Any:
            accesses = await self.ap.workspace_collaboration_service.list_account_workspaces(account.uuid)
            return self.success(data={'workspaces': [_workspace_payload(access.workspace) for access in accesses]})

        @self.route('', methods=['POST'], permission=Permission.WORKSPACE_VIEW)
        async def _(request_context: RequestContext) -> typing.Any:
            if self.ap.workspace_service.policy.multi_workspace_enabled:
                return self.http_status(
                    409,
                    'control_plane_required',
                    'Cloud Workspaces are created by the SaaS control plane',
                )
            return self.http_status(403, 'edition_limit', 'This edition supports one Workspace per instance')

        @self.route('/current/message-quota', methods=['GET'], permission=Permission.WORKSPACE_VIEW)
        async def _(request_context: RequestContext) -> typing.Any:
            return self.success(data=await message_quota_status(self.ap, request_context.workspace_uuid))

        @self.route('/current', methods=['GET'], permission=Permission.WORKSPACE_VIEW)
        async def _(request_context: RequestContext) -> typing.Any:
            membership = quart.g.workspace_membership
            workspace = await self.ap.workspace_service.get_workspace(request_context.workspace_uuid)
            plan_name: str | None = None
            limitation = None
            current_plan = None
            quota = await message_quota_display(self.ap, request_context.workspace_uuid)
            resolver = getattr(self.ap, 'entitlement_resolver', None)
            if workspace.source == WorkspaceSource.CLOUD_PROJECTION.value and resolver is not None:
                entitlement = await resolver.resolve(
                    workspace.uuid,
                    minimum_revision=request_context.entitlement_revision,
                )
                plan_name = entitlement.plan_name
                if entitlement.plan_revision is not None and entitlement.monthly_bonus_credits is not None:
                    current_plan = {
                        'name': entitlement.plan_name,
                        'subscription_started_at': entitlement.subscription_started_at,
                        'revision': entitlement.plan_revision,
                        'monthly_bonus_credits': entitlement.monthly_bonus_credits,
                        'limits': entitlement.limits,
                        'entitlement_features': entitlement.features,
                    }
                from ...service.workspace_limits import entitlement_limitation

                limitation = entitlement_limitation(entitlement)
            if request_context.principal.principal_type == PrincipalType.SUPPORT_ADMIN:
                return self.success(
                    data={
                        'workspace': _workspace_payload(workspace),
                        'membership': {
                            'uuid': None,
                            'workspace_uuid': request_context.workspace_uuid,
                            'account_uuid': None,
                            'display_name': None,
                            'email': None,
                            'role': 'owner',
                            'status': 'active',
                            'joined_at': None,
                            'created_at': None,
                        },
                        'permissions': sorted(request_context.workspace.permissions),
                        'placement_generation': request_context.placement_generation,
                        'plan_name': plan_name,
                        'current_plan': current_plan,
                        'message_quota': quota,
                        'limitation': limitation,
                    }
                )
            account = await self.ap.user_service.get_user_by_uuid(request_context.account_uuid)
            if account is None:
                return self.http_status(401, 'invalid_authentication', 'Account not found')
            return self.success(
                data={
                    'workspace': _workspace_payload(workspace),
                    'membership': _membership_payload(
                        membership,
                        display_name=account.user,
                        email=account.normalized_email,
                    ),
                    'permissions': sorted(request_context.workspace.permissions),
                    'placement_generation': request_context.placement_generation,
                    'plan_name': plan_name,
                    'current_plan': current_plan,
                    'message_quota': quota,
                    'limitation': limitation,
                }
            )

        @self.route('/<workspace_uuid>', methods=['GET'], permission=Permission.WORKSPACE_VIEW)
        async def _(workspace_uuid: str, request_context: RequestContext) -> typing.Any:
            self._require_current_workspace(workspace_uuid, request_context)
            workspace = await self.ap.workspace_service.get_workspace(workspace_uuid)
            return self.success(data={'workspace': _workspace_payload(workspace)})

        @self.route('/<workspace_uuid>/members', methods=['GET'], permission=Permission.MEMBER_VIEW)
        async def _(workspace_uuid: str, request_context: RequestContext) -> typing.Any:
            self._require_current_workspace(workspace_uuid, request_context)

            async def list_members():
                return await self.ap.workspace_collaboration_service.list_members(
                    workspace_uuid, quart.g.workspace_membership
                )

            members = await self._run_in_workspace_uow(workspace_uuid, list_members)
            return self.success(data={'members': [self._member_view_payload(item) for item in members]})

        @self.route(
            '/<workspace_uuid>/invitations',
            methods=['GET', 'POST'],
            permission=Permission.MEMBER_INVITE,
        )
        async def _(workspace_uuid: str, request_context: RequestContext) -> typing.Any:
            self._require_current_workspace(workspace_uuid, request_context)
            if quart.request.method == 'GET':

                async def list_invitations():
                    return await self.ap.workspace_collaboration_service.list_invitations(
                        workspace_uuid, quart.g.workspace_membership
                    )

                invitations = await self._run_in_workspace_uow(workspace_uuid, list_invitations)
                return self.success(data={'invitations': [_invitation_payload(item) for item in invitations]})

            data = await quart.request.get_json(silent=True) or {}

            async def create_invitation():
                return await self.ap.workspace_collaboration_service.create_invitation(
                    workspace_uuid,
                    quart.g.workspace_membership,
                    str(data.get('email', '')),
                    str(data.get('role', 'viewer')),
                )

            created = await self._run_in_workspace_uow(workspace_uuid, create_invitation)
            invite_rule = settings_service.ACTION_RULES_BY_ACTION['member_invite']
            invite_changes = [
                {
                    'field': 'invitation',
                    'before': None,
                    'after': f'{created.invitation.normalized_email}:{created.invitation.role}',
                }
            ]
            quart.g.operation_log_changes = invite_changes
            quart.g.operation_log_resource_id = created.invitation.uuid
            quart.g.operation_log_detail = {'role': created.invitation.role}
            quart.g.operation_log_summary = settings_service.build_summary(invite_rule, invite_changes)
            delivery_service = self._invitation_delivery_service()
            link = delivery_service.build_invitation_link(created.token)
            workspace = await self.ap.workspace_service.get_workspace(workspace_uuid)
            delivery = await delivery_service.deliver_invitation(
                recipient_email=created.invitation.normalized_email,
                workspace_name=workspace.name,
                invitation_link=link,
            )
            return self.success(
                data={
                    'invitation': _invitation_payload(created.invitation),
                    'token': created.token,
                    'link': link,
                    'delivery': delivery.to_public_dict(),
                }
            )

        @self.route(
            '/<workspace_uuid>/invitations/<invitation_uuid>',
            methods=['DELETE'],
            permission=Permission.MEMBER_INVITE,
        )
        async def _(
            workspace_uuid: str,
            invitation_uuid: str,
            request_context: RequestContext,
        ) -> typing.Any:
            self._require_current_workspace(workspace_uuid, request_context)

            async def revoke_invitation():
                return await self.ap.workspace_collaboration_service.revoke_invitation(
                    workspace_uuid, invitation_uuid, quart.g.workspace_membership
                )

            invitation = await self._run_in_workspace_uow(workspace_uuid, revoke_invitation)
            return self.success(data={'invitation': _invitation_payload(invitation)})

        @self.route(
            '/<workspace_uuid>/members/<account_uuid>',
            methods=['PATCH', 'DELETE'],
            permission=Permission.MEMBER_UPDATE_ROLE,
        )
        async def _(
            workspace_uuid: str,
            account_uuid: str,
            request_context: RequestContext,
        ) -> typing.Any:
            self._require_current_workspace(workspace_uuid, request_context)

            # Capture the previous role before mutating so the operation trace
            # can answer "what was changed into what" for this member.
            before_role = await self._member_role(workspace_uuid, account_uuid)

            if quart.request.method == 'DELETE':
                if Permission.MEMBER_REMOVE.value not in request_context.workspace.permissions:
                    return self.http_status(403, 'permission_denied', 'Member removal permission is required')

                async def remove_member():
                    return await self.ap.workspace_collaboration_service.remove_member(
                        workspace_uuid, account_uuid, quart.g.workspace_membership
                    )

                member = await self._run_in_workspace_uow(workspace_uuid, remove_member)
                await self._publish_member_trace(
                    rule_action='member_remove',
                    account_uuid=account_uuid,
                    changes=[
                        {
                            'field': 'member',
                            'before': f'{account_uuid}:{before_role or "unknown"}',
                            'after': 'removed',
                        }
                    ],
                )
                return self.success(data={'account_uuid': member.account_uuid})

            data = await quart.request.get_json(silent=True) or {}

            async def update_member_role():
                return await self.ap.workspace_collaboration_service.update_member_role(
                    workspace_uuid,
                    account_uuid,
                    str(data.get('role', '')),
                    quart.g.workspace_membership,
                )

            member = await self._run_in_workspace_uow(workspace_uuid, update_member_role)
            account = await self.ap.user_service.get_user_by_uuid(member.account_uuid)

            role_changes = [
                {'field': 'role', 'before': before_role, 'after': member.role},
            ]
            await self._publish_member_trace(
                rule_action='member_role_update',
                account_uuid=account_uuid,
                changes=role_changes,
                detail={
                    'member_email': account.normalized_email if account is not None else None,
                },
            )
            return self.success(
                data={
                    'member': _membership_payload(
                        member,
                        display_name=account.user if account is not None else '',
                        email=account.normalized_email if account is not None else '',
                    )
                }
            )

    async def _member_role(self, workspace_uuid: str, account_uuid: str) -> str | None:
        """Return a member's current role without failing the request."""

        try:
            members = await self.ap.workspace_collaboration_service.list_members(
                workspace_uuid, quart.g.workspace_membership
            )
        except Exception:
            return None
        for view in members:
            if view.membership.account_uuid == account_uuid:
                return view.membership.role
        return None

    async def _publish_member_trace(
        self,
        *,
        rule_action: str,
        account_uuid: str,
        changes: list[dict[str, typing.Any]],
        detail: dict[str, typing.Any] | None = None,
    ) -> None:
        """Publish request-local trace facts consumed by the route wrapper.

        ``quart.g`` is request-local, so concurrent member operations never
        share these values.
        """

        rule = settings_service.ACTION_RULES_BY_ACTION.get(rule_action)
        quart.g.operation_log_changes = changes
        quart.g.operation_log_resource_id = account_uuid
        quart.g.operation_log_detail = detail or {}
        if rule is not None:
            quart.g.operation_log_summary = settings_service.build_summary(rule, changes)

    @staticmethod
    def _require_current_workspace(workspace_uuid: str, request_context: RequestContext) -> None:
        if workspace_uuid != request_context.workspace_uuid:
            raise WorkspaceNotFoundError('Workspace not found')

    def _invitation_delivery_service(self) -> InvitationDeliveryService:
        service = getattr(self.ap, 'invitation_delivery_service', None)
        if service is None:
            service = InvitationDeliveryService(self.ap)
            self.ap.invitation_delivery_service = service
        return service

    @staticmethod
    def _member_view_payload(view: WorkspaceMemberView) -> dict[str, typing.Any]:
        return _membership_payload(
            view.membership,
            display_name=view.display_name,
            email=view.email,
        )


@group.group_class('invitations', '/api/v1/invitations')
class InvitationsRouterGroup(group.RouterGroup):
    async def initialize(self) -> None:
        @self.route('/inspect', methods=['POST'], auth_type=group.AuthType.NONE)
        async def _() -> typing.Any:
            data = await quart.request.get_json(silent=True) or {}
            invitation, workspace = await self.ap.workspace_collaboration_service.inspect_invitation(
                str(data.get('token', ''))
            )
            return self.success(
                data={
                    'invitation': _invitation_preview_payload(invitation),
                    'workspace': _workspace_preview_payload(workspace),
                }
            )

        @self.route('/accept', methods=['POST'], auth_type=group.AuthType.NONE)
        async def _() -> typing.Any:
            data = await quart.request.get_json(silent=True) or {}
            invitation_token = str(data.get('token', ''))
            if not invitation_token:
                return self.http_status(400, 'invitation_invalid', 'Invitation token is required')

            authorization = quart.request.headers.get('Authorization', '')
            if authorization.startswith('Bearer '):
                if getattr(getattr(self.ap, 'deployment', None), 'mode', 'oss') != 'cloud':
                    return self.http_status(
                        409,
                        'invitation_logout_required',
                        'Sign out before creating the invited local Account',
                    )
                try:
                    account = await self.ap.user_service.get_authenticated_account(
                        authorization.removeprefix('Bearer ')
                    )
                    if isinstance(account, str):
                        account = await self.ap.user_service.get_user_by_email(account)
                except Exception as exc:
                    return self._auth_error_response(exc)
                if account is None:
                    return self.http_status(401, 'invalid_authentication', 'Account not found')
                membership = await self.ap.workspace_collaboration_service.accept_invitation(
                    invitation_token,
                    account.uuid,
                )
                token = await self.ap.user_service.generate_jwt_token(account)
                return self.success(data={'token': token, 'workspace_uuid': membership.workspace_uuid})

            registration = data.get('registration')
            if getattr(getattr(self.ap, 'deployment', None), 'mode', 'oss') == 'cloud':
                return self.http_status(
                    401,
                    'account_exists_login_required',
                    'Login with your LangBot Account to accept this invitation',
                )
            if not isinstance(registration, dict):
                return self.http_status(
                    401,
                    'account_exists_login_required',
                    'Sign in or provide registration details to accept this invitation',
                )
            password = registration.get('password')
            if not isinstance(password, str) or len(password) < 8:
                return self.http_status(400, 'invalid_password', 'Password must contain at least 8 characters')
            try:
                _, membership = await self.ap.user_service.register_invited_account(
                    invitation_token,
                    str(registration.get('email', '')),
                    password,
                )
            except ControlPlaneDirectoryRequiredError as exc:
                return self.http_status(409, exc.code, str(exc))
            except AccountExistsLoginRequiredError as exc:
                return self.http_status(409, exc.code, str(exc))
            return self.success(data={'workspace_uuid': membership.workspace_uuid, 'login_required': True})
