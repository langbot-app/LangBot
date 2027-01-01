"""Fence Chat bindings and retirement in the same Workspace transaction."""

from contextlib import asynccontextmanager

import sqlalchemy as sa

from ...entity.persistence.pipeline import LegacyPipeline
from ..dialect import reserve_write_lock


@asynccontextmanager
async def lock_pipeline_targets(persistence, workspace, targets, *, deleting=False):
    """Lock in a stable order, then recheck existence before publishing a binding."""
    if not targets:
        yield
        return

    async with persistence.tenant_write_uow(workspace, operation='pipeline.routing') as uow:
        await reserve_write_lock(uow, uow, LegacyPipeline, sa.false())
        rows = await uow.execute(
            sa.select(LegacyPipeline.uuid)
            .where(LegacyPipeline.workspace_uuid == workspace, LegacyPipeline.uuid.in_(targets))
            .order_by(LegacyPipeline.uuid)
            .with_for_update(read=not deleting, key_share=not deleting)
        )
        if not deleting and set(rows.scalars()) != targets:
            raise ValueError('Pipeline not found')
        yield
