"""HTTP compatibility exports for transport-neutral authorization."""

from ..authz import (
    AuthenticationDeniedError,
    AuthorizationError,
    EditionLimitError,
    Permission,
    PermissionDeniedError,
    WorkspaceRequiredError,
    WorkspaceRole,
    has_permission,
    permissions_for_role,
    require_permission,
)

__all__ = [
    'AuthenticationDeniedError',
    'AuthorizationError',
    'EditionLimitError',
    'Permission',
    'PermissionDeniedError',
    'WorkspaceRequiredError',
    'WorkspaceRole',
    'has_permission',
    'permissions_for_role',
    'require_permission',
]
