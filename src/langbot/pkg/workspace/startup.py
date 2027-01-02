"""Tenant-scoped inputs for Cloud startup and the first shared plugin replay."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import sqlalchemy as sa

from ..entity.persistence.bot import Bot
from ..entity.persistence.mcp import MCPServer
from ..entity.persistence.metadata import WorkspaceMetadata
from ..entity.persistence.pipeline import LegacyPipeline
from ..entity.persistence.plugin import PluginSetting
from ..entity.persistence.rag import KnowledgeBase
from ..persistence.repositories.plugin_settings import startup_settings, watch_plugin_writes
from .entities import WorkspaceExecutionBinding

if TYPE_CHECKING:
    from ..core.app import Application

# Keep SQLAlchemy's flat Row contract. The same queries serve a live manager
# reload and the initial, combined read. Each runs under one tenant's RLS.
_QUERIES = {
    model: sa.select(model).where(model.workspace_uuid == sa.bindparam('workspace')).order_by(model.uuid)
    for model in (Bot, MCPServer, LegacyPipeline, KnowledgeBase)
}
_QUERIES[Bot] = _QUERIES[Bot].where(Bot.enable.is_(True))


class StartupPlugins:
    """Keep coverage for empty Workspaces, but retain rows only for installations."""

    def __init__(self, ap: Application):
        self.bindings: dict[str, WorkspaceExecutionBinding] = {}
        self.settings: dict[str, list[PluginSetting]] = {}
        self.stop_watching = watch_plugin_writes(ap.persistence_mgr, self.bindings)


@dataclass(slots=True)
class StartupData:
    bindings: list[WorkspaceExecutionBinding] = field(default_factory=list)
    metadata: dict[str, dict[str, str]] = field(default_factory=dict)
    rows: dict[type, list[tuple[WorkspaceExecutionBinding, list[sa.Row]]]] = field(
        default_factory=lambda: {model: [] for model in _QUERIES}
    )

    @classmethod
    async def load(cls, ap: Application, metadata_keys: tuple[str, ...], plugins: StartupPlugins | None) -> StartupData:
        metadata_query = sa.select(WorkspaceMetadata).where(
            WorkspaceMetadata.workspace_uuid == sa.bindparam('workspace'), WorkspaceMetadata.key.in_(metadata_keys)
        )

        async def read(binding: WorkspaceExecutionBinding):
            workspace = binding.workspace_uuid
            manager = ap.persistence_mgr
            metadata = {}
            if metadata_keys:
                result = await manager.execute_async(metadata_query, {'workspace': workspace})
                metadata = {row.key: row.value for row in result}
            if plugins is not None:
                # Record coverage before awaiting the read so a concurrent write
                # cannot be overwritten by a late result.
                plugins.bindings[workspace] = binding
                if settings := await startup_settings(manager, workspace):
                    plugins.settings[workspace] = settings
            rows = {}
            for model, query in _QUERIES.items():
                result = await manager.execute_async(query, {'workspace': workspace})
                if items := result.all():
                    rows[model] = items
            return binding, metadata, rows

        data = cls()
        for binding, metadata, rows in await ap.workspace_service.read_active_workspaces(read):
            data.bindings.append(binding)
            data.metadata[binding.workspace_uuid] = metadata
            for model, items in rows.items():
                data.rows[model].append((binding, items))
        return data


async def load_cloud_rows(
    ap: Application, model: type, consume: Callable[[WorkspaceExecutionBinding, list[sa.Row]], Awaitable[None]]
) -> None:
    """Give each manager only its rows, retaining a scoped live reload path."""
    service = ap.workspace_service
    startup = getattr(service, 'startup_data', None)
    if isinstance(startup, StartupData):
        # Adapter construction and pipeline compilation can be CPU-only for
        # thousands of rows. Let directory polling run between small groups.
        service.require_active_projection()
        for index, (binding, rows) in enumerate(startup.rows[model]):
            if index and index % 16 == 0:
                await asyncio.sleep(0)
                service.require_active_projection()
            async with ap.persistence_mgr.tenant_scope(binding.workspace_uuid):
                await consume(binding, rows)
        return

    list_bindings = getattr(service, 'list_active_execution_bindings', None)
    tenant_uow = getattr(ap.persistence_mgr, 'tenant_uow', None)
    if not callable(list_bindings) or not callable(tenant_uow):
        raise RuntimeError('Cloud loading requires explicit instance discovery and tenant UoWs')
    for binding in await list_bindings():
        async with tenant_uow(binding.workspace_uuid):
            result = await ap.persistence_mgr.execute_async(_QUERIES[model], {'workspace': binding.workspace_uuid})
            await consume(binding, result.all())
