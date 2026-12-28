"""Workspace-bound reads shared by plugin admission and reconciliation."""

from __future__ import annotations

import typing

import sqlalchemy as sa

from ...entity.persistence.plugin import GENERAL_PARSERS, PluginSetting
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


async def legacy_vision_settings(manager: PersistenceManager, workspace_uuid: str) -> dict:
    """Read only the old installation's OCR preferences. Never transfer plugin grants."""
    result = await manager.execute_async(
        sa.select(PluginSetting.config, PluginSetting.permission_grants).where(
            PluginSetting.workspace_uuid == workspace_uuid,
            PluginSetting.plugin_author == GENERAL_PARSERS[0],
            PluginSetting.plugin_name == GENERAL_PARSERS[1],
            PluginSetting.enabled.is_(True),
            PluginSetting.tombstoned_at.is_(None),
        )
    )
    row = result.first()
    if row is None or not isinstance(row.config, dict):
        return {}
    grants = row.permission_grants
    if grants is not None and (
        not isinstance(grants, dict) or 'models.invoke' not in (grants.get('capabilities') or [])
    ):
        return {}
    model = row.config.get('vision_llm_model_uuid')
    enabled = row.config.get('enable_vision')
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {'1', 'true', 'yes', 'y', 'on'}
    if enabled not in (True, 1) or not isinstance(model, str) or not model.strip():
        return {}
    return {'enable_vision': True, 'vision_llm_model_uuid': model.strip()}
