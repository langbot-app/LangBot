"""Fixed Workspace execution lookup shared by independent and transaction-owned reads."""

import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from ...entity.persistence.workspace import Workspace, WorkspaceExecutionState


_WORKSPACE_COLUMNS = Workspace.__table__.c
_EXECUTION_COLUMNS = WorkspaceExecutionState.__table__.c
_EXECUTION_PROJECTION = (
    sqlalchemy.select(
        _WORKSPACE_COLUMNS.uuid,
        _WORKSPACE_COLUMNS.instance_uuid,
        _WORKSPACE_COLUMNS.source,
        _WORKSPACE_COLUMNS.status,
        _WORKSPACE_COLUMNS.created_at,
        _EXECUTION_COLUMNS.instance_uuid.label('execution_instance_uuid'),
        _EXECUTION_COLUMNS.active_generation,
        _EXECUTION_COLUMNS.state,
        _EXECUTION_COLUMNS.write_fenced,
        _EXECUTION_COLUMNS.source.label('execution_source'),
    )
    .outerjoin(WorkspaceExecutionState.__table__, _EXECUTION_COLUMNS.workspace_uuid == _WORKSPACE_COLUMNS.uuid)
    .where(_WORKSPACE_COLUMNS.uuid == sqlalchemy.bindparam('workspace_uuid'))
)


async def read_execution_projection(
    executor: AsyncConnection | AsyncSession, workspace_uuid: str
) -> sqlalchemy.RowMapping | None:
    result = await executor.execute(_EXECUTION_PROJECTION, {'workspace_uuid': workspace_uuid})
    return result.mappings().first()


async def read_execution_metadata(session: AsyncSession, workspace_uuid: str, statement):
    """Join a bounded, tenant-scoped metadata lookup to the existing execution projection.

    Only for fresh input reads. Never authorize against a stale projection
    in a caller-owned unit of work with pending directory changes.
    """
    if session.new or session.dirty or session.deleted:
        raise RuntimeError('Execution metadata requires a clean session')
    item = statement.subquery()
    query = _EXECUTION_PROJECTION.outerjoin(item, item.c.workspace_uuid == _WORKSPACE_COLUMNS.uuid).add_columns(
        *(column.label('item_' + column.key) for column in item.c)
    )
    rows = (await session.execute(query, {'workspace_uuid': workspace_uuid})).mappings().all()
    return (rows[0] if rows else None), [
        {key: row['item_' + key] for key in item.c.keys()} for row in rows if row['item_workspace_uuid'] is not None
    ]
