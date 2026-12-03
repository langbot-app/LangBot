"""HTTP service compatibility exports for transport-neutral tenant scoping."""

from ....entity.tenant import TenantContext, require_workspace_uuid, scope_statement

__all__ = ['TenantContext', 'require_workspace_uuid', 'scope_statement']
