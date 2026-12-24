"""Workspace-bound reads shared by plugin admission and reconciliation."""

from __future__ import annotations

import typing

import sqlalchemy as sa

from ...entity.persistence.plugin import PluginSetting
from ..pending_reads import UNGROUPED, read_pending, workspace_lookup

if typing.TYPE_CHECKING:
    from ..mgr import PersistenceManager


_INSTALLATION_FLAGS = workspace_lookup(
    sa.select(PluginSetting.installation_uuid, PluginSetting.enabled),
    PluginSetting.workspace_uuid,
    PluginSetting.installation_uuid,
)
_COLUMNS = PluginSetting.__table__.c
_SETTING = sa.select(*_COLUMNS).where(
    _COLUMNS.workspace_uuid == sa.bindparam('workspace'), _COLUMNS.installation_uuid == sa.bindparam('installation')
)
_ENABLED = _SETTING.with_only_columns(_COLUMNS.enabled)
_DIRECTORY = (
    sa.select(*_COLUMNS)
    .where(_COLUMNS.workspace_uuid == sa.bindparam('workspace'))
    .order_by(_COLUMNS.priority.desc(), _COLUMNS.created_at.asc())
)


def _reader(manager: PersistenceManager, workspace_uuid: str):
    if (
        isinstance(workspace_uuid, str)
        and workspace_uuid.strip()
        and callable(getattr(type(manager), '_local_workspace_reader', None))
    ):
        return manager._local_workspace_reader(workspace_uuid)
    return None


async def installation_row(
    manager: PersistenceManager, workspace_uuid: str, installation_uuid: str, *, enabled_only: bool
):
    if enabled_only:
        flag = await read_pending(manager, workspace_uuid, _INSTALLATION_FLAGS, installation_uuid)
        if flag is not UNGROUPED:
            return flag
    engine = _reader(manager, workspace_uuid)
    if engine is not None:
        async with engine.connect() as conn:
            result = await conn.execute(
                _ENABLED if enabled_only else _SETTING,
                {'workspace': workspace_uuid, 'installation': installation_uuid},
            )
    else:
        result = await manager.execute_async(
            sa.select(PluginSetting.enabled if enabled_only else PluginSetting).where(
                PluginSetting.workspace_uuid == workspace_uuid,
                PluginSetting.installation_uuid == installation_uuid,
            )
        )
    return result.first()


async def workspace_settings(manager: PersistenceManager, workspace_uuid: str) -> list[PluginSetting]:
    engine = _reader(manager, workspace_uuid)
    if engine is not None:
        async with engine.connect() as conn:
            result = await conn.execute(_DIRECTORY, {'workspace': workspace_uuid})
    elif callable(getattr(manager, 'tenant_uow', None)):
        async with manager.tenant_uow(workspace_uuid) as uow:
            result = await uow.execute(_DIRECTORY.params(workspace=workspace_uuid))
            return [PluginSetting(**dict(row)) for row in result.mappings().all()]
    else:
        result = await manager.execute_async(_DIRECTORY.params(workspace=workspace_uuid))
    return [PluginSetting(**dict(row)) for row in result.mappings().all()]
