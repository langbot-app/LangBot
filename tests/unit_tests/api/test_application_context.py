import pytest

from langbot.pkg.api import authz as api_authz
from langbot.pkg.api import context as api_context
from langbot.pkg.api.http import authz as http_authz
from langbot.pkg.api.http import context as http_context
from langbot.pkg.api.http.service import tenant as http_tenant
from langbot.pkg.entity import authz, context, tenant


@pytest.mark.parametrize(
    ('canonical', 'compatibility_modules', 'exports'),
    [
        (
            context,
            (api_context, http_context),
            {'PrincipalType', 'PrincipalContext', 'WorkspaceContext', 'RequestContext', 'ExecutionContext'},
        ),
        (
            authz,
            (api_authz, http_authz),
            {
                'WorkspaceRole',
                'Permission',
                'AuthorizationError',
                'AuthenticationDeniedError',
                'WorkspaceRequiredError',
                'PermissionDeniedError',
                'EditionLimitError',
                'permissions_for_role',
                'has_permission',
                'require_permission',
            },
        ),
        (
            tenant,
            (http_tenant,),
            {'TenantContext', 'require_workspace_uuid', 'scope_statement'},
        ),
    ],
)
def test_application_contracts_are_compatibly_reexported(canonical, compatibility_modules, exports):
    assert set(canonical.__all__) == exports
    for legacy_module in compatibility_modules:
        assert legacy_module.__all__ == canonical.__all__
        for name in exports:
            assert getattr(legacy_module, name) is getattr(canonical, name)


def test_request_context_is_defined_in_foundation():
    assert context.RequestContext.__module__ == 'langbot.pkg.entity.context'


def test_workspace_roles_and_permissions_keep_their_wire_values():
    assert {name: role.value for name, role in authz.WorkspaceRole.__members__.items()} == {
        'OWNER': 'owner',
        'ADMIN': 'admin',
        'DEVELOPER': 'developer',
        'OPERATOR': 'operator',
        'VIEWER': 'viewer',
    }
    assert {name: permission.value for name, permission in authz.Permission.__members__.items()} == {
        'WORKSPACE_VIEW': 'workspace.view',
        'WORKSPACE_UPDATE': 'workspace.update',
        'WORKSPACE_DELETE': 'workspace.delete',
        'MEMBER_VIEW': 'member.view',
        'MEMBER_INVITE': 'member.invite',
        'MEMBER_UPDATE_ROLE': 'member.update_role',
        'MEMBER_REMOVE': 'member.remove',
        'RESOURCE_VIEW': 'resource.view',
        'RESOURCE_MANAGE': 'resource.manage',
        'RUNTIME_OPERATE': 'runtime.operate',
        'PROVIDER_SECRET_MANAGE': 'provider_secret.manage',
        'API_KEY_MANAGE': 'api_key.manage',
        'AUDIT_VIEW': 'audit.view',
        'DATA_EXPORT': 'data.export',
        'BILLING_LINK_MANAGE': 'billing_link.manage',
    }
