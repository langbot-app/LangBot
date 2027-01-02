"""Read the signed-in Codex connection's scan without loading its credentials."""

from contextlib import nullcontext

import sqlalchemy as sa

from ...entity.persistence.model import CodexCredential
from .codex_auth import CodexAuth


async def refresh_catalogs(ap, workspace, requesters):
    """Refresh one Workspace in a single query, including scans made by other workers."""
    targets = {
        req for req in requesters if isinstance(getattr(req, 'auth', None), CodexAuth) and req.workspace == workspace
    }
    if not targets:
        return
    tenant_scope = getattr(ap.persistence_mgr, 'tenant_scope', None)
    async with tenant_scope(workspace) if callable(tenant_scope) else nullcontext():
        rows = await ap.persistence_mgr.execute_async(
            sa.select(CodexCredential.provider_uuid, CodexCredential.payload['reasoning_levels']).where(
                CodexCredential.workspace_uuid == workspace,
                CodexCredential.provider_uuid.in_({req.provider for req in targets}),
            )
        )
    levels = dict(rows.all())
    for req in targets:
        req.reasoning_levels = levels.get(req.provider) or {}
