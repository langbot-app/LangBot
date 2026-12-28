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
