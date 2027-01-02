"""Workspace-bound reads shared by plugin admission and reconciliation."""

from __future__ import annotations

import typing

import sqlalchemy as sa

from ...entity.persistence.plugin import GENERAL_PARSERS, PluginSetting
from ..pending_reads import UNGROUPED, read_pending, workspace_lookup
from ..tenant_uow import TENANT_SETTING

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
    sa.select(PluginSetting.__table__)
    .where(_COLUMNS.workspace_uuid == sa.bindparam('workspace'))
    .order_by(_COLUMNS.priority.desc(), _COLUMNS.created_at.asc())
)
_REPLAY_FIELDS = (
    'plugin_author',
    'plugin_name',
    'installation_uuid',
    'artifact_digest',
    'runtime_revision',
    'enabled',
    'tombstoned_at',
    'install_info',
)


async def startup_settings(manager: PersistenceManager, workspace_uuid: str) -> list[PluginSetting]:
    """Use the existing startup tenant transaction and retain only replay fields."""
    result = await manager.execute_async(_DIRECTORY, {'workspace': workspace_uuid})
    return [PluginSetting(**{key: row[key] for key in _REPLAY_FIELDS}) for row in result.mappings()]


def watch_plugin_writes(manager: PersistenceManager, coverage: dict[str, typing.Any]) -> typing.Callable[[], None]:
    """Observe Core and ORM writes on this Core's engine until the first replay."""
    engine = manager.get_db_engine().sync_engine

    def before_execute(conn, statement, multiparams, params, execution_options):
        if (
            isinstance(statement, (sa.Insert, sa.Update, sa.Delete))
            and statement.table.name == PluginSetting.__tablename__
        ):
            # A rollback costs a reread. Waiting for a post-commit callback could
            # leave a committed change invisible to the startup replay.
            scope = manager.current_scope()
            workspace = dict(scope.settings).get(TENANT_SETTING) if scope else None
            if workspace:
                coverage.pop(workspace, None)
            else:
                coverage.clear()

    sa.event.listen(engine, 'before_execute', before_execute)
    return lambda: sa.event.remove(engine, 'before_execute', before_execute)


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
