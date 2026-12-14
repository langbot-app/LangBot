"""Database-backed configuration counts for Workspace heartbeats."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import sqlalchemy

if TYPE_CHECKING:
    from .mgr import PersistenceManager


# Agent, workflow and schedule rows need scoped queries. Cache them for one
# hour across five-minute Cloud ticks. Unavailable counts stay at -1.
_AGENT_COUNT_CACHE_TTL_SECONDS = 3600
_agent_count_cache: dict[str, tuple[float, dict[str, int]]] = {}


async def _workspace_agent_kind_counts(persistence: PersistenceManager, workspace_uuid: str) -> dict[str, int]:
    """Count one Workspace's Agents per ``kind``; empty when unavailable."""
    if not workspace_uuid:
        return {}
    now = time.monotonic()
    cached = _agent_count_cache.get(workspace_uuid)
    if cached is not None and cached[0] > now:
        return dict(cached[1])
    counts: dict[str, int] = {}
    try:
        from ..entity.persistence import agent as persistence_agent

        statement = sqlalchemy.select(persistence_agent.Agent.kind, sqlalchemy.func.count()).group_by(
            persistence_agent.Agent.kind
        )
        tenant_uow = getattr(persistence, 'tenant_uow', None)
        if callable(tenant_uow):
            async with tenant_uow(workspace_uuid):
                result = await persistence.execute_async(statement)
        else:
            result = await persistence.execute_async(statement)
        for kind, count in result.all():
            counts[str(kind or 'agent')] = int(count or 0)
        # Workflows and their data tables are configuration rows too.
        from ..entity.persistence import workflow as persistence_workflow

        workflows = persistence_workflow.Workflow
        for key, model, condition in (
            ('workflow', workflows, sqlalchemy.true()),
            ('workflow_enabled', workflows, workflows.is_enabled.is_(True)),
            ('workflow_table', persistence_workflow.WorkflowTable, sqlalchemy.true()),
        ):
            statement = sqlalchemy.select(sqlalchemy.func.count()).select_from(model).where(condition)
            if callable(tenant_uow):
                async with tenant_uow(workspace_uuid):
                    counted = await persistence.execute_async(statement.where(model.workspace_uuid == workspace_uuid))
            else:
                counted = await persistence.execute_async(statement.where(model.workspace_uuid == workspace_uuid))
            counts[key] = int(counted.scalar() or 0)
    except Exception:
        counts = {}
    if counts:
        try:
            counts.update(await _workspace_schedule_counts(persistence, workspace_uuid))
        except Exception:
            pass
    _agent_count_cache[workspace_uuid] = (now + _AGENT_COUNT_CACHE_TTL_SECONDS, dict(counts))
    return counts


# Scheduled tasks by who owns them: chat reminders are counted apart from the
# tasks members, plugins and workflow schedules configure.
_SCHEDULE_COUNTS = ('schedule', 'schedule_active', 'schedule_reminder')


async def _workspace_schedule_counts(persistence: PersistenceManager, workspace_uuid: str) -> dict[str, int]:
    from ..entity.persistence.schedule import ScheduledTask

    task = ScheduledTask
    live = task.status != 'archived'
    configured = sqlalchemy.and_(live, task.owner_type != 'conversation')
    active = sqlalchemy.and_(configured, task.status == 'active', task.enabled.is_(True), task.manual_paused.is_(False))
    reminder = sqlalchemy.and_(live, task.owner_type == 'conversation')
    statement = sqlalchemy.select(
        *(sqlalchemy.func.sum(sqlalchemy.case((condition, 1), else_=0)) for condition in (configured, active, reminder))
    ).where(task.workspace_uuid == workspace_uuid)
    tenant_uow = getattr(persistence, 'tenant_uow', None)
    if callable(tenant_uow):
        async with tenant_uow(workspace_uuid):
            row = (await persistence.execute_async(statement)).one()
    else:
        row = (await persistence.execute_async(statement)).one()
    return {key: int(value or 0) for key, value in zip(_SCHEDULE_COUNTS, row)}


async def workspace_counts(persistence: PersistenceManager, workspace_uuid: str) -> dict[str, int]:
    """Return the same configuration fields in both deployment modes."""
    counts = await _workspace_agent_kind_counts(persistence, workspace_uuid)
    return {
        f'{key}_count': int(counts.get(key, default)) if counts else -1
        for key, default in (
            ('agent', 0),
            ('event_processor', 0),
            ('workflow', -1),
            ('workflow_enabled', -1),
            ('workflow_table', -1),
            *((key, -1) for key in _SCHEDULE_COUNTS),
        )
    }


async def standalone_counts(
    persistence: PersistenceManager, workspace_uuid: str, *, include_bots: bool
) -> dict[str, int]:
    """Only self-hosted instances use database counts for runtime resources."""
    from ..entity.persistence.bot import Bot
    from ..entity.persistence.mcp import MCPServer
    from ..entity.persistence.pipeline import LegacyPipeline
    from ..entity.persistence.rag import File, KnowledgeBase

    async def count(model, *conditions):
        try:
            statement = sqlalchemy.select(sqlalchemy.func.count()).select_from(model).where(*conditions)
            result = await persistence.execute_async(statement)
            return int(result.scalar() or 0)
        except Exception:
            return -1

    counts = {
        'pipeline_count': await count(LegacyPipeline),
        'mcp_server_count': await count(MCPServer),
        'knowledge_base_count': await count(KnowledgeBase),
        'kb_file_count': await count(File, File.workspace_uuid == workspace_uuid),
    }
    if include_bots:
        counts['bot_count'] = await count(Bot)
    return counts
